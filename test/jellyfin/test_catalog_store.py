import sqlite3

import pytest

from components.jellyfin.catalog_store import (
    JellyfinCatalogStore,
    SCHEMA_VERSION,
)


HOST = 'http://jellyfin.local:8096'
USER_ID = 'user-1'


def make_store(tmp_path):
    return JellyfinCatalogStore(tmp_path / 'catalog.sqlite')


def album(item_id, **overrides):
    item = {
        'Id': item_id,
        'Name': f'Album {item_id}',
        'AlbumArtist': 'Artist',
        'ImageTags': {'Primary': f'tag-{item_id}'},
    }
    item.update(overrides)
    return item


def test_save_and_load_round_trip_preserves_order(tmp_path):
    store = make_store(tmp_path)
    albums = [album('album-1'), album('album-2')]

    store.save(HOST, USER_ID, albums)

    assert store.load(HOST, USER_ID) == albums


def test_load_requires_matching_host_and_user(tmp_path):
    store = make_store(tmp_path)
    store.save(HOST, USER_ID, [album('album-1')])

    assert store.load('http://other:8096', USER_ID) == []
    assert store.load(HOST, 'other-user') == []
    assert store.load('', USER_ID) == []


def test_load_requires_the_current_schema_version(tmp_path):
    store = make_store(tmp_path)
    store.save(HOST, USER_ID, [album('album-1')])
    connection = sqlite3.connect(store.path)
    try:
        connection.execute(
            'UPDATE meta SET value = ? WHERE key = ?',
            ('999', 'schema_version'))
        connection.commit()
    finally:
        connection.close()

    assert store.load(HOST, USER_ID) == []

    store.save(HOST, USER_ID, [album('album-2')])
    assert store.load(HOST, USER_ID) == [album('album-2')]
    connection = sqlite3.connect(store.path)
    try:
        meta = dict(connection.execute('SELECT key, value FROM meta'))
    finally:
        connection.close()
    assert meta['schema_version'] == str(SCHEMA_VERSION)


def test_save_replaces_the_previous_catalog(tmp_path):
    store = make_store(tmp_path)
    store.save(HOST, USER_ID, [album('album-1'), album('album-2')])

    store.save(HOST, USER_ID, [album('album-2')])

    assert store.load(HOST, USER_ID) == [album('album-2')]


def test_failed_save_keeps_the_previous_catalog(tmp_path):
    store = make_store(tmp_path)
    original = [album('album-1')]
    store.save(HOST, USER_ID, original)

    bad = album('album-2')
    bad['not_serializable'] = object()
    with pytest.raises(TypeError):
        store.save(HOST, USER_ID, [bad])

    assert store.load(HOST, USER_ID) == original


def test_missing_store_returns_an_empty_catalog(tmp_path):
    store = make_store(tmp_path)

    assert store.load(HOST, USER_ID) == []


def test_corrupt_store_returns_an_empty_catalog(tmp_path):
    store = make_store(tmp_path)
    store.path.write_bytes(b'not a sqlite database')

    assert store.load(HOST, USER_ID) == []


def test_save_creates_the_parent_directory(tmp_path):
    store = JellyfinCatalogStore(
        tmp_path / 'cache' / 'jellyfin' / 'catalog.sqlite')

    store.save(HOST, USER_ID, [album('album-1')])

    assert store.load(HOST, USER_ID) == [album('album-1')]


def test_save_requires_identity(tmp_path):
    store = make_store(tmp_path)

    with pytest.raises(ValueError):
        store.save('', USER_ID, [album('album-1')])
    with pytest.raises(ValueError):
        store.save(HOST, '', [album('album-1')])
