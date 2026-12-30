import json
import os
import stat
import threading
from pathlib import Path

import pytest
from ruamel.yaml import YAML

import jukebox.cfghandler as cfghandler
from jukebox.secretstore import SecretStore, get_secret_store


ROOT = Path(__file__).parents[2]


def make_store(tmp_path, provider='jellyfin'):
    return SecretStore(provider, tmp_path / 'secrets')


def read_payload(store):
    return json.loads(store.path.read_text(encoding='utf-8'))


def test_round_trip_key_set_and_delete(tmp_path):
    store = make_store(tmp_path)

    assert store.get('password') is None
    assert store.has('password') is False

    store.set('password', 'secret-value')
    store.set('stream_key', 'key-value')

    assert store.get('password') == 'secret-value'
    assert store.has('password') is True
    assert store.get('stream_key') == 'key-value'
    assert read_payload(store) == {
        'password': 'secret-value',
        'stream_key': 'key-value',
    }

    store.delete('password')

    assert store.get('password') is None
    assert store.has('password') is False
    assert store.get('stream_key') == 'key-value'


def test_store_persists_across_instances(tmp_path):
    first = make_store(tmp_path)
    first.set('password', 'stored')

    second = make_store(tmp_path)

    assert second.get('password') == 'stored'


def test_directory_is_0700_and_file_is_0600(tmp_path):
    store = make_store(tmp_path)

    store.set('password', 'stored')

    assert stat.S_IMODE(store.base_path.stat().st_mode) == 0o700
    assert stat.S_IMODE(store.path.stat().st_mode) == 0o600


def test_providers_use_separate_files(tmp_path):
    jellyfin = SecretStore('jellyfin', tmp_path / 'secrets')
    spotify = SecretStore('spotify', tmp_path / 'secrets')

    jellyfin.set('password', 'jellyfin-secret')
    spotify.set('password', 'spotify-secret')

    assert jellyfin.get('password') == 'jellyfin-secret'
    assert spotify.get('password') == 'spotify-secret'
    assert jellyfin.path.name == 'jellyfin.json'
    assert spotify.path.name == 'spotify.json'


@pytest.mark.parametrize('provider', ['', '../escape', 'a/b', '.hidden', 'with space'])
def test_invalid_provider_is_rejected(tmp_path, provider):
    with pytest.raises(ValueError):
        SecretStore(provider, tmp_path / 'secrets')


def test_invalid_key_and_value_are_rejected(tmp_path):
    store = make_store(tmp_path)

    with pytest.raises(ValueError):
        store.set('', 'value')
    with pytest.raises(TypeError):
        store.set('key', 42)


def test_corrupt_file_is_treated_as_empty_and_recovered(tmp_path):
    store = make_store(tmp_path)
    store.base_path.mkdir(mode=0o700)
    store.path.write_text('{not json', encoding='utf-8')

    assert store.get('password') is None

    store.set('password', 'fresh')

    assert store.get('password') == 'fresh'


def test_non_mapping_payload_is_treated_as_empty(tmp_path):
    store = make_store(tmp_path)
    store.base_path.mkdir(mode=0o700)
    store.path.write_text('[1, 2, 3]', encoding='utf-8')

    assert store.get('password') is None
    assert store.has('password') is False


def test_failed_replace_keeps_old_value_and_cleans_up(tmp_path, monkeypatch):
    store = make_store(tmp_path)
    store.set('password', 'old')
    before = store.path.read_text(encoding='utf-8')

    def failing_replace(source, target):
        raise OSError('disk full')

    monkeypatch.setattr(os, 'replace', failing_replace)
    with pytest.raises(OSError):
        store.set('password', 'new')

    assert store.path.read_text(encoding='utf-8') == before
    assert list(store.base_path.iterdir()) == [store.path]


def test_concurrent_updates_keep_both_keys(tmp_path):
    store = make_store(tmp_path)
    barrier = threading.Barrier(2)
    errors = []

    def update(key):
        try:
            barrier.wait(timeout=5)
            store.set(key, key)
        except Exception as error:
            errors.append(error)

    threads = [
        threading.Thread(target=update, args=('password',)),
        threading.Thread(target=update, args=('stream_key',)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5)

    assert errors == []
    assert store.get('password') == 'password'
    assert store.get('stream_key') == 'stream_key'


def test_helper_reads_the_configured_path(tmp_path, monkeypatch):
    class FakeConfig:
        def setndefault(self, *keys, value=None):
            assert keys == ('secrets', 'path')
            assert value == '../../shared/secrets'
            return str(tmp_path / 'configured-secrets')

    monkeypatch.setattr(
        cfghandler, 'get_handler', lambda name: FakeConfig())

    store = get_secret_store('jellyfin')

    assert store.path == tmp_path / 'configured-secrets' / 'jellyfin.json'


def test_default_config_contains_the_secrets_path():
    yaml = YAML(typ='safe')
    with (ROOT / 'resources' / 'default-settings' / 'jukebox.default.yaml').open(
            encoding='utf-8') as stream:
        config = yaml.load(stream)

    assert config['secrets']['path'] == '../../shared/secrets'
