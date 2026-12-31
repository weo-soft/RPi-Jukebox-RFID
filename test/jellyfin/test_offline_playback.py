import time
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from components.jellyfin.jellyfin_backend import (
    ALBUM_URI_PREFIX,
    TRACK_URI_PREFIX,
    JellyfinBackend,
)
from components.jellyfin.offline import (
    JellyfinOffline,
    OfflineSettings,
)
from components.jellyfin.offline_store import OfflineStore


HOST = 'http://jellyfin.local:8096'
USER_ID = 'user-id'
USERNAME = 'test-user'


class FakeTimer:
    def __init__(self, name, interval, callback):
        self.callback = callback
        self.closed = False

    def start(self):
        pass

    def close(self):
        self.closed = True


class FakeStreamProxy:
    def url_for_item(self, item_id):
        return f'http://127.0.0.1:5557/stream/{item_id}'

    def item_id_from_url(self, url):
        prefix = 'http://127.0.0.1:5557/stream/'
        if not isinstance(url, str) or not url.startswith(prefix):
            return None
        return url[len(prefix):].split('?', 1)[0] or None


class FakePublisher:
    def send(self, topic, payload):
        pass


def _album(album_id='album-1', track_ids=()):
    return {
        'Id': album_id,
        'Name': 'Album One',
        'AlbumArtist': 'Artist One',
        'Type': 'MusicAlbum',
        'Etag': 'album-etag',
        'ImageTags': {'Primary': 'album-image'},
        'OfflineTrackIds': list(track_ids),
    }


def _track(track_id='track-1', album_id='album-1', track_number=1):
    return {
        'Id': track_id,
        'AlbumId': album_id,
        'Name': f'Track {track_id}',
        'Type': 'Audio',
        'Etag': f'etag-{track_id}',
        'Container': 'mp3',
        'RunTimeTicks': 12_000_000,
        'CanDownload': True,
        'Artists': ['Artist One'],
        'Album': 'Album One',
        'IndexNumber': track_number,
        'MediaSources': [{
            'Size': 5,
            'ETag': f'source-{track_id}',
            'Container': 'mp3',
            'RunTimeTicks': 12_000_000,
        }],
    }


class FakeApi:
    def __init__(self):
        self.host = HOST
        self.user_id = USER_ID
        self.username = USERNAME
        self.albums = {}
        self.tracks = {}
        self.sever_offline = False
        self.children_calls = 0
        self.item_calls = 0
        self.get_current_user = Mock(return_value={
            'Policy': {'EnableContentDownloading': True}})

    def add_album(self, album, tracks):
        self.albums[album['Id']] = album
        for track in tracks:
            self.tracks[track['Id']] = track

    def get_item(self, item_id):
        self.item_calls += 1
        if self.sever_offline:
            raise ConnectionError('server offline')
        item = self.albums.get(item_id) or self.tracks.get(item_id)
        return dict(item) if item else {}

    def get_album_children(self, album_id):
        self.children_calls += 1
        if self.sever_offline:
            raise ConnectionError('server offline')
        return [
            dict(track) for track in self.tracks.values()
            if track.get('AlbumId') == album_id]

    def get_albums(self):
        return list(self.albums.values())

    def get_coverart(self, item_id, max_size=300):
        raise AssertionError('cover must come from the cache')

    def get_items_by_ids(self, item_ids, fields=None):
        return [dict(self.tracks[i]) for i in item_ids if i in self.tracks]

    def open_download(self, item_id, range_start=None, etag=None):
        raise AssertionError('no download expected')


class FakeMPD:
    def __init__(self):
        self.added = []
        self.cleared = 0
        self.played = 0
        self.mpd_status = {}
        self.mpd_lock = nullcontext()
        self.mpd_client = SimpleNamespace(seek=Mock(), play=Mock())
        self.playerstatus = Mock(return_value={})
        self.clear_playlist = Mock(side_effect=self._clear)
        self.add_to_playlist = Mock(side_effect=self._add)
        self.play = Mock(side_effect=self._play)
        self.stop = Mock()
        self.pause = Mock()
        self.prev = Mock()
        self.next = Mock()
        self.seek = Mock()
        self.rewind = Mock()
        self.toggle = Mock()
        self.shuffle = Mock()
        self.repeat = Mock()
        self.get_volume = Mock(return_value=70)
        self.set_volume = Mock()
        self.get_player_type_and_version = Mock(return_value='MPD')
        self.update = Mock()

    def _clear(self):
        self.cleared += 1
        self.added = []

    def _add(self, url):
        self.added.append(url)

    def _play(self, *args):
        self.played += 1


def _complete_track(store, item, content=b'audio'):
    track_id = item['Id']
    store.upsert_track(
        track_id, item.get('AlbumId'), item, state='queued')
    path = store.final_path(track_id, 'audio/mpeg')
    path.write_bytes(content)
    store.mark_track_complete(
        track_id, path.name, 'audio/mpeg', len(content))


@pytest.fixture
def make_env(tmp_path):
    created = []
    timers = []

    def factory(*, album_track_ids=('track-1', 'track-2'),
                complete=('track-1', 'track-2'), offline_album=True):
        api = FakeApi()
        tracks = [
            _track(f'track-{index}', track_number=index)
            for index in range(1, len(album_track_ids) + 1)
        ]
        api.add_album(
            _album('album-1', album_track_ids), tracks)
        api.track_count = len(album_track_ids)
        settings = OfflineSettings(tmp_path / 'offline', min_free_mb=0)
        store = OfflineStore(
            settings.path, host=HOST, user_id=USER_ID,
            username=USERNAME)
        if offline_album:
            store.upsert_album(
                'album-1', _album('album-1', album_track_ids))
        for item in tracks:
            if item['Id'] in complete:
                _complete_track(store, item)
        manager = JellyfinOffline(
            api, store, settings=settings, publisher=FakePublisher(),
            cards_loader=lambda: {}, retry_delays=(0.0,),
            publish_interval=0.0, start_workers=False,
            card_sync_debounce=0.0)
        manager._can_download = True
        mpd = FakeMPD()
        with patch('jukebox.multitimer.GenericEndlessTimerClass', FakeTimer):
            backend = JellyfinBackend(
                api, mpd, stream_proxy=FakeStreamProxy(),
                offline=manager, playback_state_file=tmp_path / 'state.json')
            timers.append(backend)
            backend._status_timer = FakeTimer(
                'status', 0.25, backend._publish_status)
        created.append(manager)
        return backend, api, mpd, manager, store

    yield factory
    for backend in timers:
        backend._active = False
    for manager in created:
        manager.stop()


def test_fully_offline_album_plays_without_server_call(make_env):
    backend, api, mpd, _manager, _store = make_env()
    api.sever_offline = True

    result = backend.play_album(
        None, None, content_uri=f'{ALBUM_URI_PREFIX}album-1')

    assert api.children_calls == 0
    assert api.item_calls == 0
    assert result['played'] == 2
    assert mpd.added == [
        'http://127.0.0.1:5557/stream/track-1',
        'http://127.0.0.1:5557/stream/track-2',
    ]


def test_partially_offline_album_streams_the_missing_tracks(make_env):
    backend, api, mpd, _manager, _store = make_env(
        album_track_ids=('track-1', 'track-2'),
        complete=('track-1',), offline_album=True)

    result = backend.play_album(
        None, None, content_uri=f'{ALBUM_URI_PREFIX}album-1')

    assert api.children_calls == 1
    assert result['played'] == 2
    assert len(mpd.added) == 2


def test_partial_album_without_server_plays_only_offline(
        make_env, caplog):
    backend, api, mpd, _manager, _store = make_env(
        album_track_ids=('track-1', 'track-2'),
        complete=('track-1',), offline_album=True)
    api.sever_offline = True

    result = backend.play_album(
        None, None, content_uri=f'{ALBUM_URI_PREFIX}album-1')

    assert result['played'] == 1
    assert mpd.added == ['http://127.0.0.1:5557/stream/track-1']
    assert 'unreachable' in caplog.text


def test_album_offline_beat_missing_local_file_with_server(make_env):
    backend, api, mpd, manager, _store = make_env(
        album_track_ids=('track-1',), complete=('track-1',))
    local = manager._store.final_file('track-1')
    local.unlink()

    result = backend.play_album(
        None, None, content_uri=f'{ALBUM_URI_PREFIX}album-1')

    assert result['played'] == 1
    assert api.children_calls == 1
    assert mpd.added == ['http://127.0.0.1:5557/stream/track-1']


def test_play_single_prefers_offline_metadata_and_file(make_env):
    backend, api, mpd, _manager, _store = make_env()
    api.sever_offline = True

    result = backend.play_single(f'{TRACK_URI_PREFIX}track-1')

    assert result['played'] == 1
    assert api.item_calls == 0
    assert mpd.added == ['http://127.0.0.1:5557/stream/track-1']


def test_play_single_without_usable_track_returns_defined_error(make_env):
    backend, api, mpd, _manager, _store = make_env(
        album_track_ids=('track-1',), complete=())
    api.sever_offline = True

    result = backend.play_single(f'{TRACK_URI_PREFIX}track-1')

    assert result['error'] == 'track_unavailable'
    assert mpd.added == []
    assert mpd.played == 0


def test_list_library_items_adds_offline_album_and_fields(make_env):
    backend, _api, _mpd, _manager, _store = make_env(
        album_track_ids=('track-1',), complete=('track-1',))
    backend._catalog_cache = []
    backend._catalog_cache_ts = time.monotonic()

    items = backend.list_library_items(['album'])

    assert len(items) == 1
    album = items[0]
    assert album['content_uri'] == f'{ALBUM_URI_PREFIX}album-1'
    assert album['offline_state'] == 'complete'
    assert album['offline_bytes'] == 5
    assert album['can_download'] is True


def test_list_library_items_marks_partial_album(make_env):
    backend, _api, _mpd, _manager, _store = make_env(
        album_track_ids=('track-1', 'track-2'),
        complete=('track-1',))
    backend._catalog_cache = []
    backend._catalog_cache_ts = time.monotonic()

    album = backend.list_library_items(['album'])[0]

    assert album['offline_state'] == 'partial'
    assert album['offline_bytes'] == 5


def test_list_library_items_reads_offline_sizes_from_the_index(
        make_env, monkeypatch):
    backend, _api, _mpd, _manager, store = make_env(
        album_track_ids=('track-1',), complete=('track-1',))
    backend._catalog_cache = []
    backend._catalog_cache_ts = time.monotonic()

    def fail_lookup(*_args, **_kwargs):
        raise AssertionError('the file index must not be consulted')

    monkeypatch.setattr(store, '_find_final_file', fail_lookup)
    album = backend.list_library_items(['album'])[0]

    assert album['offline_state'] == 'complete'
    assert album['offline_bytes'] == 5


def test_list_songs_full_offline_uses_store(make_env):
    backend, api, _mpd, _manager, _store = make_env()
    api.sever_offline = True

    songs = backend.list_songs_by_artist_and_album(
        None, None, content_uri=f'{ALBUM_URI_PREFIX}album-1')

    assert api.children_calls == 0
    assert [song['title'] for song in songs] == ['Track track-1', 'Track track-2']
    assert all(song['offline_state'] == 'complete' for song in songs)


def test_list_songs_falls_back_to_offline_metadata(make_env):
    backend, api, _mpd, _manager, _store = make_env(
        album_track_ids=('track-1', 'track-2'),
        complete=('track-1',))
    api.sever_offline = True

    songs = backend.list_songs_by_artist_and_album(
        None, None, content_uri=f'{ALBUM_URI_PREFIX}album-1')

    assert [song['file'] for song in songs] == [
        f'{TRACK_URI_PREFIX}track-1']


def test_get_song_by_url_falls_back_to_offline_metadata(make_env):
    backend, api, _mpd, _manager, _store = make_env()
    api.sever_offline = True

    songs = backend.get_song_by_url(f'{TRACK_URI_PREFIX}track-1')

    assert len(songs) == 1
    assert songs[0]['title'] == 'Track track-1'
    assert songs[0]['provider'] == 'jellyfin'


def test_album_image_tag_falls_back_to_offline_album(make_env):
    backend, _api, _mpd, _manager, _store = make_env()

    assert backend._album_image_tag('album-1') == 'album-image'


def test_restored_playback_metadata_comes_from_offline_store(make_env):
    backend, api, mpd, _manager, _store = make_env()
    api.sever_offline = True
    stream_url = FakeStreamProxy().url_for_item('track-1')
    mpd.playerstatus = Mock(return_value={
        'state': 'play', 'file': stream_url, 'song': '0'})
    status = backend.playerstatus()

    deadline = time.monotonic() + 2.0
    while ('track-1' not in backend._track_by_item_id
           and time.monotonic() < deadline):
        time.sleep(0.01)
    status = backend.playerstatus()

    assert status['title'] == 'Track track-1'
    assert status['album'] == 'Album One'
    assert api.item_calls == 0
