from unittest.mock import Mock

from components.jellyfin import _register_offline_plugin
from components.jellyfin.offline import JellyfinOffline


RPC_METHODS = (
    'get_status', 'download_items', 'prepare_cards', 'prepare_library',
    'confirm_download', 'cancel_download', 'remove_items', 'clear_all',
    'set_auto_sync_cards', 'verify_offline', 'get_storage_targets',
    'change_storage_target',
)


def test_offline_rpc_methods_are_tagged():
    for name in RPC_METHODS:
        method = getattr(JellyfinOffline, name)
        assert getattr(method, 'plugs_callable', False), name


def test_offline_service_registers_as_player_plugin(monkeypatch):
    register = Mock()
    loaded_as = Mock(return_value='player')
    monkeypatch.setattr('components.jellyfin.plugs.register', register)
    monkeypatch.setattr('components.jellyfin.plugs.loaded_as', loaded_as)
    manager = object()

    _register_offline_plugin(manager, 'components.player.plugin')

    register.assert_called_once_with(
        manager, name='jellyfin_offline', package='player')
    loaded_as.assert_called_once_with('components.player.plugin')


def test_offline_service_registration_is_optional_without_plugin(monkeypatch):
    register = Mock()
    monkeypatch.setattr('components.jellyfin.plugs.register', register)

    _register_offline_plugin(object(), None)

    register.assert_not_called()


def test_offline_registration_failure_does_not_raise(monkeypatch):
    register = Mock(side_effect=RuntimeError('not loaded'))
    monkeypatch.setattr('components.jellyfin.plugs.register', register)
    monkeypatch.setattr(
        'components.jellyfin.plugs.loaded_as', Mock(return_value='player'))

    _register_offline_plugin(object(), 'components.player.plugin')

    register.assert_called_once()
