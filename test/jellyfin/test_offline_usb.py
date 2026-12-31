import shutil
import time
from collections import namedtuple

import pytest

from components.jellyfin.offline import (
    ALBUM_URI_PREFIX,
    OFFLINE_TOPIC,
    TRACK_URI_PREFIX,
    JellyfinOffline,
    OfflineSettings,
    parse_content_uri,
)
from components.jellyfin.offline_store import OfflineStore


HOST = 'http://jellyfin.local:8096'
USER_ID = 'user-id'
USERNAME = 'test-user'
UUID = 'ABCD-1234'
DiskUsage = namedtuple('DiskUsage', 'total used free')


class FakePublisher:
    def __init__(self):
        self.messages = []

    def send(self, topic, payload):
        self.messages.append((topic, payload))


class FakeUsb:
    def __init__(self, mounts=None):
        self.mounts = list(mounts or [])

    def get_status(self):
        return {'mounts': [dict(mount) for mount in self.mounts]}


class FakeCoverCache:
    def __init__(self):
        self.pinned = []
        self.unpinned = []

    def pin(self, provider, source_key, version, fetcher):
        self.pinned.append((provider, source_key, version))

    def unpin(self, provider, source_key):
        self.unpinned.append((provider, source_key))


class FakeApi:
    def __init__(self):
        self.host = HOST
        self.user_id = USER_ID
        self.username = USERNAME

    def get_current_user(self):
        return {'Policy': {'EnableContentDownloading': True}}

    def get_coverart(self, item_id, max_size=300):
        raise AssertionError('no cover fetch expected')


def mount(tmp_path, *, read_only=False, state='mounted'):
    mount_point = tmp_path / 'media' / UUID
    mount_point.mkdir(parents=True, exist_ok=True)
    return {
        'uuid': UUID,
        'mount_point': str(mount_point),
        'label': 'MUSIC',
        'device': '/dev/sdb1',
        'fs_type': 'ext4',
        'read_only': read_only,
        'size_bytes': 10_000_000,
        'free_bytes': 9_000_000,
        'state': state,
    }


def _track(track_id='track-1', album_id='album-1'):
    return {
        'Id': track_id,
        'AlbumId': album_id,
        'Name': f'Track {track_id}',
        'Type': 'Audio',
        'Etag': f'etag-{track_id}',
        'Container': 'mp3',
        'RunTimeTicks': 12_000_000,
        'CanDownload': True,
        'Artists': ['Artist'],
        'Album': 'Album',
    }


def _album(album_id='album-1', track_ids=('track-1',)):
    return {
        'Id': album_id,
        'Name': 'Album',
        'AlbumArtist': 'Artist',
        'Type': 'MusicAlbum',
        'Etag': 'album-etag',
        'ImageTags': {'Primary': 'image-tag'},
        'OfflineTrackIds': list(track_ids),
    }


def seed_store(store, *, track_id='track-1', content=b'offline-audio'):
    item = _track(track_id)
    store.upsert_album('album-1', _album(track_ids=(track_id,)))
    store.upsert_track(
        track_id, 'album-1', item, state='queued')
    path = store.final_path(track_id, 'audio/mpeg')
    path.write_bytes(content)
    store.mark_track_complete(
        track_id, path.name, 'audio/mpeg', len(content))
    return path


def run_pending(manager, timeout=5.0, tick=0.002):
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
    persisted = {}

    def factory(*, mounts=None, disk_usage=None, seed=False,
                **kwargs):
        usb = FakeUsb(mounts)
        settings = kwargs.pop('settings', None) or OfflineSettings(
            tmp_path / 'internal',
            min_free_mb=0,
            persist=lambda key, value: persisted.__setitem__(key, value))
        cover_cache = kwargs.pop('cover_cache', None) or FakeCoverCache()
        manager = JellyfinOffline(
            FakeApi(), None, settings=settings,
            cover_cache=cover_cache, usb_storage=usb,
            publisher=kwargs.pop('publisher', FakePublisher()),
            cards_loader=lambda: {}, retry_delays=(0.0,),
            publish_interval=0.0, start_workers=False,
            card_sync_debounce=0.0,
            disk_usage=disk_usage or (
                lambda path: DiskUsage(100_000_000, 0, 100_000_000)))
        managers.append(manager)
        if seed:
            seed_store(manager._store)
        return manager, usb, cover_cache, persisted

    yield factory
    for manager in managers:
        manager.stop()


def test_storage_targets_list_only_writable_mounts(make_manager, tmp_path):
    writable = mount(tmp_path)
    read_only = mount(tmp_path)
    read_only['uuid'] = 'EFGH-5678'
    read_only['read_only'] = True
    read_only['mount_point'] = str(tmp_path / 'media' / 'EFGH-5678')
    (tmp_path / 'media' / 'EFGH-5678').mkdir()
    manager, _usb, _cover, _persisted = make_manager(
        mounts=[writable, read_only])

    targets = manager.get_storage_targets()

    assert targets['target'] == 'internal'
    assert [entry['target'] for entry in targets['targets']] == [
        'internal', f'usb:{UUID}']


def test_change_empty_target_switches_and_writes_mpdignore(
        make_manager, tmp_path):
    manager, _usb, _cover, persisted = make_manager(
        mounts=[mount(tmp_path)])

    result = manager.change_storage_target(f'usb:{UUID}', 'leave')

    assert result['ok'] is True
    assert persisted['target'] == f'usb:{UUID}'
    usb_root = tmp_path / 'media' / UUID
    assert (usb_root / '.phoniebox' / '.mpdignore').read_text() == '*\n'
    assert manager._store.root == usb_root / '.phoniebox' / 'jellyfin-offline'
    assert manager.get_status()['storage_target'] == f'usb:{UUID}'
    assert manager.get_status()['storage_available'] is True


def test_leave_keeps_old_files_and_switches(make_manager, tmp_path):
    manager, _usb, _cover, persisted = make_manager(
        mounts=[mount(tmp_path)], seed=True)
    old_path = manager._store.final_file('track-1')

    result = manager.change_storage_target(f'usb:{UUID}', 'leave')

    assert result['ok'] is True
    assert persisted['target'] == f'usb:{UUID}'
    assert old_path.is_file()
    assert manager._store.list_tracks() == []
    assert manager.get_status()['used_bytes'] == 0


def test_delete_removes_old_data_and_pins(make_manager, tmp_path):
    manager, _usb, cover, persisted = make_manager(
        mounts=[mount(tmp_path)], seed=True)
    old_path = manager._store.final_file('track-1')

    result = manager.change_storage_target(f'usb:{UUID}', 'delete')

    assert result['ok'] is True
    assert persisted['target'] == f'usb:{UUID}'
    assert not old_path.exists()
    assert cover.unpinned == [('jellyfin', 'jellyfin:album:album-1')]


def test_migrate_copies_files_and_index_and_clears_old(
        make_manager, tmp_path):
    manager, _usb, _cover, persisted = make_manager(
        mounts=[mount(tmp_path)], seed=True)
    old_path = manager._store.final_file('track-1')

    result = manager.change_storage_target(f'usb:{UUID}', 'migrate')
    assert result['ok'] is True
    request_id = result['request_id']
    run_pending(manager)

    assert persisted['target'] == f'usb:{UUID}'
    usb_root = tmp_path / 'media' / UUID / '.phoniebox' / 'jellyfin-offline'
    assert manager._store.root == usb_root
    track = manager._store.get_track('track-1')
    assert track['state'] == 'complete'
    assert manager._store.local_file('track-1')[0].read_bytes() == (
        b'offline-audio')
    assert not old_path.exists()
    request = manager._store.get_request(request_id)
    assert request['state'] == 'complete'
    assert request['total_items'] == 1


def test_migrate_rejects_insufficient_space(make_manager, tmp_path):
    manager, _usb, _cover, persisted = make_manager(
        mounts=[mount(tmp_path)], seed=True,
        disk_usage=lambda path: DiskUsage(
            1_000_000, 999_000, 1000))
    manager._settings.min_free_mb = 1

    result = manager.change_storage_target(f'usb:{UUID}', 'migrate')

    assert result['ok'] is False
    assert result['error'] == 'not_enough_space'
    assert 'target' not in persisted
    assert manager._settings.target == 'internal'


def test_migrate_rejects_non_empty_destination(make_manager, tmp_path):
    manager, _usb, _cover, _persisted = make_manager(
        mounts=[mount(tmp_path)], seed=True)
    destination = (tmp_path / 'media' / UUID / '.phoniebox'
                   / 'jellyfin-offline')
    destination.mkdir(parents=True)
    dest_store = OfflineStore(destination, host=HOST, user_id=USER_ID)
    seed_store(dest_store, track_id='other-track', content=b'other')

    result = manager.change_storage_target(f'usb:{UUID}', 'migrate')

    assert result['ok'] is False
    assert result['error'] == 'target_not_empty'
    assert manager._settings.target == 'internal'


def test_active_requests_block_target_change(make_manager, tmp_path):
    manager, _usb, _cover, _persisted = make_manager(
        mounts=[mount(tmp_path)], seed=True)
    manager._store.create_request('items', state='queued')

    result = manager.change_storage_target(f'usb:{UUID}', 'leave')

    assert result['ok'] is False
    assert result['error'] == 'busy'


def test_invalid_target_and_action_are_rejected(make_manager, tmp_path):
    manager, _usb, _cover, _persisted = make_manager(
        mounts=[mount(tmp_path)])

    assert manager.change_storage_target('usb:../bad', 'leave')['error'] == (
        'invalid_target')
    assert manager.change_storage_target(f'usb:{UUID}', 'rename')['error'] == (
        'invalid_action')


def test_missing_mount_makes_storage_unavailable_and_preserves_data(
        make_manager, tmp_path):
    manager, usb, _cover, persisted = make_manager(
        mounts=[mount(tmp_path)], seed=True)
    manager.change_storage_target(f'usb:{UUID}', 'migrate')
    run_pending(manager)
    usb_path = manager._store.final_file('track-1')

    usb.mounts = []
    manager._refresh_storage(force=True)

    status = manager.get_status()
    assert status['storage_available'] is False
    assert status['storage_error'] == 'unavailable'
    assert manager.local_file('track-1') is None
    result = manager.download_items([f'{TRACK_URI_PREFIX}track-1'])
    assert result['ok'] is False
    assert result['error'] == 'storage_unavailable'
    assert usb_path.is_file()

    usb.mounts = [mount(tmp_path)]
    manager._refresh_storage(force=True)
    assert manager.get_status()['storage_available'] is True
    assert manager.local_file('track-1')[0].read_bytes() == b'offline-audio'


def test_dispatcher_handles_a_disappearing_usb_store(make_manager, tmp_path):
    manager, _usb, _cover, _persisted = make_manager(
        mounts=[mount(tmp_path)], seed=True)
    manager.change_storage_target(f'usb:{UUID}', 'migrate')
    run_pending(manager)

    shutil.rmtree(tmp_path / 'media' / UUID)
    manager._tick()

    status = manager.get_status()
    assert status['storage_available'] is False
    assert manager.local_file('track-1') is None


def test_migration_cancel_removes_partial_destination(make_manager, tmp_path):
    manager, _usb, _cover, persisted = make_manager(
        mounts=[mount(tmp_path)], seed=True)
    result = manager.change_storage_target(f'usb:{UUID}', 'migrate')
    request_id = result['request_id']
    original = manager._copy_store

    def copy_and_cancel(*args, **kwargs):
        value = original(*args, **kwargs)
        manager._cursor_event(request_id).set()
        return value

    manager._copy_store = copy_and_cancel
    run_pending(manager)

    destination = tmp_path / 'media' / UUID / '.phoniebox'
    assert not (destination / 'jellyfin-offline' / 'files').exists() or not any(
        (destination / 'jellyfin-offline' / 'files').iterdir())
    assert persisted.get('target') is None
    assert manager._settings.target == 'internal'
    assert manager._store.get_track('track-1')['state'] == 'complete'
    store = OfflineStore(
        tmp_path / 'internal', host=HOST, user_id=USER_ID)
    assert store.get_request(request_id)['state'] == 'cancelled'


def test_not_writable_target_is_unavailable(make_manager, tmp_path):
    manager, _usb, _cover, _persisted = make_manager(
        mounts=[mount(tmp_path)], seed=True)
    manager._target_mount_point = lambda target: (None, 'not_writable')

    result = manager.change_storage_target(f'usb:{UUID}', 'leave')

    assert result['ok'] is False
    assert result['error'] == 'not_writable'
    assert manager.get_storage_targets()['targets'] == [
        {'target': 'internal', 'available': True}]


def test_leave_and_delete_without_data_switch_directly(make_manager, tmp_path):
    manager, _usb, _cover, persisted = make_manager(
        mounts=[mount(tmp_path)])

    assert manager.change_storage_target(f'usb:{UUID}', 'delete')['ok'] is True
    assert persisted['target'] == f'usb:{UUID}'
    assert manager.change_storage_target('internal', 'leave')['ok'] is True
    assert persisted['target'] == 'internal'


def test_parse_usb_content_uris_are_valid(make_manager):
    assert parse_content_uri(f'{ALBUM_URI_PREFIX}album-1') == (
        'album', 'album-1')
    assert parse_content_uri(f'{TRACK_URI_PREFIX}track-1') == (
        'track', 'track-1')


def test_target_change_publishes_status(make_manager, tmp_path):
    manager, _usb, _cover, _persisted = make_manager(
        mounts=[mount(tmp_path)])
    manager._publisher.messages.clear()

    manager.change_storage_target(f'usb:{UUID}', 'leave')

    assert any(topic == OFFLINE_TOPIC
               for topic, _payload in manager._publisher.messages)
    assert manager._publisher.messages[-1][1]['storage_target'] == (
        f'usb:{UUID}')


def test_target_persists_across_restart(make_manager, tmp_path):
    manager, usb, _cover, _persisted = make_manager(
        mounts=[mount(tmp_path)], seed=True)
    manager.change_storage_target(f'usb:{UUID}', 'migrate')
    run_pending(manager)
    manager.stop()
    settings = manager._settings

    restarted = JellyfinOffline(
        FakeApi(), None, settings=settings, usb_storage=usb,
        publisher=FakePublisher(), cards_loader=lambda: {},
        retry_delays=(0.0,), publish_interval=0.0, start_workers=False,
        card_sync_debounce=0.0)
    try:
        status = restarted.get_status()
        assert status['storage_target'] == f'usb:{UUID}'
        assert status['storage_available'] is True
        assert restarted._store.root == (
            tmp_path / 'media' / UUID / '.phoniebox' / 'jellyfin-offline')
        assert restarted.local_file('track-1')[0].read_bytes() == (
            b'offline-audio')
    finally:
        restarted.stop()
