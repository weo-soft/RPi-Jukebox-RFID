"""Player plugin entry point with MPD as the default backend."""

import jukebox.plugs as plugs

from .mpd_plugin import initialize_mpd_player
from .spotify_plugin import configure_spotify
from .usb_storage import configure_usb_storage
from components.jellyfin import configure_jellyfin


player_ctrl = None
usb_storage = None


@plugs.initialize
def initialize():
    global player_ctrl, usb_storage
    player_ctrl = initialize_mpd_player(__name__)
    configure_spotify(player_ctrl)
    configure_jellyfin(player_ctrl)
    usb_storage = configure_usb_storage(__name__, player_ctrl)


@plugs.atexit
def atexit(**ignored_kwargs):
    if usb_storage is not None:
        usb_storage.stop()
    return player_ctrl.exit()
