import pytest
from ruamel.yaml import YAML

import jukebox.cfghandler as cfghandler
from components.jellyfin import credentials
from components.jellyfin.jellyfin_token_store import JellyfinTokenStore
from jukebox.secretstore import SecretStore


HOST = 'http://jellyfin.local:8096'


@pytest.fixture(autouse=True)
def config(tmp_path):
    cfg = cfghandler.get_handler('jukebox')
    cfg.config_dict({
        'secrets': {'path': str(tmp_path / 'secrets')},
        'players': {
            'jellyfin': {
                'token_file': str(tmp_path / 'jellyfin_token.json'),
            },
        },
    })
    yield cfg, tmp_path
    cfg.config_dict({})
    cfg.loaded_from = None


def test_load_password_migrates_a_yaml_password(config):
    cfg, tmp_path = config
    cfg.setn('players', 'jellyfin', 'password', value='yaml-pw')

    assert credentials.load_password(cfg) == 'yaml-pw'

    assert SecretStore('jellyfin', tmp_path / 'secrets').get(
        'password') == 'yaml-pw'
    assert cfg.getn('players', 'jellyfin', 'password') is None


def test_load_password_prefers_the_secret_and_removes_yaml(config):
    cfg, tmp_path = config
    cfg.setn('players', 'jellyfin', 'password', value='yaml-pw')
    SecretStore('jellyfin', tmp_path / 'secrets').set(
        'password', 'secret-pw')

    assert credentials.load_password(cfg) == 'secret-pw'
    assert cfg.getn('players', 'jellyfin', 'password') is None


def test_load_password_keeps_yaml_when_secret_write_fails(config):
    cfg, tmp_path = config
    blocked = tmp_path / 'blocked-secrets'
    blocked.write_text('not a directory')
    cfg.setn('secrets', 'path', value=str(blocked))
    cfg.setn('players', 'jellyfin', 'password', value='yaml-pw')

    assert credentials.load_password(cfg) == 'yaml-pw'
    assert cfg.getn('players', 'jellyfin', 'password') == 'yaml-pw'


def test_store_password_clears_the_token_only_on_change(config):
    cfg, tmp_path = config
    SecretStore('jellyfin', tmp_path / 'secrets').set(
        'password', 'old-pw')
    token_store = JellyfinTokenStore(tmp_path / 'jellyfin_token.json')
    device_id = token_store.device_id()
    token_store.save('token', 'user-id', 'user', device_id, HOST)

    assert credentials.store_password(cfg, 'new-pw') is True
    assert SecretStore('jellyfin', tmp_path / 'secrets').get(
        'password') == 'new-pw'
    assert token_store.load('user', device_id, HOST) == (None, None)
    assert token_store.device_id() == device_id


def test_store_password_same_value_keeps_the_token(config):
    cfg, tmp_path = config
    SecretStore('jellyfin', tmp_path / 'secrets').set(
        'password', 'same-pw')
    token_store = JellyfinTokenStore(tmp_path / 'jellyfin_token.json')
    device_id = token_store.device_id()
    token_store.save('token', 'user-id', 'user', device_id, HOST)

    assert credentials.store_password(cfg, 'same-pw') is False
    assert token_store.load('user', device_id, HOST) == (
        'token', 'user-id')


def test_store_password_empty_is_a_noop(config):
    cfg, _ = config
    assert credentials.store_password(cfg, '') is False


def test_removed_yaml_password_is_written_back(config, tmp_path):
    cfg, _ = config
    path = tmp_path / 'jukebox.yaml'
    path.write_text(
        'secrets:\n'
        '  path: ' + str(tmp_path / 'secrets') + '\n'
        'players:\n'
        '  jellyfin:\n'
        '    password: yaml-pw\n'
        '    token_file: ' + str(tmp_path / 'jellyfin_token.json') + '\n',
        encoding='utf-8',
    )
    cfg.load(str(path))

    assert credentials.load_password(cfg) == 'yaml-pw'

    reloaded = YAML(typ='safe').load(path.read_text(encoding='utf-8'))
    assert 'password' not in reloaded['players']['jellyfin']
