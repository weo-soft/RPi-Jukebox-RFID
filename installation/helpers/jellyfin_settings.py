# RPi-Jukebox-RFID Version 3
# Copyright (c) See file LICENSE in project root folder
"""
Update the Jellyfin settings during installation.

The helper keeps the existing ``players.jellyfin`` block, writes the password
to the secret store and removes it from ``jukebox.yaml``. It also stores an
optional fallback server address without altering other keys. It runs before
the application starts, so it does not need the running plugin configuration.
"""

import argparse
import importlib.util
import os
import sys
from pathlib import Path

from ruamel.yaml import YAML


APP_ROOT = Path(__file__).resolve().parents[2] / 'src' / 'jukebox'
DEFAULT_SECRETS_PATH = '../../shared/secrets'
DEFAULT_TOKEN_FILE = '../../shared/settings/jellyfin_token.json'
SECRET_PROVIDER = 'jellyfin'
PASSWORD_KEY = 'password'


def _load_attribute(module_name, path, attribute):
    spec = importlib.util.spec_from_file_location(module_name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return getattr(module, attribute)


def _load_class(module_name, path, class_name):
    return _load_attribute(module_name, path, class_name)


def _secret_store_class():
    return _load_class(
        '_phoniebox_secretstore',
        APP_ROOT / 'jukebox' / 'secretstore.py',
        'SecretStore')


def _token_store_class():
    return _load_class(
        '_phoniebox_jellyfin_token_store',
        APP_ROOT / 'components' / 'jellyfin' / 'jellyfin_token_store.py',
        'JellyfinTokenStore')


def _normalize_host():
    return _load_attribute(
        '_phoniebox_endpoint_resolver',
        APP_ROOT / 'components' / 'jellyfin' / 'endpoint_resolver.py',
        'normalize_jellyfin_host')


def _resolve(base, value):
    path = Path(str(value)).expanduser()
    if not path.is_absolute():
        path = base / path
    return path


def _load(path):
    yaml = YAML(typ='rt')
    with open(path, encoding='utf-8') as stream:
        return yaml.load(stream) or {}


def _store(path, data):
    yaml = YAML(typ='rt')
    yaml.preserve_quotes = True
    temporary = str(path) + '.tmp'
    with open(temporary, 'w', encoding='utf-8') as stream:
        yaml.dump(data, stream)
    _load(temporary)
    os.replace(temporary, path)


def _clear_token(token_file, app_root, stderr):
    try:
        token_store_class = _token_store_class()
        token_store_class(token_file).clear()
    except OSError as error:
        print(
            f'WARNING: Could not clear the stored Jellyfin access token: {error}',
            file=stderr)


def update_jellyfin_settings(config_path, host, username, password,
                             fallback_host='', app_root=APP_ROOT,
                             stderr=sys.stderr):
    """Update the Jellyfin addresses, login and secret-backed configuration.

    An empty ``fallback_host`` keeps an existing fallback entry, matching an
    installation run without that option.
    """
    config_path = Path(config_path)
    data = _load(config_path)
    players = data.get('players')
    if not isinstance(players, dict):
        players = data['players'] = {}
    jellyfin = players.get('jellyfin')
    if not isinstance(jellyfin, dict):
        jellyfin = players['jellyfin'] = {}

    jellyfin['enabled'] = True
    jellyfin['host'] = host
    if username:
        jellyfin['username'] = username
    normalized_fallback = _normalize_host()(fallback_host)
    if normalized_fallback:
        jellyfin['fallback_host'] = normalized_fallback

    secrets = data.get('secrets')
    secrets_path = (secrets.get('path')
                    if isinstance(secrets, dict) else None)
    store = _secret_store_class()(
        SECRET_PROVIDER,
        _resolve(app_root, secrets_path or DEFAULT_SECRETS_PATH))

    yaml_password = str(jellyfin.get('password') or '')
    stored_password = store.get(PASSWORD_KEY)
    old_password = stored_password or yaml_password
    new_password = password or ''
    password_changed = bool(new_password) and new_password != old_password

    if new_password:
        store.set(PASSWORD_KEY, new_password)
    elif yaml_password and not stored_password:
        store.set(PASSWORD_KEY, yaml_password)
    if store.has(PASSWORD_KEY):
        jellyfin.pop('password', None)

    _store(config_path, data)

    if password_changed:
        token_file = _resolve(
            app_root,
            jellyfin.get('token_file') or DEFAULT_TOKEN_FILE)
        _clear_token(token_file, app_root, stderr)


def main(argv=None):
    parser = argparse.ArgumentParser(
        description='Update the Jellyfin settings for an installation')
    parser.add_argument('--config', required=True)
    args = parser.parse_args(argv)
    host = os.environ.get('JELLYFIN_HOST', '').strip()
    fallback_host = os.environ.get('JELLYFIN_FALLBACK_HOST', '')
    username = os.environ.get('JELLYFIN_USERNAME', '').strip()
    password = os.environ.get('JELLYFIN_PASSWORD', '')
    if not host:
        print('ERROR: JELLYFIN_HOST is required', file=sys.stderr)
        return 2
    try:
        update_jellyfin_settings(
            args.config, host, username, password, fallback_host)
    except (OSError, ValueError) as error:
        print(f'ERROR: Could not update the Jellyfin settings: {error}',
              file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
