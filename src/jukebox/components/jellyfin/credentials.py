"""Jellyfin password storage and migration.

The password lives in the secret store, not in jukebox.yaml. A password from
an older configuration file is migrated on first use: the secret is written
first, then the YAML key is removed. When the secret cannot be written, the
YAML value stays effective for the running process and the migration is tried
again on the next start.
"""

import logging

from jukebox.secretstore import get_secret_store

from .jellyfin_token_store import JellyfinTokenStore


logger = logging.getLogger('jb.player.jellyfin')

SECRET_PROVIDER = 'jellyfin'
PASSWORD_SECRET_KEY = 'password'
DEFAULT_TOKEN_FILE = '../../shared/settings/jellyfin_token.json'


def _yaml_password(cfg):
    password = cfg.getn('players', 'jellyfin', 'password', default='')
    return str(password) if password else ''


def _remove_yaml_password(cfg):
    with cfg:
        players = cfg.get('players')
        jellyfin = (players.get('jellyfin')
                    if isinstance(players, dict) else None)
        if not isinstance(jellyfin, dict) or 'password' not in jellyfin:
            return
        del jellyfin['password']
        if cfg.loaded_from is not None:
            try:
                cfg.save(only_if_changed=True)
            except OSError as error:
                logger.warning(
                    'Could not remove the Jellyfin password from jukebox.yaml: %s',
                    error)


def load_password(cfg):
    """Return the Jellyfin password, migrating a YAML value if needed."""
    yaml_password = _yaml_password(cfg)
    try:
        store = get_secret_store(SECRET_PROVIDER)
        stored_password = store.get(PASSWORD_SECRET_KEY)
    except (OSError, ValueError) as error:
        logger.warning(
            'Could not read the Jellyfin secret store: %s', error)
        return yaml_password

    if stored_password:
        if yaml_password:
            _remove_yaml_password(cfg)
        return stored_password
    if not yaml_password:
        return ''
    try:
        store.set(PASSWORD_SECRET_KEY, yaml_password)
    except OSError as error:
        logger.warning(
            'Could not migrate the Jellyfin password to the secret store; '
            'using the value from jukebox.yaml for this run: %s', error)
        return yaml_password
    _remove_yaml_password(cfg)
    return yaml_password


def store_password(cfg, new_password, current_password=None):
    """Store a new password and invalidate the token when it changed.

    Returns True when the stored password changed. An empty value leaves the
    stored password untouched.
    """
    if not new_password:
        return False
    if current_password is None:
        current_password = load_password(cfg)
    if str(new_password) == str(current_password or ''):
        return False
    store = get_secret_store(SECRET_PROVIDER)
    store.set(PASSWORD_SECRET_KEY, str(new_password))
    _remove_yaml_password(cfg)
    clear_token(cfg)
    return True


def clear_token(cfg):
    """Remove the stored access token while keeping the device id."""
    token_file = cfg.getn(
        'players', 'jellyfin', 'token_file',
        default=DEFAULT_TOKEN_FILE)
    try:
        JellyfinTokenStore(token_file).clear()
    except OSError as error:
        logger.warning(
            'Could not clear the stored Jellyfin access token: %s', error)
