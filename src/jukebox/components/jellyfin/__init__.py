"""Jellyfin player backend registration and configuration."""

import logging
import uuid

import jukebox.cfghandler
import jukebox.plugs as plugs

from .jellyfin_api_client import DEFAULT_TIMEOUT, JellyfinApiClient
from .jellyfin_backend import JellyfinBackend
from .jellyfin_token_store import JellyfinTokenStore
from .credentials import load_password
from .catalog_store import JellyfinCatalogStore
from .offline import JellyfinOffline, OfflineSettings
from .stream_proxy import JellyfinStreamProxy


logger = logging.getLogger('jb.player.jellyfin')
_jellyfin_backend = None

#: Default seconds the Jellyfin album catalog is cached before a refresh.
DEFAULT_CATALOG_CACHE_TTL = 300

#: Default maximum width/height in pixels for downloaded cover art.
DEFAULT_COVER_MAX_SIZE = 300

#: Default local address and public URL of the signed stream proxy.
DEFAULT_STREAM_PROXY_BIND_ADDRESS = '127.0.0.1'
DEFAULT_STREAM_PROXY_PORT = 5557
DEFAULT_STREAM_PROXY_PUBLIC_URL = 'http://127.0.0.1:5557'

#: Default offline store path, relative to src/jukebox.
DEFAULT_OFFLINE_PATH = '../../shared/media/jellyfin'
DEFAULT_OFFLINE_TARGET = 'internal'
DEFAULT_OFFLINE_WORKERS = 2
DEFAULT_OFFLINE_MIN_FREE_MB = 200


def _resolve_device_id(token_store, configured):
    """Return the device id for this installation.

    components.player is loaded with ignore_errors=True, so an exception here
    would take down MPD, Spotify and Jellyfin playback at once. A token file
    that cannot be written must therefore degrade to a process-lifetime id
    instead of aborting start-up.
    """
    try:
        return token_store.device_id(configured)
    except OSError as error:
        logger.warning(
            "Could not persist the Jellyfin device id in '%s' (%s); using a "
            "temporary id for this run. The access token cannot be persisted "
            "either, so the next start logs in again.",
            token_store.path, error)
        return str(configured or '').strip() or uuid.uuid4().hex


def _positive_float(value, default):
    """Parse ``value`` as a positive float, falling back to ``default``.

    Invalid or non-positive configuration values (e.g. a typo in jukebox.yaml)
    must never raise during plugin initialization: the player plugin is loaded
    with ``ignore_errors=True``, so a single bad value would otherwise take
    down MPD/Spotify/Jellyfin playback entirely.
    """
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        logger.warning(
            "Invalid players.jellyfin numeric value %r; using default %s",
            value, default)
        return default
    if parsed <= 0:
        logger.warning(
            "Non-positive players.jellyfin value %r; using default %s",
            value, default)
        return default
    return parsed


def _positive_int(value, default):
    """Parse ``value`` as a positive integer, falling back to ``default``."""
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        logger.warning(
            "Invalid players.jellyfin integer value %r; using default %s",
            value, default)
        return default
    if parsed <= 0:
        logger.warning(
            "Non-positive players.jellyfin value %r; using default %s",
            value, default)
        return default
    return parsed


def _offline_min_free_mb(value):
    try:
        return max(0.0, float(value))
    except (TypeError, ValueError):
        logger.warning(
            "Invalid players.jellyfin.offline.min_free_mb value %r; using "
            "%s", value, DEFAULT_OFFLINE_MIN_FREE_MB)
        return DEFAULT_OFFLINE_MIN_FREE_MB


def _persist_offline(cfg, key, value):
    cfg.setn('players', 'jellyfin', 'offline', key, value=value)
    if cfg.loaded_from is not None:
        cfg.save(only_if_changed=True)


def _register_offline_plugin(offline_manager, plugin_module_name):
    if not plugin_module_name:
        return
    try:
        package = plugs.loaded_as(plugin_module_name)
        plugs.register(
            offline_manager, name='jellyfin_offline', package=package)
    except Exception as error:
        logger.warning(
            "Could not register the Jellyfin offline service: %s", error)


def configure_jellyfin(player_ctrl, *, plugin_module_name=None,
                       usb_storage=None):
    """Create the Jellyfin backend and register it when enabled.

    Registration is a no-op unless ``players.jellyfin.enabled`` is set.
    Authentication is lazy: the credentials are checked on the first catalog
    or playback request, not at startup.
    """
    global _jellyfin_backend
    cfg = jukebox.cfghandler.get_handler('jukebox')

    enabled = cfg.setndefault('players', 'jellyfin', 'enabled', value=False)
    host = cfg.setndefault('players', 'jellyfin', 'host', value='')
    fallback_host = cfg.setndefault(
        'players', 'jellyfin', 'fallback_host', value='')
    username = cfg.setndefault('players', 'jellyfin', 'username', value='')
    password = load_password(cfg)
    token_file = cfg.setndefault(
        'players', 'jellyfin', 'token_file',
        value='../../shared/settings/jellyfin_token.json')
    # Jellyfin logs out every device of the same user with the same device id,
    # so each installation needs its own stable id. Empty generates one on
    # first use and stores it in the token file.
    configured_device_id = cfg.setndefault(
        'players', 'jellyfin', 'device_id', value='')
    catalog_cache_file = cfg.setndefault(
        'players', 'jellyfin', 'catalog_cache_file',
        value='../../shared/cache/jellyfin/catalog.sqlite')
    cache_ttl = _positive_float(
        cfg.setndefault('players', 'jellyfin', 'catalog_cache_ttl',
                        value=DEFAULT_CATALOG_CACHE_TTL)
        or DEFAULT_CATALOG_CACHE_TTL,
        DEFAULT_CATALOG_CACHE_TTL)
    request_timeout = _positive_float(
        cfg.setndefault('players', 'jellyfin', 'request_timeout',
                        value=DEFAULT_TIMEOUT) or DEFAULT_TIMEOUT,
        DEFAULT_TIMEOUT)
    cover_max_size = _positive_int(
        cfg.setndefault('players', 'jellyfin', 'cover_max_size',
                        value=DEFAULT_COVER_MAX_SIZE)
        or DEFAULT_COVER_MAX_SIZE,
        DEFAULT_COVER_MAX_SIZE)
    stream_proxy_bind = cfg.setndefault(
        'players', 'jellyfin', 'stream_proxy', 'bind_address',
        value=DEFAULT_STREAM_PROXY_BIND_ADDRESS)
    stream_proxy_port = _positive_int(
        cfg.setndefault(
            'players', 'jellyfin', 'stream_proxy', 'port',
            value=DEFAULT_STREAM_PROXY_PORT) or DEFAULT_STREAM_PROXY_PORT,
        DEFAULT_STREAM_PROXY_PORT)
    stream_proxy_public_url = cfg.setndefault(
        'players', 'jellyfin', 'stream_proxy', 'public_url',
        value=DEFAULT_STREAM_PROXY_PUBLIC_URL)
    offline_path = cfg.setndefault(
        'players', 'jellyfin', 'offline', 'path',
        value=DEFAULT_OFFLINE_PATH)
    offline_target = cfg.setndefault(
        'players', 'jellyfin', 'offline', 'target',
        value=DEFAULT_OFFLINE_TARGET)
    offline_workers = _positive_int(
        cfg.setndefault(
            'players', 'jellyfin', 'offline', 'download_workers',
            value=DEFAULT_OFFLINE_WORKERS) or DEFAULT_OFFLINE_WORKERS,
        DEFAULT_OFFLINE_WORKERS)
    offline_auto_sync = bool(cfg.setndefault(
        'players', 'jellyfin', 'offline', 'auto_sync_cards', value=False))
    offline_min_free = _offline_min_free_mb(cfg.setndefault(
        'players', 'jellyfin', 'offline', 'min_free_mb',
        value=DEFAULT_OFFLINE_MIN_FREE_MB))

    if not enabled:
        return None
    if not host:
        logger.error(
            "Jellyfin enabled but host missing; backend not registered")
        return None
    if not username or not password:
        logger.error(
            "Jellyfin enabled but username/password incomplete; backend not "
            "registered. The login requires a username and a password.")
        return None

    token_store = JellyfinTokenStore(token_file)
    api = JellyfinApiClient(
        host, username=username, password=password,
        fallback_host=fallback_host,
        timeout=request_timeout,
        token_store=token_store,
        device_id=_resolve_device_id(token_store, configured_device_id))

    offline_manager = None
    try:
        offline_settings = OfflineSettings(
            offline_path,
            target=offline_target,
            download_workers=offline_workers,
            auto_sync_cards=offline_auto_sync,
            min_free_mb=offline_min_free,
            persist=lambda key, value: _persist_offline(cfg, key, value),
        )
        offline_manager = JellyfinOffline(
            api, None,
            settings=offline_settings,
            cover_cache=getattr(player_ctrl, 'cover_cache', None),
            usb_storage=usb_storage,
            cover_max_size=cover_max_size,
            start_workers=False,
        )
    except Exception as error:
        logger.error(
            "Could not start the Jellyfin offline service: %s", error)
        api.close()
        return None

    try:
        stream_proxy = JellyfinStreamProxy(
            api,
            bind_address=(
                stream_proxy_bind or DEFAULT_STREAM_PROXY_BIND_ADDRESS),
            port=stream_proxy_port,
            public_url=(
                stream_proxy_public_url or DEFAULT_STREAM_PROXY_PUBLIC_URL),
            offline=offline_manager,
        )
        stream_proxy.start()
    except Exception as error:
        logger.error(
            "Could not start the Jellyfin stream proxy: %s", error)
        offline_manager.stop()
        api.close()
        return None

    backend = None
    try:
        backend = JellyfinBackend(
            api, player_ctrl._get_backend('mpd'), cache_ttl,
            catalog_store=JellyfinCatalogStore(catalog_cache_file),
            cover_cache=getattr(player_ctrl, 'cover_cache', None),
            cover_max_size=cover_max_size,
            stream_proxy=stream_proxy,
            offline=offline_manager)
        player_ctrl.register_backend('jellyfin', backend)
        _register_offline_plugin(offline_manager, plugin_module_name)
    except Exception as error:
        logger.error("Could not start the Jellyfin backend: %s", error)
        if backend is not None:
            backend.exit()
        offline_manager.stop()
        stream_proxy.stop()
        api.close()
        return None
    _jellyfin_backend = backend
    backend.start_warmup()
    # MPD restores its queue across a restart, so a Jellyfin stream can
    # already be playing when the daemon starts. That playback is reported
    # by this backend, which owns the metadata and the cover.
    backend.start_restore(lambda: player_ctrl.adopt_backend('jellyfin'))
    logger.info("Jellyfin backend registered")
    return backend
