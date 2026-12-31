import json
import time
from collections import namedtuple

import pytest

from components.jellyfin.offline import (
    ALBUM_URI_PREFIX,
    OFFLINE_TOPIC,
    TRACK_URI_PREFIX,
    JellyfinOffline,
    OfflineSettings,
    card_targets,
    parse_content_uri,
)
from components.jellyfin.offline_store import (
    OfflineStore,
    track_fingerprint,
)
from jukebox.covercache import CoverImage


HOST = 'http://jellyfin.local:8096'
USER_ID = 'user-id'
USERNAME = 'test-user'
DiskUsage = namedtuple('DiskUsage', 'total used free')


def _track(track_id='track-1', album_id='album-1', *, etag='etag-1',
           size=None, content=b'0123456789'):
    return {
        'Id': track_id,
        'AlbumId': album_id,
        'Name': f'Track {track_id}',
        'Type': 'Audio',
        'Etag': etag,
        'Container': 'mp3',
        'RunTimeTicks': 12_000_000,
        'CanDownload': True,
        'Artists': ['Artist'],
        'Album': 'Album',
        'MediaSources': [{
            'Size': len(content) if size is None else size,
            'ETag': f'source-{etag}',
            'Container': 'mp3',
            'RunTimeTicks': 12_000_000,
        }],
    }


def _album(album_id='album-1', *, etag='album-etag'):
    return {
        'Id': album_id,
        'Name': 'Album',
        'AlbumArtist': 'Artist',
        'Type': 'MusicAlbum',
        'Etag': etag,
        'ImageTags': {'Primary': 'image-tag'},
    }


class FakeDownloadResponse:
    def __init__(self, data, range_start=None, status=None):
        self.closed = False
        self.headers = {}
        self._body = b''
        if status is not None and status not in (200, 206):
            self.status_code = status
            self.headers['Content-Length'] = '0'
        elif range_start is not None:
            if range_start >= len(data) and range_start > 0:
                self.status_code = 416
                self.headers['Content-Range'] = f'bytes */{len(data)}'
            else:
                self.status_code = 206
                self._body = data[range_start:]
                end = len(data) - 1
                self.headers['Content-Range'] = (
                    f'bytes {range_start}-{end}/{len(data)}')
                self.headers['Content-Type'] = 'audio/mpeg'
                self.headers['Content-Length'] = str(len(self._body))
        else:
            self.status_code = 200
            self._body = data
            self.headers['Content-Type'] = 'audio/mpeg'
            self.headers['Content-Length'] = str(len(data))

    def iter_content(self, chunk_size=1):
        chunk_size = max(1, min(chunk_size, 3))
        for start in range(0, len(self._body), chunk_size):
            yield self._body[start:start + chunk_size]

    def close(self):
        self.closed = True


class FakeApi:
    def __init__(self, permission=True):
        self.host = HOST
        self.user_id = USER_ID
        self.username = USERNAME
        self.permission = permission
        self.albums = {}
        self.tracks = {}
        self.download_data = {}
        self.open_plan = []
        self.open_calls = []
        self.cover_calls = []
        self.items_by_ids_calls = []
        self.login_errors = 0

    def add_album(self, album=None, tracks=()):
        album = album or _album()
        self.albums[album['Id']] = album
        for track in tracks:
            self.tracks[track['Id']] = track
            self.download_data.setdefault(track['Id'], b'0123456789')
        return album

    def add_track(self, track, content=b'0123456789'):
        self.tracks[track['Id']] = track
        self.download_data.setdefault(track['Id'], content)

    def get_current_user(self):
        if isinstance(self.permission, Exception):
            raise self.permission
        return {'Policy': {'EnableContentDownloading': self.permission}}

    def get_item(self, item_id):
        item = self.albums.get(item_id) or self.tracks.get(item_id)
        return dict(item) if item else {}

    def get_album_children(self, album_id):
        return [
            dict(track) for track in self.tracks.values()
            if track.get('AlbumId') == album_id]

    def get_albums(self):
        return [dict(album) for album in self.albums.values()]

    def get_items_by_ids(self, item_ids, fields=None):
        self.items_by_ids_calls.append((list(item_ids), fields))
        return [
            dict(self.tracks[item_id]) for item_id in item_ids
            if item_id in self.tracks]

    def get_coverart(self, item_id, max_size=300):
        self.cover_calls.append((item_id, max_size))
        return CoverImage(b'\xff\xd8\xffimage', 'image/jpeg')

    def open_download(self, item_id, range_start=None, etag=None):
        self.open_calls.append({
            'item_id': item_id,
            'range_start': range_start,
            'etag': etag,
        })
        if self.open_plan:
            action = self.open_plan.pop(0)
            if isinstance(action, Exception):
                raise action
            return FakeDownloadResponse(
                self.download_data.get(item_id, b''), range_start,
                status=action)
        return FakeDownloadResponse(
            self.download_data.get(item_id, b''), range_start)


class FakePublisher:
    def __init__(self):
        self.messages = []

    def send(self, topic, payload):
        self.messages.append((topic, payload))


class FakeUsbStorage:
    def __init__(self, uuid, mount_point):
        self.uuid = uuid
        self.mount_point = str(mount_point)

    def get_status(self):
        return {
            'mounts': [{
                'uuid': self.uuid,
                'state': 'mounted',
                'mount_point': self.mount_point,
                'read_only': False,
            }],
        }


class FakeCoverCache:
    def __init__(self, fail=False):
        self.pinned = []
        self.unpinned = []
        self.fail = fail

    def pin(self, provider, source_key, version, fetcher):
        if self.fail:
            raise RuntimeError('cover failed')
        self.pinned.append((provider, source_key, version, fetcher))

    def unpin(self, provider, source_key):
        self.unpinned.append((provider, source_key))


class FakeClock:
    def __init__(self, now=10.0):
        self.now = now

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


def run_pending(manager, timeout=5.0, tick=0.002):
    """Run the dispatcher until no active request remains."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        manager._tick()
        with manager._lock:
            busy = bool(
                manager._download_futures or manager._preparer_futures
                or manager._special_futures)
        active = manager._store is not None and any(
            request['state'] in ('preparing', 'queued', 'running')
            for request in manager._store.list_requests())
        if not busy and not active:
            manager._tick()
            return
        time.sleep(tick)
    raise AssertionError('offline manager did not become idle')


@pytest.fixture
def make_manager(tmp_path):
    managers = []

    def factory(api=None, *, disk_usage=None, card_loader=None, **kwargs):
        api = api or FakeApi()
        settings = kwargs.pop('settings', None) or OfflineSettings(
            tmp_path / 'offline', min_free_mb=0,
            persist=kwargs.pop('persist', None))
        store = kwargs.pop('store', None) or OfflineStore(
            settings.path, host=HOST, user_id=USER_ID,
            username=USERNAME)
        manager = JellyfinOffline(
            api, store, settings=settings,
            publisher=kwargs.pop('publisher', FakePublisher()),
            cards_loader=card_loader or (lambda: {}),
            retry_delays=kwargs.pop('retry_delays', (0.0, 0.0, 0.0)),
            publish_interval=kwargs.pop('publish_interval', 0.0),
            card_sync_debounce=kwargs.pop('card_sync_debounce', 0.0),
            disk_usage=disk_usage or (
                lambda path: DiskUsage(1000, 0, 1000)),
            start_workers=False,
            **kwargs)
        managers.append(manager)
        return manager, api

    yield factory
    for manager in managers:
        manager.stop()


def test_download_items_downloads_album(make_manager):
    manager, api = make_manager(disk_usage=lambda p: DiskUsage(
        1_000_000, 0, 1_000_000))
    api.add_album(_album(), [
        _track('track-1'), _track('track-2')])

    result = manager.download_items([f'{ALBUM_URI_PREFIX}album-1'])
    assert result['ok'] is True
    run_pending(manager)

    status = manager.get_status()
    assert status['track_states']['complete'] == 2
    assert status['used_bytes'] == 20
    assert status['identity_ok'] is True
    assert status['can_download'] is True
    assert status['storage_available'] is True
    request = status['requests'][0]
    assert request['kind'] == 'items'
    assert request['state'] == 'complete'
    assert request['done_items'] == 2
    assert request['total_items'] == 2
    assert manager._store.get_album('album-1')['metadata']['Name'] == 'Album'
    assert manager._store.local_file('track-1')[0].read_bytes() == (
        b'0123456789')
    assert manager._store.local_file('track-2')[0].read_bytes() == (
        b'0123456789')
    assert any(topic == OFFLINE_TOPIC
               for topic, _payload in manager._publisher.messages)
    assert len(manager._publisher.messages) >= 1


def test_preflight_library_requires_confirmation(make_manager):
    manager, api = make_manager()
    api.add_album(_album(), [_track('track-1'), _track('track-2')])

    prepared = manager.prepare_library()
    assert prepared['ok'] is True
    run_pending(manager)

    request = manager._store.get_request(prepared['request_id'])
    assert request['state'] == 'awaiting_confirmation'
    assert request['total_items'] == 2
    assert request['total_bytes'] == 20
    assert manager._store.list_tracks(states=('complete',)) == []

    confirmed = manager.confirm_download(prepared['request_id'])
    assert confirmed['ok'] is True
    run_pending(manager)
    request = manager._store.get_request(prepared['request_id'])
    assert request['state'] == 'complete'
    assert manager.get_status()['track_states']['complete'] == 2


def test_confirm_rejects_when_free_space_is_too_small(make_manager):
    manager, api = make_manager(
        disk_usage=lambda p: DiskUsage(100, 0, 100))
    manager._settings.min_free_mb = 1
    api.add_album(_album(), [_track('track-1')])

    prepared = manager.prepare_library()
    run_pending(manager)
    result = manager.confirm_download(prepared['request_id'])

    assert result['ok'] is False
    assert result['error'] == 'not_enough_space'
    assert manager._store.get_request(
        prepared['request_id'])['state'] == 'awaiting_confirmation'


def test_download_aborts_when_free_space_runs_out(make_manager):
    manager, api = make_manager(
        disk_usage=lambda p: DiskUsage(100, 0, 100))
    manager._settings.min_free_mb = 1
    api.add_track(_track('track-1'))

    manager.download_items([f'{TRACK_URI_PREFIX}track-1'])
    run_pending(manager)

    request = manager._store.list_requests()[0]
    assert request['state'] == 'error'
    assert 'Not enough free space' in request['error']
    assert api.open_calls == []


def test_resume_partial_with_matching_fingerprint(make_manager):
    manager, api = make_manager()
    item = _track('track-1')
    api.add_album(_album(), [item])
    manager._store.upsert_track(
        'track-1', 'album-1', item, fingerprint=track_fingerprint(item))
    manager._store.set_track_state('track-1', 'error', error='network')
    manager._store.partial_path('track-1').write_bytes(b'01234')

    manager.download_items([f'{TRACK_URI_PREFIX}track-1'])
    run_pending(manager)

    assert api.open_calls[0]['range_start'] == 5
    assert api.open_calls[0]['etag'] == 'source-etag-1'
    assert manager._store.get_track('track-1')['state'] == 'complete'
    assert manager._store.local_file('track-1')[0].read_bytes() == (
        b'0123456789')


def test_partial_with_other_fingerprint_restarts_from_zero(make_manager):
    manager, api = make_manager()
    item = _track('track-1')
    api.add_album(_album(), [item])
    manager._store.upsert_track(
        'track-1', 'album-1', _track('track-1', etag='old'))
    manager._store.set_track_state('track-1', 'error', error='network')
    manager._store.partial_path('track-1').write_bytes(b'01234')

    manager.download_items([f'{TRACK_URI_PREFIX}track-1'])
    run_pending(manager)

    assert api.open_calls[0]['range_start'] is None
    assert manager._store.local_file('track-1')[0].read_bytes() == (
        b'0123456789')


def test_network_failure_is_retried_with_backoff(make_manager):
    manager, api = make_manager(retry_delays=(0.0, 0.0))
    api.add_track(_track('track-1'))
    api.open_plan = [
        ConnectionError('offline'),
        ConnectionError('offline'),
    ]

    manager.download_items([f'{TRACK_URI_PREFIX}track-1'])
    run_pending(manager)

    assert len(api.open_calls) == 3
    assert manager._store.get_track('track-1')['state'] == 'complete'
    request = manager._store.list_requests()[0]
    assert request['state'] == 'complete'


def test_failed_download_keeps_partial_and_marks_error(make_manager):
    manager, api = make_manager(retry_delays=(0.0,))
    api.add_track(_track('track-1'))
    api.open_plan = [
        ConnectionError('offline'),
        ConnectionError('offline'),
    ]

    manager.download_items([f'{TRACK_URI_PREFIX}track-1'])
    run_pending(manager)

    assert len(api.open_calls) == 2
    track = manager._store.get_track('track-1')
    assert track['state'] == 'error'
    request = manager._store.list_requests()[0]
    assert request['state'] == 'error'
    assert 'offline' in request['error']


def test_http_403_is_permanent_and_reported(make_manager):
    manager, api = make_manager()
    api.add_track(_track('track-1'))
    api.open_plan = [403]

    manager.download_items([f'{TRACK_URI_PREFIX}track-1'])
    run_pending(manager)

    assert len(api.open_calls) == 1
    request = manager._store.list_requests()[0]
    assert request['state'] == 'error'
    assert 'not allowed' in request['error'].lower()
    assert manager._store.get_track('track-1')['state'] == 'error'


def test_http_404_marks_track_orphaned(make_manager):
    manager, api = make_manager()
    api.add_track(_track('track-1'))
    api.open_plan = [404]

    manager.download_items([f'{TRACK_URI_PREFIX}track-1'])
    run_pending(manager)

    assert manager._store.get_track('track-1')['state'] == 'orphaned'
    request = manager._store.list_requests()[0]
    assert request['state'] == 'error'


def test_missing_download_permission_fails_request(make_manager):
    manager, api = make_manager()
    api.permission = False
    api.add_track(_track('track-1'))

    result = manager.download_items([f'{TRACK_URI_PREFIX}track-1'])
    assert result['ok'] is True
    run_pending(manager)

    request = manager._store.list_requests()[0]
    assert request['state'] == 'error'
    assert 'not allowed' in request['error'].lower()
    assert api.open_calls == []
    assert manager.get_status()['can_download'] is False


def test_can_download_false_rejects_track(make_manager):
    manager, api = make_manager()
    item = _track('track-1')
    item['CanDownload'] = False
    api.add_track(item)

    manager.download_items([f'{TRACK_URI_PREFIX}track-1'])
    run_pending(manager)

    request = manager._store.list_requests()[0]
    assert request['state'] == 'error'
    assert 'not allowed' in request['error'].lower()
    assert api.open_calls == []


def test_request_items_completed_before_dispatch_are_bulk_completed(
        make_manager):
    manager, api = make_manager()
    api.add_track(_track('track-1'))
    store = manager._store
    store.upsert_track('track-1', 'album-1', _track('track-1'))
    name = store.final_path('track-1', 'audio/mpeg').name
    path = store.final_path('track-1', 'audio/mpeg')
    path.write_bytes(b'0123456789')
    store.mark_track_complete('track-1', name, 'audio/mpeg', 10)
    request_id = store.create_request(
        'cards', state='queued', total_items=1)
    store.add_request_item(request_id, 'track-1', 'queued')

    manager._dispatch_requests()

    request = store.get_request(request_id)
    assert request['state'] == 'complete'
    assert request['done_items'] == 1
    assert store.get_request_items(request_id)[0]['state'] == 'complete'
    assert api.open_calls == []


def test_track_completed_after_dispatch_is_skipped(make_manager):
    manager, api = make_manager()
    api.add_track(_track('track-1'))
    store = manager._store
    store.upsert_track('track-1', 'album-1', _track('track-1'))
    request_id = store.create_request(
        'cards', state='running', total_items=1)
    store.add_request_item(request_id, 'track-1', 'queued')
    manager._reconciled_requests.add(request_id)
    name = store.final_path('track-1', 'audio/mpeg').name
    path = store.final_path('track-1', 'audio/mpeg')
    path.write_bytes(b'0123456789')
    store.mark_track_complete('track-1', name, 'audio/mpeg', 10)

    manager._download_once(
        request_id, 'track-1', manager._cursor_event(request_id))

    assert api.open_calls == []
    assert store.get_track('track-1')['state'] == 'complete'


def test_cancel_deletes_partial_and_keeps_finished_tracks(make_manager):
    manager, api = make_manager()
    api.add_track(_track('track-1'))
    store = manager._store
    store.upsert_track('track-1', 'album-1', _track('track-1'),
                       state='queued')
    store.set_track_state('track-1', 'downloading')
    store.partial_path('track-1').write_bytes(b'01234')
    store.upsert_track('track-2', 'album-1', _track('track-2'),
                       state='complete')
    name = store.final_path('track-2', 'audio/mpeg').name
    path = store.final_path('track-2', 'audio/mpeg')
    path.write_bytes(b'finished')
    store.mark_track_complete('track-2', name, 'audio/mpeg', 8)
    request_id = store.create_request(
        'items', target=[f'{TRACK_URI_PREFIX}track-1'], state='running',
        total_items=2)
    store.add_request_item(request_id, 'track-1', 'downloading')
    store.add_request_item(request_id, 'track-2', 'complete')

    result = manager.cancel_download(request_id)

    assert result['ok'] is True
    request = store.get_request(request_id)
    assert request['state'] == 'cancelled'
    assert store.get_track('track-1') is None
    assert not store.partial_path('track-1').exists()
    assert store.get_track('track-2')['state'] == 'complete'
    assert path.read_bytes() == b'finished'
    assert [item['track_id']
            for item in store.get_request_items(request_id)] == ['track-2']


def test_remove_items_deletes_files_and_pins(make_manager, tmp_path):
    manager, api = make_manager()
    api.add_album(_album(), [_track('track-1')])
    manager.download_items([f'{ALBUM_URI_PREFIX}album-1'])
    run_pending(manager)
    manager._cover_cache = FakeCoverCache()

    result = manager.remove_items([f'{ALBUM_URI_PREFIX}album-1'])

    assert result['ok'] is True
    assert manager._store.list_tracks() == []
    assert manager._store.get_album('album-1') is None
    assert manager._cover_cache.unpinned == [
        ('jellyfin', 'jellyfin:album:album-1')]


def test_clear_all_removes_files_and_requests(make_manager):
    manager, api = make_manager()
    api.add_album(_album(), [_track('track-1')])
    manager.download_items([f'{ALBUM_URI_PREFIX}album-1'])
    run_pending(manager)
    manager._cover_cache = FakeCoverCache()

    result = manager.clear_all()

    assert result['ok'] is True
    assert manager._store.list_tracks() == []
    assert manager._store.list_requests() == []
    assert manager._cover_cache.unpinned


def test_restart_resumes_queued_request(make_manager):
    manager, api = make_manager()
    api.add_track(_track('track-1'))
    manager.download_items([f'{TRACK_URI_PREFIX}track-1'])
    manager.stop()

    store = OfflineStore(
        manager._settings.path, host=HOST, user_id=USER_ID,
        username=USERNAME)
    restarted = JellyfinOffline(
        api, store, settings=manager._settings,
        publisher=FakePublisher(), cards_loader=lambda: {},
        retry_delays=(0.0,), publish_interval=0.0, start_workers=False,
        card_sync_debounce=0.0)
    try:
        run_pending(restarted)
        assert restarted.get_status()['track_states']['complete'] == 1
    finally:
        restarted.stop()


def test_verify_marks_stale_then_orphaned(make_manager):
    manager, api = make_manager()
    item = _track('track-1')
    api.add_album(_album(), [item])
    manager.download_items([f'{ALBUM_URI_PREFIX}album-1'])
    run_pending(manager)

    api.tracks['track-1']['Etag'] = 'changed'
    manager.verify_offline()
    run_pending(manager)
    assert manager._store.get_track('track-1')['state'] == 'stale'
    assert manager._store.local_file('track-1') is not None
    assert api.items_by_ids_calls[-1][1] == 'MediaSources'

    api.tracks.pop('track-1')
    manager.verify_offline()
    run_pending(manager)
    assert manager._store.get_track('track-1')['state'] == 'orphaned'


def test_cover_failure_does_not_block_download(make_manager):
    manager, api = make_manager()
    manager._cover_cache = FakeCoverCache(fail=True)
    api.add_album(_album(), [_track('track-1')])

    manager.download_items([f'{ALBUM_URI_PREFIX}album-1'])
    run_pending(manager)

    assert manager.get_status()['track_states']['complete'] == 1


def test_download_pins_album_cover(make_manager):
    manager, api = make_manager()
    manager._cover_cache = FakeCoverCache()
    api.add_album(_album(), [_track('track-1')])

    manager.download_items([f'{ALBUM_URI_PREFIX}album-1'])
    run_pending(manager)

    assert manager._cover_cache.pinned
    provider, source_key, version, _fetcher = manager._cover_cache.pinned[0]
    assert (provider, source_key, version) == (
        'jellyfin', 'jellyfin:album:album-1', 'image-tag')


def test_auto_sync_cards_is_off_by_default_and_downloads_missing(make_manager):
    cards = {
        'card-1': {'provider': 'jellyfin',
                   'value': f'{ALBUM_URI_PREFIX}album-1'},
        'card-2': {'provider': 'jellyfin',
                   'value': f'{ALBUM_URI_PREFIX}album-1'},
        'card-3': {'provider': 'jellyfin', 'value': 'invalid'},
        'card-4': {'provider': 'mpd', 'value': 'some-folder'},
        'card-5': {'alias': 'play_card', 'args': ['legacy']},
    }
    manager, api = make_manager(card_loader=lambda: cards)
    api.add_album(_album(), [_track('track-1')])

    assert manager.auto_sync_cards() is None
    assert manager._store.list_requests() == []

    manager.set_auto_sync_cards(True)
    run_pending(manager)

    assert manager.get_status()['track_states']['complete'] == 1
    assert manager.get_status()['auto_sync_cards'] is True
    assert manager._store.list_requests()[0]['kind'] == 'cards'

    cards.pop('card-1')
    cards.pop('card-2')
    manager.set_auto_sync_cards(True)
    run_pending(manager)
    assert manager._store.get_track('track-1')['state'] == 'complete'


def test_card_targets_reads_legacy_playback_aliases():
    cards = {
        'album-card': {
            'alias': 'play_album',
            'args': ['Artist', 'Album', f'{ALBUM_URI_PREFIX}album-1',
                     'jellyfin']},
        'duplicate': {
            'alias': 'play_album',
            'args': ['Artist', 'Album', f'{ALBUM_URI_PREFIX}album-1',
                     'jellyfin']},
        'track-card': {
            'alias': 'play_single',
            'args': [f'{TRACK_URI_PREFIX}track-1', 'jellyfin']},
        'provider-card': {
            'provider': 'jellyfin',
            'value': f'{ALBUM_URI_PREFIX}album-2'},
        'inferred': {
            'alias': 'play_album',
            'args': ['Artist', 'Album', f'{ALBUM_URI_PREFIX}album-3']},
        'local-album': {
            'alias': 'play_album',
            'args': ['Artist', 'Album', None, 'mpd']},
        'local-track': {
            'alias': 'play_single',
            'args': ['/music/file.mp3', 'mpd']},
        'mpd-provider': {
            'provider': 'mpd',
            'value': 'folder'},
        'legacy-command': {
            'alias': 'play_card',
            'args': ['legacy']},
    }

    assert card_targets(cards) == [
        f'{ALBUM_URI_PREFIX}album-1',
        f'{TRACK_URI_PREFIX}track-1',
        f'{ALBUM_URI_PREFIX}album-2',
        f'{ALBUM_URI_PREFIX}album-3',
    ]


def test_card_targets_warn_about_invalid_jellyfin_alias(caplog):
    cards = {
        'card-1': {
            'alias': 'play_album',
            'args': ['Artist', 'Album', 'invalid', 'jellyfin']},
        'card-2': {
            'alias': 'play_album',
            'args': ['Artist', 'Album', f'{ALBUM_URI_PREFIX}album-1',
                     'jellyfin']},
    }

    assert card_targets(cards) == [f'{ALBUM_URI_PREFIX}album-1']
    assert "Ignoring invalid Jellyfin card target 'invalid'" in caplog.text


def test_auto_sync_cards_reads_legacy_play_album_cards(make_manager):
    cards = {
        'card-1': {
            'alias': 'play_album',
            'args': ['Artist', 'Album', f'{ALBUM_URI_PREFIX}album-1',
                     'jellyfin']},
    }
    manager, api = make_manager(card_loader=lambda: cards)
    api.add_album(_album(), [_track('track-1')])

    manager.set_auto_sync_cards(True)
    run_pending(manager)

    assert manager.get_status()['track_states']['complete'] == 1


def test_manual_cards_include_stale_targets(make_manager):
    cards = {
        'card-1': {'provider': 'jellyfin',
                   'value': f'{TRACK_URI_PREFIX}track-1'},
    }
    manager, api = make_manager(card_loader=lambda: cards)
    api.add_album(_album(), [_track('track-1')])
    manager.download_items([f'{TRACK_URI_PREFIX}track-1'])
    run_pending(manager)
    manager._store.set_track_state('track-1', 'stale', error='changed')
    api.open_calls.clear()

    manager.set_auto_sync_cards(True)
    run_pending(manager)
    assert api.open_calls == []
    assert manager._store.get_track('track-1')['state'] == 'stale'

    manager.set_auto_sync_cards(False)
    prepared = manager.prepare_cards()
    run_pending(manager)
    request = manager._store.get_request(prepared['request_id'])
    assert request['state'] == 'awaiting_confirmation'
    manager.confirm_download(prepared['request_id'])
    run_pending(manager)
    assert api.open_calls
    assert manager._store.get_track('track-1')['state'] == 'complete'


def test_auto_sync_does_not_redownload_stale_track(make_manager):
    cards = {
        'card-1': {'provider': 'jellyfin',
                   'value': f'{TRACK_URI_PREFIX}track-1'},
    }
    manager, api = make_manager(card_loader=lambda: cards)
    api.add_album(_album(), [_track('track-1')])
    manager.download_items([f'{TRACK_URI_PREFIX}track-1'])
    run_pending(manager)
    manager._store.set_track_state('track-1', 'stale', error='changed')
    api.open_calls.clear()

    manager.set_auto_sync_cards(True)
    run_pending(manager)

    assert api.open_calls == []
    assert manager._store.get_track('track-1')['state'] == 'stale'


def test_status_event_is_throttled(make_manager):
    clock = FakeClock()
    manager, api = make_manager(clock=clock, publish_interval=1.0)

    manager._publish_status()
    manager._publish_status()
    assert len(manager._publisher.messages) == 1

    manager._store.upsert_track('track-1', 'album-1', _track('track-1'))
    clock.advance(1.0)
    manager._publish_status()
    assert len(manager._publisher.messages) == 2
    assert manager._publisher.messages[-1][0] == OFFLINE_TOPIC

    clock.advance(1.0)
    manager._publish_status()
    assert len(manager._publisher.messages) == 2


def test_album_offline_field_map_is_cached_until_store_changes(
        make_manager, monkeypatch):
    manager, _api = make_manager()
    store = manager._store
    album = _album()
    album['OfflineTrackIds'] = ['track-1']
    store.upsert_album('album-1', album)
    store.upsert_track('track-1', 'album-1', _track('track-1'))
    store.mark_track_complete('track-1', 'track-1.mp3', 'audio/mpeg', 10)

    calls = []
    original = store.list_track_state_rows

    def counting(*args, **kwargs):
        calls.append(1)
        return original(*args, **kwargs)

    monkeypatch.setattr(store, 'list_track_state_rows', counting)

    first = manager.album_offline_field_map(['album-1'])
    second = manager.album_offline_field_map(['album-1'])
    assert first == second
    assert first['album-1']['offline_state'] == 'complete'
    assert first['album-1']['offline_bytes'] == 10
    assert len(calls) == 1

    store.set_track_state('track-1', 'stale')
    third = manager.album_offline_field_map(['album-1'])
    assert third['album-1']['offline_state'] == 'stale'
    assert len(calls) == 2


def test_offline_album_metadata_is_cached_until_the_store_changes(
        make_manager, monkeypatch):
    manager, _api = make_manager()
    store = manager._store
    store.upsert_album('album-1', _album())

    calls = []
    original = store.list_albums

    def counting(*args, **kwargs):
        calls.append(1)
        return original(*args, **kwargs)

    monkeypatch.setattr(store, 'list_albums', counting)

    first = manager.offline_album_metadata()
    second = manager.offline_album_metadata()
    assert first == second
    assert first[0]['Name'] == 'Album'
    assert len(calls) == 1

    store.upsert_album('album-2', _album('album-2'))
    third = manager.offline_album_metadata()
    assert len(third) == 2
    assert len(calls) == 2


def test_invalid_content_uri_is_rejected(make_manager):
    manager, _api = make_manager()
    result = manager.download_items(['service:jellyfin:track:../etc'])
    assert result == {
        'ok': False,
        'error': 'invalid_content_uri',
        'message': "Invalid content URI: 'service:jellyfin:track:../etc'",
    }
    assert manager.download_items([])['error'] == 'invalid_content_uri'


def test_parse_content_uri():
    assert parse_content_uri('service:jellyfin:album:a-1') == ('album', 'a-1')
    assert parse_content_uri('service:jellyfin:track:t_1') == ('track', 't_1')
    assert parse_content_uri('service:jellyfin:track:') == (None, None)
    assert parse_content_uri('service:jellyfin:track:a/b') == (None, None)
    assert parse_content_uri('spotify:track:1') == (None, None)


def test_priority_orders_explicit_before_cards_before_library(make_manager):
    manager, api = make_manager()
    manager._settings._download_workers = 1
    category = _album('album-1')
    api.add_album(category, [
        _track('track-items', 'album-1'),
        _track('track-cards', 'album-1'),
        _track('track-library', 'album-1'),
    ])
    store = manager._store
    for track_id in ('track-items', 'track-cards', 'track-library'):
        store.upsert_track(
            track_id, 'album-1', api.tracks[track_id], state='queued')
    library = store.create_request(
        'library', priority=10, state='queued', total_items=1)
    store.add_request_item(library, 'track-library', 'queued')
    cards = store.create_request(
        'cards', priority=50, state='queued', total_items=1)
    store.add_request_item(cards, 'track-cards', 'queued')
    items = store.create_request(
        'items', priority=100, state='queued', total_items=1)
    store.add_request_item(items, 'track-items', 'queued')

    run_pending(manager)

    order = [call['item_id'] for call in api.open_calls]
    assert order == ['track-items', 'track-cards', 'track-library']


def test_status_contains_request_progress_and_storage(make_manager):
    manager, api = make_manager()
    api.add_album(_album(), [_track('track-1')])
    manager.download_items([f'{ALBUM_URI_PREFIX}album-1'])
    run_pending(manager)

    status = manager.get_status()
    for key in ('can_download', 'identity_ok', 'auto_sync_cards',
                'used_bytes', 'free_bytes', 'min_free_bytes',
                'track_states', 'requests', 'storage_available',
                'storage_target'):
        assert key in status
    assert status['storage_target'] == 'internal'
    assert status['requests'][0]['kind'] == 'items'


def test_unchanged_usb_mount_keeps_the_offline_store(
        make_manager, tmp_path):
    uuid = '35333968-3a44-474b-af39-4e0cabf3bcd4'
    first_mount = tmp_path / 'usb-first'
    second_mount = tmp_path / 'usb-second'
    first_mount.mkdir()
    second_mount.mkdir()
    usb_storage = FakeUsbStorage(uuid, first_mount)
    settings = OfflineSettings(
        tmp_path / 'internal', target=f'usb:{uuid}', min_free_mb=0)
    manager, _api = make_manager(
        settings=settings, usb_storage=usb_storage)
    first_store = manager._store
    assert first_store.root == first_mount / '.phoniebox' / 'jellyfin-offline'

    manager._refresh_storage(force=True)
    assert manager._store is first_store

    usb_storage.mount_point = str(second_mount)
    manager._refresh_storage(force=True)
    assert manager._store is not first_store
    assert manager._store.root == (
        second_mount / '.phoniebox' / 'jellyfin-offline')


def test_confirm_unknown_and_cancel_unknown(make_manager):
    manager, _api = make_manager()
    assert manager.confirm_download(999)['error'] == 'not_found'
    assert manager.cancel_download(999)['error'] == 'not_found'


def test_store_identity_mismatch_rejects_new_requests(tmp_path):
    api = FakeApi()
    api.add_track(_track('track-1'))
    root = tmp_path / 'foreign-offline'
    store = OfflineStore(root, host=HOST, user_id='other-user',
                         username='other')
    settings = OfflineSettings(root, min_free_mb=0)
    manager2 = JellyfinOffline(
        api, store, settings=settings, publisher=FakePublisher(),
        cards_loader=lambda: {}, retry_delays=(0.0,), publish_interval=0.0,
        start_workers=False, card_sync_debounce=0.0)
    try:
        result = manager2.download_items([f'{TRACK_URI_PREFIX}track-1'])
        assert result['ok'] is False
        assert result['error'] == 'identity_mismatch'
        assert manager2.get_status()['identity_ok'] is False
    finally:
        manager2.stop()


def test_unused_imports_and_json_targets(make_manager):
    manager, api = make_manager()
    api.add_track(_track('track-1'))
    result = manager.download_items([f'{TRACK_URI_PREFIX}track-1'])
    request = manager._store.get_request(result['request_id'])
    assert json.loads(request['target']) == [
        f'{TRACK_URI_PREFIX}track-1']


def test_single_track_download_marks_the_album_partial(make_manager):
    manager, api = make_manager()
    api.add_album(_album(), [_track('track-1'), _track('track-2')])

    manager.download_items([f'{TRACK_URI_PREFIX}track-1'])
    run_pending(manager)

    assert manager._store.get_album('album-1') is not None
    assert manager.album_state('album-1') == 'partial'
