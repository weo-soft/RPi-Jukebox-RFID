import logging
import os

import components.player
import jukebox.cfghandler
import jukebox.plugs as plugs
from jukebox.covercache import CoverCache, set_cover_cache
import misc

from .backends.mpd import PlayerMPD
from .coordinator import PlayerCoordinator
from .history import start_playback_history


logger = logging.getLogger('jb.player')
cfg = jukebox.cfghandler.get_handler('jukebox')

DEFAULT_COVER_CACHE_PATH = '../../shared/cache/covers'


def _initialize_cover_cache():
    path = cfg.setndefault(
        'cover_cache', 'path', value=DEFAULT_COVER_CACHE_PATH)
    max_size_mb = cfg.setndefault('cover_cache', 'max_size_mb', value=256)
    workers = cfg.setndefault('cover_cache', 'workers', value=2)
    negative_ttl = cfg.setndefault(
        'cover_cache', 'negative_ttl_seconds', value=60)
    try:
        cover_cache = CoverCache(
            path, max_size_mb, workers, negative_ttl)
    except Exception as error:
        logger.warning(
            "Could not initialize the cover cache at %s: %s", path, error)
        set_cover_cache(None)
        return None
    set_cover_cache(cover_cache)
    return cover_cache


def initialize_mpd_player(plugin_module_name: str) -> PlayerCoordinator:
    """Create the coordinator with MPD as its sole backend and register it."""
    cover_cache = _initialize_cover_cache()
    player_ctrl = PlayerCoordinator(
        components.player.play_card_callbacks, cover_cache=cover_cache)
    player_ctrl.register_backend('mpd', PlayerMPD(cover_cache))
    plugs.register(
        player_ctrl,
        name='ctrl',
        package=plugs.loaded_as(plugin_module_name),
    )
    start_playback_history(plugin_module_name)

    if cfg.setndefault('playermpd', 'library', 'update_on_startup', value=True):
        player_ctrl.update()

    check_user_rights = cfg.setndefault(
        'playermpd', 'library', 'check_user_rights', value=True
    )
    if check_user_rights is True:
        music_library_path = components.player.get_music_library_path()
        if music_library_path is not None:
            logger.info(f"Change user rights for {music_library_path}")
            misc.recursive_chmod(
                music_library_path, mode_files=0o666, mode_dirs=0o777,
                exclude_paths=[os.path.join(music_library_path, 'usb')])

    return player_ctrl
