#!/usr/bin/env python3
# RPi-Jukebox-RFID Version 3
# Copyright (c) See file LICENSE in project root folder
"""
Migrate obsolete Jukebox configuration entries during installation.

The shared cover cache lives under ``cover_cache.path``. A
``webapp.coverart_cache_path`` setting and its cache directory are removed
before the default configuration is written.
"""

import argparse
import os
import shutil
import sys
from pathlib import Path

from ruamel.yaml import YAML


APP_ROOT = Path(__file__).resolve().parents[2] / 'src' / 'jukebox'
OLD_COVER_CACHE_KEY = 'coverart_cache_path'
DEFAULT_OLD_COVER_CACHE = '../../src/webapp/build/cover-cache'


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


def _resolve(base, value):
    path = Path(str(value)).expanduser()
    if not path.is_absolute():
        path = base / path
    return path


def _is_protected(path, app_root):
    resolved = path.resolve()
    root = app_root.resolve()
    return (
        resolved == Path(resolved.anchor)
        or resolved == root
        or resolved in root.parents
    )


def _delete_old_cache(path, app_root, stderr):
    if not (path.exists() or path.is_symlink()):
        return
    if _is_protected(path, app_root):
        print(
            f'WARNING: Refusing to delete protected path {path}', file=stderr)
        return
    try:
        if path.is_symlink() or path.is_file():
            path.unlink()
        elif path.is_dir():
            shutil.rmtree(path)
    except OSError as error:
        print(
            f'WARNING: Could not delete the old cover cache {path}: {error}',
            file=stderr)


def _configured_old_path(config_path):
    if not config_path.is_file():
        return None
    data = _load(config_path)
    webapp = data.get('webapp')
    if not isinstance(webapp, dict) or OLD_COVER_CACHE_KEY not in webapp:
        return None
    old_path = webapp.pop(OLD_COVER_CACHE_KEY)
    _store(config_path, data)
    return str(old_path) if old_path else None


def migrate_cover_cache(config_path, app_root=APP_ROOT, stderr=sys.stderr):
    """Remove the old cover-cache setting and its cache directory."""
    config_path = Path(config_path)
    old_path = _configured_old_path(config_path)
    targets = []
    if old_path:
        targets.append(_resolve(app_root, old_path))
    targets.append(_resolve(app_root, DEFAULT_OLD_COVER_CACHE))
    seen = set()
    for target in targets:
        resolved = target.resolve(strict=False)
        if resolved in seen:
            continue
        seen.add(resolved)
        _delete_old_cache(target, app_root, stderr)


def main(argv=None):
    parser = argparse.ArgumentParser(
        description='Migrate obsolete Jukebox configuration entries')
    parser.add_argument('--config', required=True)
    args = parser.parse_args(argv)
    try:
        migrate_cover_cache(args.config)
    except (OSError, ValueError) as error:
        print(f'ERROR: Could not migrate {args.config}: {error}',
              file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
