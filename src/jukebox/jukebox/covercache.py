"""Central cover cache shared by all player backends.

The cache stores image metadata in a SQLite index and the image bytes as
content-addressed blobs. A provider resolves a cover through a source key
and a version; the bytes are fetched at most once per version and reused by
every provider that produces the same bytes.
"""

import hashlib
import itertools
import logging
import os
import queue
import sqlite3
import tempfile
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path


logger = logging.getLogger('jb.covercache')

IMAGE_TYPES = {
    'image/jpeg': 'jpg',
    'image/png': 'png',
    'image/webp': 'webp',
    'image/gif': 'gif',
}
EXTENSION_TYPES = {extension: content_type
                   for content_type, extension in IMAGE_TYPES.items()}
PENDING_RETRY_SECONDS = 1.0
SHUTDOWN_PRIORITY = -(1 << 60)

_cover_cache = None


class CoverNotFound(Exception):
    """Raised by a fetcher when the source has no cover at all."""


@dataclass(frozen=True)
class CoverImage:
    """The raw bytes and declared type returned by a provider fetcher."""

    data: bytes
    content_type: str


@dataclass(frozen=True)
class CoverResult:
    """The state of one cover as reported to callers."""

    state: str
    url: str = None
    retry_after: float = None

    def as_dict(self):
        """Return the result as the dictionary used by the cover RPCs."""
        return {
            'state': self.state,
            'url': self.url,
            'retry_after': self.retry_after,
        }


def get_cover_cache():
    """Return the process-wide cover cache, or None before initialization."""
    return _cover_cache


def set_cover_cache(cover_cache):
    """Install the process-wide cover cache (None disables the cover route)."""
    global _cover_cache
    _cover_cache = cover_cache


def _detect_content_type(data, declared=''):
    """Return the supported content type of image data, or None."""
    if data.startswith(b'\xff\xd8\xff'):
        return 'image/jpeg'
    if data.startswith(b'\x89PNG\r\n\x1a\n'):
        return 'image/png'
    if data.startswith((b'GIF87a', b'GIF89a')):
        return 'image/gif'
    if len(data) >= 12 and data[:4] == b'RIFF' and data[8:12] == b'WEBP':
        return 'image/webp'
    normalized = str(declared or '').split(';', 1)[0].strip().lower()
    if normalized in IMAGE_TYPES:
        return normalized
    return None


class CoverCache:
    """SQLite-indexed, content-addressed cover store with a worker pool."""

    def __init__(self, path, max_size_mb=256, workers=2,
                 negative_ttl_seconds=60):
        self.path = Path(path).expanduser()
        self.blob_dir = self.path / 'blobs'
        self.index_path = self.path / 'index.sqlite'
        self.max_size_bytes = int(float(max_size_mb) * 1024 * 1024)
        self.workers = max(1, int(workers))
        self.negative_ttl_seconds = max(0.0, float(negative_ttl_seconds))
        self._lock = threading.RLock()
        self._queue = queue.PriorityQueue()
        self._sequence = itertools.count()
        self._generations = {}
        self._closed = False
        self._threads = []
        self._prepare_storage()
        for index in range(self.workers):
            thread = threading.Thread(
                target=self._worker_loop,
                name=f'covercache-{index}',
                daemon=True,
            )
            thread.start()
            self._threads.append(thread)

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
            'CREATE TABLE IF NOT EXISTS covers ('
            'provider TEXT NOT NULL, '
            'source_key TEXT NOT NULL, '
            'version TEXT NOT NULL, '
            'state TEXT NOT NULL, '
            'pinned INTEGER NOT NULL DEFAULT 0, '
            'blob_hash TEXT, '
            'content_type TEXT, '
            'retry_after REAL, '
            'last_used REAL NOT NULL, '
            'last_error TEXT, '
            'PRIMARY KEY (provider, source_key))')
        connection.execute(
            'CREATE TABLE IF NOT EXISTS blobs ('
            'hash TEXT PRIMARY KEY, '
            'size INTEGER NOT NULL, '
            'content_type TEXT NOT NULL, '
            'last_used REAL NOT NULL)')

    def _prepare_storage(self):
        self.blob_dir.mkdir(parents=True, exist_ok=True)
        try:
            with self._lock, self._db() as connection:
                self._ensure_schema(connection)
        except sqlite3.DatabaseError as error:
            logger.warning(
                "Cover cache index %s is unreadable (%s); recreating it",
                self.index_path, error)
            for suffix in ('', '-wal', '-shm', '-journal'):
                try:
                    Path(f'{self.index_path}{suffix}').unlink()
                except FileNotFoundError:
                    pass
            with self._lock, self._db() as connection:
                self._ensure_schema(connection)
        with self._lock, self._db() as connection:
            connection.execute(
                "UPDATE covers SET state = 'error', retry_after = 0 "
                "WHERE state IN ('pending', 'error')")
            self._reset_missing_blobs(connection)
            self._delete_unreferenced_blobs(connection, scan_files=True)

    def _reset_missing_blobs(self, connection):
        """Mark ready entries whose blob file vanished as retryable errors."""
        rows = connection.execute(
            "SELECT rowid, blob_hash, content_type FROM covers "
            "WHERE state = 'ready'").fetchall()
        for row in rows:
            path = self._blob_path(row['blob_hash'], row['content_type'])
            if path is not None and path.is_file():
                continue
            connection.execute(
                "UPDATE covers SET state = 'error', blob_hash = NULL, "
                "content_type = NULL, retry_after = 0 WHERE rowid = ?",
                (row['rowid'],))

    def _blob_path(self, blob_hash, content_type):
        extension = IMAGE_TYPES.get(content_type)
        if not blob_hash or extension is None:
            return None
        return self.blob_dir / f'{blob_hash}.{extension}'

    def _delete_unreferenced_blobs(self, connection, scan_files=False):
        rows = connection.execute(
            'SELECT hash, content_type FROM blobs WHERE NOT EXISTS ('
            'SELECT 1 FROM covers WHERE covers.blob_hash = blobs.hash)'
        ).fetchall()
        for row in rows:
            path = self._blob_path(row['hash'], row['content_type'])
            if path is not None:
                self._unlink(path)
        connection.execute(
            'DELETE FROM blobs WHERE NOT EXISTS ('
            'SELECT 1 FROM covers WHERE covers.blob_hash = blobs.hash)')
        if scan_files:
            referenced = {
                f"{row['hash']}.{IMAGE_TYPES.get(row['content_type'], '')}"
                for row in connection.execute(
                    'SELECT hash, content_type FROM blobs')
            }
            for path in self.blob_dir.iterdir():
                if path.is_file() and path.name not in referenced:
                    self._unlink(path)

    @staticmethod
    def _unlink(path):
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        except OSError as error:
            logger.warning("Could not remove cover blob %s: %s", path, error)

    def _touch(self, connection, row, now):
        connection.execute(
            'UPDATE covers SET last_used = ? '
            'WHERE provider = ? AND source_key = ?',
            (now, row['provider'], row['source_key']))
        if row['blob_hash']:
            connection.execute(
                'UPDATE blobs SET last_used = ? WHERE hash = ?',
                (now, row['blob_hash']))

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def resolve(self, provider, source_key, version, fetcher, *, priority=0):
        """Return the current state and start a fetch when one is needed."""
        self._validate_key(provider, source_key)
        if self._closed:
            raise RuntimeError('Cover cache is closed')
        version = '' if version is None else str(version)
        now = time.time()
        with self._lock:
            with self._db() as connection:
                row = self._load_row(connection, provider, source_key)
                if row is not None and row['version'] == version:
                    result = self._result_from_row(row)
                    if result.state == 'ready':
                        self._touch(connection, row, now)
                        return result
                    if result.state in ('pending', 'missing'):
                        return result
                    if result.state == 'error' and result.retry_after:
                        return result
                self._schedule_fetch(
                    connection, provider, source_key, version, fetcher,
                    priority, now, row if row is not None
                    and row['version'] != version else None)
                return CoverResult('pending', None, PENDING_RETRY_SECONDS)

    def peek(self, provider, source_key, version=''):
        """Return the stored state without starting a fetch."""
        self._validate_key(provider, source_key)
        version = '' if version is None else str(version)
        with self._lock:
            with self._db() as connection:
                row = self._load_row(connection, provider, source_key)
        if row is None or (version and row['version'] != version):
            return CoverResult('missing')
        return self._result_from_row(row)

    def peek_many(self, provider, versions):
        """Return several stored results using one index connection."""
        if not isinstance(provider, str) or not provider:
            raise ValueError('Cover provider must be a non-empty string')
        if not versions:
            return {}
        keys = list(versions)
        for source_key in keys:
            self._validate_key(provider, source_key)
        rows = []
        with self._lock:
            with self._db() as connection:
                for start in range(0, len(keys), 500):
                    chunk = keys[start:start + 500]
                    placeholders = ', '.join('?' for _ in chunk)
                    rows.extend(connection.execute(
                        'SELECT * FROM covers WHERE provider = ? '
                        f'AND source_key IN ({placeholders})',
                        [provider, *chunk]).fetchall())
        by_key = {row['source_key']: row for row in rows}
        results = {}
        for source_key in keys:
            row = by_key.get(source_key)
            version = versions[source_key]
            version = '' if version is None else str(version)
            if row is None or (version and row['version'] != version):
                results[source_key] = CoverResult('missing')
            else:
                results[source_key] = self._result_from_row(row)
        return results

    def pin(self, provider, source_key, version, fetcher, *, priority=0):
        """Resolve a cover and protect it from eviction and pruning.

        The pinned entry stays available for as long as the caller keeps the
        pin, even when the cache reaches its size limit or a provider flush
        runs without force.
        """
        self._validate_key(provider, source_key)
        result = self.resolve(
            provider, source_key, version, fetcher, priority=priority)
        with self._lock:
            with self._db() as connection:
                connection.execute(
                    'UPDATE covers SET pinned = 1 '
                    'WHERE provider = ? AND source_key = ?',
                    (provider, source_key))
        return result

    def unpin(self, provider, source_key):
        """Allow a previously pinned cover to be evicted again."""
        self._validate_key(provider, source_key)
        with self._lock:
            with self._db() as connection:
                connection.execute(
                    'UPDATE covers SET pinned = 0 '
                    'WHERE provider = ? AND source_key = ?',
                    (provider, source_key))

    def flush(self, provider=None, *, force=False):
        """Remove cached entries and the blobs that lose their last reference."""
        with self._lock:
            with self._db() as connection:
                if provider is None:
                    connection.execute(
                        'DELETE FROM covers' + ('' if force
                                                else ' WHERE pinned = 0'))
                else:
                    connection.execute(
                        'DELETE FROM covers WHERE provider = ?' + (
                            '' if force else ' AND pinned = 0'),
                        (provider,))
                self._delete_unreferenced_blobs(connection)

    def prune(self, provider, keep_keys):
        """Drop entries of one provider whose source key is not in keep_keys."""
        keep = set(keep_keys)
        with self._lock:
            with self._db() as connection:
                rows = connection.execute(
                    'SELECT source_key FROM covers '
                    'WHERE provider = ? AND pinned = 0', (provider,)).fetchall()
                for row in rows:
                    if row['source_key'] in keep:
                        continue
                    connection.execute(
                        'DELETE FROM covers WHERE provider = ? '
                        'AND source_key = ? AND pinned = 0',
                        (provider, row['source_key']))
                self._delete_unreferenced_blobs(connection)

    def stats(self):
        """Return index and blob statistics."""
        with self._lock:
            with self._db() as connection:
                counts = {
                    row['state']: row['count'] for row in connection.execute(
                        'SELECT state, COUNT(*) AS count FROM covers '
                        'GROUP BY state')
                }
                blobs = connection.execute(
                    'SELECT COUNT(*) AS count, COALESCE(SUM(size), 0) '
                    'AS total FROM blobs').fetchone()
                pinned = connection.execute(
                    'SELECT COUNT(*) AS count FROM covers '
                    'WHERE pinned != 0').fetchone()['count']
        return {
            'entries': sum(counts.values()),
            'states': {
                state: counts.get(state, 0)
                for state in ('ready', 'pending', 'missing', 'error')
            },
            'pinned': pinned,
            'blobs': blobs['count'],
            'size_bytes': blobs['total'],
            'max_size_bytes': self.max_size_bytes,
            'workers': self.workers,
        }

    def close(self):
        """Stop the worker threads."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
        for _ in self._threads:
            self._queue.put((SHUTDOWN_PRIORITY, 0, None))
        for thread in self._threads:
            thread.join()
        self._threads = []

    # ------------------------------------------------------------------
    # Fetch scheduling and worker loop
    # ------------------------------------------------------------------

    @staticmethod
    def _validate_key(provider, source_key):
        if not isinstance(provider, str) or not provider:
            raise ValueError('Cover provider must be a non-empty string')
        if not isinstance(source_key, str) or not source_key:
            raise ValueError('Cover source key must be a non-empty string')

    @staticmethod
    def _load_row(connection, provider, source_key):
        return connection.execute(
            'SELECT * FROM covers WHERE provider = ? AND source_key = ?',
            (provider, source_key)).fetchone()

    def _schedule_fetch(self, connection, provider, source_key, version,
                        fetcher, priority, now, existing_row):
        generation = self._generations.get((provider, source_key), 0) + 1
        self._generations[(provider, source_key)] = generation
        retry_after = now + PENDING_RETRY_SECONDS
        if existing_row is None:
            connection.execute(
                'INSERT OR REPLACE INTO covers (provider, source_key, '
                'version, state, pinned, blob_hash, content_type, '
                'retry_after, last_used, last_error) '
                "VALUES (?, ?, ?, 'pending', 0, NULL, NULL, ?, ?, NULL)",
                (provider, source_key, version, retry_after, now))
        else:
            connection.execute(
                "UPDATE covers SET version = ?, state = 'pending', "
                'pinned = 0, blob_hash = NULL, content_type = NULL, '
                'retry_after = ?, last_used = ?, last_error = NULL '
                'WHERE provider = ? AND source_key = ?',
                (version, retry_after, now, provider, source_key))
        self._delete_unreferenced_blobs(connection)
        self._queue.put((priority, next(self._sequence),
                         (provider, source_key, version, fetcher,
                          generation)))

    def _result_from_row(self, row):
        state = row['state']
        if state == 'ready':
            path = self._blob_path(row['blob_hash'], row['content_type'])
            if path is None or not path.is_file():
                return CoverResult('error', None, 0.0)
            extension = IMAGE_TYPES[row['content_type']]
            return CoverResult(
                'ready', f'/cover-cache/{row["blob_hash"]}.{extension}', None)
        if state in ('pending', 'error'):
            retry_after = max(
                0.0, float(row['retry_after'] or 0.0) - time.time())
            return CoverResult(state, None, retry_after)
        if state == 'missing':
            return CoverResult('missing', None, None)
        return CoverResult('error', None, 0.0)

    def _worker_loop(self):
        while True:
            _priority, _sequence, task = self._queue.get()
            if task is None:
                return
            self._run_fetch(task)

    def _run_fetch(self, task):
        provider, source_key, version, fetcher, generation = task
        if not self._is_current_task(provider, source_key, version, generation):
            return
        try:
            image = fetcher()
        except CoverNotFound as error:
            self._finish_missing(provider, source_key, version, generation,
                                 error)
            return
        except Exception as error:
            self._finish_error(provider, source_key, version, generation,
                               error)
            return
        if image is None:
            self._finish_missing(provider, source_key, version, generation)
            return
        try:
            content_type = _detect_content_type(
                image.data, image.content_type)
            if content_type is None or not image.data:
                raise ValueError('Unsupported or empty cover image')
            blob_hash, path = self._write_blob(image.data, content_type)
        except Exception as error:
            self._finish_error(provider, source_key, version, generation,
                               error)
            return
        self._finish_ready(
            provider, source_key, version, generation, blob_hash,
            content_type, len(image.data), path)

    def _is_current_task(self, provider, source_key, version, generation):
        with self._lock:
            if self._generations.get((provider, source_key)) != generation:
                return False
            with self._db() as connection:
                row = self._load_row(connection, provider, source_key)
                return (row is not None and row['version'] == version
                        and row['state'] == 'pending')

    def _write_blob(self, data, content_type):
        blob_hash = hashlib.sha256(data).hexdigest()
        extension = IMAGE_TYPES[content_type]
        path = self.blob_dir / f'{blob_hash}.{extension}'
        if path.exists():
            return blob_hash, path
        descriptor, temp_name = tempfile.mkstemp(
            dir=self.blob_dir, prefix='.cover-', suffix='.tmp')
        try:
            with os.fdopen(descriptor, 'wb') as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_name, path)
        except Exception:
            self._unlink(Path(temp_name))
            raise
        return blob_hash, path

    def _task_still_pending(self, connection, provider, source_key, version,
                            generation):
        if self._generations.get((provider, source_key)) != generation:
            return False
        row = self._load_row(connection, provider, source_key)
        return (row is not None and row['version'] == version
                and row['state'] == 'pending')

    def _finish_ready(self, provider, source_key, version, generation,
                      blob_hash, content_type, size, path):
        with self._lock:
            with self._db() as connection:
                if not self._task_still_pending(
                        connection, provider, source_key, version,
                        generation):
                    return
                now = time.time()
                connection.execute(
                    'INSERT OR REPLACE INTO blobs '
                    '(hash, size, content_type, last_used) VALUES (?, ?, ?, ?)',
                    (blob_hash, size, content_type, now))
                connection.execute(
                    "UPDATE covers SET state = 'ready', blob_hash = ?, "
                    'content_type = ?, retry_after = NULL, last_error = NULL, '
                    'last_used = ? WHERE provider = ? AND source_key = ?',
                    (blob_hash, content_type, now, provider, source_key))
                self._enforce_lru(connection)
        logger.debug("Cached %s cover %s from %s", provider, source_key, path)

    def _finish_missing(self, provider, source_key, version, generation,
                        error=None):
        with self._lock:
            with self._db() as connection:
                if not self._task_still_pending(
                        connection, provider, source_key, version,
                        generation):
                    return
                connection.execute(
                    "UPDATE covers SET state = 'missing', blob_hash = NULL, "
                    'content_type = NULL, retry_after = NULL, last_error = ?, '
                    'last_used = ? WHERE provider = ? AND source_key = ?',
                    (str(error) if error else None, time.time(), provider,
                     source_key))
                self._delete_unreferenced_blobs(connection)
        logger.debug("No %s cover for %s", provider, source_key)

    def _finish_error(self, provider, source_key, version, generation,
                      error):
        with self._lock:
            with self._db() as connection:
                if not self._task_still_pending(
                        connection, provider, source_key, version,
                        generation):
                    return
                retry_after = time.time() + self.negative_ttl_seconds
                connection.execute(
                    "UPDATE covers SET state = 'error', blob_hash = NULL, "
                    'content_type = NULL, retry_after = ?, last_error = ?, '
                    'last_used = ? WHERE provider = ? AND source_key = ?',
                    (retry_after, str(error), time.time(), provider,
                     source_key))
                self._delete_unreferenced_blobs(connection)
        logger.warning(
            "Cover fetch failed for %s %s: %s", provider, source_key, error)

    def _enforce_lru(self, connection):
        self._delete_unreferenced_blobs(connection)
        total = connection.execute(
            'SELECT COALESCE(SUM(size), 0) FROM blobs').fetchone()[0]
        while total > self.max_size_bytes:
            row = connection.execute(
                'SELECT rowid FROM covers WHERE blob_hash IS NOT NULL '
                'AND pinned = 0 ORDER BY last_used ASC, rowid ASC LIMIT 1'
            ).fetchone()
            if row is None:
                break
            connection.execute(
                'DELETE FROM covers WHERE rowid = ?', (row['rowid'],))
            self._delete_unreferenced_blobs(connection)
            total = connection.execute(
                'SELECT COALESCE(SUM(size), 0) FROM blobs').fetchone()[0]
