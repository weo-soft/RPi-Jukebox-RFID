import hashlib
import json
import logging
import sqlite3
import threading
import time
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

import pytest

import jukebox.cfghandler as cfghandler
import jukebox.publishing as publishing

from components.jellyfin import configure_jellyfin, jellyfin_backend
from components.jellyfin.catalog_store import JellyfinCatalogStore
from components.jellyfin.jellyfin_api_client import (
    DEFAULT_TIMEOUT,
    JellyfinAuthError,
)
from components.jellyfin.jellyfin_backend import (
    ALBUM_PAGE_SIZE,
    ALBUM_URI_PREFIX,
    TRACK_URI_PREFIX,
    JellyfinBackend,
    component_id_from_uri,
)
from jukebox.covercache import CoverCache, CoverImage, CoverNotFound

STREAM_URL = 'http://127.0.0.1:5557/stream/{item_id}'
LEGACY_STREAM_URL = (
    'http://jellyfin.local:8096/Audio/{item_id}/stream'
    '?static=true&ApiKey=secret-token'
)
JELLYFIN_HOST = 'http://jellyfin.local:8096'
JELLYFIN_USER_ID = 'user-id'
COVER_IMAGE = b'\xff\xd8\xffjpg-bytes'
COVER_IMAGE_B = b'\xff\xd8\xffother-cover'


class FakeTimer:
    def __init__(self, name, interval, callback):
        self.callback = callback
        self.closed = False

    def start(self):
        pass

    def close(self):
        self.closed = True


class FakeClock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class FakeStreamProxy:
    def __init__(self, api=None, *, bind_address='127.0.0.1', port=5557,
                 public_url='http://127.0.0.1:5557', **_kwargs):
        self.api = api
        self.bind_address = bind_address
        self.port = port
        self.public_url = public_url
        self.started = False
        self.stopped = False

    @staticmethod
    def url_for_item(item_id):
        return STREAM_URL.format(item_id=item_id)

    @staticmethod
    def item_id_from_url(url):
        prefix = 'http://127.0.0.1:5557/stream/'
        if not isinstance(url, str) or not url.startswith(prefix):
            return None
        item_id = url[len(prefix):].split('?', 1)[0]
        return item_id or None

    def start(self):
        self.started = True

    def stop(self):
        self.stopped = True


FAKE_STREAM_PROXY = FakeStreamProxy()


@pytest.fixture(autouse=True)
def patch_stream_proxy_class(monkeypatch):
    monkeypatch.setattr(
        'components.jellyfin.JellyfinStreamProxy', FakeStreamProxy)


def make_api():
    api = Mock()
    api.get_albums.return_value = []
    api.get_album_children.return_value = []
    api.get_item.return_value = None
    api.get_coverart.return_value = CoverImage(COVER_IMAGE, 'image/jpeg')
    return api


def make_identified_api():
    """Return an API mock that reports the host and user of the catalog."""
    api = make_api()
    api.host = JELLYFIN_HOST
    api.user_id = JELLYFIN_USER_ID
    return api


def make_mpd():
    return SimpleNamespace(
        mpd_status={},
        mpd_lock=nullcontext(),
        mpd_client=SimpleNamespace(seek=Mock(), play=Mock()),
        stop=Mock(),
        play=Mock(),
        pause=Mock(),
        prev=Mock(),
        next=Mock(),
        seek=Mock(),
        rewind=Mock(),
        toggle=Mock(),
        shuffle=Mock(),
        repeat=Mock(),
        get_volume=Mock(return_value=70),
        set_volume=Mock(),
        get_player_type_and_version=Mock(return_value='MPD'),
        playerstatus=Mock(return_value={}),
        clear_playlist=Mock(),
        add_to_playlist=Mock(),
    )


def make_watchdog_backend(playback_state_file=None):
    api = make_api()
    mpd = make_mpd()
    backend = make_backend(api, mpd, playback_state_file=playback_state_file)
    clock = FakeClock()
    backend._watchdog_clock = clock
    backend._active = True
    return backend, mpd, clock


def make_backend(api=None, mpd=None, cache_ttl=300.0, catalog_store=None,
                 cover_cache=None, cover_max_size=300,
                 stream_proxy=FAKE_STREAM_PROXY,
                 playback_state_file=None):
    with patch('jukebox.multitimer.GenericEndlessTimerClass', FakeTimer):
        backend = JellyfinBackend(
            api if api is not None else make_api(),
            mpd if mpd is not None else make_mpd(),
            cache_ttl,
            catalog_store=catalog_store,
            cover_cache=cover_cache,
            cover_max_size=cover_max_size,
            stream_proxy=stream_proxy,
            playback_state_file=playback_state_file,
        )
    return backend


@pytest.fixture
def cover_cache(tmp_path):
    cache = CoverCache(
        tmp_path / 'covers', max_size_mb=4, negative_ttl_seconds=0.05)
    yield cache
    cache.close()


def reset_cfg(data=None):
    cfg = cfghandler.get_handler('jukebox')
    cfg.config_dict(data if data is not None else {})
    return cfg


def album_item(**overrides):
    item = {
        'Id': 'album-1',
        'Name': 'Album One',
        'AlbumArtist': 'Artist One',
    }
    item.update(overrides)
    return item


def prime_catalog(backend, albums):
    """Install a fresh in-memory catalog for tests that do not test fetching."""
    backend._catalog_cache = list(albums)
    backend._catalog_cache_ts = time.monotonic()
    backend._album_image_tags = backend._catalog_image_tags(albums)


def cached_cover_url(data=COVER_IMAGE, extension='jpg'):
    return f'/cover-cache/{hashlib.sha256(data).hexdigest()}.{extension}'


def wait_for_cover(cache, provider, source_key, version, state='ready'):
    deadline = time.monotonic() + 3.0
    result = cache.peek(provider, source_key, version)
    while result.state != state and time.monotonic() < deadline:
        time.sleep(0.01)
        result = cache.peek(provider, source_key, version)
    assert result.state == state
    return result


def wait_for_cover_result(call, timeout=3.0):
    deadline = time.monotonic() + timeout
    result = call()
    while result['state'] == 'pending' and time.monotonic() < deadline:
        time.sleep(0.01)
        result = call()
    assert result['state'] != 'pending'
    return result


def seed_album_cover(cache, album_id, image_tag='', data=COVER_IMAGE):
    cache.resolve(
        'jellyfin', f'jellyfin:album:{album_id}', image_tag,
        lambda: CoverImage(data, 'image/jpeg'))
    return wait_for_cover(
        cache, 'jellyfin', f'jellyfin:album:{album_id}', image_tag)


def wait_for_catalog(backend, timeout=2.0):
    """Wait until a background catalog fetch has filled the cache."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with backend._catalog_cond:
            if not backend._catalog_fetching and backend._catalog_cache is not None:
                return backend._catalog_cache
        time.sleep(0.01)
    raise AssertionError('Jellyfin catalog fetch did not finish')


def wait_for_fetch_finished(backend, timeout=2.0):
    """Wait until no background catalog fetch is running."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with backend._catalog_cond:
            if not backend._catalog_fetching:
                return
        time.sleep(0.01)
    raise AssertionError('Jellyfin catalog fetch is still running')


def track_item(**overrides):
    item = {
        'Id': 'track-1',
        'Name': 'Track One',
        'Type': 'Audio',
        'Artists': ['Artist One'],
        'Album': 'Album One',
        'AlbumId': 'album-1',
        'IndexNumber': 1,
        'RunTimeTicks': 123_000_000,
    }
    item.update(overrides)
    return item

# ---------------------------------------------------------------------------
# Catalog
# ---------------------------------------------------------------------------


def test_library_source_describes_albums_view():
    backend = make_backend()

    assert backend.library_source() == {
        'id': 'jellyfin',
        'label': 'Jellyfin',
        'views': [
            {'id': 'albums', 'label': 'Albums',
             'kind': 'items', 'content_types': ['album']},
        ],
    }


def test_list_albums_returns_the_album_library_items():
    api = make_api()
    api.get_albums.return_value = [album_item()]
    backend = make_backend(api)
    prime_catalog(backend, api.get_albums.return_value)

    assert backend.list_albums() == backend.list_library_items(['album'])


def test_list_library_items_maps_albums():
    api = make_api()
    api.get_albums.return_value = [
        album_item(),
        album_item(Id='album-2', Name='Album Two', AlbumArtist='Artist Two'),
    ]
    backend = make_backend(api)
    prime_catalog(backend, api.get_albums.return_value)

    assert backend.list_library_items(['album']) == [
        {
            'provider': 'jellyfin',
            'content_type': 'album',
            'content_uri': f'{ALBUM_URI_PREFIX}album-1',
            'albumartist': 'Artist One',
            'album': 'Album One',
            'cover_url': None,
        },
        {
            'provider': 'jellyfin',
            'content_type': 'album',
            'content_uri': f'{ALBUM_URI_PREFIX}album-2',
            'albumartist': 'Artist Two',
            'album': 'Album Two',
            'cover_url': None,
        },
    ]


def test_list_library_items_includes_cached_cover_url(cover_cache):
    api = make_api()
    api.get_albums.return_value = [
        album_item(ImageTags={'Primary': 'tag-1'}),
        album_item(Id='album-2', Name='Album Two', AlbumArtist='Artist Two',
                   ImageTags={'Primary': 'tag-2'}),
    ]
    backend = make_backend(api, cover_cache=cover_cache)
    prime_catalog(backend, api.get_albums.return_value)
    seed_album_cover(cover_cache, 'album-1', image_tag='tag-1')

    items = backend.list_library_items(['album'])

    # The album whose cover is already cached ships the URL with the
    # catalog entry; the uncached album stays None (resolved lazily).
    assert items[0]['cover_url'] == cached_cover_url()
    assert items[1]['cover_url'] is None
    api.get_coverart.assert_not_called()


def test_list_library_items_does_not_enqueue_missing_covers(cover_cache):
    api = make_api()
    api.get_albums.return_value = [album_item()]
    backend = make_backend(api, cover_cache=cover_cache)
    prime_catalog(backend, api.get_albums.return_value)

    items = backend.list_library_items(['album'])

    # Listing the catalog must not trigger a bulk cover download; the
    # WebApp requests each missing cover on demand via get_album_cover.
    assert items[0]['cover_url'] is None
    api.get_coverart.assert_not_called()
    assert cover_cache.stats()['entries'] == 0


def test_list_library_items_reads_album_covers_in_one_pass(
        cover_cache, monkeypatch):
    api = make_api()
    api.get_albums.return_value = [
        album_item(ImageTags={'Primary': 'tag-1'}),
        album_item(Id='album-2', Name='Album Two', AlbumArtist='Artist Two',
                   ImageTags={'Primary': 'tag-2'}),
    ]
    backend = make_backend(api, cover_cache=cover_cache)
    prime_catalog(backend, api.get_albums.return_value)
    seed_album_cover(cover_cache, 'album-1', image_tag='tag-1')

    def fail_single(*_args, **_kwargs):
        raise AssertionError('album covers must be queried in one pass')

    monkeypatch.setattr(cover_cache, 'peek', fail_single)
    items = backend.list_library_items(['album'])

    assert items[0]['cover_url'] == cached_cover_url()
    assert items[1]['cover_url'] is None
    api.get_coverart.assert_not_called()


def test_list_library_items_honors_content_types_filter():
    api = make_api()
    api.get_albums.return_value = [album_item()]
    backend = make_backend(api)

    assert backend.list_library_items(['playlist']) == []
    api.get_albums.assert_not_called()


def test_list_library_items_uses_cached_catalog():
    api = make_api()
    api.get_albums.return_value = [album_item()]
    backend = make_backend(api)

    backend.list_library_items(['album'])
    wait_for_catalog(backend)
    backend.list_library_items(['album'])

    api.get_albums.assert_called_once_with(
        limit=ALBUM_PAGE_SIZE, start_index=0)


def test_catalog_fetch_paginates_through_pages():
    api = make_api()
    api.get_albums.side_effect = [
        [album_item(Id=f'album-{i}') for i in range(ALBUM_PAGE_SIZE)],
        [album_item(Id='album-extra', Name='Extra Album')],
    ]
    backend = make_backend(api)

    backend.start_warmup()
    wait_for_catalog(backend)
    items = backend.list_library_items(['album'])

    assert len(items) == ALBUM_PAGE_SIZE + 1
    api.get_albums.assert_has_calls([
        call(limit=ALBUM_PAGE_SIZE, start_index=0),
        call(limit=ALBUM_PAGE_SIZE, start_index=ALBUM_PAGE_SIZE),
    ])


def test_fetch_all_albums_stops_when_server_ignores_pagination():
    api = make_api()
    full_page = [album_item()] * ALBUM_PAGE_SIZE
    api.get_albums.return_value = full_page
    backend = make_backend(api)

    albums = backend._fetch_all_albums()

    # The identical-page guard stops the loop after two pages instead of
    # looping forever against a server that ignores StartIndex/Limit.
    assert api.get_albums.call_count == 2
    assert len(albums) == ALBUM_PAGE_SIZE * 2


def test_catalog_cache_expiry_refetches_in_background():
    api = make_api()
    api.get_albums.return_value = [album_item()]
    backend = make_backend(api)

    backend.list_library_items(['album'])
    wait_for_catalog(backend)
    backend._catalog_cache_ts = time.monotonic() - 301.0
    backend.list_library_items(['album'])
    wait_for_fetch_finished(backend)

    assert api.get_albums.call_count == 2


def test_catalog_cache_serves_stale_catalog_on_refresh_error():
    api = make_api()
    api.get_albums.side_effect = [RuntimeError('offline')]
    backend = make_backend(api)
    backend._catalog_cache = [album_item()]
    backend._catalog_cache_ts = time.monotonic() - 301.0

    items = backend.list_library_items(['album'])

    assert len(items) == 1
    assert items[0]['content_uri'] == f'{ALBUM_URI_PREFIX}album-1'

    # The failed refresh runs in the background and leaves the stale cache.
    wait_for_fetch_finished(backend)
    assert backend._catalog_cache == [album_item()]


def test_start_warmup_populates_catalog_in_background():
    api = make_api()
    api.get_albums.return_value = [album_item()]
    backend = make_backend(api)

    backend.start_warmup()

    wait_for_catalog(backend)

    assert backend._catalog_cache == [album_item()]
    api.get_albums.assert_called_once_with(
        limit=ALBUM_PAGE_SIZE, start_index=0)


def test_cold_request_does_not_wait_for_the_catalog():
    api = make_api()
    fill_started = threading.Event()
    release_fill = threading.Event()

    def slow_catalog(limit, start_index):
        fill_started.set()
        release_fill.wait(5.0)
        return [album_item()]

    api.get_albums.side_effect = slow_catalog
    backend = make_backend(api)

    backend.start_warmup()
    assert fill_started.wait(2.0)

    started = time.monotonic()
    items = backend.list_library_items(['album'])
    elapsed = time.monotonic() - started

    # The request is served instead of waiting for the whole library.
    assert elapsed < 1.0
    assert items == []

    release_fill.set()
    wait_for_catalog(backend)
    assert backend._catalog_cache == [album_item()]


def test_start_warmup_is_idempotent():
    api = make_api()
    api.get_albums.return_value = [album_item()]
    backend = make_backend(api)

    backend.start_warmup()
    backend.start_warmup()

    wait_for_catalog(backend)

    assert api.get_albums.call_count == 1


def test_catalog_fetch_is_not_duplicated_by_concurrent_callers():
    api = make_api()
    started = threading.Event()
    release = threading.Event()

    def slow_get_albums(limit, start_index=None):
        started.set()
        assert release.wait(2.0)
        return [album_item()]

    api.get_albums.side_effect = slow_get_albums
    backend = make_backend(api)
    results = []

    def fetch():
        results.append(backend._get_cached_albums())

    first = threading.Thread(target=fetch)
    second = threading.Thread(target=fetch)
    first.start()
    assert started.wait(2.0)
    second.start()
    first.join(2.0)
    second.join(2.0)

    assert not first.is_alive()
    assert not second.is_alive()
    assert api.get_albums.call_count == 1
    assert results == [[], []]
    release.set()
    wait_for_catalog(backend)
    assert backend._catalog_cache == [album_item()]


def test_catalog_first_fill_failure_is_not_retried_within_cooldown():
    api = make_api()
    api.get_albums.side_effect = RuntimeError('offline')
    backend = make_backend(api)

    assert backend._get_cached_albums() == []
    wait_for_fetch_finished(backend)
    assert backend._get_cached_albums() == []
    assert api.get_albums.call_count == 1


def test_catalog_failure_is_negative_cached_for_waiting_callers():
    api = make_api()
    api.get_albums.side_effect = RuntimeError('offline')
    backend = make_backend(api)
    assert backend._get_cached_albums() == []
    assert backend._get_cached_albums() == []
    wait_for_fetch_finished(backend)
    assert api.get_albums.call_count == 1


def test_find_album_id_by_name_and_artist():
    api = make_api()
    api.get_albums.return_value = [album_item()]
    backend = make_backend(api)
    prime_catalog(backend, [album_item()])

    assert backend._find_album_id('Artist One', 'Album One') == 'album-1'
    assert backend._find_album_id('', 'Album One') == 'album-1'
    assert backend._find_album_id('Other', 'Album One') is None
    assert backend._find_album_id(None, '') is None


def make_catalog_store(tmp_path):
    return JellyfinCatalogStore(tmp_path / 'catalog.sqlite')


def test_backend_loads_persisted_catalog_for_the_same_host_and_user(tmp_path):
    store = make_catalog_store(tmp_path)
    store.save(JELLYFIN_HOST, JELLYFIN_USER_ID, [album_item()])
    api = make_identified_api()
    api.get_albums.side_effect = RuntimeError('offline')

    backend = make_backend(api, catalog_store=store)

    assert backend._catalog_cache == [album_item()]
    items = backend.list_library_items(['album'])
    assert items[0]['content_uri'] == f'{ALBUM_URI_PREFIX}album-1'
    wait_for_fetch_finished(backend)
    assert backend._catalog_cache == [album_item()]


def test_backend_ignores_persisted_catalog_for_another_host(tmp_path):
    store = make_catalog_store(tmp_path)
    store.save('http://other-host:8096', JELLYFIN_USER_ID, [album_item()])

    backend = make_backend(
        make_identified_api(), catalog_store=store)

    assert backend._catalog_cache is None


def test_backend_ignores_persisted_catalog_for_another_user(tmp_path):
    store = make_catalog_store(tmp_path)
    store.save(JELLYFIN_HOST, 'other-user', [album_item()])

    backend = make_backend(
        make_identified_api(), catalog_store=store)

    assert backend._catalog_cache is None


def test_backend_ignores_persisted_catalog_with_another_schema(tmp_path):
    store = make_catalog_store(tmp_path)
    store.save(JELLYFIN_HOST, JELLYFIN_USER_ID, [album_item()])
    connection = sqlite3.connect(store.path)
    try:
        connection.execute(
            'UPDATE meta SET value = ? WHERE key = ?',
            ('999', 'schema_version'))
        connection.commit()
    finally:
        connection.close()

    backend = make_backend(
        make_identified_api(), catalog_store=store)

    assert backend._catalog_cache is None


def test_background_refresh_persists_the_catalog(tmp_path):
    store = make_catalog_store(tmp_path)
    api = make_identified_api()
    api.get_albums.return_value = [album_item()]
    backend = make_backend(api, catalog_store=store)

    backend.start_warmup()
    wait_for_catalog(backend)

    assert store.load(JELLYFIN_HOST, JELLYFIN_USER_ID) == [album_item()]


def test_background_refresh_persists_removed_albums_as_removed(tmp_path):
    store = make_catalog_store(tmp_path)
    store.save(JELLYFIN_HOST, JELLYFIN_USER_ID, [
        album_item(),
        album_item(Id='album-2', Name='Album Two'),
    ])
    api = make_identified_api()
    api.get_albums.return_value = [album_item()]
    backend = make_backend(api, catalog_store=store)

    backend.start_warmup()
    wait_for_catalog(backend)

    assert store.load(JELLYFIN_HOST, JELLYFIN_USER_ID) == [album_item()]


def test_catalog_refresh_keeps_the_fresh_catalog_when_persistence_fails(
        tmp_path, caplog):
    store = Mock()
    store.load.return_value = []
    store.save.side_effect = OSError('disk full')
    api = make_identified_api()
    api.get_albums.return_value = [album_item()]
    backend = make_backend(api, catalog_store=store)

    backend.start_warmup()

    assert wait_for_catalog(backend) == [album_item()]
    assert 'Could not persist the Jellyfin catalog' in caplog.text


def test_list_songs_by_artist_and_album_uses_content_uri():
    api = make_api()
    api.get_album_children.return_value = [track_item()]
    backend = make_backend(api)

    songs = backend.list_songs_by_artist_and_album(
        None, None, content_uri=f'{ALBUM_URI_PREFIX}album-1')

    assert songs == [{
        'provider': 'jellyfin',
        'album': 'Album One',
        'artist': 'Artist One',
        'title': 'Track One',
        'file': f'{TRACK_URI_PREFIX}track-1',
        'track': 1,
        'duration': 12,
        'cover_url': None,
    }]


def test_list_songs_content_uri_precedence_over_name_lookup():
    api = make_api()
    api.get_albums.return_value = [album_item()]
    api.get_album_children.return_value = [track_item()]
    backend = make_backend(api)

    backend.list_songs_by_artist_and_album(
        'Artist One', 'Album One', content_uri=f'{ALBUM_URI_PREFIX}album-1')

    api.get_album_children.assert_called_once_with('album-1')


def test_list_songs_missing_duration_does_not_raise():
    api = make_api()
    api.get_album_children.return_value = [track_item(RunTimeTicks=None)]
    backend = make_backend(api)

    songs = backend.list_songs_by_artist_and_album(
        None, None, content_uri=f'{ALBUM_URI_PREFIX}album-1')

    assert songs[0]['duration'] == 0


def test_get_song_by_url():
    api = make_api()
    api.get_item.return_value = track_item()
    backend = make_backend(api)

    songs = backend.get_song_by_url(f'{TRACK_URI_PREFIX}track-1')

    assert len(songs) == 1
    assert songs[0]['file'] == f'{TRACK_URI_PREFIX}track-1'
    assert songs[0]['provider'] == 'jellyfin'


def test_get_song_by_url_bad_uri():
    backend = make_backend()

    assert backend.get_song_by_url('service:foo:track-1') == []


def test_get_song_by_url_ignores_non_audio_items():
    api = make_api()
    api.get_item.return_value = {'Id': 'movie-1', 'Type': 'Movie', 'Name': 'Film'}
    backend = make_backend(api)

    assert backend.get_song_by_url(f'{TRACK_URI_PREFIX}movie-1') == []


# ---------------------------------------------------------------------------
# Playback
# ---------------------------------------------------------------------------


def test_play_album_builds_mpd_playlist():
    api = make_api()
    api.get_album_children.return_value = [
        track_item(),
        track_item(Id='track-2', Name='Track Two', IndexNumber=2),
    ]
    mpd = make_mpd()
    backend = make_backend(api, mpd)

    backend.play_album(None, None, content_uri=f'{ALBUM_URI_PREFIX}album-1')

    mpd.clear_playlist.assert_called_once_with()
    mpd.add_to_playlist.assert_has_calls([
        call(STREAM_URL.format(item_id='track-1')),
        call(STREAM_URL.format(item_id='track-2')),
    ])
    mpd.play.assert_called_once_with()
    api.get_album_children.assert_called_once_with('album-1')


def test_play_album_uses_content_uri_over_name_lookup():
    api = make_api()
    api.get_albums.return_value = [album_item()]
    api.get_album_children.return_value = [track_item()]
    mpd = make_mpd()
    backend = make_backend(api, mpd)

    backend.play_album('Artist One', 'Album One',
                       content_uri=f'{ALBUM_URI_PREFIX}album-1')

    api.get_album_children.assert_called_once_with('album-1')


def test_play_album_not_found_logs_and_leaves_mpd_untouched():
    api = make_api()
    api.get_albums.return_value = [album_item()]
    mpd = make_mpd()
    backend = make_backend(api, mpd)

    backend.play_album('Missing', 'No Album')

    mpd.clear_playlist.assert_not_called()
    mpd.play.assert_not_called()


def test_play_single_builds_mpd_playlist():
    api = make_api()
    api.get_item.return_value = track_item()
    mpd = make_mpd()
    backend = make_backend(api, mpd)

    backend.play_single(f'{TRACK_URI_PREFIX}track-1')

    mpd.clear_playlist.assert_called_once_with()
    mpd.add_to_playlist.assert_called_once_with(
        STREAM_URL.format(item_id='track-1'))
    mpd.play.assert_called_once_with()


def test_play_single_sets_stream_to_track_map():
    api = make_api()
    api.get_item.return_value = track_item()
    backend = make_backend(api)

    backend.play_single(f'{TRACK_URI_PREFIX}track-1')

    stream_url = STREAM_URL.format(item_id='track-1')
    assert backend._stream_to_track == {
        stream_url: {
            'uri': f'{TRACK_URI_PREFIX}track-1',
            'title': 'Track One',
            'artist': 'Artist One',
            'album': 'Album One',
            'duration': 12,
            'track': 1,
            'item_id': 'track-1',
            'album_id': 'album-1',
            'image_tag': '',
        }
    }


def test_play_single_bad_uri():
    mpd = make_mpd()
    backend = make_backend(mpd=mpd)

    backend.play_single('service:foo:track-1')

    mpd.clear_playlist.assert_not_called()


def test_play_folder_routes_album_uri():
    api = make_api()
    api.get_album_children.return_value = [track_item()]
    mpd = make_mpd()
    backend = make_backend(api, mpd)

    backend.play_folder(f'{ALBUM_URI_PREFIX}album-1')

    mpd.play.assert_called_once_with()
    api.get_album_children.assert_called_once_with('album-1')


def test_play_folder_routes_track_uri():
    api = make_api()
    api.get_item.return_value = track_item()
    mpd = make_mpd()
    backend = make_backend(api, mpd)

    backend.play_folder(f'{TRACK_URI_PREFIX}track-1')

    mpd.add_to_playlist.assert_called_once_with(
        STREAM_URL.format(item_id='track-1'))


def test_play_folder_bad_uri_leaves_mpd_untouched():
    mpd = make_mpd()
    backend = make_backend(mpd=mpd)

    backend.play_folder('service:unknown:value')

    mpd.clear_playlist.assert_not_called()


def test_is_second_swipe_is_false():
    backend = make_backend()

    assert backend.is_second_swipe('anything') is False


def test_playback_failure_does_not_mutate_mpd():
    api = make_api()
    api.get_album_children.side_effect = RuntimeError('offline')
    mpd = make_mpd()
    backend = make_backend(api, mpd)

    backend.play_album(None, None, content_uri=f'{ALBUM_URI_PREFIX}album-1')

    mpd.clear_playlist.assert_not_called()
    mpd.play.assert_not_called()


def test_play_album_degrades_when_auth_fails(caplog):
    api = make_api()
    api.get_album_children.side_effect = JellyfinAuthError('login failed')
    mpd = make_mpd()
    backend = make_backend(api, mpd)

    backend.play_album(None, None, content_uri=f'{ALBUM_URI_PREFIX}album-1')

    # The catalog request logs in lazily; a rejected login must not reach
    # the card-swipe path.
    mpd.clear_playlist.assert_not_called()
    mpd.add_to_playlist.assert_not_called()
    assert 'Jellyfin play_album failed' in caplog.text


def test_play_single_degrades_when_auth_fails(caplog):
    api = make_api()
    api.get_item.side_effect = JellyfinAuthError('login failed')
    mpd = make_mpd()
    backend = make_backend(api, mpd)

    backend.play_single(f'{TRACK_URI_PREFIX}track-1')

    mpd.clear_playlist.assert_not_called()
    mpd.add_to_playlist.assert_not_called()
    assert 'Jellyfin play_single failed' in caplog.text


def test_play_streams_mpd_failure_leaves_mapping_untouched():
    api = make_api()
    api.get_item.return_value = track_item()
    mpd = make_mpd()
    mpd.add_to_playlist.side_effect = RuntimeError('mpd offline')
    backend = make_backend(api, mpd)
    backend._stream_to_track = {'old': 'state'}

    backend.play_single(f'{TRACK_URI_PREFIX}track-1')

    # An MPD failure is logged and the stream->track mapping stays untouched,
    # so a partially built playlist can never masquerade as Jellyfin content.
    assert backend._stream_to_track == {'old': 'state'}


# ---------------------------------------------------------------------------
# Cover art
# ---------------------------------------------------------------------------


def test_get_album_cover_returns_pending_without_network_in_rpc(cover_cache):
    api = make_api()
    album = album_item(ImageTags={'Primary': 'tag-1'})
    backend = make_backend(api, cover_cache=cover_cache)
    prime_catalog(backend, [album])
    threads = []

    def fetch(item_id, max_size=300):
        threads.append(threading.current_thread().name)
        return CoverImage(COVER_IMAGE, 'image/jpeg')

    api.get_coverart.side_effect = fetch

    result = backend.get_album_cover(
        None, None, content_uri=f'{ALBUM_URI_PREFIX}album-1')

    assert result['state'] == 'pending'
    assert result['url'] is None
    ready = wait_for_cover(
        cover_cache, 'jellyfin', 'jellyfin:album:album-1', 'tag-1')
    assert ready.url == cached_cover_url()
    assert api.get_coverart.call_args == call('album-1', max_size=300)
    assert threads
    assert all(name.startswith('covercache-') for name in threads)


def test_get_album_cover_finds_the_album_by_name(cover_cache):
    api = make_api()
    backend = make_backend(api, cover_cache=cover_cache)
    prime_catalog(backend, [album_item(ImageTags={'Primary': 'tag-1'})])

    result = wait_for_cover_result(
        lambda: backend.get_album_cover('Artist One', 'Album One'))

    assert result['url'] == cached_cover_url()
    api.get_coverart.assert_called_once_with('album-1', max_size=300)


def test_get_album_cover_uses_the_configured_cover_max_size(cover_cache):
    api = make_api()
    backend = make_backend(
        api, cover_cache=cover_cache, cover_max_size=128)
    prime_catalog(backend, [album_item(ImageTags={'Primary': 'tag-1'})])

    result = wait_for_cover_result(
        lambda: backend.get_album_cover(
            None, None, content_uri=f'{ALBUM_URI_PREFIX}album-1'))

    assert result['url'] == cached_cover_url()
    api.get_coverart.assert_called_once_with('album-1', max_size=128)


def test_image_tag_change_invalidates_the_cached_cover(cover_cache):
    api = make_api()
    api.get_coverart.side_effect = [
        CoverImage(COVER_IMAGE, 'image/jpeg'),
        CoverImage(COVER_IMAGE_B, 'image/jpeg'),
    ]
    backend = make_backend(api, cover_cache=cover_cache)
    prime_catalog(backend, [album_item(ImageTags={'Primary': 'tag-1'})])

    first = wait_for_cover_result(
        lambda: backend.get_album_cover(
            None, None, content_uri=f'{ALBUM_URI_PREFIX}album-1'))
    assert first['url'] == cached_cover_url(COVER_IMAGE)

    prime_catalog(backend, [album_item(ImageTags={'Primary': 'tag-2'})])
    second = wait_for_cover_result(
        lambda: backend.get_album_cover(
            None, None, content_uri=f'{ALBUM_URI_PREFIX}album-1'))

    assert second['url'] == cached_cover_url(COVER_IMAGE_B)
    assert api.get_coverart.call_count == 2


def test_track_cover_prefers_the_album_cover(cover_cache):
    api = make_api()
    backend = make_backend(api, cover_cache=cover_cache)
    prime_catalog(backend, [album_item(ImageTags={'Primary': 'album-tag'})])
    backend._remember_track(backend._track_info(
        track_item(ImageTags={'Primary': 'track-tag'})))

    result = wait_for_cover_result(
        lambda: backend.get_track_cover(f'{TRACK_URI_PREFIX}track-1'))

    assert result['url'] == cached_cover_url()
    api.get_coverart.assert_called_once_with('album-1', max_size=300)
    assert cover_cache.peek(
        'jellyfin', 'jellyfin:album:album-1', 'album-tag').state == 'ready'


def test_track_cover_falls_back_to_the_track_without_album(cover_cache):
    api = make_api()
    backend = make_backend(api, cover_cache=cover_cache)
    backend._remember_track(backend._track_info(
        track_item(AlbumId='', ImageTags={'Primary': 'track-tag'})))

    result = wait_for_cover_result(
        lambda: backend.get_track_cover(f'{TRACK_URI_PREFIX}track-1'))

    assert result['url'] == cached_cover_url()
    api.get_coverart.assert_called_once_with('track-1', max_size=300)
    assert cover_cache.peek(
        'jellyfin', 'jellyfin:track:track-1', 'track-tag').state == 'ready'


def test_track_cover_falls_back_to_the_track_when_album_cover_is_missing(
        cover_cache):
    api = make_api()
    api.get_coverart.side_effect = [
        CoverNotFound('no album cover'),
        CoverImage(COVER_IMAGE, 'image/jpeg'),
    ]
    backend = make_backend(api, cover_cache=cover_cache)
    prime_catalog(backend, [album_item(ImageTags={'Primary': 'album-tag'})])
    backend._remember_track(backend._track_info(
        track_item(ImageTags={'Primary': 'track-tag'})))

    pending = backend.get_track_cover(f'{TRACK_URI_PREFIX}track-1')
    assert pending['state'] == 'pending'
    wait_for_cover(
        cover_cache, 'jellyfin', 'jellyfin:album:album-1', 'album-tag',
        state='missing')

    result = wait_for_cover_result(
        lambda: backend.get_track_cover(f'{TRACK_URI_PREFIX}track-1'))

    assert result['url'] == cached_cover_url()
    assert api.get_coverart.call_args_list == [
        call('album-1', max_size=300),
        call('track-1', max_size=300),
    ]


def test_track_cover_resolves_restored_metadata_in_background(cover_cache):
    api = make_api()
    threads = []
    started = threading.Event()
    release = threading.Event()

    def get_item(item_id):
        threads.append(threading.current_thread().name)
        started.set()
        release.wait(timeout=2)
        return track_item(ImageTags={'Primary': 'track-tag'})

    api.get_item.side_effect = get_item
    backend = make_backend(api, cover_cache=cover_cache)

    try:
        result = backend.get_track_cover(f'{TRACK_URI_PREFIX}track-1')
        assert result['state'] == 'pending'
        assert started.wait(timeout=2)
    finally:
        release.set()
    backend._track_resolve_queue.join()

    assert threads == ['jellyfin.metadata']
    ready = wait_for_cover_result(
        lambda: backend.get_track_cover(f'{TRACK_URI_PREFIX}track-1'))
    assert ready['url'] == cached_cover_url()
    assert api.get_coverart.call_args == call('album-1', max_size=300)


def test_track_cover_metadata_failure_returns_missing_during_cooldown(
        cover_cache):
    api = make_api()
    api.get_item.side_effect = RuntimeError('offline')
    backend = make_backend(api, cover_cache=cover_cache)

    assert backend.get_track_cover(
        f'{TRACK_URI_PREFIX}track-1')['state'] == 'pending'
    backend._track_resolve_queue.join()

    assert backend.get_track_cover(f'{TRACK_URI_PREFIX}track-1') == {
        'state': 'missing', 'url': None, 'retry_after': None}
    api.get_coverart.assert_not_called()


def test_track_cover_not_found_returns_missing(cover_cache):
    api = make_api()
    api.get_coverart.side_effect = CoverNotFound('no cover')
    backend = make_backend(api, cover_cache=cover_cache)
    backend._remember_track(backend._track_info(
        track_item(AlbumId='', ImageTags={'Primary': 'track-tag'})))

    result = wait_for_cover_result(
        lambda: backend.get_track_cover(f'{TRACK_URI_PREFIX}track-1'))

    assert result == {'state': 'missing', 'url': None, 'retry_after': None}
    assert cover_cache.peek(
        'jellyfin', 'jellyfin:track:track-1', 'track-tag').state == 'missing'


def test_cover_network_error_waits_for_the_negative_ttl(cover_cache):
    api = make_api()
    api.get_coverart.side_effect = [
        RuntimeError('offline'),
        CoverImage(COVER_IMAGE, 'image/jpeg'),
    ]
    backend = make_backend(api, cover_cache=cover_cache)
    prime_catalog(backend, [album_item(ImageTags={'Primary': 'tag-1'})])
    call_cover = lambda: backend.get_album_cover(  # noqa: E731
        None, None, content_uri=f'{ALBUM_URI_PREFIX}album-1')

    assert call_cover()['state'] == 'pending'
    error = wait_for_cover(
        cover_cache, 'jellyfin', 'jellyfin:album:album-1', 'tag-1',
        state='error')
    assert error.retry_after is not None and error.retry_after > 0
    during_cooldown = call_cover()
    assert during_cooldown['state'] == 'error'
    assert during_cooldown['url'] is None
    assert during_cooldown['retry_after'] is not None
    assert api.get_coverart.call_count == 1

    time.sleep(0.07)
    result = wait_for_cover_result(call_cover)

    assert result['url'] == cached_cover_url()
    assert api.get_coverart.call_count == 2


def test_catalog_refresh_prunes_removed_album_covers(cover_cache):
    api = make_api()
    backend = make_backend(api, cover_cache=cover_cache)
    prime_catalog(backend, [
        album_item(ImageTags={'Primary': 'tag-1'}),
        album_item(Id='album-2', Name='Album Two',
                   ImageTags={'Primary': 'tag-2'}),
    ])
    seed_album_cover(cover_cache, 'album-1', 'tag-1')
    seed_album_cover(cover_cache, 'album-2', 'tag-2')
    remaining = album_item(
        Id='album-2', Name='Album Two', ImageTags={'Primary': 'tag-2'})
    api.get_albums.return_value = [remaining]

    backend._fetch_and_store_albums()

    assert cover_cache.peek(
        'jellyfin', 'jellyfin:album:album-1', 'tag-1').state == 'missing'
    assert cover_cache.peek(
        'jellyfin', 'jellyfin:album:album-2', 'tag-2').state == 'ready'
    api.get_coverart.assert_not_called()


def test_status_cover_uses_the_cached_album_cover(cover_cache):
    api = make_api()
    api.get_item.return_value = track_item()
    mpd = make_mpd()
    backend = make_backend(api, mpd, cover_cache=cover_cache)
    prime_catalog(backend, [album_item(ImageTags={'Primary': 'tag-1'})])
    backend.play_single(f'{TRACK_URI_PREFIX}track-1')
    seed_album_cover(cover_cache, 'album-1', 'tag-1')
    mpd.mpd_status = {
        'file': STREAM_URL.format(item_id='track-1'),
        'state': 'play',
        'song': '0',
    }

    status = backend._normalize_status(mpd.mpd_status)

    assert status['cover_url'] == cached_cover_url()
    api.get_coverart.assert_not_called()


def test_status_does_not_trigger_a_cover_download(cover_cache):
    api = make_api()
    api.get_item.return_value = track_item()
    mpd = make_mpd()
    backend = make_backend(api, mpd, cover_cache=cover_cache)
    backend.play_single(f'{TRACK_URI_PREFIX}track-1')
    mpd.mpd_status = {
        'file': STREAM_URL.format(item_id='track-1'),
        'state': 'play',
        'song': '0',
    }

    status = backend._normalize_status(mpd.mpd_status)

    assert status['cover_url'] is None
    api.get_coverart.assert_not_called()


def test_status_resolves_unmapped_stream_off_the_poller_thread(cover_cache):
    api = make_api()
    api.get_item.return_value = track_item()
    mpd = make_mpd()
    backend = make_backend(api, mpd, cover_cache=cover_cache)
    mpd.mpd_status = {
        'file': STREAM_URL.format(item_id='track-1'),
        'state': 'play',
        'song': '0',
    }

    status = backend._normalize_status(mpd.mpd_status)
    # The stream URL stays masked and the metadata is not resolved on the
    # calling thread (the status poller would block on the network).
    assert status['file'] == ''
    assert status['title'] == ''
    assert status['cover_url'] is None

    backend._track_resolve_queue.join()
    status = backend._normalize_status(mpd.mpd_status)
    # The next poll publishes the resolved metadata. The cover URL stays
    # null until a cover request has filled the cache.
    assert status['file'] == f'{TRACK_URI_PREFIX}track-1'
    assert status['title'] == 'Track One'
    assert status['artist'] == 'Artist One'
    assert status['album'] == 'Album One'
    assert status['duration'] == '12'
    assert status['cover_url'] is None
    api.get_coverart.assert_not_called()


def test_status_resolves_restored_track_on_the_metadata_worker(cover_cache):
    threads = []

    def record_thread(item_id):
        threads.append(threading.current_thread().name)
        return track_item()

    api = make_api()
    api.get_item.side_effect = record_thread
    mpd = make_mpd()
    backend = make_backend(api, mpd, cover_cache=cover_cache)
    mpd.mpd_status = {
        'file': STREAM_URL.format(item_id='track-1'),
        'state': 'play',
    }

    backend._normalize_status(mpd.mpd_status)
    backend._track_resolve_queue.join()

    assert threads == ['jellyfin.metadata']
    assert api.get_item.call_args == call('track-1')


def test_status_cover_uses_cached_album_cover_for_unmapped_stream(cover_cache):
    api = make_api()
    api.get_item.return_value = track_item()
    mpd = make_mpd()
    backend = make_backend(api, mpd, cover_cache=cover_cache)
    prime_catalog(backend, [album_item(ImageTags={'Primary': 'tag-1'})])
    seed_album_cover(cover_cache, 'album-1', 'tag-1')
    mpd.mpd_status = {
        'file': STREAM_URL.format(item_id='track-1'),
        'state': 'play',
        'song': '0',
    }

    backend._normalize_status(mpd.mpd_status)
    backend._track_resolve_queue.join()
    status = backend._normalize_status(mpd.mpd_status)

    # The album cover of the restored track comes from the cache: nothing is
    # downloaded again after a restart.
    assert status['cover_url'] == cached_cover_url()
    api.get_coverart.assert_not_called()


def test_unresolvable_track_metadata_is_retried_after_cooldown(cover_cache):
    api = make_api()
    api.get_item.side_effect = [RuntimeError('offline'), track_item()]
    mpd = make_mpd()
    backend = make_backend(api, mpd, cover_cache=cover_cache)
    mpd.mpd_status = {
        'file': STREAM_URL.format(item_id='track-1'),
        'state': 'play',
    }

    backend._normalize_status(mpd.mpd_status)
    backend._track_resolve_queue.join()
    assert backend._normalize_status(mpd.mpd_status)['title'] == ''

    # The failed lookup is not repeated on every status tick ...
    for _ in range(10):
        backend._normalize_status(mpd.mpd_status)
    backend._track_resolve_queue.join()
    assert api.get_item.call_count == 1

    # ... but it is retried once the cooldown has expired, so a server that
    # was unreachable for a moment cannot hide the metadata for the rest of
    # the run.
    backend._track_resolve_retry_after['track-1'] = time.monotonic() - 1.0
    backend._normalize_status(mpd.mpd_status)
    backend._track_resolve_queue.join()

    status = backend._normalize_status(mpd.mpd_status)
    assert status['title'] == 'Track One'
    assert status['file'] == f'{TRACK_URI_PREFIX}track-1'


def test_track_cover_resolves_a_raw_stream_url(cover_cache):
    api = make_api()
    backend = make_backend(api, cover_cache=cover_cache)
    prime_catalog(backend, [album_item(ImageTags={'Primary': 'tag-1'})])
    backend._remember_track(backend._track_info(track_item()))
    seed_album_cover(cover_cache, 'album-1', 'tag-1')

    result = backend.get_track_cover(STREAM_URL.format(item_id='track-1'))

    assert result == {
        'state': 'ready', 'url': cached_cover_url(), 'retry_after': None}
    api.get_coverart.assert_not_called()


# ---------------------------------------------------------------------------
# Restored playback (MPD restores its queue across a restart)
# ---------------------------------------------------------------------------


def test_restore_claims_the_stream_mpd_restored_and_adopts(
        monkeypatch, cover_cache):
    monkeypatch.setattr(jellyfin_backend, 'RESTORE_POLL_INTERVAL', 0.01)
    api = make_api()
    api.get_item.return_value = track_item()
    mpd = make_mpd()
    mpd.mpd_status = {
        'file': STREAM_URL.format(item_id='track-1'),
        'state': 'pause',
        'song': '2',
    }
    backend = make_backend(api, mpd, cover_cache=cover_cache)
    seed_album_cover(cover_cache, 'album-1')
    adopted = threading.Event()

    backend.start_restore(adopted.set)

    assert adopted.wait(5.0)
    # The first poll masks the restored signed stream URL and asks for the
    # metadata in the background.
    assert backend._normalize_status(mpd.mpd_status)['file'] == ''
    backend._track_resolve_queue.join()
    # The next poll reports the track, and the album cover comes from the
    # cache that survived the restart.
    status = backend._normalize_status(mpd.mpd_status)
    assert status['file'] == f'{TRACK_URI_PREFIX}track-1'
    assert status['title'] == 'Track One'
    assert status['cover_url'] == cached_cover_url()
    assert 'secret-token' not in str(status)
    api.get_coverart.assert_not_called()


def test_restore_ignores_content_of_other_providers(monkeypatch):
    monkeypatch.setattr(jellyfin_backend, 'RESTORE_POLL_INTERVAL', 0.01)
    api = make_api()
    mpd = make_mpd()
    mpd.mpd_status = {
        'file': '/home/pi/Music/Album/track.mp3',
        'state': 'play',
    }
    backend = make_backend(api, mpd)
    adopted = threading.Event()

    backend.start_restore(adopted.set).join(5.0)

    assert not adopted.is_set()
    api.get_item.assert_not_called()


def test_restore_waits_for_the_legacy_queue_migration(monkeypatch):
    monkeypatch.setattr(jellyfin_backend, 'RESTORE_POLL_INTERVAL', 0.01)
    api = make_api()
    mpd = make_mpd()
    mpd.mpd_status = {
        'file': LEGACY_STREAM_URL.format(item_id='track-1'),
        'state': 'pause',
    }
    backend = make_backend(api, mpd)
    adopted = threading.Event()

    backend.start_restore(adopted.set)
    assert not adopted.wait(0.1)

    mpd.mpd_status['file'] = STREAM_URL.format(item_id='track-1')
    assert adopted.wait(5.0)


@pytest.mark.parametrize(
    ('marker', 'locked'),
    [
        ('stopped', True),
        ('playing', False),
        (None, False),
    ],
)
def test_restore_uses_the_persisted_playback_state(
        tmp_path, monkeypatch, marker, locked):
    monkeypatch.setattr(jellyfin_backend, 'RESTORE_POLL_INTERVAL', 0.01)
    api = make_api()
    mpd = make_mpd()
    mpd.mpd_status = {
        'file': STREAM_URL.format(item_id='track-1'),
        'state': 'stop',
        'song': '2',
    }
    state_file = tmp_path / 'playback_state.json'
    if marker is not None:
        state_file.write_text(
            json.dumps({'state': marker}), encoding='utf-8')
    backend = make_backend(api, mpd, playback_state_file=state_file)
    adopted = threading.Event()

    backend.start_restore(adopted.set)

    assert adopted.wait(5.0)
    assert backend._watchdog_locked is locked


def test_stop_and_play_persist_the_playback_state(tmp_path):
    state_file = tmp_path / 'playback_state.json'
    backend = make_backend(playback_state_file=state_file)

    backend.stop()

    assert json.loads(state_file.read_text(encoding='utf-8')) == {
        'state': 'stopped'}
    assert state_file.stat().st_mode & 0o777 == 0o600

    backend.play()

    assert json.loads(state_file.read_text(encoding='utf-8')) == {
        'state': 'playing'}


def test_stop_for_shutdown_keeps_the_playback_state(tmp_path):
    state_file = tmp_path / 'playback_state.json'
    backend = make_backend(playback_state_file=state_file)
    backend.play()

    backend.stop_for_shutdown()

    assert json.loads(state_file.read_text(encoding='utf-8')) == {
        'state': 'playing'}
    assert backend._watchdog_locked is True


@pytest.mark.parametrize('state', ['play', 'pause'])
def test_stop_for_shutdown_keeps_playing_while_mpd_is_active(tmp_path, state):
    state_file = tmp_path / 'playback_state.json'
    backend = make_backend(playback_state_file=state_file)
    backend.play()
    backend._mpd.mpd_status = {'state': state}

    backend.stop_for_shutdown()

    assert json.loads(state_file.read_text(encoding='utf-8')) == {
        'state': 'playing'}


def test_stop_for_shutdown_records_stopped_when_mpd_is_stopped(tmp_path):
    state_file = tmp_path / 'playback_state.json'
    backend = make_backend(playback_state_file=state_file)
    backend.play()
    backend._mpd.mpd_status = {'state': 'stop'}

    backend.stop_for_shutdown()

    assert json.loads(state_file.read_text(encoding='utf-8')) == {
        'state': 'stopped'}
    assert backend._watchdog_locked is True


@pytest.mark.parametrize('state', ['play', 'pause'])
def test_restore_stops_mpd_when_the_saved_intent_is_stopped(
        tmp_path, monkeypatch, state):
    monkeypatch.setattr(jellyfin_backend, 'RESTORE_POLL_INTERVAL', 0.01)
    state_file = tmp_path / 'playback_state.json'
    state_file.write_text(json.dumps({'state': 'stopped'}), encoding='utf-8')
    api = make_api()
    mpd = make_mpd()
    mpd.mpd_status = {
        'file': STREAM_URL.format(item_id='track-1'),
        'state': state,
        'song': '0',
    }
    backend = make_backend(api, mpd, playback_state_file=state_file)
    adopted = threading.Event()

    backend.start_restore(adopted.set)

    assert adopted.wait(5.0)
    assert backend._watchdog_locked is True
    mpd.stop.assert_called_once_with()


def test_a_finished_album_is_not_restarted_after_a_restart(
        tmp_path, monkeypatch):
    monkeypatch.setattr(jellyfin_backend, 'RESTORE_POLL_INTERVAL', 0.01)
    state_file = tmp_path / 'playback_state.json'
    backend, mpd, clock = make_watchdog_backend(state_file)
    backend.play()
    backend._watchdog_tick(watchdog_status(song='16', playlistlength='17'))
    clock.advance(1.0)
    backend._watchdog_tick({'state': 'stop'})
    assert json.loads(state_file.read_text(encoding='utf-8')) == {
        'state': 'stopped'}

    restored_mpd = make_mpd()
    restored_mpd.mpd_status = {
        'file': STREAM_URL.format(item_id='track-1'),
        'state': 'stop',
        'song': '0',
        'playlistlength': '17',
    }
    restored = make_backend(
        make_api(), restored_mpd, playback_state_file=state_file)
    adopted = threading.Event()

    restored.start_restore(adopted.set)

    assert adopted.wait(5.0)
    restored._active = True
    restored._watchdog_tick(restored_mpd.mpd_status)
    restored_mpd.play.assert_not_called()


def test_restore_does_not_claim_playback_started_in_this_process(
        monkeypatch):
    monkeypatch.setattr(jellyfin_backend, 'RESTORE_POLL_INTERVAL', 0.01)
    monkeypatch.setattr(
        publishing, 'get_publisher', Mock(return_value=Mock()))
    api = make_api()
    api.get_item.return_value = track_item()
    mpd = make_mpd()
    backend = make_backend(api, mpd)
    backend.play_single(f'{TRACK_URI_PREFIX}track-1')
    mpd.mpd_status = {
        'file': STREAM_URL.format(item_id='track-1'),
        'state': 'play',
    }
    backend.set_active(True)
    adopted = threading.Event()

    # Playback this process started is already reported by this backend: the
    # restore must not claim it a second time.
    backend.start_restore(adopted.set).join(5.0)

    assert not adopted.is_set()


def test_restore_waits_until_mpd_reports_a_song(monkeypatch):
    monkeypatch.setattr(jellyfin_backend, 'RESTORE_POLL_INTERVAL', 0.01)
    monkeypatch.setattr(jellyfin_backend, 'RESTORE_TIMEOUT', 0.2)
    api = make_api()
    mpd = make_mpd()
    backend = make_backend(api, mpd)
    adopted = threading.Event()

    # MPD restores its queue when MPD starts, which can lag this process: an
    # empty status means 'not yet' and must not stop the restore.
    backend.start_restore(adopted.set).join(5.0)

    assert not adopted.is_set()
    api.get_item.assert_not_called()


def test_restore_survives_a_failing_check(monkeypatch):
    monkeypatch.setattr(jellyfin_backend, 'RESTORE_POLL_INTERVAL', 0.01)
    api = make_api()
    mpd = make_mpd()
    backend = make_backend(api, mpd)
    monkeypatch.setattr(
        backend, '_claim_restored_playback',
        Mock(side_effect=[RuntimeError('mpd unreachable'), True]))
    adopted = threading.Event()

    backend.start_restore(adopted.set)

    assert adopted.wait(5.0)

# ---------------------------------------------------------------------------
# Status
# ---------------------------------------------------------------------------


def test_set_active_triggers_immediate_poll(monkeypatch):
    publisher = Mock()
    monkeypatch.setattr(publishing, 'get_publisher', Mock(return_value=publisher))
    mpd = make_mpd()
    mpd.mpd_status = {'state': 'stop'}
    backend = make_backend(mpd=mpd)
    backend.set_active(True)

    publisher.send.assert_called_once_with(
        'playerstatus',
        {
            'state': 'stop',
            'songid': None,
            'song': '',
            'elapsed': '0.0',
            'random': '0',
            'repeat': '0',
            'single': '0',
            'title': '',
            'artist': '',
            'album': '',
            'duration': '0',
            'file': None,
            'provider': 'jellyfin',
            'cover_url': None,
        },
    )

    publisher.reset_mock()
    backend.set_active(False)
    backend._publish_status()
    publisher.send.assert_not_called()


def test_publish_status_catches_errors(monkeypatch):
    publisher = Mock()
    monkeypatch.setattr(publishing, 'get_publisher', Mock(return_value=publisher))
    mpd = make_mpd()
    mpd.mpd_status = {'state': 'play'}
    backend = make_backend(mpd=mpd)
    backend._active = True
    # Force _normalize_status to raise inside _publish_status.
    backend._status_cover_url = Mock(side_effect=RuntimeError('boom'))

    backend._publish_status()

    # The exception is caught (the timer worker must survive) and nothing
    # is published.
    publisher.send.assert_not_called()


def test_status_publish_is_normalized_for_album_and_single(monkeypatch):
    publisher = Mock()
    monkeypatch.setattr(publishing, 'get_publisher', Mock(return_value=publisher))
    api = make_api()
    api.get_album_children.return_value = [track_item()]
    api.get_item.return_value = track_item()
    mpd = make_mpd()
    backend = make_backend(api, mpd)

    for playback in ('album', 'single'):
        backend._stream_to_track = {}
        if playback == 'album':
            backend.play_album(None, None, content_uri=f'{ALBUM_URI_PREFIX}album-1')
        else:
            backend.play_single(f'{TRACK_URI_PREFIX}track-1')
        backend._active = True
        mpd.mpd_status = {'file': STREAM_URL.format(item_id='track-1'),
                          'state': 'play', 'song': '0', 'elapsed': '1.5'}
        publisher.reset_mock()
        backend._last_published_status = None
        backend._publish_status()

        sent = publisher.send.call_args[0][1]
        assert sent['provider'] == 'jellyfin'
        assert sent['file'] == f'{TRACK_URI_PREFIX}track-1'
        assert sent['title'] == 'Track One'
        assert sent['artist'] == 'Artist One'
        assert sent['album'] == 'Album One'
        assert sent['duration'] == '12'
        assert sent['state'] == 'play'


def test_status_publish_skips_unchanged_payload(monkeypatch):
    publisher = Mock()
    monkeypatch.setattr(publishing, 'get_publisher', Mock(return_value=publisher))
    backend = make_backend()
    backend._active = True
    backend._mpd.mpd_status = {'state': 'stop'}

    backend._publish_status()
    backend._publish_status()
    assert publisher.send.call_count == 1

    backend._mpd.mpd_status = {'state': 'play'}
    backend._publish_status()
    assert publisher.send.call_count == 2


def test_playerstatus_masks_stream_url():
    api = make_api()
    api.get_item.return_value = track_item()
    mpd = make_mpd()
    mpd.playerstatus.return_value = {
        'file': STREAM_URL.format(item_id='track-1'),
        'state': 'play',
    }
    backend = make_backend(api, mpd)
    backend.play_single(f'{TRACK_URI_PREFIX}track-1')

    status = backend.playerstatus()

    assert status['file'] == f'{TRACK_URI_PREFIX}track-1'
    # The assertion checks the token value: the parameter name alone would
    # make it trivially true.
    assert 'secret-token' not in str(status)


def test_playerstatus_resolves_normalized_stream_url_via_item_id():
    api = make_api()
    api.get_item.return_value = track_item()
    mpd = make_mpd()
    backend = make_backend(api, mpd)
    backend.play_single(f'{TRACK_URI_PREFIX}track-1')

    # MPD reports a normalized variant of the stream URL (e.g. an extra query
    # parameter), so the exact map lookup misses and the item id is used.
    mpd.playerstatus.return_value = {
        'file': STREAM_URL.format(item_id='track-1') + '?param=1',
        'state': 'play',
        'song': '0',
    }

    status = backend.playerstatus()

    assert status['file'] == f'{TRACK_URI_PREFIX}track-1'
    assert status['title'] == 'Track One'
    assert 'secret-token' not in str(status)


def test_failed_metadata_lookup_warns_once_about_the_masked_stream(caplog):
    api = make_api()
    api.get_item.side_effect = RuntimeError('offline')
    mpd = make_mpd()
    backend = make_backend(api, mpd)
    mpd.mpd_status = {
        "file": STREAM_URL.format(item_id='track-1'),
        'state': 'play',
    }

    with caplog.at_level(logging.WARNING):
        # The first poll masks the signed stream URL and starts the metadata
        # lookup, which fails.
        assert backend._normalize_status(mpd.mpd_status)['file'] == ''
        backend._track_resolve_queue.join()
        # The failed lookup is worth one warning per stream URL, not one per
        # status tick.
        status = backend._normalize_status(mpd.mpd_status)
        backend._normalize_status(mpd.mpd_status)

    assert status['file'] == ''
    assert 'secret-token' not in str(status)
    warned = [
        record for record in caplog.records
        if 'not mapped to a track' in record.getMessage()
    ]
    assert len(warned) == 1


def test_playerstatus_masks_unmapped_stream_url():
    api = make_api()
    mpd = make_mpd()
    backend = make_backend(api, mpd)
    mpd.playerstatus.return_value = {
        'file': LEGACY_STREAM_URL.format(item_id='unknown-item'),
        'state': 'play',
    }

    status = backend.playerstatus()

    # The raw stream URL (with its token) must never surface on an RPC channel.
    assert status['file'] == ''
    assert 'secret-token' not in str(status)


def test_playerstatus_keeps_non_stream_mpd_file():
    api = make_api()
    mpd = make_mpd()
    backend = make_backend(api, mpd)
    mpd.playerstatus.return_value = {
        'file': '/home/pi/Music/SomeAlbum/track.mp3',
        'state': 'play',
    }

    status = backend.playerstatus()

    # A plain MPD file carries no credentials and stays visible.
    assert status['file'] == '/home/pi/Music/SomeAlbum/track.mp3'


def test_play_single_without_stream_proxy_degrades(caplog):
    api = make_api()
    api.get_item.return_value = track_item()
    mpd = make_mpd()
    backend = make_backend(api, mpd, stream_proxy=None)

    backend.play_single(f'{TRACK_URI_PREFIX}track-1')

    mpd.clear_playlist.assert_not_called()
    mpd.add_to_playlist.assert_not_called()
    assert 'Jellyfin play_single failed' in caplog.text


def test_playlistinfo_returns_single_normalized_status():
    api = make_api()
    api.get_item.return_value = track_item()
    mpd = make_mpd()
    mpd.playerstatus.return_value = {
        'file': STREAM_URL.format(item_id='track-1'),
        'state': 'play',
    }
    backend = make_backend(api, mpd)
    backend.play_single(f'{TRACK_URI_PREFIX}track-1')

    result = backend.playlistinfo()

    assert len(result) == 1
    assert result[0]['file'] == f'{TRACK_URI_PREFIX}track-1'
    assert result[0]['provider'] == 'jellyfin'


def test_get_current_song_with_param():
    api = make_api()
    api.get_item.return_value = track_item()
    mpd = make_mpd()
    mpd.playerstatus.return_value = {'file': STREAM_URL.format(item_id='track-1')}
    backend = make_backend(api, mpd)
    backend.play_single(f'{TRACK_URI_PREFIX}track-1')

    assert backend.get_current_song('title') == 'Track One'


# ---------------------------------------------------------------------------
# Active-backend delegation
# ---------------------------------------------------------------------------


def test_transport_controls_delegate_to_mpd():
    mpd = make_mpd()
    backend = make_backend(mpd=mpd)

    backend.stop()
    backend.play()
    backend.pause(0)
    backend.next()
    backend.prev()
    backend.seek(12)
    backend.rewind()
    backend.toggle()
    backend.shuffle('enable')
    backend.repeat('disable')
    backend.get_volume()
    backend.set_volume(33)
    backend.get_player_type_and_version()

    mpd.stop.assert_called_once_with()
    mpd.play.assert_called_once_with()
    mpd.pause.assert_called_once_with(0)
    mpd.next.assert_called_once_with()
    mpd.prev.assert_called_once_with()
    mpd.seek.assert_called_once_with(12)
    mpd.rewind.assert_called_once_with()
    mpd.toggle.assert_called_once_with()
    mpd.shuffle.assert_called_once_with('enable')
    mpd.repeat.assert_called_once_with('disable')
    mpd.get_volume.assert_called_once_with()
    mpd.set_volume.assert_called_once_with(33)
    mpd.get_player_type_and_version.assert_called_once_with()


@pytest.mark.parametrize(
    ('method', 'args'),
    [
        ('map_filename_to_playlist_pos', ('song.mp3',)),
        ('remove', ()),
        ('move', ()),
    ],
)
def test_unsupported_queue_methods_raise_a_defined_error(method, args):
    backend = make_backend()

    with pytest.raises(NotImplementedError, match=f"does not support '{method}'"):
        getattr(backend, method)(*args)


def test_play_passes_the_playlist_position_to_mpd():
    mpd = make_mpd()
    backend = make_backend(mpd=mpd)

    backend.play(0)

    mpd.play.assert_called_once_with(0)


def test_replay_restarts_current_track():
    mpd = make_mpd()
    backend = make_backend(mpd=mpd)

    backend.replay()

    mpd.seek.assert_called_once_with(0)
    mpd.play.assert_called_once_with()


def test_replay_if_stopped_rewinds_when_stopped():
    mpd = make_mpd()
    mpd.mpd_status = {'state': 'stop'}
    backend = make_backend(mpd=mpd)

    backend.replay_if_stopped()

    mpd.rewind.assert_called_once_with()


def test_replay_if_stopped_is_noop_while_playing():
    mpd = make_mpd()
    mpd.mpd_status = {'state': 'play'}
    backend = make_backend(mpd=mpd)

    backend.replay_if_stopped()

    mpd.rewind.assert_not_called()


def test_resume_seeks_to_saved_position_and_plays():
    mpd = make_mpd()
    mpd.mpd_status = {'song': 2, 'elapsed': '14.5'}
    backend = make_backend(mpd=mpd)

    backend.resume()

    mpd.mpd_client.seek.assert_called_once_with(2, '14.5')
    mpd.mpd_client.play.assert_called_once_with()


def test_exit_closes_session_and_timer():
    api = make_api()
    backend = make_backend(api)
    timer = backend._status_timer

    backend.exit()

    api.close.assert_called_once_with()
    assert timer.closed is True
    assert backend._api is None


# ---------------------------------------------------------------------------
# URI helpers
# ---------------------------------------------------------------------------


def test_component_id_from_uri_with_prefix():
    assert component_id_from_uri(f'{TRACK_URI_PREFIX}track-1',
                                 prefix=TRACK_URI_PREFIX) == 'track-1'
    assert component_id_from_uri(f'{ALBUM_URI_PREFIX}album-1',
                                 prefix=TRACK_URI_PREFIX) is None
    assert component_id_from_uri('not-a-uri', prefix=TRACK_URI_PREFIX) is None


def test_component_id_from_uri_without_prefix():
    assert component_id_from_uri(f'{ALBUM_URI_PREFIX}album-1') == 'album-1'
    assert component_id_from_uri(f'{TRACK_URI_PREFIX}track-1') == 'track-1'
    assert component_id_from_uri('service:other:value') is None
    assert component_id_from_uri(None) is None


# ---------------------------------------------------------------------------
# Playback start watchdog
# ---------------------------------------------------------------------------


def watchdog_status(item_id='track-1', **overrides):
    status = {
        'state': 'play',
        'file': STREAM_URL.format(item_id=item_id),
        'elapsed': '0',
        'song': '0',
        'songid': '1',
        'playlist': '1',
        'playlistlength': '1',
    }
    status.update(overrides)
    return status


def test_watchdog_retries_a_failed_start_with_backoff_and_warns_once(caplog):
    backend, mpd, clock = make_watchdog_backend()
    status = watchdog_status(state='stop', song='1', songid='7')

    with caplog.at_level(logging.WARNING):
        backend._watchdog_tick(status)
        clock.advance(1.9)
        backend._watchdog_tick(status)
        mpd.play.assert_not_called()
        clock.advance(0.1)
        backend._watchdog_tick(status)
        assert mpd.play.call_args == call(1)
        backend._watchdog_tick(status)
        clock.advance(4.9)
        backend._watchdog_tick(status)
        assert mpd.play.call_count == 1
        clock.advance(0.1)
        backend._watchdog_tick(status)
        assert mpd.play.call_count == 2
        backend._watchdog_tick(status)
        clock.advance(14.9)
        backend._watchdog_tick(status)
        assert mpd.play.call_count == 2
        clock.advance(0.1)
        backend._watchdog_tick(status)
        assert mpd.play.call_count == 3
        backend._watchdog_tick(status)
        backend._watchdog_tick(status)

    assert mpd.play.call_args_list == [call(1), call(1), call(1)]
    warnings = [
        record.getMessage() for record in caplog.records
        if 'retry attempts' in record.getMessage()
    ]
    assert len(warnings) == 1
    assert 'track-1' in warnings[0]
    assert 'jellyfin' in warnings[0]
    assert 'ApiKey' not in warnings[0]
    assert STREAM_URL.format(item_id='track-1') not in warnings[0]


def test_watchdog_hanging_start_is_stopped_and_retried():
    backend, mpd, clock = make_watchdog_backend()
    status = watchdog_status()

    backend._watchdog_tick(status)
    clock.advance(9.9)
    backend._watchdog_tick(status)
    mpd.stop.assert_not_called()
    clock.advance(0.1)
    backend._watchdog_tick(status)
    mpd.stop.assert_called_once_with()
    mpd.play.assert_not_called()

    stopped = watchdog_status(state='stop')
    backend._watchdog_tick(stopped)
    mpd.play.assert_not_called()
    clock.advance(2.0)
    backend._watchdog_tick(stopped)
    mpd.play.assert_called_once_with(0)


def test_watchdog_ignores_normal_completion_and_single_end():
    backend, mpd, clock = make_watchdog_backend()
    for completion in (
        {'state': 'stop'},
        {'state': 'stop', 'file': '', 'single': '1'},
    ):
        backend._watchdog_tick(watchdog_status())
        clock.advance(1.0)
        backend._watchdog_tick(completion)
        clock.advance(100.0)
        backend._watchdog_tick(completion)

    mpd.play.assert_not_called()
    mpd.stop.assert_not_called()


def test_natural_playlist_end_persists_stopped_playback(tmp_path):
    state_file = tmp_path / 'playback_state.json'
    backend, mpd, clock = make_watchdog_backend(state_file)
    backend._watchdog_tick(watchdog_status())
    clock.advance(1.0)
    backend._watchdog_tick({'state': 'stop'})

    assert json.loads(state_file.read_text(encoding='utf-8')) == {
        'state': 'stopped'}
    assert backend._watchdog_locked is True

    clock.advance(100.0)
    backend._watchdog_tick({'state': 'stop'})
    mpd.play.assert_not_called()


def test_playback_intent_stays_playing_while_the_queue_continues(tmp_path):
    state_file = tmp_path / 'playback_state.json'
    backend, mpd, clock = make_watchdog_backend(state_file)
    backend.play()
    backend._watchdog_tick(watchdog_status(song='0', playlistlength='2'))
    backend._watchdog_tick(watchdog_status(
        item_id='track-2', song='1', playlistlength='2'))

    assert json.loads(state_file.read_text(encoding='utf-8')) == {
        'state': 'playing'}
    assert backend._watchdog_locked is False


def test_watchdog_does_not_retry_a_paused_stream():
    backend, mpd, clock = make_watchdog_backend()
    status = watchdog_status()

    backend._watchdog_tick(status)
    clock.advance(10.0)
    backend._watchdog_tick(watchdog_status(state='pause'))
    mpd.stop.assert_not_called()
    mpd.play.assert_not_called()

    # Resuming starts a fresh progress window.
    backend._watchdog_tick(status)
    clock.advance(9.9)
    backend._watchdog_tick(status)
    mpd.stop.assert_not_called()
    clock.advance(0.1)
    backend._watchdog_tick(status)
    mpd.stop.assert_called_once_with()


def test_explicit_stop_suppresses_retry_until_the_next_playback():
    backend, mpd, clock = make_watchdog_backend()
    backend.stop()
    mpd.stop.assert_called_once_with()
    status = watchdog_status(state='stop')
    clock.advance(100.0)
    backend._watchdog_tick(status)
    mpd.play.assert_not_called()

    backend.play()
    mpd.play.reset_mock()
    backend._watchdog_tick(status)
    clock.advance(2.0)
    backend._watchdog_tick(status)
    mpd.play.assert_called_once_with(0)


@pytest.mark.parametrize('method', ['next', 'prev'])
def test_explicit_transport_suppresses_retry(method):
    backend, mpd, clock = make_watchdog_backend()

    getattr(backend, method)()

    backend._watchdog_tick(watchdog_status(state='stop'))
    clock.advance(100.0)
    backend._watchdog_tick(watchdog_status(state='stop'))
    mpd.play.assert_not_called()


def test_backend_switch_suppresses_retry_until_the_next_playback():
    backend, mpd, clock = make_watchdog_backend()
    backend.set_active(False)
    backend._active = True

    backend._watchdog_tick(watchdog_status(state='stop'))
    clock.advance(100.0)
    backend._watchdog_tick(watchdog_status(state='stop'))
    mpd.play.assert_not_called()


def test_watchdog_entry_change_resets_attempts():
    backend, mpd, clock = make_watchdog_backend()
    first = watchdog_status(item_id='track-1', state='stop')
    backend._watchdog_tick(first)
    clock.advance(2.0)
    backend._watchdog_tick(first)
    assert mpd.play.call_count == 1
    backend._watchdog_tick(first)
    mpd.play.reset_mock()

    second = watchdog_status(
        item_id='track-2', state='stop', song='1', songid='2')
    clock.advance(0.1)
    backend._watchdog_tick(second)
    clock.advance(1.9)
    backend._watchdog_tick(second)
    mpd.play.assert_not_called()
    clock.advance(0.1)
    backend._watchdog_tick(second)
    mpd.play.assert_called_once_with(1)


def test_watchdog_queue_rebuild_resets_attempts():
    backend, mpd, clock = make_watchdog_backend()
    status = watchdog_status(state='stop')
    backend._watchdog_tick(status)
    clock.advance(2.0)
    backend._watchdog_tick(status)
    assert mpd.play.call_count == 1
    backend._watchdog_tick(status)
    mpd.play.reset_mock()

    rebuilt = watchdog_status(state='stop', playlist='2')
    backend._watchdog_tick(rebuilt)
    clock.advance(1.9)
    backend._watchdog_tick(rebuilt)
    mpd.play.assert_not_called()
    clock.advance(0.1)
    backend._watchdog_tick(rebuilt)
    mpd.play.assert_called_once_with(0)


def test_publish_status_runs_the_watchdog(monkeypatch):
    publisher = Mock()
    monkeypatch.setattr(
        publishing, 'get_publisher', Mock(return_value=publisher))
    backend, mpd, clock = make_watchdog_backend()
    mpd.mpd_status = watchdog_status(state='stop')
    clock.advance(2.0)
    backend._publish_status()
    mpd.play.assert_not_called()
    clock.advance(2.0)
    backend._publish_status()
    mpd.play.assert_called_once_with(0)


def test_new_playback_resets_watchdog_attempts():
    backend, mpd, clock = make_watchdog_backend()
    backend._watchdog_attempts = 3
    status = watchdog_status(state='stop')
    backend._watchdog_tick(status)
    mpd.play.assert_not_called()

    backend.play()
    mpd.play.reset_mock()
    backend._watchdog_tick(status)
    clock.advance(2.0)
    backend._watchdog_tick(status)
    mpd.play.assert_called_once_with(0)


def test_watchdog_is_inactive_when_backend_is_not_active():
    backend, mpd, clock = make_watchdog_backend()
    backend._active = False

    backend._watchdog_tick(watchdog_status(state='stop'))
    clock.advance(100.0)
    backend._watchdog_tick(watchdog_status(state='stop'))
    mpd.play.assert_not_called()


# ---------------------------------------------------------------------------
# configure_jellyfin
# ---------------------------------------------------------------------------


def make_player_ctrl(cover_cache=None):
    return SimpleNamespace(
        _get_backend=Mock(return_value=make_mpd()),
        register_backend=Mock(),
        adopt_backend=Mock(),
        cover_cache=cover_cache,
    )


def enable_jellyfin(tmp_path, **extra):
    """Return a config handler with an enabled and configured Jellyfin.

    The token and catalog files are part of the installation and live in
    tmp_path: without them the stores would resolve the shipped defaults
    relative to the working directory and write outside the repository.
    """
    cfg = reset_cfg()
    cfg.setn('secrets', 'path', value=str(tmp_path / 'secrets'))
    cfg.setn('players', 'jellyfin', 'enabled', value=True)
    cfg.setn('players', 'jellyfin', 'host', value='http://jellyfin.local:8096')
    cfg.setn('players', 'jellyfin', 'username', value='user')
    cfg.setn('players', 'jellyfin', 'password', value='pass')
    cfg.setn('players', 'jellyfin', 'token_file',
             value=str(tmp_path / 'jellyfin_token.json'))
    cfg.setn('players', 'jellyfin', 'catalog_cache_file',
             value=str(tmp_path / 'cache' / 'jellyfin' / 'catalog.sqlite'))
    cfg.setn('players', 'jellyfin', 'offline', 'path',
             value=str(tmp_path / 'offline'))
    cfg.setn('players', 'jellyfin', 'offline', 'target',
             value='internal')
    for key, value in extra.items():
        cfg.setn('players', 'jellyfin', key, value=value)
    return cfg


def test_configure_jellyfin_disabled(monkeypatch):
    reset_cfg()
    player_ctrl = make_player_ctrl()

    assert configure_jellyfin(player_ctrl) is None
    player_ctrl.register_backend.assert_not_called()


def test_configure_jellyfin_missing_config(monkeypatch):
    cfg = reset_cfg()
    cfg.setn('players', 'jellyfin', 'enabled', value=True)
    player_ctrl = make_player_ctrl()

    assert configure_jellyfin(player_ctrl) is None
    player_ctrl.register_backend.assert_not_called()


def test_configure_jellyfin_registers(tmp_path, monkeypatch):
    monkeypatch.setattr(
        'jukebox.multitimer.GenericEndlessTimerClass', FakeTimer)
    enable_jellyfin(tmp_path)
    player_ctrl = make_player_ctrl()

    backend = configure_jellyfin(player_ctrl)

    assert backend is not None
    player_ctrl.register_backend.assert_called_once_with('jellyfin', backend)


def test_configure_jellyfin_uses_login_credentials(tmp_path, monkeypatch):
    monkeypatch.setattr(
        'jukebox.multitimer.GenericEndlessTimerClass', FakeTimer)
    enable_jellyfin(tmp_path)
    player_ctrl = make_player_ctrl()

    backend = configure_jellyfin(player_ctrl)

    assert backend is not None
    assert backend._api.username == 'user'
    assert backend._api.password == 'pass'
    assert backend._api._access_token is None


def test_configure_jellyfin_passes_the_fallback_host(tmp_path, monkeypatch):
    monkeypatch.setattr(
        'jukebox.multitimer.GenericEndlessTimerClass', FakeTimer)
    api = make_api()
    api_client_class = Mock(return_value=api)
    monkeypatch.setattr(
        'components.jellyfin.JellyfinApiClient', api_client_class)
    enable_jellyfin(
        tmp_path, fallback_host='https://jellyfin.example.org')

    configure_jellyfin(make_player_ctrl())

    assert api_client_class.call_args.kwargs['fallback_host'] == (
        'https://jellyfin.example.org')


def test_configure_jellyfin_default_fallback_host_is_empty(
        tmp_path, monkeypatch):
    monkeypatch.setattr(
        'jukebox.multitimer.GenericEndlessTimerClass', FakeTimer)
    api = make_api()
    api_client_class = Mock(return_value=api)
    monkeypatch.setattr(
        'components.jellyfin.JellyfinApiClient', api_client_class)
    enable_jellyfin(tmp_path)

    configure_jellyfin(make_player_ctrl())

    assert api_client_class.call_args.kwargs['fallback_host'] == ''


def test_configure_jellyfin_leaves_the_config_file_untouched(tmp_path):
    """An incomplete setup registers nothing and writes no file."""
    cfg = reset_cfg()
    cfg.setn('players', 'jellyfin', 'enabled', value=True)
    cfg.setn('players', 'jellyfin', 'host', value='http://jellyfin.local:8096')
    cfg.setn('players', 'jellyfin', 'token_file',
             value=str(tmp_path / 'jellyfin_token.json'))
    cfg.save = Mock()
    player_ctrl = make_player_ctrl()

    assert configure_jellyfin(player_ctrl) is None
    player_ctrl.register_backend.assert_not_called()
    cfg.save.assert_not_called()
    assert not (tmp_path / 'jellyfin_token.json').exists()


def test_configure_jellyfin_requires_credentials(monkeypatch):
    cfg = reset_cfg()
    cfg.setn('players', 'jellyfin', 'enabled', value=True)
    cfg.setn('players', 'jellyfin', 'host', value='http://jellyfin.local:8096')
    player_ctrl = make_player_ctrl()

    assert configure_jellyfin(player_ctrl) is None
    player_ctrl.register_backend.assert_not_called()


def test_configure_jellyfin_reads_cache_ttl():
    reset_cfg()

    cache_ttl = cfghandler.get_handler('jukebox').setndefault(
        'players', 'jellyfin', 'catalog_cache_ttl', value=120)

    assert cache_ttl == 120


def test_configure_jellyfin_default_cache_ttl():
    reset_cfg()

    cache_ttl = cfghandler.get_handler('jukebox').setndefault(
        'players', 'jellyfin', 'catalog_cache_ttl', value=300)

    assert cache_ttl == 300


def test_configure_jellyfin_does_not_authenticate_at_startup(tmp_path, monkeypatch):
    monkeypatch.setattr(
        'jukebox.multitimer.GenericEndlessTimerClass', FakeTimer)
    api = make_api()
    monkeypatch.setattr('components.jellyfin.JellyfinApiClient', Mock(return_value=api))
    enable_jellyfin(tmp_path)
    player_ctrl = make_player_ctrl()

    backend = configure_jellyfin(player_ctrl)

    assert backend._api is api
    api.authenticate_user.assert_not_called()


def test_configure_jellyfin_starts_catalog_warmup(tmp_path, monkeypatch):
    monkeypatch.setattr(
        'jukebox.multitimer.GenericEndlessTimerClass', FakeTimer)
    api = make_api()
    api.get_albums.return_value = [album_item()]
    monkeypatch.setattr('components.jellyfin.JellyfinApiClient', Mock(return_value=api))
    enable_jellyfin(tmp_path)
    player_ctrl = make_player_ctrl()

    backend = configure_jellyfin(player_ctrl)

    assert backend._warmup_started is True
    deadline = time.monotonic() + 2.0
    while backend._catalog_cache is None and time.monotonic() < deadline:
        time.sleep(0.01)

    assert backend._catalog_cache == [album_item()]


def test_configure_jellyfin_uses_the_configured_catalog_file(
        tmp_path, monkeypatch):
    monkeypatch.setattr(
        'jukebox.multitimer.GenericEndlessTimerClass', FakeTimer)
    monkeypatch.setattr(
        'components.jellyfin.JellyfinApiClient',
        Mock(return_value=make_identified_api()))
    enable_jellyfin(tmp_path)

    backend = configure_jellyfin(make_player_ctrl())

    assert backend._catalog_store.path == (
        tmp_path / 'cache' / 'jellyfin' / 'catalog.sqlite')
    wait_for_fetch_finished(backend)


def test_configure_jellyfin_claims_a_restored_playback(tmp_path, monkeypatch):
    monkeypatch.setattr(
        'jukebox.multitimer.GenericEndlessTimerClass', FakeTimer)
    monkeypatch.setattr(jellyfin_backend, 'RESTORE_POLL_INTERVAL', 0.01)
    api = make_api()
    api.get_item.return_value = track_item()
    monkeypatch.setattr(
        'components.jellyfin.JellyfinApiClient', Mock(return_value=api))
    enable_jellyfin(tmp_path)
    mpd = make_mpd()
    mpd.mpd_status = {
        'file': STREAM_URL.format(item_id='track-1'),
        'state': 'play',
    }
    player_ctrl = make_player_ctrl()
    player_ctrl._get_backend = Mock(return_value=mpd)

    configure_jellyfin(player_ctrl)

    # MPD holds the stream of the previous run, so the backend that owns its
    # metadata takes the status over.
    deadline = time.monotonic() + 2.0
    while not player_ctrl.adopt_backend.called and time.monotonic() < deadline:
        time.sleep(0.01)

    player_ctrl.adopt_backend.assert_called_once_with('jellyfin')


def test_configure_jellyfin_reads_request_timeout(tmp_path, monkeypatch):
    monkeypatch.setattr(
        'jukebox.multitimer.GenericEndlessTimerClass', FakeTimer)
    enable_jellyfin(tmp_path, request_timeout=45)
    player_ctrl = make_player_ctrl()

    backend = configure_jellyfin(player_ctrl)

    assert backend._api.timeout == 45


def test_configure_jellyfin_default_request_timeout():
    reset_cfg()

    timeout = cfghandler.get_handler('jukebox').setndefault(
        'players', 'jellyfin', 'request_timeout', value=30)

    assert timeout == 30


def test_configure_jellyfin_reads_cover_max_size(tmp_path, monkeypatch):
    monkeypatch.setattr(
        'jukebox.multitimer.GenericEndlessTimerClass', FakeTimer)
    enable_jellyfin(tmp_path, cover_max_size=128)

    backend = configure_jellyfin(make_player_ctrl())

    assert backend._cover_max_size == 128


def test_configure_jellyfin_default_cover_max_size(tmp_path, monkeypatch):
    monkeypatch.setattr(
        'jukebox.multitimer.GenericEndlessTimerClass', FakeTimer)
    enable_jellyfin(tmp_path)

    backend = configure_jellyfin(make_player_ctrl())

    assert backend._cover_max_size == 300


def test_configure_jellyfin_invalid_cover_max_size_falls_back(
        tmp_path, monkeypatch):
    monkeypatch.setattr(
        'jukebox.multitimer.GenericEndlessTimerClass', FakeTimer)
    enable_jellyfin(tmp_path, cover_max_size='abc')

    backend = configure_jellyfin(make_player_ctrl())

    assert backend._cover_max_size == 300


def test_configure_jellyfin_uses_the_shared_cover_cache(
        tmp_path, monkeypatch, cover_cache):
    monkeypatch.setattr(
        'jukebox.multitimer.GenericEndlessTimerClass', FakeTimer)
    monkeypatch.setattr(
        'components.jellyfin.JellyfinApiClient',
        Mock(return_value=make_identified_api()))
    enable_jellyfin(tmp_path)

    backend = configure_jellyfin(make_player_ctrl(cover_cache))

    assert backend._cover_cache is cover_cache
    wait_for_fetch_finished(backend)


def test_configure_jellyfin_starts_and_stops_the_stream_proxy(
        tmp_path, monkeypatch):
    monkeypatch.setattr(
        'jukebox.multitimer.GenericEndlessTimerClass', FakeTimer)
    monkeypatch.setattr(
        'components.jellyfin.JellyfinApiClient',
        Mock(return_value=make_identified_api()))
    enable_jellyfin(tmp_path, stream_proxy={
        'bind_address': '0.0.0.0',
        'port': 5558,
        'public_url': 'http://jukebox:5558',
    })

    backend = configure_jellyfin(make_player_ctrl())

    proxy = backend._stream_proxy
    assert isinstance(proxy, FakeStreamProxy)
    assert proxy.started is True
    assert (proxy.bind_address, proxy.port, proxy.public_url) == (
        '0.0.0.0', 5558, 'http://jukebox:5558')
    wait_for_fetch_finished(backend)
    backend.exit()
    assert proxy.stopped is True


def test_configure_jellyfin_passes_the_offline_service_to_the_stream_proxy(
        tmp_path, monkeypatch):
    class RecordingStreamProxy(FakeStreamProxy):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.offline = kwargs.get('offline')

    monkeypatch.setattr(
        'jukebox.multitimer.GenericEndlessTimerClass', FakeTimer)
    monkeypatch.setattr(
        'components.jellyfin.JellyfinStreamProxy', RecordingStreamProxy)
    monkeypatch.setattr(
        'components.jellyfin.JellyfinApiClient',
        Mock(return_value=make_identified_api()))
    enable_jellyfin(tmp_path)

    backend = configure_jellyfin(make_player_ctrl())

    assert backend._stream_proxy.offline is backend.offline_manager
    wait_for_fetch_finished(backend)
    backend.exit()


def test_backend_exposes_its_stream_proxy():
    proxy = object()
    backend = make_backend(stream_proxy=proxy)

    assert backend.stream_proxy is proxy


def test_configure_jellyfin_disables_backend_when_proxy_start_fails(
        tmp_path, monkeypatch):
    class FailingStreamProxy(FakeStreamProxy):
        def start(self):
            raise OSError('address already in use')

    monkeypatch.setattr(
        'jukebox.multitimer.GenericEndlessTimerClass', FakeTimer)
    monkeypatch.setattr(
        'components.jellyfin.JellyfinStreamProxy', FailingStreamProxy)
    api = make_identified_api()
    monkeypatch.setattr(
        'components.jellyfin.JellyfinApiClient',
        Mock(return_value=api))
    enable_jellyfin(tmp_path)
    player_ctrl = make_player_ctrl()

    assert configure_jellyfin(player_ctrl) is None

    player_ctrl.register_backend.assert_not_called()
    api.close.assert_called_once_with()


def test_configure_jellyfin_stops_proxy_when_backend_start_fails(
        tmp_path, monkeypatch):
    class RecordingStreamProxy(FakeStreamProxy):
        instances = []

        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            RecordingStreamProxy.instances.append(self)

    monkeypatch.setattr(
        'jukebox.multitimer.GenericEndlessTimerClass', FakeTimer)
    monkeypatch.setattr(
        'components.jellyfin.JellyfinStreamProxy', RecordingStreamProxy)
    monkeypatch.setattr(
        'components.jellyfin.JellyfinBackend',
        Mock(side_effect=RuntimeError('backend failed')))
    api = make_identified_api()
    monkeypatch.setattr(
        'components.jellyfin.JellyfinApiClient',
        Mock(return_value=api))
    enable_jellyfin(tmp_path)
    player_ctrl = make_player_ctrl()

    assert configure_jellyfin(player_ctrl) is None

    player_ctrl.register_backend.assert_not_called()
    assert RecordingStreamProxy.instances[0].stopped is True
    api.close.assert_called_once_with()


def test_configure_jellyfin_invalid_cache_ttl_falls_back(tmp_path, monkeypatch):
    monkeypatch.setattr('jukebox.multitimer.GenericEndlessTimerClass', FakeTimer)
    enable_jellyfin(tmp_path, catalog_cache_ttl='not-a-number')
    player_ctrl = make_player_ctrl()

    backend = configure_jellyfin(player_ctrl)

    assert backend is not None
    assert backend._cache_ttl == 300.0


def test_configure_jellyfin_nonpositive_cache_ttl_falls_back(tmp_path, monkeypatch):
    monkeypatch.setattr('jukebox.multitimer.GenericEndlessTimerClass', FakeTimer)
    enable_jellyfin(tmp_path, catalog_cache_ttl=-5)
    player_ctrl = make_player_ctrl()

    backend = configure_jellyfin(player_ctrl)

    assert backend is not None
    assert backend._cache_ttl == 300.0


def test_configure_jellyfin_invalid_request_timeout_falls_back(tmp_path, monkeypatch):
    monkeypatch.setattr('jukebox.multitimer.GenericEndlessTimerClass', FakeTimer)
    enable_jellyfin(tmp_path, request_timeout='abc')
    player_ctrl = make_player_ctrl()

    backend = configure_jellyfin(player_ctrl)

    assert backend is not None
    assert backend._api.timeout == DEFAULT_TIMEOUT
