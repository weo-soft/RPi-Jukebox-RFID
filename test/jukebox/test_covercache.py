import hashlib
import sqlite3
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock

import pytest
import tornado.testing

from jukebox.api.server import EventBroker, make_application
from jukebox.covercache import (
    CoverCache,
    CoverImage,
    CoverResult,
    CoverNotFound,
    get_cover_cache,
    set_cover_cache,
)


JPEG = b'\xff\xd8\xff' + b'jpeg-data'
PNG = b'\x89PNG\r\n\x1a\n' + b'png-data'
GIF = b'GIF89a' + b'gif-data'
WEBP = b'RIFF' + (20).to_bytes(4, 'little') + b'WEBP' + b'webp-data'


@pytest.fixture
def make_cache(tmp_path):
    created = []

    def factory(subdir='covers', **kwargs):
        kwargs.setdefault('max_size_mb', 4)
        kwargs.setdefault('negative_ttl_seconds', 0.05)
        cache = CoverCache(tmp_path / subdir, **kwargs)
        created.append(cache)
        return cache

    yield factory
    for cache in created:
        cache.close()


def wait_for_state(cache, provider, source_key, version, state,
                   timeout=3.0):
    deadline = time.monotonic() + timeout
    result = cache.peek(provider, source_key, version)
    while result.state != state and time.monotonic() < deadline:
        time.sleep(0.01)
        result = cache.peek(provider, source_key, version)
    assert result.state == state, (
        f'Cover did not reach {state!r}; last state was {result.state!r}')
    return result


def image_fetcher(data, content_type='image/jpeg'):
    return Mock(return_value=CoverImage(data, content_type))


def test_resolve_fetches_once_and_returns_a_content_addressed_url(make_cache):
    cache = make_cache()
    fetcher = image_fetcher(JPEG)

    pending = cache.resolve('mpd', 'track-a', 'v1', fetcher)

    assert pending.state == 'pending'
    assert pending.retry_after is not None
    result = wait_for_state(cache, 'mpd', 'track-a', 'v1', 'ready')
    url = f'/cover-cache/{hashlib.sha256(JPEG).hexdigest()}.jpg'
    assert result == CoverResult('ready', url, None)
    assert fetcher.call_count == 1
    assert (cache.blob_dir / f'{hashlib.sha256(JPEG).hexdigest()}.jpg'
            ).read_bytes() == JPEG

    assert cache.resolve('mpd', 'track-a', 'v1', fetcher) == result
    assert fetcher.call_count == 1


def test_same_bytes_from_two_providers_share_one_blob(make_cache):
    cache = make_cache()
    fetcher = image_fetcher(JPEG)

    cache.resolve('mpd', 'track-a', 'v1', fetcher)
    cache.resolve('jellyfin', 'album-a', 'v1', fetcher)
    first = wait_for_state(cache, 'mpd', 'track-a', 'v1', 'ready')
    second = wait_for_state(cache, 'jellyfin', 'album-a', 'v1', 'ready')

    assert first.url == second.url
    assert fetcher.call_count == 2
    assert cache.stats()['blobs'] == 1
    assert len([path for path in cache.blob_dir.iterdir()
                if path.is_file()]) == 1


def test_peek_does_not_start_a_fetch(make_cache):
    cache = make_cache()
    fetcher = image_fetcher(JPEG)

    assert cache.peek('mpd', 'track-a', 'v1') == CoverResult(
        'missing', None, None)
    fetcher.assert_not_called()

    cache.resolve('mpd', 'track-a', 'v1', fetcher)
    wait_for_state(cache, 'mpd', 'track-a', 'v1', 'ready')
    assert cache.peek('mpd', 'track-a', 'v1').state == 'ready'
    assert cache.peek('mpd', 'track-a', 'other-version').state == 'missing'


def test_peek_many_matches_individual_peeks(make_cache):
    cache = make_cache()
    cache.resolve('jellyfin', 'album-a', 'v1', image_fetcher(JPEG))
    cache.resolve('jellyfin', 'album-b', 'v2', image_fetcher(PNG))
    cache.resolve('mpd', 'track-a', 'v1', image_fetcher(GIF))
    wait_for_state(cache, 'jellyfin', 'album-a', 'v1', 'ready')
    wait_for_state(cache, 'jellyfin', 'album-b', 'v2', 'ready')

    versions = {
        'album-a': 'v1',
        'album-b': 'v2',
        'album-c': 'v1',
    }
    results = cache.peek_many('jellyfin', versions)

    for source_key, version in versions.items():
        assert results[source_key] == cache.peek(
            'jellyfin', source_key, version)
    assert 'track-a' not in results
    assert cache.peek_many('jellyfin', {
        'album-b': 'v1',
    })['album-b'] == CoverResult('missing')
    assert cache.peek_many('jellyfin', {
        'album-b': '',
    })['album-b'].state == 'ready'
    assert cache.peek_many('jellyfin', {}) == {}


def test_peek_many_handles_more_keys_than_one_chunk(make_cache):
    cache = make_cache()
    versions = {f'album-{index}': 'v1' for index in range(1100)}

    results = cache.peek_many('jellyfin', versions)

    assert len(results) == len(versions)
    assert {result.state for result in results.values()} == {'missing'}


def test_pending_does_not_duplicate_the_fetch(make_cache):
    cache = make_cache()
    started = threading.Event()
    release = threading.Event()
    calls = []

    def fetcher():
        calls.append(1)
        started.set()
        release.wait(timeout=3)
        return CoverImage(JPEG, 'image/jpeg')

    try:
        first = cache.resolve('mpd', 'track-a', 'v1', fetcher)
        assert first.state == 'pending'
        assert started.wait(timeout=2)

        second = cache.resolve('mpd', 'track-a', 'v1', fetcher)
        third = cache.resolve('mpd', 'track-a', 'v1', fetcher)

        assert second.state == 'pending'
        assert second.retry_after is not None
        assert third.state == 'pending'
        assert len(calls) == 1
        assert cache.peek('mpd', 'track-a', 'v1').state == 'pending'
    finally:
        release.set()
    wait_for_state(cache, 'mpd', 'track-a', 'v1', 'ready')
    assert len(calls) == 1


def test_definitive_not_found_is_missing_and_not_retried(make_cache):
    cache = make_cache()
    fetcher = Mock(side_effect=CoverNotFound('no cover'))

    cache.resolve('mpd', 'track-a', 'v1', fetcher)

    result = wait_for_state(cache, 'mpd', 'track-a', 'v1', 'missing')
    assert result == CoverResult('missing', None, None)
    assert cache.resolve('mpd', 'track-a', 'v1', fetcher) == result
    assert fetcher.call_count == 1


def test_fetch_error_waits_for_the_negative_ttl(make_cache):
    cache = make_cache(negative_ttl_seconds=0.1)
    fetcher = Mock(side_effect=[
        RuntimeError('offline'),
        CoverImage(JPEG, 'image/jpeg'),
    ])

    cache.resolve('mpd', 'track-a', 'v1', fetcher)

    error = wait_for_state(cache, 'mpd', 'track-a', 'v1', 'error')
    assert error.url is None
    assert error.retry_after is not None
    assert error.retry_after > 0
    assert cache.resolve('mpd', 'track-a', 'v1', fetcher).state == 'error'
    assert fetcher.call_count == 1

    time.sleep(0.15)
    assert cache.resolve('mpd', 'track-a', 'v1', fetcher).state == 'pending'
    wait_for_state(cache, 'mpd', 'track-a', 'v1', 'ready')
    assert fetcher.call_count == 2


def test_version_change_replaces_the_entry_and_its_blob(make_cache):
    cache = make_cache()
    jpeg_fetcher = image_fetcher(JPEG)
    png_fetcher = image_fetcher(PNG, 'image/png')

    cache.resolve('mpd', 'track-a', 'v1', jpeg_fetcher)
    old = wait_for_state(cache, 'mpd', 'track-a', 'v1', 'ready')
    cache.resolve('mpd', 'track-a', 'v2', png_fetcher)
    new = wait_for_state(cache, 'mpd', 'track-a', 'v2', 'ready')

    assert new.url != old.url
    assert cache.peek('mpd', 'track-a', 'v1').state == 'missing'
    assert cache.peek('mpd', 'track-a', 'v2') == new
    assert cache.stats()['blobs'] == 1
    old_blob = cache.blob_dir / f'{hashlib.sha256(JPEG).hexdigest()}.jpg'
    assert not old_blob.exists()


def test_startup_turns_open_entries_into_retryable_errors(make_cache):
    cache = make_cache()
    for key in ('track-a', 'track-b'):
        cache.resolve('mpd', key, 'v1', image_fetcher(JPEG))
        wait_for_state(cache, 'mpd', key, 'v1', 'ready')
    connection = sqlite3.connect(cache.index_path)
    try:
        connection.execute(
            "UPDATE covers SET state = 'pending' WHERE source_key = ?",
            ('track-a',))
        connection.execute(
            "UPDATE covers SET state = 'error', retry_after = ? "
            'WHERE source_key = ?', (time.time() + 3600, 'track-b'))
        connection.commit()
    finally:
        connection.close()
    cache.close()

    restarted = make_cache()
    for key in ('track-a', 'track-b'):
        result = restarted.peek('mpd', key, 'v1')
        assert result.state == 'error'
        assert result.retry_after == 0.0
    assert restarted.stats()['states']['error'] == 2

    fetcher = image_fetcher(JPEG)
    for key in ('track-a', 'track-b'):
        assert restarted.resolve('mpd', key, 'v1', fetcher).state == 'pending'
        wait_for_state(restarted, 'mpd', key, 'v1', 'ready')
    assert fetcher.call_count == 2


def test_missing_blob_is_reported_and_recreated(make_cache):
    cache = make_cache()
    fetcher = image_fetcher(JPEG)
    cache.resolve('mpd', 'track-a', 'v1', fetcher)
    result = wait_for_state(cache, 'mpd', 'track-a', 'v1', 'ready')
    blob = cache.blob_dir / Path(result.url).name
    blob.unlink()

    assert cache.peek('mpd', 'track-a', 'v1') == CoverResult(
        'error', None, 0.0)
    assert cache.resolve('mpd', 'track-a', 'v1', fetcher).state == 'pending'
    wait_for_state(cache, 'mpd', 'track-a', 'v1', 'ready')
    assert fetcher.call_count == 2
    assert blob.exists()


def test_failed_blob_replace_leaves_no_temporary_file(make_cache, monkeypatch):
    import jukebox.covercache as covercache_module

    cache = make_cache()

    def fail_replace(source, target):
        raise OSError('disk full')

    monkeypatch.setattr(covercache_module.os, 'replace', fail_replace)
    cache.resolve('mpd', 'track-a', 'v1', image_fetcher(JPEG))
    result = wait_for_state(cache, 'mpd', 'track-a', 'v1', 'error')
    assert result.retry_after is not None
    assert list(cache.blob_dir.iterdir()) == []
    assert cache.stats()['blobs'] == 0


def test_flush_removes_only_the_requested_provider(make_cache):
    cache = make_cache()
    fetcher = image_fetcher(JPEG)
    cache.resolve('mpd', 'track-a', 'v1', fetcher)
    cache.resolve('jellyfin', 'album-a', 'v1', fetcher)
    wait_for_state(cache, 'mpd', 'track-a', 'v1', 'ready')
    wait_for_state(cache, 'jellyfin', 'album-a', 'v1', 'ready')

    cache.flush('mpd')

    assert cache.peek('mpd', 'track-a', 'v1').state == 'missing'
    assert cache.peek('jellyfin', 'album-a', 'v1').state == 'ready'
    assert cache.stats()['blobs'] == 1

    cache.flush('jellyfin')

    assert cache.stats()['entries'] == 0
    assert cache.stats()['blobs'] == 0
    assert list(cache.blob_dir.iterdir()) == []


def test_prune_keeps_only_the_requested_keys(make_cache):
    cache = make_cache()
    jpeg_fetcher = image_fetcher(JPEG)
    png_fetcher = image_fetcher(PNG, 'image/png')
    gif_fetcher = image_fetcher(GIF, 'image/gif')
    cache.resolve('mpd', 'track-a', 'v1', jpeg_fetcher)
    cache.resolve('mpd', 'track-b', 'v1', png_fetcher)
    cache.resolve('jellyfin', 'album-a', 'v1', gif_fetcher)
    for provider, key in (('mpd', 'track-a'), ('mpd', 'track-b'),
                          ('jellyfin', 'album-a')):
        wait_for_state(cache, provider, key, 'v1', 'ready')

    cache.prune('mpd', {'track-a'})

    assert cache.peek('mpd', 'track-a', 'v1').state == 'ready'
    assert cache.peek('mpd', 'track-b', 'v1').state == 'missing'
    assert cache.peek('jellyfin', 'album-a', 'v1').state == 'ready'
    assert cache.stats()['blobs'] == 2
    removed_blob = cache.blob_dir / f'{hashlib.sha256(PNG).hexdigest()}.png'
    assert not removed_blob.exists()


def test_lru_evicts_the_least_recently_used_cover(make_cache):
    cache = make_cache(max_size_mb=0.002)
    images = {
        'track-a': b'\xff\xd8\xff' + b'a' * 900,
        'track-b': b'\xff\xd8\xff' + b'b' * 900,
        'track-c': b'\xff\xd8\xff' + b'c' * 900,
    }
    for key, data in images.items():
        cache.resolve('mpd', key, 'v1', image_fetcher(data))
        wait_for_state(cache, 'mpd', key, 'v1', 'ready')
        time.sleep(0.01)

    assert cache.stats()['blobs'] == 2
    assert cache.stats()['size_bytes'] < cache.stats()['max_size_bytes']
    assert cache.peek('mpd', 'track-a', 'v1').state == 'missing'
    assert cache.peek('mpd', 'track-b', 'v1').state == 'ready'
    assert cache.peek('mpd', 'track-c', 'v1').state == 'ready'


def test_corrupt_index_is_recreated(make_cache):
    cache = make_cache()
    fetcher = image_fetcher(JPEG)
    cache.resolve('mpd', 'track-a', 'v1', fetcher)
    wait_for_state(cache, 'mpd', 'track-a', 'v1', 'ready')
    cache.close()
    cache.index_path.write_bytes(b'not a sqlite database')

    restarted = make_cache()

    assert restarted.stats()['entries'] == 0
    assert restarted.peek('mpd', 'track-a', 'v1').state == 'missing'
    restarted.resolve('mpd', 'track-a', 'v1', fetcher)
    wait_for_state(restarted, 'mpd', 'track-a', 'v1', 'ready')


def test_magic_bytes_win_over_declared_content_type(make_cache):
    cache = make_cache()
    declared = image_fetcher(PNG, 'image/jpeg')
    cache.resolve('mpd', 'track-a', 'v1', declared)
    result = wait_for_state(cache, 'mpd', 'track-a', 'v1', 'ready')

    assert result.url == (
        f'/cover-cache/{hashlib.sha256(PNG).hexdigest()}.png')


class CoverRouteTest(tornado.testing.AsyncHTTPTestCase):
    def get_app(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.cache = CoverCache(Path(self.temporary.name) / 'covers',
                                max_size_mb=4)
        set_cover_cache(self.cache)
        self.executor = ThreadPoolExecutor(max_workers=1)
        return make_application(
            EventBroker(),
            self.executor,
            rpc_processor=lambda request: None,
            library=object(),
            spotify_service=object(),
        )

    def tearDown(self):
        self.cache.close()
        set_cover_cache(None)
        self.temporary.cleanup()
        self.executor.shutdown(wait=True, cancel_futures=True)
        super().tearDown()

    def test_cached_blob_is_served_under_the_cover_cache_path(self):
        self.cache.resolve('mpd', 'track-a', 'v1', image_fetcher(JPEG))
        result = wait_for_state(
            self.cache, 'mpd', 'track-a', 'v1', 'ready')

        response = self.fetch(result.url)

        assert response.code == 200
        assert response.body == JPEG
        assert response.headers['Content-Type'].startswith('image/jpeg')

    def test_invalid_cover_paths_are_rejected(self):
        blob_hash = hashlib.sha256(JPEG).hexdigest()
        for path in (
            '/cover-cache/not-a-hash.jpg',
            f'/cover-cache/{blob_hash}.bmp',
            f'/cover-cache/{blob_hash.upper()}.jpg',
            '/cover-cache/..%2Findex.sqlite',
            f'/cover-cache/{blob_hash}.jpg/../../index.sqlite',
        ):
            assert self.fetch(path).code == 404


class CoverRouteDisabledTest(tornado.testing.AsyncHTTPTestCase):
    def setUp(self):
        set_cover_cache(None)
        super().setUp()

    def get_app(self):
        self.executor = ThreadPoolExecutor(max_workers=1)
        return make_application(
            EventBroker(),
            self.executor,
            rpc_processor=lambda request: None,
            library=object(),
            spotify_service=object(),
        )

    def tearDown(self):
        self.executor.shutdown(wait=True, cancel_futures=True)
        set_cover_cache(None)
        super().tearDown()

    def test_cover_route_is_disabled_without_a_cache(self):
        blob_hash = hashlib.sha256(JPEG).hexdigest()
        response = self.fetch(f'/cover-cache/{blob_hash}.jpg')

        assert response.code == 404
        assert get_cover_cache() is None


def test_pin_protects_from_flush_prune_and_eviction(make_cache):
    cache = make_cache(max_size_mb=0.002)
    pinned_fetcher = image_fetcher(b'\xff\xd8\xff' + b'a' * 900)
    other_fetcher = image_fetcher(b'\xff\xd8\xff' + b'b' * 900)

    cache.pin('jellyfin', 'jellyfin:album:a', 'v1', pinned_fetcher)
    wait_for_state(cache, 'jellyfin', 'jellyfin:album:a', 'v1', 'ready')
    assert cache.stats()['pinned'] == 1

    cache.resolve('mpd', 'track-b', 'v1', other_fetcher)
    wait_for_state(cache, 'mpd', 'track-b', 'v1', 'ready')
    time.sleep(0.01)
    cache.resolve('mpd', 'track-c', 'v1', other_fetcher)
    wait_for_state(cache, 'mpd', 'track-c', 'v1', 'ready')
    time.sleep(0.01)

    assert cache.peek('jellyfin', 'jellyfin:album:a', 'v1').state == 'ready'
    assert cache.stats()['pinned'] == 1

    cache.flush('jellyfin')
    assert cache.peek('jellyfin', 'jellyfin:album:a', 'v1').state == 'ready'
    cache.prune('mpd', set())
    assert cache.peek('jellyfin', 'jellyfin:album:a', 'v1').state == 'ready'

    cache.flush('jellyfin', force=True)
    assert cache.peek('jellyfin', 'jellyfin:album:a', 'v1').state == 'missing'
    assert cache.stats()['blobs'] == 0


def test_unpin_allows_eviction_again(make_cache):
    cache = make_cache(max_size_mb=0.002)
    cache.pin(
        'jellyfin', 'jellyfin:album:a', 'v1',
        image_fetcher(b'\xff\xd8\xff' + b'a' * 900))
    wait_for_state(cache, 'jellyfin', 'jellyfin:album:a', 'v1', 'ready')

    cache.unpin('jellyfin', 'jellyfin:album:a')
    assert cache.stats()['pinned'] == 0
    for key in ('track-b', 'track-c'):
        cache.resolve(
            'mpd', key, 'v1',
            image_fetcher(b'\xff\xd8\xff' + key[-1].encode() * 900))
        wait_for_state(cache, 'mpd', key, 'v1', 'ready')
        time.sleep(0.01)

    assert cache.peek('jellyfin', 'jellyfin:album:a', 'v1').state == 'missing'
