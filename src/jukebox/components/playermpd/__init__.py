"""Compatibility plugin for configurations which still load ``playermpd``."""

import jukebox.plugs as plugs

from components.player import play_card_callbacks
from components.player.backends.mpd import MpdLock, PlayerMPD
from components.player.history import stop_playback_history
from components.player.mpd_plugin import initialize_mpd_player
from components.player.spotify_plugin import configure_spotify
from components.jellyfin.stream_proxy import start_legacy_queue_cleanup


player_ctrl = None


@plugs.initialize
def initialize():
    global player_ctrl
    try:
        player_ctrl = initialize_mpd_player(__name__)
    except Exception:
        start_legacy_queue_cleanup(None)
        raise
    try:
        configure_spotify(player_ctrl)
    finally:
        start_legacy_queue_cleanup(None)


@plugs.atexit
def atexit(**ignored_kwargs):
    stop_playback_history()
    return player_ctrl.exit()


__all__ = ['MpdLock', 'PlayerMPD', 'play_card_callbacks']
