import json
import os
import stat
import sqlite3

import pytest

from components.jellyfin.offline_store import (
    OfflineStore,
    SCHEMA_VERSION,
    album_fingerprint,
    file_extension,
    track_fingerprint,
)


HOST = 'http://jellyfin.local:8096'
USER_ID = 'user-id'
USERNAME = 'test-user'


def _track(track_id='track-1', album_id='album-1', *, etag='etag-1',
           size=100, container='mp3'):
    return {
        'Id': track_id,
        'AlbumId': album_id,
        'Name': f'Track {track_id}',
        'Type': 'Audio',
        'Etag': etag,
        'Container': container,
        'RunTimeTicks': 12_000_000,
        'MediaSources': [{
            'Size': size,
            'ETag': f'source-{etag}',
            'Container': container,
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


def _create_final_file(store, track_id, content, content_type='audio/mpeg'):
    name = store.final_path(track_id, content_type).name
    path = store.files_dir / name
    path.write_bytes(content)
    return name, path


def test_store_creates_layout_and_permissions(tmp_path):
    root = tmp_path / 'offline'
    store = OfflineStore(root)
    assert (root / 'files').is_dir()
    assert (root / 'partial').is_dir()
    assert (root / 'index.sqlite').is_file()
    assert stat.S_IMODE(os.stat(root).st_mode) == 0o700
    assert stat.S_IMODE(os.stat(store.index_path).st_mode) == 0o600
    with sqlite3.connect(store.index_path) as connection:
        version = connection.execute(
            "SELECT value FROM meta WHERE key = 'schema_version'"
        ).fetchone()[0]
    assert version == str(SCHEMA_VERSION)


def test_store_indexes_tracks_by_album(tmp_path):
    store = OfflineStore(tmp_path / 'offline')
    with sqlite3.connect(store.index_path) as connection:
        indexes = [
            row[1] for row in connection.execute(
                "PRAGMA index_list('tracks')")]
    assert 'tracks_album_id' in indexes


def test_fingerprints_change_with_relevant_metadata():
    item = _track()
    original = track_fingerprint(item)
    assert original == track_fingerprint(json.loads(json.dumps(item)))
    changed = dict(item, Etag='other')
    assert track_fingerprint(changed) != original
    changed_source = json.loads(json.dumps(item))
    changed_source['MediaSources'][0]['Size'] = 999
    assert track_fingerprint(changed_source) != original

    album = _album()
    assert album_fingerprint(album) == album_fingerprint(dict(album))
    assert album_fingerprint(dict(album, Etag='other')) != album_fingerprint(
        album)
    tags = dict(album)
    tags['ImageTags'] = {'Primary': 'other'}
    assert album_fingerprint(tags) != album_fingerprint(album)


def test_file_extension_maps_type_and_container():
    assert file_extension('audio/mpeg') == 'mp3'
    assert file_extension('audio/flac; charset=x') == 'flac'
    assert file_extension('', 'FLAC') == 'flac'
    assert file_extension('', 'unknown') == 'bin'


def test_identity_binding_matches_and_detects_mismatch(tmp_path):
    root = tmp_path / 'offline'
    store = OfflineStore(root, host=HOST, user_id=USER_ID)
    assert store.identity_ok is True
    stored = store.stored_identity()
    assert stored['host'] == HOST
    assert stored['user_id'] == USER_ID

    mismatched = OfflineStore(root, host=HOST, user_id='other-user')
    assert mismatched.identity_ok is False
    assert mismatched.stored_identity()['user_id'] == USER_ID

    reopened = OfflineStore(root, host=HOST, user_id=USER_ID)
    assert reopened.identity_ok is True

    username_only = OfflineStore(
        root, host=HOST, user_id='', username=USERNAME)
    assert username_only.identity_ok is False


def test_identity_accepts_username_when_user_id_is_unknown(tmp_path):
    root = tmp_path / 'offline'
    store = OfflineStore(root, host=HOST, username=USERNAME)
    assert store.bind_identity(HOST, '', USERNAME) is True
    lookup = OfflineStore(root, host=HOST, user_id=USER_ID, username=USERNAME)
    assert lookup.identity_ok is True


def test_track_and_album_crud_and_metadata(tmp_path):
    store = OfflineStore(tmp_path / 'offline', host=HOST, user_id=USER_ID)
    store.upsert_album('album-1', _album())
    store.upsert_track(
        'track-1', 'album-1', _track(), expected_bytes=100)
    album = store.get_album('album-1')
    track = store.get_track('track-1')
    assert album['metadata']['Name'] == 'Album'
    assert track['metadata']['Name'] == 'Track track-1'
    assert track['state'] == 'queued'
    assert track['expected_bytes'] == 100
    assert [row['track_id'] for row in store.list_tracks()] == ['track-1']
    assert store.get_track('missing') is None
    assert store.get_album('missing') is None

    store.set_track_state('track-1', 'downloading')
    assert store.get_track('track-1')['state'] == 'downloading'
    with pytest.raises(ValueError):
        store.set_track_state('track-1', 'unknown')
    with pytest.raises(ValueError):
        store.set_track_state('track-1', 'queued', bogus=1)


def test_reconciliation_resets_downloading_and_adopts_final_file(tmp_path):
    root = tmp_path / 'offline'
    store = OfflineStore(root, host=HOST, user_id=USER_ID)
    store.upsert_track('track-running', 'album-1', _track('track-running'))
    store.set_track_state('track-running', 'downloading')
    store.upsert_track('track-adopt', 'album-1', _track('track-adopt'))
    file_name, path = _create_final_file(
        store, 'track-adopt', b'x' * 100)
    store.set_track_state('track-adopt', 'downloading')

    reopened = OfflineStore(root, host=HOST, user_id=USER_ID)
    assert reopened.get_track('track-running')['state'] == 'queued'
    adopted = reopened.get_track('track-adopt')
    assert adopted['state'] == 'complete'
    assert adopted['file_name'] == file_name
    assert adopted['size_bytes'] == 100
    assert adopted['downloaded_at'] is not None
    assert reopened.local_file('track-adopt') == (
        path, 'application/octet-stream')


def test_reconciliation_requires_matching_size_and_fingerprint(tmp_path):
    root = tmp_path / 'offline'
    store = OfflineStore(root, host=HOST, user_id=USER_ID)
    store.upsert_track('track-1', 'album-1', _track(size=100))
    _create_final_file(store, 'track-1', b'x' * 50)

    reopened = OfflineStore(root, host=HOST, user_id=USER_ID)
    assert reopened.get_track('track-1')['state'] == 'queued'

    store = OfflineStore(root, host=HOST, user_id=USER_ID)
    _create_final_file(store, 'track-1', b'x' * 100)
    store.set_track_state('track-1', 'error', error='network')
    reopened = OfflineStore(root, host=HOST, user_id=USER_ID)
    assert reopened.get_track('track-1')['state'] == 'complete'

    # A fingerprint that no longer matches the stored metadata prevents
    # adopting the final file as complete.
    store.set_track_state(
        'track-1', 'error', error='network', fingerprint='mismatch')
    reopened = OfflineStore(root, host=HOST, user_id=USER_ID)
    assert reopened.get_track('track-1')['state'] == 'error'


def test_reconciliation_lists_the_files_directory_once(
        tmp_path, monkeypatch):
    root = tmp_path / 'offline'
    store = OfflineStore(root, host=HOST, user_id=USER_ID)
    for index in range(20):
        track_id = f'track-{index}'
        store.upsert_track(track_id, 'album-1', _track(track_id))
    _create_final_file(store, 'track-0', b'x' * 100)

    import components.jellyfin.offline_store as store_module
    calls = []
    original_scandir = os.scandir

    def counting_scandir(path):
        calls.append(str(path))
        return original_scandir(path)

    monkeypatch.setattr(store_module.os, 'scandir', counting_scandir)

    reopened = OfflineStore(root, host=HOST, user_id=USER_ID)

    assert reopened.get_track('track-0')['state'] == 'complete'
    assert len(calls) == 1


def test_final_file_index_is_updated_on_completion_and_removal(
        tmp_path, monkeypatch):
    store = OfflineStore(tmp_path / 'offline', host=HOST, user_id=USER_ID)
    store.upsert_track('track-1', 'album-1', _track('track-1'))
    store.upsert_track('track-2', 'album-1', _track('track-2'))
    name, path = _create_final_file(store, 'track-1', b'x' * 100)
    store.mark_track_complete('track-1', name, 'audio/mpeg', 100)
    assert store._find_final_file('track-1') == path

    import components.jellyfin.offline_store as store_module
    calls = []
    original_scandir = os.scandir

    def counting_scandir(directory):
        calls.append(str(directory))
        return original_scandir(directory)

    monkeypatch.setattr(store_module.os, 'scandir', counting_scandir)

    name, path = _create_final_file(store, 'track-2', b'y' * 100)
    store.mark_track_complete('track-2', name, 'audio/mpeg', 100)
    assert store._find_final_file('track-2') == path
    assert calls == []

    store.remove_track('track-1')
    assert store._find_final_file('track-1') is None
    assert calls == []


def test_complete_track_without_file_becomes_error_and_local_file(tmp_path):
    root = tmp_path / 'offline'
    store = OfflineStore(root, host=HOST, user_id=USER_ID)
    store.upsert_track('track-1', 'album-1', _track())
    name, path = _create_final_file(store, 'track-1', b'x' * 100)
    store.mark_track_complete('track-1', name, 'audio/mpeg', 100)
    assert store.local_file('track-1') == (path, 'audio/mpeg')
    assert store.used_bytes() == 100
    assert store.count_states()['complete'] == 1

    path.unlink()
    assert store.local_file('track-1') is None
    assert store.get_track('track-1')['state'] == 'error'

    reopened = OfflineStore(root, host=HOST, user_id=USER_ID)
    assert reopened.get_track('track-1')['state'] == 'error'


def test_identity_mismatch_blocks_local_file(tmp_path):
    root = tmp_path / 'offline'
    store = OfflineStore(root, host=HOST, user_id=USER_ID)
    store.upsert_track('track-1', 'album-1', _track())
    name, _path = _create_final_file(store, 'track-1', b'x' * 100)
    store.mark_track_complete('track-1', name, 'audio/mpeg', 100)

    mismatched = OfflineStore(root, host=HOST, user_id='other-user')
    assert mismatched.local_file('track-1') is None
    assert mismatched.get_track('track-1')['state'] == 'complete'


def test_remove_album_deletes_tracks_and_files(tmp_path):
    store = OfflineStore(tmp_path / 'offline', host=HOST, user_id=USER_ID)
    store.upsert_album('album-1', _album())
    store.upsert_track('track-1', 'album-1', _track('track-1'))
    store.upsert_track('track-2', 'album-1', _track('track-2'))
    store.partial_path('track-1').write_bytes(b'partial')
    name, path = _create_final_file(store, 'track-1', b'x' * 100)
    store.mark_track_complete('track-1', name, 'audio/mpeg', 100)

    removed = store.remove_album('album-1')
    assert sorted(removed) == ['track-1', 'track-2']
    assert store.list_tracks() == []
    assert store.get_album('album-1') is None
    assert not path.exists()
    assert not store.partial_path('track-1').exists()
    assert store.remove_album('album-1') == []


def test_clear_removes_files_and_rows(tmp_path):
    store = OfflineStore(tmp_path / 'offline', host=HOST, user_id=USER_ID)
    store.upsert_album('album-1', _album())
    store.upsert_track('track-1', 'album-1', _track())
    name, path = _create_final_file(store, 'track-1', b'x' * 100)
    store.mark_track_complete('track-1', name, 'audio/mpeg', 100)
    store.create_request('items', target=['service:jellyfin:track:track-1'])
    store.partial_path('track-1').write_bytes(b'partial')

    store.clear()
    assert store.list_tracks() == []
    assert store.list_albums() == []
    assert store.list_requests() == []
    assert not path.exists()
    assert not store.partial_path('track-1').exists()
    assert store.stored_identity()['host'] == HOST


def test_track_file_names_do_not_use_server_names(tmp_path):
    store = OfflineStore(tmp_path / 'offline', host=HOST, user_id=USER_ID)
    store.upsert_track('../../etc/passwd', 'album-1', _track('../../etc/passwd'))
    row = store.get_track('../../etc/passwd')
    store.mark_track_complete(
        '../../etc/passwd', 'abc.mp3', 'audio/mpeg', 3)
    assert row is not None
    final = store.files_dir / 'abc.mp3'
    final.write_bytes(b'abc')
    assert store.local_file('../../etc/passwd') == (final, 'audio/mpeg')
    assert '..' not in str(store.final_path('../../etc/passwd'))


def test_corrupt_index_is_recreated(tmp_path):
    root = tmp_path / 'offline'
    root.mkdir()
    (root / 'index.sqlite').write_bytes(b'not a sqlite database')
    store = OfflineStore(root, host=HOST, user_id=USER_ID)
    store.upsert_track('track-1', 'album-1', _track())
    assert store.get_track('track-1') is not None
    assert store.identity_ok is True


def test_locked_index_is_not_recreated(tmp_path, monkeypatch, caplog):
    root = tmp_path / 'offline'
    store = OfflineStore(root, host=HOST, user_id=USER_ID)
    store.upsert_track('track-1', 'album-1', _track())

    def locked_ensure_schema(_connection):
        raise sqlite3.OperationalError('database is locked')

    with monkeypatch.context() as patch:
        patch.setattr(
            OfflineStore, '_ensure_schema',
            staticmethod(locked_ensure_schema))
        with pytest.raises(sqlite3.OperationalError):
            OfflineStore(root, host=HOST, user_id=USER_ID)
        assert 'recreating it' not in caplog.text
    reopened = OfflineStore(root, host=HOST, user_id=USER_ID)
    assert reopened.get_track('track-1') is not None


def test_requests_and_items(tmp_path):
    store = OfflineStore(tmp_path / 'offline', host=HOST, user_id=USER_ID)
    request_id = store.create_request(
        'items', target=['service:jellyfin:album:album-1'], priority=100,
        state='queued')
    request = store.get_request(request_id)
    assert request['kind'] == 'items'
    assert request['state'] == 'queued'
    assert json.loads(request['target']) == [
        'service:jellyfin:album:album-1']
    store.update_request(request_id, state='running', started_at=1.0)
    store.add_request_item(request_id, 'track-1')
    assert store.next_queued_request_item(request_id) == 'track-1'
    store.update_request_item(request_id, 'track-1', 'complete')
    assert store.next_queued_request_item(request_id) is None
    items = store.get_request_items(request_id)
    assert items == [{
        'request_id': request_id,
        'track_id': 'track-1',
        'state': 'complete',
        'error': None,
    }]
    assert store.request_track_ids(request_id) == {'track-1'}

    other = store.create_request(
        'cards', priority=50, state='running')
    store.add_request_item(other, 'track-2', state='downloading')
    assert store.active_track_ids(exclude_request=request_id) == {'track-2'}
    assert {'track-2'} <= store.active_track_ids()

    store.delete_request(request_id)
    assert store.get_request(request_id) is None
    assert store.get_request_items(request_id) == []


def test_request_items_can_be_completed_in_bulk(tmp_path):
    store = OfflineStore(tmp_path / 'offline', host=HOST, user_id=USER_ID)
    store.upsert_track('track-1', 'album-1', _track('track-1'))
    store.upsert_track('track-2', 'album-1', _track('track-2'))
    name, _path = _create_final_file(store, 'track-1', b'x' * 100)
    store.mark_track_complete('track-1', name, 'audio/mpeg', 100)
    request_id = store.create_request(
        'cards', state='queued', total_items=2)
    store.add_request_item(request_id, 'track-1', 'queued')
    store.add_request_item(request_id, 'track-2', 'queued')

    candidates = store.queued_complete_track_files(request_id)
    assert candidates == [{'track_id': 'track-1', 'file_name': name}]
    assert store.complete_request_items(request_id, ['track-1']) == 1
    assert store.complete_request_items(request_id, ['track-1']) == 0
    assert store.request_item_counts(request_id) == {
        'complete': 1, 'queued': 1}
    assert store.next_queued_request_item(request_id) == 'track-2'


def test_reconciliation_resumes_running_requests(tmp_path):
    root = tmp_path / 'offline'
    store = OfflineStore(root, host=HOST, user_id=USER_ID)
    request_id = store.create_request('items', state='running')
    store.add_request_item(request_id, 'track-1', state='downloading')

    reopened = OfflineStore(root, host=HOST, user_id=USER_ID)
    assert reopened.get_request(request_id)['state'] == 'queued'
    assert reopened.get_request_items(request_id)[0]['state'] == 'queued'


def test_used_bytes_counts_playable_files_only(tmp_path):
    store = OfflineStore(tmp_path / 'offline', host=HOST, user_id=USER_ID)
    store.upsert_track('track-1', 'album-1', _track('track-1'))
    store.upsert_track('track-2', 'album-1', _track('track-2'))
    name, _path = _create_final_file(store, 'track-1', b'x' * 100)
    store.mark_track_complete('track-1', name, 'audio/mpeg', 100)
    store.set_track_state('track-2', 'stale')
    _create_final_file(store, 'track-2', b'x' * 30)
    store.set_track_state('track-2', 'stale')
    assert store.used_bytes() == 130


def test_used_bytes_uses_the_index_without_file_lookup(tmp_path, monkeypatch):
    store = OfflineStore(tmp_path / 'offline', host=HOST, user_id=USER_ID)
    store.upsert_track('track-1', 'album-1', _track('track-1'))
    store.mark_track_complete(
        'track-1', 'track-1.mp3', 'audio/mpeg', 123)

    def fail_lookup(*_args, **_kwargs):
        raise AssertionError('the file index must not be consulted')

    monkeypatch.setattr(store, '_find_final_file', fail_lookup)
    assert store.used_bytes() == 123


def test_status_aggregates_use_the_state_size_index(tmp_path):
    store = OfflineStore(tmp_path / 'offline', host=HOST, user_id=USER_ID)
    store.upsert_track('track-1', 'album-1', _track('track-1'))
    store.mark_track_complete(
        'track-1', 'track-1.mp3', 'audio/mpeg', 123)

    with sqlite3.connect(store.index_path) as connection:
        count_plan = connection.execute(
            'EXPLAIN QUERY PLAN SELECT state, COUNT(*) FROM tracks '
            'GROUP BY state').fetchall()
        bytes_plan = connection.execute(
            'EXPLAIN QUERY PLAN '
            'SELECT COALESCE(SUM(size_bytes), 0) FROM tracks '
            "WHERE state IN ('complete', 'stale')").fetchall()

    assert any('tracks_state_size' in ' '.join(map(str, row))
               for row in count_plan)
    assert any('tracks_state_size' in ' '.join(map(str, row))
               for row in bytes_plan)


def test_album_fields_revision_changes_with_albums_and_tracks(tmp_path):
    store = OfflineStore(tmp_path / 'offline', host=HOST, user_id=USER_ID)
    start = store.album_fields_revision()

    store.upsert_album('album-1', _album())
    assert store.album_fields_revision() > start

    after_album = store.album_fields_revision()
    store.upsert_track('track-1', 'album-1', _track('track-1'))
    assert store.album_fields_revision() > after_album

    after_track = store.album_fields_revision()
    store.set_track_state('track-1', 'stale')
    assert store.album_fields_revision() > after_track
