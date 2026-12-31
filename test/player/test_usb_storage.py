import json
import importlib
import socket
import sys
import threading
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest

from components.player import usb_storage as manager_module
from components.player.backends.mpd import PlayerMPD
from components.player.coordinator import PlayerCoordinator
from components.player.usb_storage import UsbStorageManager, send_socket_request
import jukebox.plugs as plugs

UUID = 'ABCD-1234'


class FakeClock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


def mount_entry(mount_root, uuid=UUID):
    return {
        'uuid': uuid,
        'mount_point': f'{mount_root}/{uuid}',
        'label': 'MUSIC',
        'device': '/dev/sdb1',
        'fs_type': 'vfat',
        'read_only': False,
        'size_bytes': 1000,
        'free_bytes': 900,
        'state': 'mounted',
    }


def write_status(path, mounts=None, errors=None):
    path.write_text(json.dumps({
        'version': 1,
        'updated_at': 1.0,
        'mounts': mounts or [],
        'errors': errors or [],
    }))


def make_manager(tmp_path, monkeypatch, *, clock=None, update_callback=None,
                 debounce=2.0):
    mount_root = str(tmp_path / 'audio' / 'usb')
    monkeypatch.setattr(manager_module.os.path, 'ismount', lambda path: True)
    publisher = Mock()
    monkeypatch.setattr(
        manager_module.publishing, 'get_publisher', lambda: publisher)
    manager = UsbStorageManager(
        status_file=str(tmp_path / 'status.json'),
        socket_path=str(tmp_path / 'usb.sock'),
        mount_root=mount_root,
        poll_interval_seconds=2.0,
        debounce_seconds=debounce,
        update_callback=update_callback or Mock(),
        socket_request=Mock(),
        clock=clock or FakeClock(),
    )
    return manager, mount_root, publisher


def test_status_without_service_is_unavailable(tmp_path, monkeypatch):
    manager, mount_root, _ = make_manager(tmp_path, monkeypatch)

    status = manager.poll_once()

    assert status['service_available'] is False
    assert status['mounts'] == []
    assert status['mount_root'] == mount_root
    assert status['poll_interval_seconds'] == 2.0
    assert status['debounce_seconds'] == 2.0
    assert status['configuration_mismatch'] is False


def test_unchanged_status_is_not_published_again(tmp_path, monkeypatch):
    manager, mount_root, publisher = make_manager(tmp_path, monkeypatch)
    write_status(tmp_path / 'status.json', [mount_entry(mount_root)])

    manager.poll_once()
    manager.poll_once()

    publisher.send.assert_called_once()


def test_mounts_are_exposed_and_updates_are_debounced(tmp_path, monkeypatch):
    clock = FakeClock()
    updates = Mock()
    manager, mount_root, publisher = make_manager(
        tmp_path, monkeypatch, clock=clock, update_callback=updates)
    write_status(tmp_path / 'status.json', [mount_entry(mount_root)])

    first = manager.poll_once()

    assert first['service_available'] is True
    assert [mount['uuid'] for mount in first['mounts']] == [UUID]
    updates.assert_not_called()
    publisher.send.assert_called_with('usb.storage', first)

    clock.now = 2.0
    manager.poll_once()

    updates.assert_called_once_with(f'usb/{UUID}')

    write_status(tmp_path / 'status.json', [])
    clock.now = 4.0
    manager.poll_once()
    updates.assert_called_once_with(f'usb/{UUID}')

    clock.now = 6.0
    manager.poll_once()
    assert updates.call_args_list == [call(f'usb/{UUID}'), call('usb')]


def test_failed_path_update_falls_back_to_full_update(tmp_path, monkeypatch):
    clock = FakeClock()
    calls = []

    def update(path):
        calls.append(path)
        if path is not None:
            raise TypeError('path argument unsupported')

    manager, mount_root, _ = make_manager(
        tmp_path, monkeypatch, clock=clock, update_callback=update,
        debounce=0.0)
    write_status(tmp_path / 'status.json', [mount_entry(mount_root)])

    manager.poll_once()

    assert calls == [f'usb/{UUID}', None]


def test_mount_outside_root_reports_configuration_mismatch(tmp_path, monkeypatch):
    manager, mount_root, _ = make_manager(tmp_path, monkeypatch)
    mount = mount_entry(mount_root)
    mount['mount_point'] = f'/other/{UUID}'
    write_status(tmp_path / 'status.json', [mount])

    status = manager.poll_once()

    assert status['service_available'] is False
    assert status['configuration_mismatch'] is True
    assert status['errors'] == ['configuration_mismatch']
    assert status['mounts'] == []


def test_entry_that_is_not_mounted_is_reported(tmp_path, monkeypatch):
    manager, mount_root, _ = make_manager(tmp_path, monkeypatch)
    monkeypatch.setattr(manager_module.os.path, 'ismount',
                        lambda path: False)
    write_status(tmp_path / 'status.json', [mount_entry(mount_root)])

    status = manager.poll_once()

    assert status['service_available'] is True
    assert status['errors'] == [f'not_mounted:{UUID}']
    assert status['mounts'] == []


def test_socket_errors_and_unknown_uuids_are_rejected(tmp_path, monkeypatch):
    manager, mount_root, _ = make_manager(tmp_path, monkeypatch)
    write_status(tmp_path / 'status.json', [mount_entry(mount_root)])
    manager.poll_once()

    assert manager.unmount('../escape') == {
        'ok': False, 'error': 'invalid_uuid'}
    assert manager.unmount('UNKNOWN') == {
        'ok': False, 'error': 'unknown_uuid'}
    manager._socket_request.assert_not_called()

    manager._socket_request.side_effect = OSError('socket missing')
    assert manager.unmount(UUID) == {
        'ok': False, 'error': 'service_unavailable'}

    manager._socket_request.side_effect = None
    manager._socket_request.return_value = {'ok': True}
    assert manager.unmount(UUID) == {'ok': True}
    manager._socket_request.assert_called_with(
        str(tmp_path / 'usb.sock'),
        {'command': 'unmount', 'uuid': UUID})


def test_unavailable_service_rejects_eject(tmp_path, monkeypatch):
    manager, _, _ = make_manager(tmp_path, monkeypatch)

    assert manager.unmount(UUID) == {
        'ok': False, 'error': 'service_unavailable'}


def test_send_socket_request_roundtrip(tmp_path):
    path = tmp_path / 'request.sock'
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(str(path))
    server.listen(1)
    received = {}

    def serve():
        connection, _ = server.accept()
        with connection:
            received['request'] = json.loads(
                connection.makefile('r').readline())
            connection.sendall(b'{"ok": true}\n')

    thread = threading.Thread(target=serve)
    thread.start()
    try:
        response = send_socket_request(
            str(path), {'command': 'unmount', 'uuid': UUID})
    finally:
        thread.join(timeout=2.0)
        server.close()

    assert response == {'ok': True}
    assert received['request'] == {
        'command': 'unmount', 'uuid': UUID}


def make_mpd_backend():
    backend = PlayerMPD.__new__(PlayerMPD)
    backend.mpd_lock = nullcontext()
    return backend


def test_mpd_update_accepts_a_normalized_path():
    backend = make_mpd_backend()
    update = Mock()
    backend.mpd_client = SimpleNamespace(update=update)

    backend.update('usb//ABCD-1234/')

    update.assert_called_once_with('usb/ABCD-1234')


def test_mpd_update_without_path_keeps_old_behaviour():
    backend = make_mpd_backend()
    update = Mock()
    backend.mpd_client = SimpleNamespace(update=update)

    backend.update()

    update.assert_called_once_with()


@pytest.mark.parametrize('path', ['', '/absolute', '../outside', 'usb/../../x'])
def test_mpd_update_rejects_unsafe_paths(path):
    backend = make_mpd_backend()
    backend.mpd_client = SimpleNamespace(update=Mock())

    with pytest.raises(ValueError):
        backend.update(path)


def test_mpd_update_wait_forwards_path():
    backend = make_mpd_backend()
    backend.mpd_client = SimpleNamespace(update=Mock(return_value=7))
    backend._db_wait_for_update = Mock()

    result = backend.update_wait('usb/ABCD-1234')

    assert result == 7
    backend.mpd_client.update.assert_called_once_with('usb/ABCD-1234')
    backend._db_wait_for_update.assert_called_once_with(7)


def test_coordinator_update_forwards_optional_path():
    coordinator = PlayerCoordinator()
    backend = SimpleNamespace(update=Mock(return_value='state'),
                              stop=Mock(), exit=Mock())
    coordinator.register_backend('mpd', backend)

    assert coordinator.update() == 'state'
    backend.update.assert_called_once_with()

    backend.update.reset_mock()
    assert coordinator.update('usb/ABCD-1234') == 'state'
    backend.update.assert_called_once_with('usb/ABCD-1234')


def test_player_plugin_starts_and_stops_the_usb_manager(monkeypatch):
    monkeypatch.setattr(plugs, 'ALLOW_DIRECT_IMPORTS', True)
    sys.modules.pop('components.player.plugin', None)
    player_plugin = importlib.import_module('components.player.plugin')
    coordinator = Mock()
    manager = Mock()
    configure_usb = Mock(return_value=manager)
    cleanup = Mock()
    jellyfin_backend = SimpleNamespace(stream_proxy=object())
    monkeypatch.setattr(player_plugin, 'player_ctrl', None)
    monkeypatch.setattr(player_plugin, 'usb_storage', None)
    monkeypatch.setattr(player_plugin, 'initialize_mpd_player',
                        Mock(return_value=coordinator))
    monkeypatch.setattr(player_plugin, 'configure_spotify', Mock())
    monkeypatch.setattr(
        player_plugin, 'configure_jellyfin',
        Mock(return_value=jellyfin_backend))
    monkeypatch.setattr(
        player_plugin, 'start_legacy_queue_cleanup', cleanup)
    monkeypatch.setattr(player_plugin, 'configure_usb_storage', configure_usb)

    player_plugin.initialize()
    player_plugin.atexit()

    configure_usb.assert_called_once_with(
        player_plugin.__name__, coordinator)
    cleanup.assert_called_once_with(jellyfin_backend.stream_proxy)
    manager.stop.assert_called_once_with()
    coordinator.exit.assert_called_once_with()


def test_player_plugin_cleans_the_queue_when_mpd_is_unavailable(monkeypatch):
    monkeypatch.setattr(plugs, 'ALLOW_DIRECT_IMPORTS', True)
    sys.modules.pop('components.player.plugin', None)
    player_plugin = importlib.import_module('components.player.plugin')
    cleanup = Mock()
    monkeypatch.setattr(player_plugin, 'player_ctrl', None)
    monkeypatch.setattr(player_plugin, 'usb_storage', None)
    monkeypatch.setattr(
        player_plugin, 'initialize_mpd_player',
        Mock(side_effect=RuntimeError('mpd offline')))
    monkeypatch.setattr(
        player_plugin, 'start_legacy_queue_cleanup', cleanup)

    with pytest.raises(RuntimeError, match='mpd offline'):
        player_plugin.initialize()

    cleanup.assert_called_once_with(None)
