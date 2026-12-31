"""SQLite index and file layout of the Jellyfin offline store.

The store manages one offline root: the index file, the finished track files
and the partial downloads. It never contacts Jellyfin; the download manager
and the stream proxy use it to persist and look up offline content.
"""

import hashlib
import json
import logging
import os
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path


logger = logging.getLogger('jb.player.jellyfin')

SCHEMA_VERSION = 1
TRACK_STATES = (
    'queued', 'downloading', 'complete', 'stale', 'error', 'orphaned')
PLAYABLE_STATES = ('complete', 'stale')
REQUEST_STATES = (
    'preparing', 'awaiting_confirmation', 'queued', 'running',
    'complete', 'error', 'cancelled')
ACTIVE_REQUEST_STATES = (
    'preparing', 'awaiting_confirmation', 'queued', 'running')

#: Audio content types mapped to the extension used for the offline file.
CONTENT_TYPE_EXTENSIONS = {
    'audio/mpeg': 'mp3',
    'audio/mp3': 'mp3',
    'audio/flac': 'flac',
    'audio/x-flac': 'flac',
    'audio/ogg': 'ogg',
    'audio/vorbis': 'ogg',
    'audio/mp4': 'm4a',
    'audio/x-m4a': 'm4a',
    'audio/aac': 'aac',
    'audio/wav': 'wav',
    'audio/x-wav': 'wav',
    'audio/webm': 'webm',
    'audio/opus': 'opus',
}
CONTAINER_EXTENSIONS = {
    'mp3': 'mp3',
    'flac': 'flac',
    'ogg': 'ogg',
    'oga': 'ogg',
    'm4a': 'm4a',
    'mp4': 'm4a',
    'aac': 'aac',
    'wav': 'wav',
    'webm': 'webm',
    'opus': 'opus',
}


def _extension_from_values(content_type, container):
    normalized = str(content_type or '').split(';', 1)[0].strip().lower()
    if normalized in CONTENT_TYPE_EXTENSIONS:
        return CONTENT_TYPE_EXTENSIONS[normalized]
    container_name = str(container or '').strip().lower().lstrip('.')
    return CONTAINER_EXTENSIONS.get(container_name, 'bin')


def file_extension(content_type='', container=''):
    """Return the file extension for an audio type or container."""
    return _extension_from_values(content_type, container)


def partial_file_name(track_id):
    """Return the file name of a partial download for ``track_id``."""
    return f'{hashlib.sha256(str(track_id).encode("utf-8")).hexdigest()}.part'


def track_file_name(track_id, content_type='', container=''):
    """Return the file name of the finished download for ``track_id``."""
    return (f'{hashlib.sha256(str(track_id).encode("utf-8")).hexdigest()}.'
            f'{file_extension(content_type, container)}')


def _canonical_hash(payload):
    encoded = json.dumps(
        payload, sort_keys=True, separators=(',', ':'),
        ensure_ascii=False).encode('utf-8')
    return hashlib.sha256(encoded).hexdigest()


def track_fingerprint(item):
    """Return the fingerprint of an Audio item DTO.

    The fingerprint covers the fields the server can change for the same item
    id: the item etag, container, runtime and the media source details.
    """
    item = item if isinstance(item, dict) else {}
    sources = []
    for source in item.get('MediaSources') or []:
        if not isinstance(source, dict):
            continue
        sources.append({
            'size': source.get('Size'),
            'etag': source.get('ETag') or source.get('Etag') or '',
            'container': source.get('Container') or '',
            'runtime_ticks': source.get('RunTimeTicks'),
        })
    payload = {
        'etag': item.get('Etag') or item.get('ETag') or '',
        'container': item.get('Container') or '',
        'runtime_ticks': item.get('RunTimeTicks'),
        'media_sources': sources,
    }
    return _canonical_hash(payload)


def album_fingerprint(item):
    """Return the fingerprint of a MusicAlbum item DTO."""
    item = item if isinstance(item, dict) else {}
    image_tags = item.get('ImageTags') if isinstance(
        item.get('ImageTags'), dict) else {}
    payload = {
        'etag': item.get('Etag') or item.get('ETag') or '',
        'primary_image_tag': str(image_tags.get('Primary') or ''),
        'name': item.get('Name') or '',
        'album_artist': item.get('AlbumArtist') or '',
        'production_year': item.get('ProductionYear'),
    }
    return _canonical_hash(payload)


def media_source_size(item):
    """Return the advertised track size from its DTO, if any."""
    for source in (item or {}).get('MediaSources') or []:
        if not isinstance(source, dict):
            continue
        size = source.get('Size')
        if isinstance(size, (int, float)) and size >= 0:
            return int(size)
    return None


def media_source_etag(item):
    """Return a media source etag usable for ``If-Range``, if any."""
    for source in (item or {}).get('MediaSources') or []:
        if not isinstance(source, dict):
            continue
        etag = source.get('ETag') or source.get('Etag')
        if etag:
            return str(etag)
    etag = (item or {}).get('Etag') or (item or {}).get('ETag')
    return str(etag) if etag else None


class OfflineStore:
    """Persist offline tracks, albums and download requests in one directory."""

    def __init__(self, root, *, host='', user_id='', username=''):
        self.root = Path(root).expanduser()
        self.files_dir = self.root / 'files'
        self.partial_dir = self.root / 'partial'
        self.index_path = self.root / 'index.sqlite'
        self._lock = threading.RLock()
        self._files_lock = threading.Lock()
        self._files_index = None
        self._identity = {
            'host': str(host or ''),
            'user_id': str(user_id or ''),
            'username': str(username or ''),
        }
        self._identity_ok = True
        self._prepare_storage()
        if host:
            self.bind_identity(host, user_id, username)
        elif not self._stored_identity():
            # A brand-new store has no identity to contradict yet.
            self._identity_ok = True

    # ------------------------------------------------------------------
    # Storage setup and SQLite helpers
    # ------------------------------------------------------------------

    @contextmanager
    def _db(self):
        connection = sqlite3.connect(self.index_path, timeout=5.0)
        connection.row_factory = sqlite3.Row
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    @staticmethod
    def _ensure_schema(connection):
        connection.execute(
            'CREATE TABLE IF NOT EXISTS meta ('
            'key TEXT PRIMARY KEY, value TEXT NOT NULL)')
        connection.execute(
            'CREATE TABLE IF NOT EXISTS albums ('
            'album_id TEXT PRIMARY KEY, '
            'metadata_json TEXT NOT NULL, '
            'fingerprint TEXT, '
            'updated_at REAL NOT NULL)')
        connection.execute(
            'CREATE TABLE IF NOT EXISTS tracks ('
            'track_id TEXT PRIMARY KEY, '
            'album_id TEXT, '
            'metadata_json TEXT NOT NULL, '
            'file_name TEXT, '
            'content_type TEXT, '
            'size_bytes INTEGER, '
            'expected_bytes INTEGER, '
            'fingerprint TEXT, '
            'state TEXT NOT NULL, '
            'error TEXT, '
            'updated_at REAL NOT NULL, '
            'downloaded_at REAL)')
        connection.execute(
            'CREATE TABLE IF NOT EXISTS requests ('
            'id INTEGER PRIMARY KEY, '
            'kind TEXT NOT NULL, '
            'target TEXT, '
            'priority INTEGER NOT NULL, '
            'state TEXT NOT NULL, '
            'total_items INTEGER NOT NULL DEFAULT 0, '
            'done_items INTEGER NOT NULL DEFAULT 0, '
            'total_bytes INTEGER, '
            'created_at REAL NOT NULL, '
            'started_at REAL, '
            'finished_at REAL, '
            'error TEXT)')
        connection.execute(
            'CREATE TABLE IF NOT EXISTS request_items ('
            'request_id INTEGER NOT NULL, '
            'track_id TEXT NOT NULL, '
            'state TEXT NOT NULL, '
            'error TEXT, '
            'PRIMARY KEY (request_id, track_id))')
        connection.execute(
            'CREATE INDEX IF NOT EXISTS tracks_album_id ON tracks(album_id)')
        # The status and byte totals are read every second. This covering
        # index answers both aggregates without scanning the track metadata.
        connection.execute(
            'CREATE INDEX IF NOT EXISTS tracks_state_size '
            'ON tracks(state, size_bytes)')
        connection.execute(
            'CREATE TABLE IF NOT EXISTS revision ('
            'name TEXT PRIMARY KEY, value INTEGER NOT NULL)')
        connection.execute(
            "INSERT OR IGNORE INTO revision (name, value) "
            "VALUES ('album_fields', 0)")
        for table in ('tracks', 'albums'):
            for operation in ('INSERT', 'UPDATE', 'DELETE'):
                connection.execute(
                    f'CREATE TRIGGER IF NOT EXISTS {table}_revision_'
                    f'{operation.lower()} AFTER {operation} ON {table} '
                    'BEGIN '
                    "UPDATE revision SET value = value + 1 "
                    "WHERE name = 'album_fields'; "
                    'END')

    @staticmethod
    def _secure_directory(path):
        path.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(path, 0o700)
        except OSError:
            logger.debug("Could not set permissions on %s", path)

    @staticmethod
    def _secure_file(path):
        try:
            os.chmod(path, 0o600)
        except OSError:
            logger.debug("Could not set permissions on %s", path)

    def _prepare_storage(self):
        self._secure_directory(self.root)
        self._secure_directory(self.files_dir)
        self._secure_directory(self.partial_dir)
        try:
            with self._lock, self._db() as connection:
                self._ensure_schema(connection)
        except sqlite3.OperationalError:
            # A transient lock is not evidence of a damaged index; let it
            # propagate and retry on the next caller instead of deleting
            # the user's offline metadata.
            raise
        except sqlite3.DatabaseError as error:
            logger.warning(
                "Offline index %s is unreadable (%s); recreating it",
                self.index_path, error)
            for suffix in ('', '-wal', '-shm', '-journal'):
                try:
                    Path(f'{self.index_path}{suffix}').unlink()
                except FileNotFoundError:
                    pass
            with self._lock, self._db() as connection:
                self._ensure_schema(connection)
        self._secure_file(self.index_path)
        with self._lock:
            with self._db() as connection:
                version = connection.execute(
                    "SELECT value FROM meta WHERE key = 'schema_version'"
                ).fetchone()
                if version is not None and version['value'] != str(
                        SCHEMA_VERSION):
                    logger.warning(
                        "Offline index %s has schema version %s; rebuilding "
                        "the index", self.index_path, version['value'])
                    for table in ('request_items', 'requests', 'tracks',
                                  'albums', 'meta'):
                        connection.execute(f'DELETE FROM {table}')
                connection.execute(
                    "INSERT OR REPLACE INTO meta (key, value) VALUES "
                    "('schema_version', ?)", (str(SCHEMA_VERSION),))
                self._reconcile(connection)

    def _reconcile(self, connection):
        now = time.time()
        connection.execute(
            "UPDATE tracks SET state = 'queued', updated_at = ? "
            "WHERE state = 'downloading'", (now,))
        rows = connection.execute(
            "SELECT * FROM tracks WHERE state = 'complete'").fetchall()
        for row in rows:
            path = self._track_path(row)
            if path is None or not path.is_file():
                connection.execute(
                    "UPDATE tracks SET state = 'error', "
                    "error = 'file_missing', updated_at = ? "
                    "WHERE track_id = ?", (now, row['track_id']))
        rows = connection.execute(
            "SELECT * FROM tracks WHERE state IN "
            "('queued', 'downloading', 'error')").fetchall()
        for row in rows:
            path = self._find_final_file(row['track_id'], row['file_name'])
            if path is None:
                continue
            expected = row['expected_bytes']
            if expected is None:
                expected = row['size_bytes']
            if expected is not None and path.stat().st_size != expected:
                continue
            metadata = self._decode_metadata(row['metadata_json'])
            if (row['fingerprint']
                    and row['fingerprint'] != track_fingerprint(metadata)):
                continue
            connection.execute(
                "UPDATE tracks SET state = 'complete', error = NULL, "
                "file_name = ?, size_bytes = ?, downloaded_at = ?, "
                "updated_at = ? WHERE track_id = ?",
                (path.name, path.stat().st_size, now, now, row['track_id']))
        connection.execute(
            "UPDATE requests SET state = 'queued' WHERE state = 'running'")
        connection.execute(
            "UPDATE request_items SET state = 'queued', error = NULL "
            "WHERE state = 'downloading'")

    # ------------------------------------------------------------------
    # Identity binding
    # ------------------------------------------------------------------

    def _stored_identity(self):
        with self._db() as connection:
            meta = dict(connection.execute(
                'SELECT key, value FROM meta').fetchall())
        if not meta.get('server_host'):
            return None
        return {
            'host': meta.get('server_host', ''),
            'user_id': meta.get('user_id', ''),
            'username': meta.get('username', ''),
        }

    @property
    def identity_ok(self):
        """Return whether the stored identity matches the bound identity."""
        return bool(self._identity_ok)

    @property
    def identity(self):
        """Return the currently bound identity."""
        return dict(self._identity)

    def stored_identity(self):
        """Return the identity stored in the index, if any."""
        with self._lock:
            return self._stored_identity()

    def bind_identity(self, host, user_id='', username=''):
        """Bind the store to a host and user; return whether it matches.

        The first binding writes the identity into the index. A later binding
        that contradicts an already stored identity keeps the files and the
        index but marks the store as not usable for playback.
        """
        host = str(host or '')
        user_id = str(user_id or '')
        username = str(username or '')
        if not host:
            return self._identity_ok
        self._identity = {
            'host': host, 'user_id': user_id, 'username': username}
        with self._lock:
            stored = self._stored_identity()
            if stored is None:
                with self._db() as connection:
                    connection.execute(
                        "INSERT OR REPLACE INTO meta (key, value) VALUES "
                        "('server_host', ?)", (host,))
                    connection.execute(
                        "INSERT OR REPLACE INTO meta (key, value) VALUES "
                        "('user_id', ?)", (user_id,))
                    connection.execute(
                        "INSERT OR REPLACE INTO meta (key, value) VALUES "
                        "('username', ?)", (username,))
                self._identity_ok = True
                return True
            host_ok = stored.get('host') == host
            user_ok = (
                (bool(stored.get('user_id')) and bool(user_id)
                 and stored.get('user_id') == user_id)
                or (bool(stored.get('username')) and bool(username)
                    and stored.get('username') == username)
                or (not stored.get('user_id') and not stored.get('username')))
            ok = host_ok and user_ok
            self._identity_ok = ok
            if ok:
                # Fill in information that was unknown at the first binding.
                with self._db() as connection:
                    if user_id and not stored.get('user_id'):
                        connection.execute(
                            "INSERT OR REPLACE INTO meta (key, value) "
                            "VALUES ('user_id', ?)", (user_id,))
                    if username and not stored.get('username'):
                        connection.execute(
                            "INSERT OR REPLACE INTO meta (key, value) "
                            "VALUES ('username', ?)", (username,))
            return ok

    # ------------------------------------------------------------------
    # File paths
    # ------------------------------------------------------------------

    def _track_path(self, row):
        file_name = row['file_name']
        if not file_name:
            return None
        path = self.files_dir / Path(str(file_name)).name
        return path

    @staticmethod
    def _track_hash(track_id):
        return hashlib.sha256(str(track_id).encode('utf-8')).hexdigest()

    def _scan_final_files(self):
        index = {}
        try:
            with os.scandir(self.files_dir) as entries:
                for entry in entries:
                    try:
                        if not entry.is_file():
                            continue
                    except OSError:
                        continue
                    index.setdefault(
                        entry.name.split('.', 1)[0], Path(entry.path))
        except OSError:
            pass
        return index

    def _cached_final_file(self, track_id):
        key = self._track_hash(track_id)
        with self._files_lock:
            if self._files_index is None:
                self._files_index = self._scan_final_files()
            return self._files_index.get(key)

    def _remember_final_file(self, track_id, path):
        with self._files_lock:
            if self._files_index is not None:
                self._files_index[self._track_hash(track_id)] = Path(path)

    def _forget_final_file(self, track_id):
        with self._files_lock:
            if self._files_index is not None:
                self._files_index.pop(self._track_hash(track_id), None)

    def _find_final_file(self, track_id, file_name=None):
        if file_name:
            candidate = self.files_dir / Path(str(file_name)).name
            if candidate.is_file():
                return candidate
        path = self._cached_final_file(track_id)
        if path is not None and path.is_file():
            return path
        if path is not None:
            self._forget_final_file(track_id)
        return None

    def final_file(self, track_id):
        """Return the existing finished file of a track, if any."""
        with self._lock:
            row = self._load_track_row(track_id)
            if row is None:
                return None
            return self._find_final_file(track_id, row['file_name'])

    def partial_path(self, track_id):
        """Return the partial download path of a track."""
        return self.partial_dir / partial_file_name(track_id)

    def final_path(self, track_id, content_type='', container=''):
        """Return the final path for a track download."""
        return self.files_dir / track_file_name(
            track_id, content_type, container)

    # ------------------------------------------------------------------
    # Albums and tracks
    # ------------------------------------------------------------------

    @staticmethod
    def _decode_metadata(payload):
        try:
            data = json.loads(payload)
        except (TypeError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def upsert_album(self, album_id, metadata, fingerprint=None):
        """Store or update album metadata."""
        if not album_id:
            return
        album_id = str(album_id)
        fingerprint = (fingerprint if fingerprint is not None
                       else album_fingerprint(metadata))
        payload = json.dumps(
            metadata or {}, ensure_ascii=False, separators=(',', ':'))
        now = time.time()
        with self._lock, self._db() as connection:
            connection.execute(
                'INSERT OR REPLACE INTO albums '
                '(album_id, metadata_json, fingerprint, updated_at) '
                'VALUES (?, ?, ?, ?)',
                (album_id, payload, str(fingerprint or ''), now))
        self._secure_file(self.index_path)

    def get_album(self, album_id):
        """Return one album row with its decoded metadata, or None."""
        with self._lock:
            with self._db() as connection:
                row = connection.execute(
                    'SELECT * FROM albums WHERE album_id = ?',
                    (str(album_id),)).fetchone()
        if row is None:
            return None
        album = dict(row)
        album['metadata'] = self._decode_metadata(album['metadata_json'])
        return album

    def list_albums(self):
        """Return all stored albums with decoded metadata."""
        with self._lock:
            with self._db() as connection:
                rows = connection.execute(
                    'SELECT * FROM albums ORDER BY rowid').fetchall()
        albums = []
        for row in rows:
            album = dict(row)
            album['metadata'] = self._decode_metadata(album['metadata_json'])
            albums.append(album)
        return albums

    def upsert_track(self, track_id, album_id, metadata, *,
                     fingerprint=None, expected_bytes=None,
                     state='queued'):
        """Store or update track metadata and its expected state."""
        if not track_id:
            return
        track_id = str(track_id)
        fingerprint = (fingerprint if fingerprint is not None
                       else track_fingerprint(metadata))
        if expected_bytes is None:
            expected_bytes = media_source_size(metadata)
        payload = json.dumps(
            metadata or {}, ensure_ascii=False, separators=(',', ':'))
        now = time.time()
        with self._lock, self._db() as connection:
            existing = connection.execute(
                'SELECT * FROM tracks WHERE track_id = ?',
                (track_id,)).fetchone()
            if existing is None:
                connection.execute(
                    'INSERT INTO tracks '
                    '(track_id, album_id, metadata_json, file_name, '
                    'content_type, size_bytes, expected_bytes, fingerprint, '
                    'state, error, updated_at, downloaded_at) '
                    'VALUES (?, ?, ?, NULL, NULL, NULL, ?, ?, ?, NULL, ?, '
                    'NULL)',
                    (track_id, str(album_id or ''), payload, expected_bytes,
                     str(fingerprint or ''), state, now))
            else:
                connection.execute(
                    'UPDATE tracks SET album_id = ?, metadata_json = ?, '
                    'expected_bytes = ?, fingerprint = ?, updated_at = ? '
                    'WHERE track_id = ?',
                    (str(album_id or ''), payload, expected_bytes,
                     str(fingerprint or ''), now, track_id))

    def update_track_metadata(self, track_id, album_id, metadata, *,
                              fingerprint=None, expected_bytes=None):
        """Update metadata without changing the current state or file."""
        if not track_id:
            return
        track_id = str(track_id)
        fingerprint = (fingerprint if fingerprint is not None
                       else track_fingerprint(metadata))
        if expected_bytes is None:
            expected_bytes = media_source_size(metadata)
        payload = json.dumps(
            metadata or {}, ensure_ascii=False, separators=(',', ':'))
        with self._lock, self._db() as connection:
            connection.execute(
                'UPDATE tracks SET album_id = ?, metadata_json = ?, '
                'expected_bytes = ?, fingerprint = ?, updated_at = ? '
                'WHERE track_id = ?',
                (str(album_id or ''), payload, expected_bytes,
                 str(fingerprint or ''), time.time(), track_id))

    def get_track(self, track_id):
        """Return one track row with its decoded metadata, or None."""
        with self._lock:
            row = self._load_track_row(track_id)
            if row is None:
                return None
            track = dict(row)
            track['metadata'] = self._decode_metadata(track['metadata_json'])
            return track

    def _load_track_row(self, track_id):
        with self._db() as connection:
            return connection.execute(
                'SELECT * FROM tracks WHERE track_id = ?',
                (str(track_id),)).fetchone()

    def list_tracks(self, album_id=None, states=None):
        """Return track rows with decoded metadata, optionally filtered."""
        query = 'SELECT * FROM tracks'
        params = []
        clauses = []
        if album_id is not None:
            clauses.append('album_id = ?')
            params.append(str(album_id))
        if states:
            placeholders = ', '.join('?' for _ in states)
            clauses.append(f'state IN ({placeholders})')
            params.extend(states)
        if clauses:
            query += ' WHERE ' + ' AND '.join(clauses)
        query += ' ORDER BY rowid'
        with self._lock:
            with self._db() as connection:
                rows = connection.execute(query, params).fetchall()
        tracks = []
        for row in rows:
            track = dict(row)
            track['metadata'] = self._decode_metadata(track['metadata_json'])
            tracks.append(track)
        return tracks

    def list_track_state_rows(self, album_id=None):
        """Return track state rows without decoding their metadata."""
        query = (
            'SELECT track_id, album_id, state, size_bytes, file_name '
            'FROM tracks')
        params = []
        if album_id is not None:
            query += ' WHERE album_id = ?'
            params.append(str(album_id))
        query += ' ORDER BY rowid'
        with self._lock:
            with self._db() as connection:
                rows = connection.execute(query, params).fetchall()
        return [dict(row) for row in rows]

    def set_track_state(self, track_id, state, error=None, **fields):
        """Set a track state and optionally additional columns."""
        if state not in TRACK_STATES:
            raise ValueError(f'Unknown offline track state: {state}')
        columns = ['state = ?', 'error = ?', 'updated_at = ?']
        params = [state, error, time.time()]
        allowed = {
            'file_name', 'content_type', 'size_bytes', 'expected_bytes',
            'fingerprint', 'downloaded_at'}
        for key, value in fields.items():
            if key not in allowed:
                raise ValueError(f'Unknown offline track column: {key}')
            columns.append(f'{key} = ?')
            params.append(value)
        params.append(str(track_id))
        with self._lock, self._db() as connection:
            connection.execute(
                f"UPDATE tracks SET {', '.join(columns)} "
                'WHERE track_id = ?', params)

    def mark_track_complete(self, track_id, file_name, content_type,
                            size_bytes, fingerprint=None):
        """Mark a track as complete after its final file was renamed."""
        now = time.time()
        with self._lock, self._db() as connection:
            if fingerprint is None:
                connection.execute(
                    'UPDATE tracks SET state = ?, error = NULL, '
                    'file_name = ?, content_type = ?, size_bytes = ?, '
                    'downloaded_at = ?, updated_at = ? WHERE track_id = ?',
                    ('complete', file_name, content_type, size_bytes, now,
                     now, str(track_id)))
            else:
                connection.execute(
                    'UPDATE tracks SET state = ?, error = NULL, '
                    'file_name = ?, content_type = ?, size_bytes = ?, '
                    'fingerprint = ?, downloaded_at = ?, updated_at = ? '
                    'WHERE track_id = ?',
                    ('complete', file_name, content_type, size_bytes,
                     str(fingerprint), now, now, str(track_id)))
        self._remember_final_file(track_id, self.files_dir / file_name)

    def remove_track(self, track_id):
        """Delete a track row and its files; return whether it existed."""
        with self._lock:
            row = self._load_track_row(track_id)
            if row is None:
                return False
            for path in (
                    self._track_path(row),
                    self.partial_path(track_id)):
                if path is not None:
                    try:
                        path.unlink()
                    except FileNotFoundError:
                        pass
                    except OSError as error:
                        logger.warning(
                            "Could not remove offline file %s: %s",
                            path, error)
            final = self._find_final_file(track_id)
            if final is not None:
                try:
                    final.unlink()
                except OSError as error:
                    logger.warning(
                        "Could not remove offline file %s: %s", final, error)
            self._forget_final_file(track_id)
            with self._db() as connection:
                connection.execute(
                    'DELETE FROM tracks WHERE track_id = ?', (str(track_id),))
            return True

    def remove_album(self, album_id):
        """Delete an album, its tracks and their files."""
        with self._lock:
            rows = self.list_tracks(album_id=album_id)
            removed = []
            for row in rows:
                if self.remove_track(row['track_id']):
                    removed.append(row['track_id'])
            with self._db() as connection:
                connection.execute(
                    'DELETE FROM albums WHERE album_id = ?', (str(album_id),))
            return removed

    def clear(self):
        """Remove all tracks, albums, requests and their files."""
        with self._lock:
            for directory in (self.files_dir, self.partial_dir):
                if directory.is_dir():
                    for path in directory.iterdir():
                        if not path.is_file():
                            continue
                        try:
                            path.unlink()
                        except OSError as error:
                            logger.warning(
                                "Could not remove offline file %s: %s",
                                path, error)
            with self._files_lock:
                self._files_index = None
            with self._db() as connection:
                for table in ('request_items', 'requests', 'tracks',
                              'albums'):
                    connection.execute(f'DELETE FROM {table}')

    # ------------------------------------------------------------------
    # Offline playback helpers
    # ------------------------------------------------------------------

    def local_file(self, track_id):
        """Return ``(path, content_type)`` for a playable offline track."""
        if not self._identity_ok:
            return None
        track = self.get_track(track_id)
        if track is None or track['state'] not in PLAYABLE_STATES:
            return None
        path = self._find_final_file(track_id, track['file_name'])
        if path is None or not path.is_file():
            self.set_track_state(track_id, 'error', error='file_missing')
            return None
        return path, track.get('content_type') or 'application/octet-stream'

    def count_states(self):
        """Return the number of tracks per offline state."""
        counts = {state: 0 for state in TRACK_STATES}
        with self._lock:
            with self._db() as connection:
                rows = connection.execute(
                    'SELECT state, COUNT(*) AS count FROM tracks '
                    'GROUP BY state').fetchall()
        for row in rows:
            if row['state'] in counts:
                counts[row['state']] = row['count']
        return counts

    def album_fields_revision(self):
        """Return a counter that changes when albums or tracks change."""
        with self._lock:
            with self._db() as connection:
                row = connection.execute(
                    "SELECT value FROM revision "
                    "WHERE name = 'album_fields'").fetchone()
        return int(row['value']) if row is not None else 0

    def used_bytes(self):
        """Return the bytes of all playable final files."""
        with self._lock:
            with self._db() as connection:
                row = connection.execute(
                    'SELECT COALESCE(SUM(size_bytes), 0) AS total '
                    'FROM tracks WHERE state IN (?, ?)',
                    PLAYABLE_STATES).fetchone()
                missing = connection.execute(
                    'SELECT track_id, file_name FROM tracks '
                    'WHERE state IN (?, ?) AND size_bytes IS NULL',
                    PLAYABLE_STATES).fetchall()
        total = int(row['total'] or 0)
        for track in missing:
            path = self._find_final_file(
                track['track_id'], track['file_name'])
            if path is not None and path.is_file():
                try:
                    total += path.stat().st_size
                except OSError:
                    continue
        return total

    # ------------------------------------------------------------------
    # Requests
    # ------------------------------------------------------------------

    def create_request(self, kind, target=None, priority=0,
                       state='preparing', total_items=0, total_bytes=None):
        """Insert a download request and return its id."""
        if not kind:
            raise ValueError('Request kind must not be empty')
        now = time.time()
        if target is not None and not isinstance(target, str):
            target = json.dumps(target, ensure_ascii=False,
                                separators=(',', ':'))
        with self._lock, self._db() as connection:
            cursor = connection.execute(
                'INSERT INTO requests (kind, target, priority, state, '
                'total_items, done_items, total_bytes, created_at, '
                'started_at, finished_at, error) '
                "VALUES (?, ?, ?, ?, ?, 0, ?, ?, NULL, NULL, NULL)",
                (kind, target, int(priority), state, int(total_items),
                 total_bytes, now))
            return cursor.lastrowid

    def get_request(self, request_id):
        """Return one request row or None."""
        with self._lock:
            with self._db() as connection:
                row = connection.execute(
                    'SELECT * FROM requests WHERE id = ?',
                    (request_id,)).fetchone()
        return dict(row) if row is not None else None

    def list_requests(self, states=None, limit=None):
        """Return requests, newest first, optionally filtered by state."""
        query = 'SELECT * FROM requests'
        params = []
        if states:
            placeholders = ', '.join('?' for _ in states)
            query += f' WHERE state IN ({placeholders})'
            params.extend(states)
        query += ' ORDER BY id DESC'
        if limit is not None:
            query += ' LIMIT ?'
            params.append(int(limit))
        with self._lock:
            with self._db() as connection:
                rows = connection.execute(query, params).fetchall()
        return [dict(row) for row in rows]

    def update_request(self, request_id, **fields):
        """Update request columns; unknown columns are rejected."""
        allowed = {
            'kind', 'target', 'priority', 'state', 'total_items',
            'done_items', 'total_bytes', 'started_at', 'finished_at',
            'error'}
        if not fields:
            return
        columns = []
        params = []
        for key, value in fields.items():
            if key not in allowed:
                raise ValueError(f'Unknown request column: {key}')
            columns.append(f'{key} = ?')
            if key == 'target' and value is not None and not isinstance(
                    value, str):
                value = json.dumps(
                    value, ensure_ascii=False, separators=(',', ':'))
            params.append(value)
        params.append(request_id)
        with self._lock, self._db() as connection:
            connection.execute(
                f"UPDATE requests SET {', '.join(columns)} WHERE id = ?",
                params)

    def delete_request(self, request_id):
        """Delete a request and its item rows."""
        with self._lock, self._db() as connection:
            connection.execute(
                'DELETE FROM request_items WHERE request_id = ?',
                (request_id,))
            connection.execute(
                'DELETE FROM requests WHERE id = ?', (request_id,))

    def add_request_item(self, request_id, track_id, state='queued'):
        """Add or replace one track assignment of a request."""
        with self._lock, self._db() as connection:
            connection.execute(
                'INSERT OR REPLACE INTO request_items '
                '(request_id, track_id, state, error) VALUES (?, ?, ?, NULL)',
                (request_id, str(track_id), state))

    def update_request_item(self, request_id, track_id, state, error=None):
        """Set the state of one request item."""
        with self._lock, self._db() as connection:
            connection.execute(
                'UPDATE request_items SET state = ?, error = ? '
                'WHERE request_id = ? AND track_id = ?',
                (state, error, request_id, str(track_id)))

    def get_request_items(self, request_id):
        """Return all item rows of a request."""
        with self._lock:
            with self._db() as connection:
                rows = connection.execute(
                    'SELECT * FROM request_items WHERE request_id = ? '
                    'ORDER BY rowid', (request_id,)).fetchall()
        return [dict(row) for row in rows]

    def request_item_counts(self, request_id):
        """Return the item counts of a request grouped by state."""
        with self._lock:
            with self._db() as connection:
                rows = connection.execute(
                    'SELECT state, COUNT(*) AS count FROM request_items '
                    'WHERE request_id = ? GROUP BY state',
                    (request_id,)).fetchall()
        return {row['state']: int(row['count']) for row in rows}

    def queued_complete_track_files(self, request_id):
        """Return queued items whose track is already marked complete."""
        with self._lock:
            with self._db() as connection:
                rows = connection.execute(
                    'SELECT request_items.track_id AS track_id, '
                    'tracks.file_name AS file_name '
                    'FROM request_items JOIN tracks '
                    'ON tracks.track_id = request_items.track_id '
                    'WHERE request_items.request_id = ? '
                    "AND request_items.state = 'queued' "
                    "AND tracks.state = 'complete'",
                    (request_id,)).fetchall()
        return [dict(row) for row in rows]

    def complete_request_items(self, request_id, track_ids):
        """Mark queued request items complete and return the changed count."""
        ids = [str(track_id) for track_id in track_ids]
        if not ids:
            return 0
        changed = 0
        with self._lock, self._db() as connection:
            for start in range(0, len(ids), 500):
                chunk = ids[start:start + 500]
                placeholders = ', '.join('?' for _ in chunk)
                cursor = connection.execute(
                    'UPDATE request_items SET state = ?, error = NULL '
                    'WHERE request_id = ? AND state = ? '
                    f'AND track_id IN ({placeholders})',
                    ['complete', request_id, 'queued', *chunk])
                changed += cursor.rowcount
        return changed

    def next_queued_request_item(self, request_id):
        """Return the track id of the next queued item of a request."""
        with self._lock:
            with self._db() as connection:
                row = connection.execute(
                    "SELECT track_id FROM request_items "
                    "WHERE request_id = ? AND state = 'queued' "
                    "ORDER BY rowid LIMIT 1", (request_id,)).fetchone()
        return row['track_id'] if row is not None else None

    def active_track_ids(self, exclude_request=None):
        """Return track ids needed by active requests."""
        query = (
            'SELECT DISTINCT request_items.track_id FROM request_items '
            'JOIN requests ON requests.id = request_items.request_id '
            "WHERE requests.state IN ('preparing', 'awaiting_confirmation', "
            "'queued', 'running') "
            'AND request_items.state = ?')
        params = ['queued']
        if exclude_request is not None:
            query += ' AND request_items.request_id != ?'
            params.append(exclude_request)
        with self._lock:
            with self._db() as connection:
                rows = connection.execute(query, params).fetchall()
                rows += connection.execute(
                    'SELECT DISTINCT request_items.track_id FROM request_items '
                    'JOIN requests ON requests.id = request_items.request_id '
                    "WHERE requests.state IN ('preparing', "
                    "'awaiting_confirmation', 'queued', 'running') AND "
                    'request_items.request_id != ? AND '
                    'request_items.state = ?',
                    (exclude_request or -1, 'downloading')).fetchall()
        return {row['track_id'] for row in rows}

    def request_track_ids(self, request_id):
        """Return the track ids assigned to one request."""
        return {item['track_id']
                for item in self.get_request_items(request_id)}

    def delete_request_items(self, request_id, states=None):
        """Delete item rows of a request, optionally limited to states."""
        query = 'DELETE FROM request_items WHERE request_id = ?'
        params = [request_id]
        if states:
            placeholders = ', '.join('?' for _ in states)
            query += f' AND state IN ({placeholders})'
            params.extend(states)
        with self._lock, self._db() as connection:
            connection.execute(query, params)
