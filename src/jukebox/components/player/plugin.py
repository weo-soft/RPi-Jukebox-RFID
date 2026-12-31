"""Player plugin entry point with MPD as the default backend."""

import jukebox.plugs as plugs

from .history import stop_playback_history
from .mpd_plugin import initialize_mpd_player
from .spotify_plugin import configure_spotify
from .usb_storage import configure_usb_storage
from components.jellyfin import configure_jellyfin
from components.jellyfin.stream_proxy import start_legacy_queue_cleanup


player_ctrl = None
usb_storage = None


@plugs.initialize
def initialize():
    global player_ctrl, usb_storage
    try:
        player_ctrl = initialize_mpd_player(__name__)
    except Exception:
        start_legacy_queue_cleanup(None)
        raise
    jellyfin_backend = None
    try:
        configure_spotify(player_ctrl)
        usb_storage = configure_usb_storage(__name__, player_ctrl)
        jellyfin_backend = configure_jellyfin(
            player_ctrl, plugin_module_name=__name__,
            usb_storage=usb_storage)
        offline_manager = getattr(
            jellyfin_backend, 'offline_manager', None)
        if offline_manager is not None:
            offline_manager.start()
    finally:
        start_legacy_queue_cleanup(
            getattr(jellyfin_backend, 'stream_proxy', None))


@plugs.atexit
def atexit(**ignored_kwargs):
    stop_playback_history()
    if usb_storage is not None:
        usb_storage.stop()
    return player_ctrl.exit()
