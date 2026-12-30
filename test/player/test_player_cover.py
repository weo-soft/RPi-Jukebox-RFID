import hashlib
import sqlite3
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from mutagen.id3 import APIC, ID3

import components.player as player_module
from components.player.backends.mpd import PlayerMPD
from components.player.coordinator import PlayerCoordinator
import jukebox.cfghandler as cfghandler
from jukebox.covercache import (
    CoverCache,
    CoverImage,
    get_cover_cache,
    set_cover_cache,
)


JPEG_A = b'\xff\xd8\xff' + b'cover-a'
JPEG_B = b'\xff\xd8\xff' + b'cover-b'
PNG_A = b'\x89PNG\r\n\x1a\n' + b'cover-png'


@pytest.fixture
def cover_cache(tmp_path):
    cache = CoverCache(
        tmp_path / 'covers', max_size_mb=4, negative_ttl_seconds=0.05)
    yield cache
    cache.close()


@pytest.fixture
def local_backend(tmp_path, monkeypatch, cover_cache):
    library = tmp_path / 'music'
    library.mkdir()
    monkeypatch.setattr(
        player_module, 'get_music_library_path', lambda: str(library))
    backend = PlayerMPD.__new__(PlayerMPD)
    backend._cover_cache = cover_cache
    return SimpleNamespace(
        backend=backend, library=library, cache=cover_cache)


def write_audio(backend, relative_path, data=b'audio'):
    path = backend.library / relative_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def write_embedded_cover(path, data, mime='image/jpeg'):
    path.write_bytes(b'')
    tags = ID3()
    tags.add(APIC(encoding=3, mime=mime, type=3, desc='cover', data=data))
    tags.save(path)
    return path


def write_folder_cover(path, data, name='cover.jpg'):
    cover = path.parent / name
    cover.write_bytes(data)
    return cover


def wait_for_result(call, timeout=3.0):
    deadline = time.monotonic() + timeout
    result = call()
    while result['state'] == 'pending' and time.monotonic() < deadline:
        time.sleep(0.01)
        result = call()
    assert result['state'] != 'pending'
    return result


def cached_url(data, extension='jpg'):
    return f'/cover-cache/{hashlib.sha256(data).hexdigest()}.{extension}'


def test_same_filename_in_different_folders_gets_separate_entries(local_backend):
    backend = local_backend.backend
    for folder, image in (('first', JPEG_A), ('second', JPEG_B)):
        audio = write_audio(local_backend, f'{folder}/track.mp3')
        write_folder_cover(audio, image)

    first = wait_for_result(
        lambda: backend.get_track_cover('first/track.mp3'))
    second = wait_for_result(
        lambda: backend.get_track_cover('second/track.mp3'))

    assert first == {
        'state': 'ready', 'url': cached_url(JPEG_A), 'retry_after': None}
    assert second == {
        'state': 'ready', 'url': cached_url(JPEG_B), 'retry_after': None}
    connection = sqlite3.connect(local_backend.cache.index_path)
    try:
        keys = [row[0] for row in connection.execute(
            'SELECT source_key FROM covers ORDER BY source_key')]
    finally:
        connection.close()
    assert keys == [
        'mpd:track:first/track.mp3',
        'mpd:track:second/track.mp3',
    ]


def test_embedded_cover_wins_over_folder_cover(local_backend):
    audio = write_audio(local_backend, 'album/track.mp3')
    write_embedded_cover(audio, JPEG_A)
    write_folder_cover(audio, JPEG_B)

    result = wait_for_result(
        lambda: local_backend.backend.get_track_cover('album/track.mp3'))

    assert result == {
        'state': 'ready', 'url': cached_url(JPEG_A), 'retry_after': None}


def test_folder_cover_is_used_without_embedded_artwork(local_backend):
    audio = write_audio(local_backend, 'album/track.mp3')
    write_folder_cover(audio, PNG_A, name='cover.png')

    result = wait_for_result(
        lambda: local_backend.backend.get_track_cover('album/track.mp3'))

    assert result == {
        'state': 'ready', 'url': cached_url(PNG_A, 'png'),
        'retry_after': None}


def test_track_without_any_cover_is_missing_and_legacy_api_returns_empty(
        local_backend):
    write_audio(local_backend, 'album/track.mp3')
    backend = local_backend.backend
    backend.list_songs_by_artist_and_album = Mock(return_value=[])

    result = wait_for_result(
        lambda: backend.get_track_cover('album/track.mp3'))

    assert result == {'state': 'missing', 'url': None, 'retry_after': None}
    assert backend.get_single_coverart('album/track.mp3') == ''
    assert backend.get_album_coverart('Artist', 'Album') == ''


def test_legacy_api_returns_the_cached_filename(local_backend):
    audio = write_audio(local_backend, 'album/track.mp3')
    write_folder_cover(audio, JPEG_A)
    backend = local_backend.backend

    result = wait_for_result(
        lambda: backend.get_track_cover('album/track.mp3'))

    assert result['url'] == cached_url(JPEG_A)
    assert backend.get_single_coverart('album/track.mp3') == (
        f'{hashlib.sha256(JPEG_A).hexdigest()}.jpg')


def test_changing_a_folder_cover_invalidates_the_cache_entry(local_backend):
    audio = write_audio(local_backend, 'album/track.mp3')
    cover = write_folder_cover(audio, JPEG_A)
    first = wait_for_result(
        lambda: local_backend.backend.get_track_cover('album/track.mp3'))

    cover.write_bytes(JPEG_B + b'changed-size')
    second = wait_for_result(
        lambda: local_backend.backend.get_track_cover('album/track.mp3'))

    assert second['url'] == cached_url(JPEG_B + b'changed-size')
    assert second['url'] != first['url']
    assert local_backend.cache.stats()['blobs'] == 1


def test_album_cover_uses_the_first_album_file(local_backend):
    first_file = write_audio(local_backend, 'album/01.mp3')
    second_file = write_audio(local_backend, 'album/02.mp3')
    write_embedded_cover(first_file, JPEG_A)
    write_embedded_cover(second_file, JPEG_B)
    backend = local_backend.backend
    backend.list_songs_by_artist_and_album = Mock(return_value=[
        {'file': 'album/02.mp3'},
        {'file': 'album/01.mp3'},
    ])

    result = wait_for_result(
        lambda: backend.get_album_cover('Artist', 'Album'))

    assert result['url'] == cached_url(JPEG_B)
    backend.list_songs_by_artist_and_album.assert_called_with(
        'Artist', 'Album')


def test_identical_local_covers_share_one_blob(local_backend):
    for folder in ('first', 'second'):
        audio = write_audio(local_backend, f'{folder}/track.mp3')
        write_folder_cover(audio, JPEG_A)

    first = wait_for_result(
        lambda: local_backend.backend.get_track_cover('first/track.mp3'))
    second = wait_for_result(
        lambda: local_backend.backend.get_track_cover('second/track.mp3'))

    assert first['url'] == second['url']
    assert local_backend.cache.stats()['blobs'] == 1


def test_local_flush_does_not_remove_jellyfin_covers(local_backend):
    audio = write_audio(local_backend, 'album/track.mp3')
    write_folder_cover(audio, JPEG_A)
    backend = local_backend.backend
    wait_for_result(lambda: backend.get_track_cover('album/track.mp3'))
    local_backend.cache.resolve(
        'jellyfin', 'jellyfin:album:album-1', 'tag-1',
        lambda: CoverImage(JPEG_B, 'image/jpeg'))
    deadline = time.monotonic() + 3.0
    while (local_backend.cache.peek(
            'jellyfin', 'jellyfin:album:album-1', 'tag-1').state == 'pending'
            and time.monotonic() < deadline):
        time.sleep(0.01)
    coordinator = PlayerCoordinator(cover_cache=local_backend.cache)

    coordinator.flush_coverart_cache('mpd')

    assert local_backend.cache.peek(
        'mpd', 'mpd:track:album/track.mp3').state == 'missing'
    assert local_backend.cache.peek(
        'jellyfin', 'jellyfin:album:album-1', 'tag-1').state == 'ready'


@pytest.fixture
def jukebox_config(tmp_path):
    cfg = cfghandler.get_handler('jukebox')
    cfg.config_dict({
        'cover_cache': {
            'path': str(tmp_path / 'covers'),
            'max_size_mb': 4,
            'workers': 1,
            'negative_ttl_seconds': 0.05,
        },
        'playermpd': {
            'library': {
                'update_on_startup': False,
                'check_user_rights': False,
            },
        },
    })
    yield cfg
    cfg.config_dict({})
    set_cover_cache(None)


def test_initialize_mpd_player_wires_one_cover_cache(
        monkeypatch, jukebox_config):
    from components.player import mpd_plugin

    class FakePlayerMPD:
        def __init__(self, cover_cache=None):
            self.cover_cache = cover_cache

        def stop(self):
            pass

        def exit(self):
            pass

    monkeypatch.setattr(mpd_plugin, 'PlayerMPD', FakePlayerMPD)
    monkeypatch.setattr(mpd_plugin.plugs, 'register', Mock())
    monkeypatch.setattr(mpd_plugin.plugs, 'loaded_as', lambda name: 'player')

    coordinator = mpd_plugin.initialize_mpd_player('components.player')
    try:
        cache = get_cover_cache()
        assert cache is not None
        assert coordinator.cover_cache is cache
        assert coordinator._get_backend('mpd').cover_cache is cache
        assert cache.path.samefile(jukebox_config.getn(
            'cover_cache', 'path'))
    finally:
        coordinator.exit()
        set_cover_cache(None)


def test_initialize_mpd_player_continues_without_a_cover_cache(
        monkeypatch, jukebox_config):
    from components.player import mpd_plugin

    class FakePlayerMPD:
        def __init__(self, cover_cache=None):
            self.cover_cache = cover_cache

        def stop(self):
            pass

        def exit(self):
            pass

    monkeypatch.setattr(mpd_plugin, 'PlayerMPD', FakePlayerMPD)
    monkeypatch.setattr(mpd_plugin.plugs, 'register', Mock())
    monkeypatch.setattr(mpd_plugin.plugs, 'loaded_as', lambda name: 'player')
    monkeypatch.setattr(
        mpd_plugin, 'CoverCache', Mock(side_effect=OSError('no storage')))

    coordinator = mpd_plugin.initialize_mpd_player('components.player')
    try:
        assert coordinator.cover_cache is None
        assert get_cover_cache() is None
        assert coordinator._get_backend('mpd').cover_cache is None
    finally:
        coordinator.exit()
        set_cover_cache(None)
