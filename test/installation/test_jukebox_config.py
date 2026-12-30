"""Tests for the obsolete cover-cache configuration migration."""

import importlib.util
from pathlib import Path

from ruamel.yaml import YAML


ROOT = Path(__file__).resolve().parents[2]
HELPER = ROOT / 'installation' / 'helpers' / 'jukebox_config.py'
SPEC = importlib.util.spec_from_file_location('jukebox_config', HELPER)
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


def write_config(path, old_path=None):
    text = (
        '# Keep this comment\n'
        'webapp:\n'
        '  show_covers: true\n'
    )
    if old_path is not None:
        text += f'  coverart_cache_path: {old_path}\n'
    text += (
        'display:\n'
        '  backlight_device: ""\n'
    )
    path.write_text(text, encoding='utf-8')


def read_config(path):
    yaml = YAML(typ='safe')
    with path.open(encoding='utf-8') as stream:
        return yaml.load(stream)


def install_tree(tmp_path):
    app_root = tmp_path / 'install' / 'src' / 'jukebox'
    app_root.mkdir(parents=True)
    return app_root


def test_migrate_removes_the_key_and_both_old_cache_directories(tmp_path):
    app_root = install_tree(tmp_path)
    configured = tmp_path / 'install' / 'shared' / 'old-covers'
    configured.mkdir(parents=True)
    (configured / 'cover-abc.jpg').write_bytes(b'old cover')
    default = (tmp_path / 'install' / 'src' / 'webapp' / 'build'
               / 'cover-cache')
    default.mkdir(parents=True)
    (default / 'cover-def.jpg').write_bytes(b'old cover')
    config_path = tmp_path / 'jukebox.yaml'
    write_config(config_path, '../../shared/old-covers')

    MODULE.migrate_cover_cache(config_path, app_root=app_root)

    data = read_config(config_path)
    assert 'coverart_cache_path' not in data['webapp']
    assert data['webapp']['show_covers'] is True
    assert data['display']['backlight_device'] == ''
    assert 'Keep this comment' in config_path.read_text(encoding='utf-8')
    assert not configured.exists()
    assert not default.exists()


def test_migrate_deletes_the_default_cache_without_the_old_key(tmp_path):
    app_root = install_tree(tmp_path)
    default = (tmp_path / 'install' / 'src' / 'webapp' / 'build'
               / 'cover-cache')
    default.mkdir(parents=True)
    (default / 'cover-abc.jpg').write_bytes(b'old cover')
    config_path = tmp_path / 'jukebox.yaml'
    write_config(config_path)
    before = config_path.read_text(encoding='utf-8')

    MODULE.migrate_cover_cache(config_path, app_root=app_root)

    assert config_path.read_text(encoding='utf-8') == before
    assert not default.exists()


def test_migrate_without_a_config_file_still_removes_the_old_cache(tmp_path):
    app_root = install_tree(tmp_path)
    default = (tmp_path / 'install' / 'src' / 'webapp' / 'build'
               / 'cover-cache')
    default.mkdir(parents=True)
    (default / 'cover-abc.jpg').write_bytes(b'old cover')

    MODULE.migrate_cover_cache(tmp_path / 'missing.yaml', app_root=app_root)

    assert not default.exists()


def test_migrate_refuses_to_delete_the_installation_root(tmp_path):
    app_root = install_tree(tmp_path)
    keep = app_root / 'marker.txt'
    keep.write_text('keep', encoding='utf-8')
    config_path = tmp_path / 'jukebox.yaml'
    write_config(config_path, '.')
    stderr = tmp_path / 'stderr.txt'

    with stderr.open('w', encoding='utf-8') as error_stream:
        MODULE.migrate_cover_cache(
            config_path, app_root=app_root, stderr=error_stream)

    assert keep.read_text(encoding='utf-8') == 'keep'
    assert 'Refusing to delete protected path' in stderr.read_text(
        encoding='utf-8')
    data = read_config(config_path)
    assert 'coverart_cache_path' not in data['webapp']


def test_shipped_configuration_and_docker_drop_the_old_cover_cache():
    default = (
        ROOT / 'resources' / 'default-settings' / 'jukebox.default.yaml'
    ).read_text(encoding='utf-8')
    compose = (ROOT / 'docker' / 'docker-compose.yml').read_text(
        encoding='utf-8')

    assert 'coverart_cache_path' not in default
    assert 'cover-cache' not in compose
