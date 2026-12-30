"""SQLite persistence for the Jellyfin album catalog."""

import json
import logging
import sqlite3
import threading
import time
from pathlib import Path


SCHEMA_VERSION = 1
logger = logging.getLogger('jb.player.jellyfin')


class JellyfinCatalogStore:
    """Persist one server/user's album catalog between daemon restarts."""

    def __init__(self, path):
        self.path = Path(path).expanduser()
        self._lock = threading.RLock()

    def load(self, host, user_id):
        """Return the stored albums for this host and user, or an empty list."""
        if not host or not user_id:
            return []
        with self._lock:
            try:
                connection = sqlite3.connect(self.path)
            except sqlite3.Error as error:
                logger.warning(
                    'Could not open Jellyfin catalog store %s: %s',
                    self.path, error)
                return []
            try:
                with connection:
                    self._ensure_schema(connection)
                    meta = dict(connection.execute(
                        'SELECT key, value FROM meta').fetchall())
                    if (meta.get('schema_version') != str(SCHEMA_VERSION)
                            or meta.get('host') != str(host)
                            or meta.get('user_id') != str(user_id)):
                        return []
                    rows = connection.execute(
                        'SELECT payload FROM albums ORDER BY rowid').fetchall()
                albums = []
                for (payload,) in rows:
                    try:
                        album = json.loads(payload)
                    except (TypeError, ValueError):
                        continue
                    if isinstance(album, dict):
                        albums.append(album)
                return albums
            except sqlite3.Error as error:
                logger.warning(
                    'Could not read Jellyfin catalog store %s: %s',
                    self.path, error)
                return []
            finally:
                connection.close()

    def save(self, host, user_id, albums):
        """Replace the stored catalog for this host and user atomically."""
        if not host or not user_id:
            raise ValueError('Catalog identity requires a host and a user id')
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._lock:
            connection = sqlite3.connect(self.path)
            try:
                with connection:
                    self._ensure_schema(connection)
                    connection.execute('DELETE FROM albums')
                    now = int(time.time())
                    for album in albums:
                        if not isinstance(album, dict):
                            continue
                        item_id = album.get('Id')
                        if not item_id:
                            continue
                        image_tags = album.get('ImageTags') or {}
                        image_tag = (image_tags.get('Primary', '')
                                     if isinstance(image_tags, dict) else '')
                        payload = json.dumps(
                            album, ensure_ascii=False, separators=(',', ':'))
                        connection.execute(
                            'INSERT OR REPLACE INTO albums '
                            '(item_id, payload, image_tag, last_seen) '
                            'VALUES (?, ?, ?, ?)',
                            (str(item_id), payload, str(image_tag or ''),
                             now))
                    meta = {
                        'schema_version': str(SCHEMA_VERSION),
                        'host': str(host),
                        'user_id': str(user_id),
                        'last_sync': str(time.time()),
                    }
                    for key, value in meta.items():
                        connection.execute(
                            'INSERT OR REPLACE INTO meta (key, value) '
                            'VALUES (?, ?)', (key, value))
            except sqlite3.Error:
                logger.exception(
                    'Could not write Jellyfin catalog store %s', self.path)
                raise
            finally:
                connection.close()

    @staticmethod
    def _ensure_schema(connection):
        connection.execute(
            'CREATE TABLE IF NOT EXISTS meta ('
            'key TEXT PRIMARY KEY, value TEXT NOT NULL)')
        connection.execute(
            'CREATE TABLE IF NOT EXISTS albums ('
            'item_id TEXT PRIMARY KEY, '
            'payload TEXT NOT NULL, '
            'image_tag TEXT, '
            'last_seen INTEGER NOT NULL)')
