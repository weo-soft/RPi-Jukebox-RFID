import importlib
import sys
from unittest.mock import Mock, sentinel

import jukebox.plugs as plugs
import pytest


def test_compatibility_player_entrypoint_configures_optional_backends(monkeypatch):
    monkeypatch.setattr(plugs, 'ALLOW_DIRECT_IMPORTS', True)
    sys.modules.pop('components.playermpd', None)
    module = importlib.import_module('components.playermpd')
    initialize_mpd = Mock(return_value=sentinel.coordinator)
    configure_spotify = Mock()
    cleanup = Mock()
    monkeypatch.setattr(module, 'initialize_mpd_player', initialize_mpd)
    monkeypatch.setattr(module, 'configure_spotify', configure_spotify)
    monkeypatch.setattr(module, 'start_legacy_queue_cleanup', cleanup)

    module.initialize()

    initialize_mpd.assert_called_once_with('components.playermpd')
    configure_spotify.assert_called_once_with(sentinel.coordinator)
    cleanup.assert_called_once_with(None)


def test_compatibility_player_cleans_the_queue_when_mpd_is_unavailable(
        monkeypatch):
    monkeypatch.setattr(plugs, 'ALLOW_DIRECT_IMPORTS', True)
    sys.modules.pop('components.playermpd', None)
    module = importlib.import_module('components.playermpd')
    cleanup = Mock()
    monkeypatch.setattr(
        module, 'initialize_mpd_player',
        Mock(side_effect=RuntimeError('mpd offline')))
    monkeypatch.setattr(module, 'start_legacy_queue_cleanup', cleanup)

    with pytest.raises(RuntimeError, match='mpd offline'):
        module.initialize()

    cleanup.assert_called_once_with(None)


def test_player_entrypoint_cleans_the_queue_without_jellyfin(monkeypatch):
    monkeypatch.setattr(plugs, 'ALLOW_DIRECT_IMPORTS', True)
    sys.modules.pop('components.player.plugin', None)
    module = importlib.import_module('components.player.plugin')
    cleanup = Mock()
    monkeypatch.setattr(module, 'player_ctrl', None)
    monkeypatch.setattr(module, 'usb_storage', None)
    monkeypatch.setattr(
        module, 'initialize_mpd_player', Mock(return_value=Mock()))
    monkeypatch.setattr(module, 'configure_spotify', Mock())
    monkeypatch.setattr(
        module, 'configure_jellyfin', Mock(return_value=None))
    monkeypatch.setattr(module, 'configure_usb_storage', Mock())
    monkeypatch.setattr(module, 'start_legacy_queue_cleanup', cleanup)

    module.initialize()

    cleanup.assert_called_once_with(None)


def test_player_entrypoint_passes_the_jellyfin_stream_proxy_to_cleanup(
        monkeypatch):
    monkeypatch.setattr(plugs, 'ALLOW_DIRECT_IMPORTS', True)
    sys.modules.pop('components.player.plugin', None)
    module = importlib.import_module('components.player.plugin')
    cleanup = Mock()
    backend = Mock(stream_proxy=sentinel.stream_proxy)
    monkeypatch.setattr(module, 'player_ctrl', None)
    monkeypatch.setattr(module, 'usb_storage', None)
    monkeypatch.setattr(
        module, 'initialize_mpd_player', Mock(return_value=Mock()))
    monkeypatch.setattr(module, 'configure_spotify', Mock())
    monkeypatch.setattr(
        module, 'configure_jellyfin', Mock(return_value=backend))
    monkeypatch.setattr(module, 'configure_usb_storage', Mock())
    monkeypatch.setattr(module, 'start_legacy_queue_cleanup', cleanup)

    module.initialize()

    cleanup.assert_called_once_with(sentinel.stream_proxy)


def test_player_entrypoint_cleans_the_queue_when_spotify_setup_fails(
        monkeypatch):
    monkeypatch.setattr(plugs, 'ALLOW_DIRECT_IMPORTS', True)
    sys.modules.pop('components.player.plugin', None)
    module = importlib.import_module('components.player.plugin')
    cleanup = Mock()
    configure_jellyfin = Mock()
    monkeypatch.setattr(module, 'player_ctrl', None)
    monkeypatch.setattr(module, 'usb_storage', None)
    monkeypatch.setattr(
        module, 'initialize_mpd_player', Mock(return_value=Mock()))
    monkeypatch.setattr(
        module, 'configure_spotify',
        Mock(side_effect=RuntimeError('spotify failed')))
    monkeypatch.setattr(module, 'configure_jellyfin', configure_jellyfin)
    monkeypatch.setattr(module, 'configure_usb_storage', Mock())
    monkeypatch.setattr(module, 'start_legacy_queue_cleanup', cleanup)

    with pytest.raises(RuntimeError, match='spotify failed'):
        module.initialize()

    configure_jellyfin.assert_not_called()
    cleanup.assert_called_once_with(None)


def test_compatibility_player_cleans_the_queue_when_spotify_setup_fails(
        monkeypatch):
    monkeypatch.setattr(plugs, 'ALLOW_DIRECT_IMPORTS', True)
    sys.modules.pop('components.playermpd', None)
    module = importlib.import_module('components.playermpd')
    cleanup = Mock()
    monkeypatch.setattr(
        module, 'initialize_mpd_player', Mock(return_value=Mock()))
    monkeypatch.setattr(
        module, 'configure_spotify',
        Mock(side_effect=RuntimeError('spotify failed')))
    monkeypatch.setattr(module, 'start_legacy_queue_cleanup', cleanup)

    with pytest.raises(RuntimeError, match='spotify failed'):
        module.initialize()

    cleanup.assert_called_once_with(None)
