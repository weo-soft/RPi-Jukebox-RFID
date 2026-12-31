"""Tests for the Jellyfin installer helper."""

import importlib.util
from pathlib import Path

import pytest
from ruamel.yaml import YAML

from components.jellyfin.jellyfin_token_store import JellyfinTokenStore
from jukebox.secretstore import SecretStore


ROOT = Path(__file__).resolve().parents[2]
HELPER = ROOT / 'installation' / 'helpers' / 'jellyfin_settings.py'
SPEC = importlib.util.spec_from_file_location('jellyfin_settings', HELPER)
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)

HOST = 'http://jellyfin.local:8096'


def write_config(path, secrets_path, token_file, password='yaml-pw',
                 fallback_host=None):
    fallback_line = (
        f'    fallback_host: {fallback_host}\n'
        if fallback_host is not None else '')
    text = (
        '# Keep this comment\n'
        'secrets:\n'
        f'  path: {secrets_path}\n'
        'players:\n'
        '  jellyfin:\n'
        '    enabled: false\n'
        '    host: http://old-host:8096\n'
        f'{fallback_line}'
        '    username: old-user\n'
        f'    password: {password}\n'
        '    catalog_cache_ttl: 120\n'
        '    request_timeout: 45\n'
        '    cover_max_size: 200\n'
        '    stream_proxy:\n'
        '      bind_address: 0.0.0.0\n'
        '      port: 5558\n'
        '      public_url: http://jukebox:5558\n'
        f'    token_file: {token_file}\n'
        '    device_id: installation-device\n'
    )
    path.write_text(text, encoding='utf-8')


def read_config(path):
    yaml = YAML(typ='safe')
    with path.open(encoding='utf-8') as stream:
        return yaml.load(stream)


def test_helper_moves_password_to_secret_and_clears_changed_token(tmp_path):
    config_path = tmp_path / 'jukebox.yaml'
    secrets_path = tmp_path / 'secrets'
    token_path = tmp_path / 'jellyfin_token.json'
    write_config(config_path, secrets_path, token_path, password='old-pw')
    store = SecretStore('jellyfin', secrets_path)
    store.set('password', 'old-pw')
    store.set('stream_key', 'stream-key')
    token_store = JellyfinTokenStore(token_path)
    device_id = token_store.device_id()
    token_store.save('token', 'user-id', 'old-user', device_id, HOST)

    MODULE.update_jellyfin_settings(
        config_path, 'http://new-host:8096', 'new-user', 'new-pw')

    jellyfin = read_config(config_path)['players']['jellyfin']
    assert jellyfin['enabled'] is True
    assert jellyfin['host'] == 'http://new-host:8096'
    assert jellyfin['username'] == 'new-user'
    assert 'password' not in jellyfin
    assert jellyfin['catalog_cache_ttl'] == 120
    assert jellyfin['request_timeout'] == 45
    assert jellyfin['cover_max_size'] == 200
    assert jellyfin['stream_proxy'] == {
        'bind_address': '0.0.0.0',
        'port': 5558,
        'public_url': 'http://jukebox:5558',
    }
    assert jellyfin['token_file'] == str(token_path)
    assert jellyfin['device_id'] == 'installation-device'
    assert 'Keep this comment' in config_path.read_text(encoding='utf-8')
    assert store.get('password') == 'new-pw'
    assert store.get('stream_key') == 'stream-key'
    assert token_store.load('old-user', device_id, HOST) == (None, None)
    assert token_store.device_id() == device_id


def test_helper_migrates_legacy_password_without_clearing_token(tmp_path):
    config_path = tmp_path / 'jukebox.yaml'
    secrets_path = tmp_path / 'secrets'
    token_path = tmp_path / 'jellyfin_token.json'
    write_config(config_path, secrets_path, token_path, password='yaml-pw')
    token_store = JellyfinTokenStore(token_path)
    device_id = token_store.device_id()
    token_store.save('token', 'user-id', 'old-user', device_id, HOST)

    MODULE.update_jellyfin_settings(
        config_path, 'http://old-host:8096', 'old-user', '')

    jellyfin = read_config(config_path)['players']['jellyfin']
    assert 'password' not in jellyfin
    assert SecretStore('jellyfin', secrets_path).get(
        'password') == 'yaml-pw'
    assert token_store.load('old-user', device_id, HOST) == (
        'token', 'user-id')


def test_helper_keeps_token_when_password_is_unchanged(tmp_path):
    config_path = tmp_path / 'jukebox.yaml'
    secrets_path = tmp_path / 'secrets'
    token_path = tmp_path / 'jellyfin_token.json'
    write_config(config_path, secrets_path, token_path, password='same-pw')
    store = SecretStore('jellyfin', secrets_path)
    store.set('password', 'same-pw')
    token_store = JellyfinTokenStore(token_path)
    device_id = token_store.device_id()
    token_store.save('token', 'user-id', 'old-user', device_id, HOST)

    MODULE.update_jellyfin_settings(
        config_path, 'http://old-host:8096', 'old-user', 'same-pw')

    assert store.get('password') == 'same-pw'
    assert token_store.load('old-user', device_id, HOST) == (
        'token', 'user-id')


def test_helper_leaves_yaml_untouched_when_secret_write_fails(tmp_path):
    config_path = tmp_path / 'jukebox.yaml'
    blocked = tmp_path / 'blocked-secrets'
    blocked.write_text('not a directory')
    token_path = tmp_path / 'jellyfin_token.json'
    write_config(config_path, blocked, token_path, password='old-pw')
    before = config_path.read_text(encoding='utf-8')

    with pytest.raises(OSError):
        MODULE.update_jellyfin_settings(
            config_path, 'http://new-host:8096', 'new-user', 'new-pw')

    assert config_path.read_text(encoding='utf-8') == before


def test_main_reads_credentials_from_environment(tmp_path, monkeypatch):
    config_path = tmp_path / 'jukebox.yaml'
    secrets_path = tmp_path / 'secrets'
    token_path = tmp_path / 'jellyfin_token.json'
    write_config(config_path, secrets_path, token_path, password='yaml-pw')
    monkeypatch.setenv('JELLYFIN_HOST', 'http://env-host:8096')
    monkeypatch.setenv(
        'JELLYFIN_FALLBACK_HOST', 'https://env-fallback.example.org')
    monkeypatch.setenv('JELLYFIN_USERNAME', 'env-user')
    monkeypatch.setenv('JELLYFIN_PASSWORD', 'env-pw')

    assert MODULE.main(['--config', str(config_path)]) == 0

    jellyfin = read_config(config_path)['players']['jellyfin']
    assert jellyfin['host'] == 'http://env-host:8096'
    assert jellyfin['fallback_host'] == 'https://env-fallback.example.org'
    assert jellyfin['username'] == 'env-user'
    assert SecretStore('jellyfin', secrets_path).get(
        'password') == 'env-pw'


def test_helper_stores_and_normalizes_the_fallback_host(tmp_path):
    config_path = tmp_path / 'jukebox.yaml'
    secrets_path = tmp_path / 'secrets'
    token_path = tmp_path / 'jellyfin_token.json'
    write_config(
        config_path, secrets_path, token_path,
        fallback_host='https://old-fallback.example.org')

    MODULE.update_jellyfin_settings(
        config_path, HOST, 'old-user', '', 'fallback.example.org')

    jellyfin = read_config(config_path)['players']['jellyfin']
    assert jellyfin['fallback_host'] == 'http://fallback.example.org'
    assert jellyfin['catalog_cache_ttl'] == 120
    assert jellyfin['request_timeout'] == 45
    assert jellyfin['device_id'] == 'installation-device'


def test_helper_keeps_an_existing_fallback_when_the_input_is_empty(
        tmp_path):
    config_path = tmp_path / 'jukebox.yaml'
    secrets_path = tmp_path / 'secrets'
    token_path = tmp_path / 'jellyfin_token.json'
    write_config(
        config_path, secrets_path, token_path,
        fallback_host='https://old-fallback.example.org')

    MODULE.update_jellyfin_settings(
        config_path, HOST, 'old-user', '', '')

    jellyfin = read_config(config_path)['players']['jellyfin']
    assert jellyfin['fallback_host'] == 'https://old-fallback.example.org'


def test_helper_keeps_an_existing_fallback_when_the_argument_is_omitted(
        tmp_path):
    config_path = tmp_path / 'jukebox.yaml'
    secrets_path = tmp_path / 'secrets'
    token_path = tmp_path / 'jellyfin_token.json'
    write_config(
        config_path, secrets_path, token_path,
        fallback_host='https://old-fallback.example.org')

    MODULE.update_jellyfin_settings(
        config_path, HOST, 'old-user', '')

    jellyfin = read_config(config_path)['players']['jellyfin']
    assert jellyfin['fallback_host'] == 'https://old-fallback.example.org'
