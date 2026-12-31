"""SQLite playback history, usage statistics and resume positions."""

import logging
import os
import queue
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path

import jukebox.cfghandler
import jukebox.plugs as plugs


logger = logging.getLogger('jb.player.history')

SCHEMA_VERSION = 1
DEFAULT_PATH = '../../shared/settings/playback_history.sqlite'
DEFAULT_MAX_ENTRIES = 5000
DEFAULT_RETENTION_DAYS = 365
DEFAULT_PROGRESS_INTERVAL_SECONDS = 15.0
MAX_QUERY_LIMIT = 500
SUBSCRIBER_TIMEOUT_SECONDS = 0.5
SUBSCRIBER_TOPICS = ('playerstatus',)


def _to_float(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number == number else None


def _elapsed(status):
    value = _to_float(status.get('elapsed'))
    return max(0.0, value) if value is not None else 0.0


def _duration(status):
    for key in ('duration', 'Duration', 'time', 'Time'):
        value = status.get(key)
        if value is None:
            continue
        if isinstance(value, str) and ':' in value:
            value = value.rsplit(':', 1)[-1]
        number = _to_float(value)
        if number is not None and number > 0:
            return number
    return None


def _text(status, *keys):
    for key in keys:
        value = status.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ''


def _media_key(status):
    songid = status.get('songid')
    file_name = status.get('file')
    if isinstance(songid, str) and songid and not songid.isdigit():
        return songid
    if (isinstance(file_name, str) and file_name
            and not file_name.startswith(('http://', 'https://'))):
        return file_name
    return ''


def _media_from_status(status):
    return {
        'media_key': _media_key(status),
        'provider': _text(status, 'provider') or 'unknown',
        'title': _text(status, 'title', 'Title'),
        'artist': _text(status, 'artist', 'Artist'),
        'album': _text(status, 'album', 'Album'),
        'duration': _duration(status),
    }


class PlaybackHistory:
    """Persist playback sessions and the last position of each media item."""

    def __init__(self, path, *, max_entries=DEFAULT_MAX_ENTRIES,
                 retention_days=DEFAULT_RETENTION_DAYS,
                 progress_interval=DEFAULT_PROGRESS_INTERVAL_SECONDS,
                 subscriber_factory=None, clock=time.monotonic,
                 wall_clock=time.time):
        self.path = Path(path).expanduser()
        self._max_entries = max(0, int(max_entries))
        self._retention_days = max(0.0, float(retention_days))
        self._progress_interval = max(0.0, float(progress_interval))
        self._subscriber_factory = subscriber_factory
        self._clock = clock
        self._wall_clock = wall_clock
        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._thread = None
        self._subscriber = None
        self._current = None
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._ensure_storage()

    # ------------------------------------------------------------------
    # Storage
    # ------------------------------------------------------------------

    @contextmanager
    def _db(self):
        connection = sqlite3.connect(self.path, timeout=5.0)
        connection.row_factory = sqlite3.Row
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    def _ensure_storage(self):
        with self._lock, self._db() as connection:
            self._ensure_schema(connection)
            connection.execute(
                'UPDATE plays SET ended_at = ? WHERE ended_at IS NULL',
                (self._wall_clock(),))
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            logger.debug("Could not set permissions on %s", self.path)

    @staticmethod
    def _ensure_schema(connection):
        connection.execute(
            'CREATE TABLE IF NOT EXISTS meta ('
            'key TEXT PRIMARY KEY, value TEXT NOT NULL)')
        connection.execute(
            'CREATE TABLE IF NOT EXISTS media ('
            'media_key TEXT PRIMARY KEY, '
            'provider TEXT NOT NULL, '
            'title TEXT NOT NULL DEFAULT \'\', '
            'artist TEXT NOT NULL DEFAULT \'\', '
            'album TEXT NOT NULL DEFAULT \'\', '
            'duration REAL, '
            'first_played_at REAL NOT NULL, '
            'last_played_at REAL NOT NULL, '
            'play_count INTEGER NOT NULL DEFAULT 0, '
            'resume_position REAL NOT NULL DEFAULT 0, '
            'resume_updated_at REAL)')
        connection.execute(
            'CREATE TABLE IF NOT EXISTS plays ('
            'id INTEGER PRIMARY KEY AUTOINCREMENT, '
            'media_key TEXT NOT NULL, '
            'provider TEXT NOT NULL, '
            'title TEXT NOT NULL DEFAULT \'\', '
            'artist TEXT NOT NULL DEFAULT \'\', '
            'album TEXT NOT NULL DEFAULT \'\', '
            'duration REAL, '
            'started_at REAL NOT NULL, '
            'ended_at REAL, '
            'position REAL NOT NULL DEFAULT 0, '
            'completed INTEGER NOT NULL DEFAULT 0)')
        connection.execute(
            'CREATE INDEX IF NOT EXISTS plays_started_at '
            'ON plays(started_at)')
        connection.execute(
            'CREATE INDEX IF NOT EXISTS plays_media_key '
            'ON plays(media_key)')
        connection.execute(
            'CREATE INDEX IF NOT EXISTS media_last_played_at '
            'ON media(last_played_at)')
        connection.execute(
            'CREATE INDEX IF NOT EXISTS media_play_count '
            'ON media(play_count)')
        connection.execute(
            "INSERT OR REPLACE INTO meta (key, value) "
            "VALUES ('schema_version', ?)", (str(SCHEMA_VERSION),))

    def _prune(self, connection, now):
        if self._retention_days > 0:
            cutoff = now - self._retention_days * 86400.0
            connection.execute(
                'DELETE FROM plays WHERE started_at < ?', (cutoff,))
            connection.execute(
                'DELETE FROM media WHERE last_played_at < ?', (cutoff,))
        if self._max_entries > 0:
            connection.execute(
                'DELETE FROM plays WHERE id NOT IN ('
                'SELECT id FROM plays ORDER BY started_at DESC, id DESC '
                'LIMIT ?)', (self._max_entries,))

    # ------------------------------------------------------------------
    # Subscriber lifecycle
    # ------------------------------------------------------------------

    def start(self):
        with self._lock:
            if self._thread is not None:
                return
            self._stop_event.clear()
            self._thread = threading.Thread(
                target=self._subscriber_loop,
                name='player.history',
                daemon=True,
            )
            self._thread.start()

    def stop(self):
        self._stop_event.set()
        thread = self._thread
        if thread is not None:
            thread.join(timeout=2.0)
            self._thread = None
        with self._lock:
            self._finish_current(self._wall_clock())

    def _subscriber_loop(self):
        subscriber = self._open_subscriber()
        if subscriber is None:
            return
        self._subscriber = subscriber
        try:
            self._consume_subscriber(subscriber)
        finally:
            self._close_subscriber(subscriber)

    def _open_subscriber(self):
        factory = self._subscriber_factory
        if factory is None:
            from jukebox.publishing.subscriber import Subscriber as factory
        try:
            return factory(list(SUBSCRIBER_TOPICS))
        except Exception as error:
            logger.warning(
                "Could not subscribe to playback history: %s", error)
            return None

    def _consume_subscriber(self, subscriber):
        while not self._stop_event.is_set():
            try:
                topic, payload = subscriber.receive(
                    timeout=SUBSCRIBER_TIMEOUT_SECONDS)
            except queue.Empty:
                continue
            except Exception as error:
                if not self._stop_event.is_set():
                    logger.warning(
                        "Playback history subscriber failed: %s", error)
                return
            if topic != 'playerstatus' or not isinstance(payload, dict):
                continue
            try:
                self.handle_status(payload)
            except Exception:
                logger.exception("Playback history recording failed")

    def _close_subscriber(self, subscriber):
        try:
            subscriber.close()
        except Exception:
            logger.debug(
                "Could not close the playback history subscriber",
                exc_info=True)
        self._subscriber = None

    # ------------------------------------------------------------------
    # Recording
    # ------------------------------------------------------------------

    def handle_status(self, status):
        """Record one player status update when it changes the session."""
        if not isinstance(status, dict):
            return
        state = status.get('state')
        if state not in ('play', 'pause', 'stop'):
            return
        now = self._wall_clock()
        monotonic = self._clock()
        with self._lock:
            if state == 'stop':
                self._finish_current(now)
                return
            media = _media_from_status(status)
            if not media['media_key']:
                return
            current = self._current
            if (current is not None
                    and current['media_key'] == media['media_key']
                    and current['provider'] == media['provider']):
                self._continue_current(
                    media, status, state, now, monotonic)
                return
            if state == 'play':
                self._finish_current(now)
                self._start_play(media, status, now, monotonic)
            else:
                self._finish_current(now)

    def _continue_current(self, media, status, state, now, monotonic):
        current = self._current
        current['last_elapsed'] = _elapsed(status)
        self._merge_metadata(media)
        if state == 'pause':
            if not current['paused']:
                current['paused'] = True
                self._write_progress(now)
            return
        current['paused'] = False
        if monotonic - current['last_progress_at'] >= self._progress_interval:
            self._write_progress(now)

    def _start_play(self, media, status, now, monotonic):
        elapsed = _elapsed(status)
        with self._db() as connection:
            connection.execute(
                'INSERT INTO media ('
                'media_key, provider, title, artist, album, duration, '
                'first_played_at, last_played_at, play_count, '
                'resume_position, resume_updated_at) '
                'VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?) '
                'ON CONFLICT(media_key) DO UPDATE SET '
                'provider = excluded.provider, '
                'title = CASE WHEN excluded.title != \'\' '
                'THEN excluded.title ELSE media.title END, '
                'artist = CASE WHEN excluded.artist != \'\' '
                'THEN excluded.artist ELSE media.artist END, '
                'album = CASE WHEN excluded.album != \'\' '
                'THEN excluded.album ELSE media.album END, '
                'duration = COALESCE(excluded.duration, media.duration), '
                'last_played_at = excluded.last_played_at, '
                'play_count = media.play_count + 1, '
                'resume_position = excluded.resume_position, '
                'resume_updated_at = excluded.resume_updated_at',
                (
                    media['media_key'], media['provider'], media['title'],
                    media['artist'], media['album'], media['duration'],
                    now, now, elapsed, now,
                ))
            play_id = connection.execute(
                'INSERT INTO plays ('
                'media_key, provider, title, artist, album, duration, '
                'started_at, ended_at, position, completed) '
                'VALUES (?, ?, ?, ?, ?, ?, ?, NULL, ?, 0)',
                (
                    media['media_key'], media['provider'], media['title'],
                    media['artist'], media['album'], media['duration'],
                    now, elapsed,
                )).lastrowid
            self._prune(connection, now)
        self._current = {
            'play_id': play_id,
            'media_key': media['media_key'],
            'provider': media['provider'],
            'title': media['title'],
            'artist': media['artist'],
            'album': media['album'],
            'duration': media['duration'],
            'last_elapsed': elapsed,
            'last_progress_at': monotonic,
            'paused': False,
        }

    def _merge_metadata(self, media):
        current = self._current
        merged = {
            'title': media['title'] or current['title'],
            'artist': media['artist'] or current['artist'],
            'album': media['album'] or current['album'],
            'duration': (
                media['duration'] if media['duration'] is not None
                else current['duration']),
        }
        if (merged['title'] == current['title']
                and merged['artist'] == current['artist']
                and merged['album'] == current['album']
                and merged['duration'] == current['duration']):
            return
        current.update(merged)
        with self._db() as connection:
            connection.execute(
                'UPDATE plays SET title = ?, artist = ?, album = ?, '
                'duration = ? WHERE id = ?',
                (merged['title'], merged['artist'], merged['album'],
                 merged['duration'], current['play_id']))
            connection.execute(
                'UPDATE media SET title = ?, artist = ?, album = ?, '
                'duration = ? WHERE media_key = ?',
                (merged['title'], merged['artist'], merged['album'],
                 merged['duration'], current['media_key']))

    def _write_progress(self, now):
        current = self._current
        if current is None:
            return
        position = max(0.0, float(current['last_elapsed'] or 0.0))
        with self._db() as connection:
            connection.execute(
                'UPDATE plays SET position = ? WHERE id = ?',
                (position, current['play_id']))
            connection.execute(
                'UPDATE media SET resume_position = ?, resume_updated_at = ? '
                'WHERE media_key = ?',
                (position, now, current['media_key']))
        current['last_progress_at'] = self._clock()

    def _finish_current(self, now):
        current = self._current
        if current is None:
            return
        position = max(0.0, float(current['last_elapsed'] or 0.0))
        duration = current['duration']
        completed = bool(
            duration and position > 0 and position >= duration - 2.0)
        resume = 0.0 if completed else position
        with self._db() as connection:
            connection.execute(
                'UPDATE plays SET ended_at = ?, position = ?, completed = ? '
                'WHERE id = ?',
                (now, position, int(completed), current['play_id']))
            connection.execute(
                'UPDATE media SET resume_position = ?, resume_updated_at = ? '
                'WHERE media_key = ?',
                (resume, now, current['media_key']))
        self._current = None

    # ------------------------------------------------------------------
    # RPC facade
    # ------------------------------------------------------------------

    @staticmethod
    def _limit(value):
        try:
            limit = int(value)
        except (TypeError, ValueError):
            limit = 20
        return max(1, min(limit, MAX_QUERY_LIMIT))

    @plugs.tag
    def get_recent(self, limit=20):
        """Return the most recent playback sessions."""
        limit = self._limit(limit)
        with self._db() as connection:
            rows = connection.execute(
                'SELECT * FROM plays ORDER BY started_at DESC, id DESC '
                'LIMIT ?', (limit,)).fetchall()
        return [self._play_dict(row) for row in rows]

    @plugs.tag
    def get_most_played(self, limit=20):
        """Return media ordered by its all-time play count."""
        limit = self._limit(limit)
        with self._db() as connection:
            rows = connection.execute(
                'SELECT * FROM media ORDER BY play_count DESC, '
                'last_played_at DESC LIMIT ?', (limit,)).fetchall()
        return [self._media_dict(row) for row in rows]

    @plugs.tag
    def get_last(self):
        """Return the last media item and its last known position."""
        with self._db() as connection:
            row = connection.execute(
                'SELECT * FROM media ORDER BY last_played_at DESC, '
                'media_key LIMIT 1').fetchone()
        return self._media_dict(row) if row is not None else None

    @plugs.tag
    def get_stats(self):
        """Return the size and retention settings of the history store."""
        with self._lock:
            currently_playing = (
                self._current['media_key'] if self._current else None)
        with self._db() as connection:
            plays = connection.execute(
                'SELECT COUNT(*) FROM plays').fetchone()[0]
            media = connection.execute(
                'SELECT COUNT(*) FROM media').fetchone()[0]
            last = connection.execute(
                'SELECT MAX(last_played_at) FROM media').fetchone()[0]
        return {
            'plays': int(plays),
            'media': int(media),
            'last_played_at': last,
            'currently_playing': currently_playing,
            'path': str(self.path),
            'max_entries': self._max_entries,
            'retention_days': self._retention_days,
            'progress_interval_seconds': self._progress_interval,
        }

    @staticmethod
    def _play_dict(row):
        return {
            'id': int(row['id']),
            'media_key': row['media_key'],
            'provider': row['provider'],
            'title': row['title'],
            'artist': row['artist'],
            'album': row['album'],
            'duration': row['duration'],
            'started_at': row['started_at'],
            'ended_at': row['ended_at'],
            'position': row['position'],
            'completed': bool(row['completed']),
        }

    @staticmethod
    def _media_dict(row):
        return {
            'media_key': row['media_key'],
            'provider': row['provider'],
            'title': row['title'],
            'artist': row['artist'],
            'album': row['album'],
            'duration': row['duration'],
            'first_played_at': row['first_played_at'],
            'last_played_at': row['last_played_at'],
            'play_count': int(row['play_count']),
            'resume_position': row['resume_position'],
            'resume_updated_at': row['resume_updated_at'],
        }


def _config_bool(value, default):
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in ('1', 'true', 'yes', 'on'):
            return True
        if normalized in ('0', 'false', 'no', 'off'):
            return False
    return default


def _config_int(value, default, minimum=0):
    try:
        return max(minimum, int(value))
    except (TypeError, ValueError):
        logger.warning(
            "Invalid playback history value %r; using %s", value, default)
        return default


def _config_float(value, default, minimum=0.0):
    try:
        return max(minimum, float(value))
    except (TypeError, ValueError):
        logger.warning(
            "Invalid playback history value %r; using %s", value, default)
        return default


_history = None


def create_playback_history():
    """Create the history store from the application configuration."""
    cfg = jukebox.cfghandler.get_handler('jukebox')
    if not _config_bool(
            cfg.setndefault('history', 'enabled', value=True), True):
        return None
    path = cfg.setndefault('history', 'path', value=DEFAULT_PATH)
    max_entries = _config_int(
        cfg.setndefault(
            'history', 'max_entries', value=DEFAULT_MAX_ENTRIES),
        DEFAULT_MAX_ENTRIES)
    retention_days = _config_float(
        cfg.setndefault(
            'history', 'retention_days', value=DEFAULT_RETENTION_DAYS),
        DEFAULT_RETENTION_DAYS)
    progress_interval = _config_float(
        cfg.setndefault(
            'history', 'progress_interval_seconds',
            value=DEFAULT_PROGRESS_INTERVAL_SECONDS),
        DEFAULT_PROGRESS_INTERVAL_SECONDS)
    return PlaybackHistory(
        path,
        max_entries=max_entries,
        retention_days=retention_days,
        progress_interval=progress_interval,
    )


def start_playback_history(plugin_module_name):
    """Start the history recorder and register its RPC facade."""
    global _history
    if _history is not None:
        return _history
    try:
        history = create_playback_history()
        if history is None:
            return None
        history.start()
        try:
            package = plugs.loaded_as(plugin_module_name)
            plugs.register(history, name='history', package=package)
        except Exception:
            history.stop()
            logger.warning(
                "Could not register the playback history service",
                exc_info=True)
            return None
        _history = history
        return history
    except Exception:
        logger.warning(
            "Could not start the playback history service", exc_info=True)
        return None


def stop_playback_history():
    """Stop and release the history recorder."""
    global _history
    history = _history
    _history = None
    if history is not None:
        history.stop()
