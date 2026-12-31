"""Jellyfin offline manager: download queue, cards sync and storage targets.

The manager owns the persistent download requests, the worker pool, the
preflight for cards and library downloads, the background verification and
the optional USB storage target. It publishes its state on the
``jellyfin.offline`` topic and exposes the RPC facade used by the Web App.
"""

import errno
import json
import logging
import os
import queue
import re
import shutil
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import jukebox.cfghandler
import jukebox.plugs as plugs
import jukebox.publishing

from .offline_store import (
    ACTIVE_REQUEST_STATES,
    OfflineStore,
    PLAYABLE_STATES,
    media_source_etag,
    media_source_size,
    track_fingerprint,
    track_file_name,
)


logger = logging.getLogger('jb.player.jellyfin.offline')

ALBUM_URI_PREFIX = 'service:jellyfin:album:'
TRACK_URI_PREFIX = 'service:jellyfin:track:'
OFFLINE_TOPIC = 'jellyfin.offline'
CARDS_TOPIC = 'cards.database.has_changed'
USB_TOPIC = 'usb.storage'
ITEM_ID_PATTERN = re.compile(r'^[A-Za-z0-9_-]+$')
DEFAULT_CARD_SYNC_DEBOUNCE = 2.0
DEFAULT_POLL_INTERVAL = 0.5
DEFAULT_PUBLISH_INTERVAL = 1.0
DEFAULT_RETRY_DELAYS = (5.0, 15.0, 60.0)
DEFAULT_COVER_MAX_SIZE = 300
DOWNLOAD_CHUNK = 64 * 1024
#: Request kinds that resolve targets and then download tracks.
DOWNLOAD_KINDS = ('items', 'cards', 'library')
#: Request kinds handled by a single task instead of the track queue.
SPECIAL_KINDS = ('verify', 'storage_migration')
#: Priority of each request kind; larger values run first.
REQUEST_PRIORITIES = {
    'items': 100,
    'cards': 50,
    'library': 10,
    'verify': 1,
    'storage_migration': 100,
}


class OfflineSettings:
    """Configuration of the offline manager with optional persistence hooks."""

    def __init__(self, path, target='internal', download_workers=2,
                 auto_sync_cards=False, min_free_mb=200, persist=None):
        self.path = path
        self.target = target or 'internal'
        self._download_workers = download_workers
        self.auto_sync_cards = bool(auto_sync_cards)
        self.min_free_mb = min_free_mb
        self._persist = persist

    @property
    def download_workers(self):
        """Return the worker count clamped to 1-4."""
        try:
            workers = int(self._download_workers)
        except (TypeError, ValueError):
            workers = 2
        return max(1, min(4, workers))

    @property
    def min_free_bytes(self):
        """Return the free-space reserve in bytes."""
        try:
            return int(max(0.0, float(self.min_free_mb))) * 1024 * 1024
        except (TypeError, ValueError):
            return 200 * 1024 * 1024

    def _write(self, key, value):
        if self._persist is not None:
            try:
                self._persist(key, value)
            except Exception as error:
                logger.warning(
                    "Could not persist players.jellyfin.offline.%s: %s",
                    key, error)

    def set_target(self, target):
        """Set and persist the storage target."""
        self.target = target
        self._write('target', target)

    def set_auto_sync_cards(self, enabled):
        """Set and persist the card auto-sync switch."""
        self.auto_sync_cards = bool(enabled)
        self._write('auto_sync_cards', bool(enabled))


class OfflineRequestError(Exception):
    """A request failed with a user-visible message."""

    def __init__(self, message, code='error'):
        super().__init__(message)
        self.message = message
        self.code = code


class RetryableDownloadError(Exception):
    """A download failed in a way that is retried with backoff."""


class PermanentDownloadError(Exception):
    """A download failed finally for this track."""

    def __init__(self, message, orphaned=False):
        super().__init__(message)
        self.message = message
        self.orphaned = orphaned


class NotEnoughSpaceError(Exception):
    """The destination filesystem lacks the required free space."""


class _Cancelled(Exception):
    """The request was cancelled or the manager is stopping."""


def _valid_item_id(item_id):
    return isinstance(item_id, str) and bool(ITEM_ID_PATTERN.match(item_id))


def parse_content_uri(uri):
    """Return ``(kind, item_id)`` for a Jellyfin content URI."""
    if not isinstance(uri, str):
        return None, None
    if uri.startswith(ALBUM_URI_PREFIX):
        kind, item_id = 'album', uri[len(ALBUM_URI_PREFIX):]
    elif uri.startswith(TRACK_URI_PREFIX):
        kind, item_id = 'track', uri[len(TRACK_URI_PREFIX):]
    else:
        return None, None
    if not _valid_item_id(item_id):
        return None, None
    return kind, item_id


def _card_target(entry):
    """Return ``(is_jellyfin, content_uri)`` for a playback card entry.

    Cards registered by the Web App use the playback aliases ``play_album``
    and ``play_single`` with the provider and content URI as positional
    arguments. Cards may also carry an explicit ``provider``/``value`` pair.
    """
    if not isinstance(entry, dict):
        return False, None
    if 'provider' in entry:
        return entry.get('provider') == 'jellyfin', entry.get('value')
    alias = entry.get('alias')
    if alias not in ('play_album', 'play_single'):
        return False, None
    args = entry.get('args')
    kwargs = entry.get('kwargs')
    if isinstance(args, (list, tuple)):
        if alias == 'play_album':
            content_uri = args[2] if len(args) > 2 else None
            provider = args[3] if len(args) > 3 else None
        else:
            content_uri = args[0] if args else None
            provider = args[1] if len(args) > 1 else None
    elif isinstance(kwargs, dict):
        content_uri = kwargs.get(
            'content_uri' if alias == 'play_album' else 'song_url')
        provider = kwargs.get('provider')
    else:
        return False, None
    if provider:
        return provider == 'jellyfin', content_uri
    if isinstance(content_uri, str) and content_uri.startswith(
            (ALBUM_URI_PREFIX, TRACK_URI_PREFIX)):
        return True, content_uri
    return False, None


def card_targets(entries):
    """Return the deduplicated Jellyfin content URIs of the card database."""
    targets = []
    seen = set()
    for card_id, entry in (entries or {}).items():
        if not isinstance(entry, dict):
            continue
        is_jellyfin, value = _card_target(entry)
        if not is_jellyfin:
            continue
        kind, item_id = parse_content_uri(value)
        if kind is None:
            logger.warning(
                "Ignoring invalid Jellyfin card target %r on card %s",
                value, card_id)
            continue
        if value in seen:
            continue
        seen.add(value)
        targets.append(value)
    return targets


def _default_cards_loader():
    cfg = jukebox.cfghandler.get_handler('cards')
    with cfg:
        return {key: cfg.getn(key, default=None) for key in cfg.keys()}


def _default_publisher():
    try:
        return jukebox.publishing.get_publisher()
    except Exception:
        return None


def _content_type_from_response(response, item):
    headers = getattr(response, 'headers', None) or {}
    declared = str(headers.get('Content-Type') or '').split(';', 1)[0].strip()
    if declared and declared.lower() != 'application/octet-stream':
        return declared.lower()
    container = str((item or {}).get('Container') or '').strip().lower()
    mapping = {
        'mp3': 'audio/mpeg',
        'flac': 'audio/flac',
        'ogg': 'audio/ogg',
        'oga': 'audio/ogg',
        'm4a': 'audio/mp4',
        'mp4': 'audio/mp4',
        'aac': 'audio/aac',
        'wav': 'audio/wav',
        'webm': 'audio/webm',
        'opus': 'audio/opus',
    }
    return mapping.get(container, 'application/octet-stream')


def _content_range_start(value):
    if not isinstance(value, str):
        return None
    match = re.match(r'^\s*bytes\s+(\d+)-', value)
    return int(match.group(1)) if match else None


def _content_range_total(value):
    if not isinstance(value, str):
        return None
    match = re.match(r'^\s*bytes\s+(\*|\d+-\d+)/(\d+|\*)\s*$', value)
    if not match:
        return None
    total = match.group(2)
    return int(total) if total.isdigit() else None


def _unlink(path):
    try:
        Path(path).unlink()
    except FileNotFoundError:
        pass
    except OSError as error:
        logger.warning("Could not remove %s: %s", path, error)


def _album_state(tracks):
    """Return the aggregated offline state for a list of track rows."""
    if not tracks:
        return 'none'
    states = [track['state'] for track in tracks]
    if 'downloading' in states:
        return 'downloading'
    if 'queued' in states:
        return 'queued'
    playable = [state for state in states if state in PLAYABLE_STATES]
    if playable and len(playable) == len(states):
        if 'stale' in states:
            return 'stale'
        return 'complete'
    if playable:
        return 'partial'
    if 'stale' in states:
        return 'stale'
    if 'error' in states:
        return 'error'
    if 'orphaned' in states:
        return 'orphaned'
    return 'none'


def _album_metadata_track_ids(album):
    metadata = (album or {}).get('metadata') or album or {}
    track_ids = metadata.get('OfflineTrackIds')
    if isinstance(track_ids, list):
        return [str(track_id) for track_id in track_ids if track_id]
    return None


class JellyfinOffline:
    """Persistent offline download service of the Jellyfin backend."""

    def __init__(self, api, store, *, settings=None, cover_cache=None,
                 usb_storage=None, publisher=None, cards_loader=None,
                 retry_delays=DEFAULT_RETRY_DELAYS,
                 publish_interval=DEFAULT_PUBLISH_INTERVAL,
                 poll_interval=DEFAULT_POLL_INTERVAL,
                 card_sync_debounce=DEFAULT_CARD_SYNC_DEBOUNCE,
                 cover_max_size=DEFAULT_COVER_MAX_SIZE,
                 disk_usage=shutil.disk_usage, clock=time.monotonic,
                 subscriber_factory=None, start_workers=True):
        self._api = api
        self._store = store
        self._settings = settings or OfflineSettings(
            getattr(store, 'root', Path('.')))
        self._cover_cache = cover_cache
        self._usb_storage = usb_storage
        self._publisher = publisher
        self._cards_loader = cards_loader or _default_cards_loader
        self._retry_delays = tuple(retry_delays)
        self._publish_interval = max(0.0, float(publish_interval))
        self._poll_interval = max(0.05, float(poll_interval))
        self._card_debounce = max(0.0, float(card_sync_debounce))
        self._cover_max_size = int(cover_max_size or DEFAULT_COVER_MAX_SIZE)
        self._disk_usage = disk_usage
        self._clock = clock
        self._subscriber_factory = subscriber_factory
        self._lock = threading.RLock()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._store_target = None
        self._storage_available = False
        self._storage_error = None
        self._can_download = None
        self._last_publish = 0.0
        self._last_published_payload = None
        self._album_fields_cache = None
        self._album_fields_cache_key = None
        self._album_fields_store = None
        self._album_metadata_cache = None
        self._album_metadata_revision = None
        self._album_metadata_store = None
        self._cards_deadline = None
        self._preparing_requests = set()
        self._special_requests = set()
        self._reconciled_requests = set()
        self._preparer_futures = set()
        self._download_futures = set()
        self._special_futures = set()
        self._cancel_events = {}
        self._removed_tracks = set()
        self._subscriber = None
        self._subscriber_thread = None
        self._dispatcher_thread = None
        self._dispatcher = None
        self._preparer = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix='jellyfin-offline-prepare')
        self._special_executor = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix='jellyfin-offline-special')
        self._workers = ThreadPoolExecutor(
            max_workers=self._settings.download_workers,
            thread_name_prefix='jellyfin-offline-download')
        self._refresh_storage(force=True)
        if start_workers:
            self.start()

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def start(self):
        """Start the dispatcher, the event subscriber and the initial sync."""
        with self._lock:
            if self._dispatcher_thread is not None:
                return
            self._stop.clear()
            self._dispatcher_thread = threading.Thread(
                target=self._dispatcher_loop,
                name='jellyfin.offline', daemon=True)
            self._dispatcher_thread.start()
        self._start_subscriber()
        threading.Thread(
            target=self._initial_sync, name='jellyfin.offline.init',
            daemon=True).start()

    def _initial_sync(self):
        self._refresh_permission(strict=False)
        if self._settings.auto_sync_cards:
            self._auto_sync_cards()
        self._publish_status(force=True)

    def stop(self):
        """Stop threads, workers and the card subscription."""
        self._stop.set()
        self._wake.set()
        for event in list(self._cancel_events.values()):
            event.set()
        subscriber = self._subscriber
        if subscriber is not None:
            try:
                subscriber.close()
            except Exception:
                logger.debug("Could not close the cards subscriber", exc_info=True)
        for executor in (self._preparer, self._special_executor, self._workers):
            executor.shutdown(wait=False, cancel_futures=True)
        thread = self._subscriber_thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=2)
        thread = self._dispatcher_thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=2)
        self._dispatcher_thread = None
        self._subscriber_thread = None
        self._subscriber = None

    def _start_subscriber(self):
        factory = self._subscriber_factory
        if factory is None:
            from jukebox.publishing.subscriber import Subscriber

            def factory():
                return Subscriber([CARDS_TOPIC, USB_TOPIC])
        try:
            subscriber = factory()
        except Exception as error:
            logger.warning(
                "Could not subscribe to card and USB events: %s", error)
            return
        self._subscriber = subscriber
        self._subscriber_thread = threading.Thread(
            target=self._subscriber_loop, args=(subscriber,),
            name='jellyfin.offline.events', daemon=True)
        self._subscriber_thread.start()

    def _subscriber_loop(self, subscriber):
        while not self._stop.is_set():
            try:
                topic, _payload = subscriber.receive(timeout=0.2)
            except queue.Empty:
                topic = None
            except Exception as error:
                if not self._stop.is_set():
                    logger.warning(
                        "Jellyfin offline event subscriber failed: %s", error)
                return
            if isinstance(topic, str):
                if topic.startswith(USB_TOPIC):
                    self._refresh_storage(force=True)
                    if (self._settings.auto_sync_cards
                            and self._storage_available):
                        self._auto_sync_cards()
                    self._publish_status(force=True)
                elif topic == CARDS_TOPIC:
                    self._cards_deadline = self._clock() + self._card_debounce
            self._run_card_debounce()

    def _run_card_debounce(self):
        with self._lock:
            if self._cards_deadline is None:
                return
            if self._clock() < self._cards_deadline:
                return
            self._cards_deadline = None
        if self._settings.auto_sync_cards:
            self._auto_sync_cards()

    # ------------------------------------------------------------------
    # Configuration and status
    # ------------------------------------------------------------------

    def _publish(self, payload):
        if payload == self._last_published_payload:
            return
        publisher = self._publisher or _default_publisher()
        if publisher is None:
            return
        try:
            publisher.send(OFFLINE_TOPIC, payload)
        except Exception:
            logger.debug("Could not publish the offline status", exc_info=True)
            return
        self._last_published_payload = payload

    def _publish_status(self, force=False):
        now = self._clock()
        if not force and now - self._last_publish < self._publish_interval:
            return
        self._last_publish = now
        self._publish(self.get_status())

    def _free_bytes(self, root=None):
        path = Path(root or (self._store.root if self._store else '.'))
        try:
            return int(self._disk_usage(path).free)
        except OSError:
            return None

    def _request_views(self, store):
        active = store.list_requests(ACTIVE_REQUEST_STATES)
        active_ids = {request['id'] for request in active}
        recent = [
            request for request in store.list_requests(limit=10)
            if request['id'] not in active_ids]
        return active + recent

    @plugs.tag
    def get_status(self):
        """Return the complete offline status used by RPC and events."""
        with self._lock:
            store = self._store
        if store is None:
            counts = {state: 0 for state in (
                'queued', 'downloading', 'complete', 'stale', 'error',
                'orphaned')}
            used = 0
            requests = []
            identity_ok = False
            free = None
        else:
            counts = store.count_states()
            used = store.used_bytes()
            requests = self._request_views(store)
            identity_ok = store.identity_ok
            free = self._free_bytes(store.root)
        return {
            'can_download': self._can_download,
            'identity_ok': identity_ok,
            'auto_sync_cards': self._settings.auto_sync_cards,
            'used_bytes': used,
            'free_bytes': free,
            'min_free_bytes': self._settings.min_free_bytes,
            'track_states': counts,
            'requests': requests,
            'storage_target': self._settings.target,
            'storage_available': self._storage_available,
            'storage_error': self._storage_error,
            'storage_path': (str(self._store.root) if store else None),
        }

    def _refresh_permission(self, strict=False):
        get_user = getattr(self._api, 'get_current_user', None)
        if not callable(get_user):
            self._can_download = None
            return None
        try:
            user = get_user()
        except Exception as error:
            if strict:
                raise OfflineRequestError(
                    f'Could not check the Jellyfin download permission: {error}',
                    'permission_unavailable')
            logger.warning(
                "Could not check the Jellyfin download permission: %s", error)
            return self._can_download
        policy = user.get('Policy') if isinstance(user, dict) else None
        value = (policy.get('EnableContentDownloading')
                 if isinstance(policy, dict) else None)
        self._can_download = value if isinstance(value, bool) else None
        return self._can_download

    # ------------------------------------------------------------------
    # Store access used by playback and the stream proxy
    # ------------------------------------------------------------------

    def local_file(self, track_id):
        """Return ``(path, content_type)`` for a locally held track, if any."""
        with self._lock:
            if not self._storage_available or self._store is None:
                return None
            store = self._store
        return store.local_file(track_id)

    def mark_local_error(self, track_id):
        """Record that an offline file is no longer readable."""
        with self._lock:
            if not self._storage_available or self._store is None:
                return
            track = self._store.get_track(track_id)
            if track is not None:
                self._store.set_track_state(
                    track_id, 'error', error='file_unreadable')

    def get_track(self, track_id):
        """Return the offline track row when the storage is usable."""
        with self._lock:
            if not self._storage_available or self._store is None:
                return None
            if not self._store.identity_ok:
                return None
            return self._store.get_track(track_id)

    def get_album(self, album_id):
        """Return the offline album row when the storage is usable."""
        with self._lock:
            if not self._storage_available or self._store is None:
                return None
            if not self._store.identity_ok:
                return None
            return self._store.get_album(album_id)

    def list_albums(self):
        """Return all offline albums when the storage is usable."""
        with self._lock:
            if not self._storage_available or self._store is None:
                return []
            if not self._store.identity_ok:
                return []
            return self._store.list_albums()

    def list_tracks(self, album_id=None, states=None):
        """Return offline tracks, optionally filtered, when usable."""
        with self._lock:
            if not self._storage_available or self._store is None:
                return []
            if not self._store.identity_ok:
                return []
            return self._store.list_tracks(album_id=album_id, states=states)

    def list_track_state_rows(self, album_id=None):
        """Return track state rows when the storage is usable."""
        with self._lock:
            if not self._storage_available or self._store is None:
                return []
            if not self._store.identity_ok:
                return []
            return self._store.list_track_state_rows(album_id=album_id)

    def album_state(self, album_id):
        """Return the aggregated offline state of an album."""
        tracks = self.list_tracks(album_id=album_id)
        album = self.get_album(album_id)
        return self._album_offline_state(tracks, album)

    def _album_offline_state(self, tracks, album):
        """Return the offline state from already loaded tracks and album."""
        state = _album_state(tracks)
        expected_ids = _album_metadata_track_ids(album)
        if album is not None and expected_ids is None and state == 'complete':
            return 'partial'
        if expected_ids:
            playable = {
                track['track_id'] for track in tracks
                if track['state'] in PLAYABLE_STATES}
            if any(track_id not in playable for track_id in expected_ids):
                return 'partial' if state in ('complete', 'stale') else state
        return state

    def album_offline_fields(self, album_id, can_download=None):
        """Return the additive offline fields of a library album."""
        tracks = self.list_track_state_rows(album_id=album_id)
        used = self._album_track_bytes(tracks)
        album = self.get_album(album_id)
        return {
            'offline_state': self._album_offline_state(tracks, album),
            'offline_bytes': used,
            'can_download': (
                self._can_download if can_download is None
                else can_download),
        }

    def album_offline_field_map(self, album_ids=None, can_download=None):
        """Return the additive offline fields for library albums."""
        requested = None
        if album_ids is not None:
            requested = {str(album_id) for album_id in album_ids}
        value = self._can_download if can_download is None else can_download
        result = {
            album_id: {
                'offline_state': 'none',
                'offline_bytes': 0,
                'can_download': value,
            }
            for album_id in (requested or ())
        }
        with self._lock:
            store = self._store
            if not self._storage_available or store is None:
                return result
            if not store.identity_ok:
                return result
            revision = store.album_fields_revision()
            key = (revision, value)
            if (self._album_fields_store is store
                    and self._album_fields_cache_key == key):
                fields = self._album_fields_cache
            else:
                fields = self._build_album_offline_fields(store, value)
                self._album_fields_cache = fields
                self._album_fields_cache_key = key
                self._album_fields_store = store
        if requested is None:
            return {
                album_id: dict(item) for album_id, item in fields.items()
            }
        for album_id in requested:
            item = fields.get(album_id)
            if item is not None:
                result[album_id] = dict(item)
        return result

    def _build_album_offline_fields(self, store, value):
        """Build the offline fields of every offline album once."""
        tracks = store.list_track_state_rows()
        albums = {
            str(album['album_id']): album
            for album in store.list_albums()
        }
        tracks_by_album = {}
        for track in tracks:
            album_id = str(track.get('album_id') or '')
            tracks_by_album.setdefault(album_id, []).append(track)
        fields = {}
        for album_id, album_tracks in tracks_by_album.items():
            fields[album_id] = {
                'offline_state': self._album_offline_state(
                    album_tracks, albums.get(album_id)),
                'offline_bytes': self._album_track_bytes(
                    album_tracks, store),
                'can_download': value,
            }
        return fields

    def _album_track_bytes(self, tracks, store=None):
        """Sum the stored final file sizes, with a filesystem fallback."""
        store = store or self._store
        used = 0
        for track in tracks:
            size = track.get('size_bytes')
            if size is not None and track.get('file_name'):
                used += int(size)
                continue
            path = store._find_final_file(
                track['track_id'], track.get('file_name')) if store else None
            if path is not None and path.is_file():
                try:
                    used += path.stat().st_size
                except OSError:
                    continue
        return used

    def track_offline_fields(self, track_id, can_download=None):
        """Return the additive offline fields of a library track."""
        track = self.get_track(track_id)
        if track is None:
            return {
                'offline_state': 'none',
                'offline_bytes': 0,
                'can_download': (
                    self._can_download if can_download is None
                    else can_download),
            }
        used = 0
        path = self._store._find_final_file(
            track_id, track['file_name']) if self._store else None
        if path is not None and path.is_file():
            try:
                used = path.stat().st_size
            except OSError:
                used = 0
        return {
            'offline_state': track['state'],
            'offline_bytes': used,
            'can_download': (
                self._can_download if can_download is None
                else can_download),
        }

    def offline_album_metadata(self):
        """Return the metadata of all offline albums."""
        with self._lock:
            store = self._store
            if store is None:
                return []
            revision = store.album_fields_revision()
            if (self._album_metadata_store is store
                    and self._album_metadata_revision == revision):
                metadata = self._album_metadata_cache
            else:
                metadata = [
                    album['metadata'] for album in store.list_albums()
                ]
                self._album_metadata_cache = metadata
                self._album_metadata_revision = revision
                self._album_metadata_store = store
        return list(metadata)

    def offline_track_metadata(self, album_id):
        """Return playable track metadata of an offline album."""
        tracks = self.list_tracks(album_id=album_id)
        return [
            track['metadata'] for track in tracks
            if track['state'] in PLAYABLE_STATES
            and self.local_file(track['track_id']) is not None]

    def album_is_complete(self, album_id):
        """Return whether every track of the album is locally playable."""
        tracks = self.list_tracks(album_id=album_id)
        if not tracks:
            return False
        album = self.get_album(album_id)
        expected_ids = _album_metadata_track_ids(album)
        if not expected_ids:
            return False
        playable = {
            track['track_id'] for track in tracks
            if track['state'] in PLAYABLE_STATES
            and self.local_file(track['track_id']) is not None}
        return all(track_id in playable for track_id in expected_ids)

    @property
    def can_download(self):
        """Return the cached download permission of the current user."""
        return self._can_download

    # ------------------------------------------------------------------
    # Storage target handling
    # ------------------------------------------------------------------

    def _mounts(self):
        if self._usb_storage is None:
            return None
        try:
            status = self._usb_storage.get_status()
        except Exception as error:
            logger.warning("Could not read the USB storage status: %s", error)
            return None
        mounts = status.get('mounts') if isinstance(status, dict) else None
        return mounts if isinstance(mounts, list) else None

    def _usb_mount(self, uuid):
        for mount in self._mounts() or []:
            if not isinstance(mount, dict):
                continue
            if str(mount.get('uuid')) == str(uuid):
                return mount
        return None

    def _target_mount_point(self, target):
        """Return ``(mount_point, error)`` for a USB target."""
        if not isinstance(target, str) or not target.startswith('usb:'):
            return None, 'invalid_target'
        uuid = target[4:]
        if not _valid_item_id(uuid):
            return None, 'invalid_target'
        mount = self._usb_mount(uuid)
        if mount is None or mount.get('state') != 'mounted':
            return None, 'unavailable'
        mount_point = mount.get('mount_point')
        if not isinstance(mount_point, str) or not mount_point:
            return None, 'unavailable'
        if mount.get('read_only'):
            return None, 'not_writable'
        try:
            writable = os.access(mount_point, os.W_OK, effective_ids=True)
        except TypeError:
            writable = os.access(mount_point, os.W_OK)
        if not writable:
            return None, 'not_writable'
        return mount_point, None

    def _prepare_usb_root(self, mount_point):
        try:
            phoniebox = Path(mount_point) / '.phoniebox'
            phoniebox.mkdir(exist_ok=True)
            ignore = phoniebox / '.mpdignore'
            if not ignore.exists():
                ignore.write_text('*\n', encoding='utf-8')
            root = phoniebox / 'jellyfin-offline'
            root.mkdir(exist_ok=True)
            return root, None
        except OSError as error:
            if error.errno in (errno.EACCES, errno.EPERM, errno.EROFS):
                return None, 'not_writable'
            logger.warning(
                "Could not prepare the USB offline directory: %s", error)
            return None, 'storage_error'

    def _resolve_target_root(self, target, prepare=True):
        if target == 'internal':
            return Path(self._settings.path).expanduser(), None
        mount_point, error = self._target_mount_point(target)
        if error:
            return None, error
        if not prepare:
            return (Path(mount_point) / '.phoniebox' / 'jellyfin-offline',
                    None)
        return self._prepare_usb_root(mount_point)

    def _bind_identity(self, store):
        host = getattr(self._api, 'host', '')
        user_id = getattr(self._api, 'user_id', '') or ''
        username = getattr(self._api, 'username', '') or ''
        return store.bind_identity(host, user_id, username)

    def _refresh_storage(self, force=False):
        target = self._settings.target
        with self._lock:
            if (self._store is not None
                    and self._store_target == target
                    and self._storage_available):
                if not force:
                    self._bind_identity(self._store)
                    return
                root, error = self._resolve_target_root(target, prepare=False)
                if (error is None
                        and self._store.root == Path(root).expanduser()):
                    self._bind_identity(self._store)
                    return
            root, error = self._resolve_target_root(target)
            if error:
                self._storage_available = False
                self._storage_error = error
                self._store = None
                self._store_target = target
                return
            self._store = OfflineStore(
                root,
                host=getattr(self._api, 'host', '') or '',
                user_id=getattr(self._api, 'user_id', '') or '',
                username=getattr(self._api, 'username', '') or '')
            self._store_target = target
            self._storage_available = True
            self._storage_error = None

    def _writable_targets(self):
        targets = [{'target': 'internal', 'available': True}]
        for mount in self._mounts() or []:
            if not isinstance(mount, dict):
                continue
            uuid = mount.get('uuid')
            if not _valid_item_id(str(uuid or '')):
                continue
            target = f'usb:{uuid}'
            mount_point, error = self._target_mount_point(target)
            if error:
                continue
            targets.append({
                'target': target,
                'available': True,
                'label': mount.get('label') or '',
                'mount_point': mount_point,
                'free_bytes': mount.get('free_bytes'),
                'size_bytes': mount.get('size_bytes'),
            })
        return targets

    @plugs.tag
    def get_storage_targets(self):
        """Return the current target, its state and all selectable targets."""
        status = self.get_status()
        return {
            'target': self._settings.target,
            'storage_available': self._storage_available,
            'storage_error': self._storage_error,
            'used_bytes': status['used_bytes'],
            'free_bytes': status['free_bytes'],
            'min_free_bytes': self._settings.min_free_bytes,
            'targets': self._writable_targets(),
        }

    # ------------------------------------------------------------------
    # Cards and preflight
    # ------------------------------------------------------------------

    def _load_cards(self):
        try:
            return self._cards_loader()
        except Exception as error:
            logger.warning("Could not read the card database: %s", error)
            return {}

    def _scan_card_targets(self):
        return card_targets(self._load_cards())

    def _target_has_missing(self, uri):
        kind, item_id = parse_content_uri(uri)
        store = self._store
        if kind is None or store is None:
            return False
        if kind == 'track':
            track = store.get_track(item_id)
            return track is None or not self._playable_file(store, item_id)
        tracks = store.list_tracks(album_id=item_id)
        if not tracks:
            return True
        return any(not self._playable_file(store, track['track_id'])
                   for track in tracks)

    @staticmethod
    def _playable_file(store, track_id):
        track = store.get_track(track_id)
        if track is None or track['state'] not in PLAYABLE_STATES:
            return False
        path = store._find_final_file(track_id, track['file_name'])
        return path is not None and path.is_file()

    def auto_sync_cards(self):
        """Enqueue the missing card targets when auto-sync is enabled."""
        if not self._settings.auto_sync_cards:
            return None
        targets = [
            uri for uri in self._scan_card_targets()
            if self._target_has_missing(uri)
            and not self._target_is_active(uri)]
        if not targets:
            return None
        with self._lock:
            if (self._migration_active() or not self._storage_available
                    or self._has_active_cards_request()):
                return None
            request_id = self._store.create_request(
                'cards', target=targets,
                priority=REQUEST_PRIORITIES['cards'], state='queued')
        self._wake.set()
        self._publish_status(force=True)
        return request_id

    def _has_active_cards_request(self):
        store = self._store
        if store is None:
            return False
        return any(
            request['kind'] == 'cards'
            for request in store.list_requests(ACTIVE_REQUEST_STATES))

    def _target_is_active(self, uri):
        store = self._store
        if store is None:
            return False
        active = store.active_track_ids()
        if not active:
            return False
        kind, item_id = parse_content_uri(uri)
        if kind == 'track':
            return item_id in active
        if kind == 'album':
            album_tracks = store.list_tracks(album_id=item_id)
            if any(track['track_id'] in active for track in album_tracks):
                return True
            for request in store.list_requests(ACTIVE_REQUEST_STATES):
                if request['kind'] == 'library':
                    return True
        return False

    def _auto_sync_cards(self):
        try:
            return self.auto_sync_cards()
        except Exception as error:
            logger.warning("Jellyfin card auto-sync failed: %s", error)
            return None

    @plugs.tag
    def download_items(self, content_uris):
        """Queue explicit downloads for album and track content URIs."""
        if not isinstance(content_uris, (list, tuple)) or not content_uris:
            return self._error('invalid_content_uri',
                               'At least one content URI is required')
        for uri in content_uris:
            if parse_content_uri(uri)[0] is None:
                return self._error(
                    'invalid_content_uri', f'Invalid content URI: {uri!r}')
        return self._create_download_request(
            'items', list(content_uris), 'queued')

    @plugs.tag
    def prepare_cards(self):
        """Create a preflight request for all currently linked cards."""
        return self._create_download_request('cards', None, 'preparing')

    @plugs.tag
    def prepare_library(self):
        """Create a preflight request for the complete Jellyfin library."""
        return self._create_download_request('library', None, 'preparing')

    def _create_download_request(self, kind, target, state):
        with self._lock:
            if self._migration_active():
                return self._error(
                    'busy', 'A storage migration is in progress')
            if not self._storage_available or self._store is None:
                return self._error(
                    'storage_unavailable',
                    'The offline storage is not available')
            if not self._store.identity_ok:
                return self._error(
                    'identity_mismatch',
                    'The offline store belongs to another Jellyfin user')
            request_id = self._store.create_request(
                kind, target=target, priority=REQUEST_PRIORITIES[kind],
                state=state)
        self._wake.set()
        self._publish_status(force=True)
        result = {'ok': True, 'request_id': request_id}
        result.update(self.get_status())
        return result

    @plugs.tag
    def confirm_download(self, request_id):
        """Confirm a prepared request and queue it for downloading."""
        with self._lock:
            store = self._store
            if store is None:
                return self._error(
                    'storage_unavailable', 'The offline storage is not available')
            request = store.get_request(request_id)
            if request is None:
                return self._error('not_found', 'Unknown request')
            if request['state'] != 'awaiting_confirmation':
                return self._error(
                    'not_confirmable', 'The request does not wait for confirmation')
            total_bytes = request.get('total_bytes')
            free = self._free_bytes(store.root)
            if (total_bytes is not None and free is not None
                    and total_bytes + self._settings.min_free_bytes > free):
                return self._error(
                    'not_enough_space', 'Not enough free space for this download')
            store.update_request(request_id, state='queued')
        self._wake.set()
        self._publish_status(force=True)
        result = {'ok': True, 'request_id': request_id}
        result.update(self.get_status())
        return result

    # ------------------------------------------------------------------
    # Requests and cancellation
    # ------------------------------------------------------------------

    def _cursor_event(self, request_id):
        with self._lock:
            return self._cancel_events.setdefault(
                request_id, threading.Event())

    def _request_cancelled(self, request_id, event):
        if self._stop.is_set() or event.is_set():
            return True
        request = self._store.get_request(request_id)
        return request is None or request['state'] == 'cancelled'

    @plugs.tag
    def cancel_download(self, request_id):
        """Stop a request and drop its unfinished assignments."""
        with self._lock:
            store = self._store
            if store is None:
                return self._error(
                    'storage_unavailable', 'The offline storage is not available')
            request = store.get_request(request_id)
            if request is None:
                return self._error('not_found', 'Unknown request')
            if request['state'] not in ACTIVE_REQUEST_STATES:
                return self._error(
                    'not_cancellable', 'The request is not active')
            self._cursor_event(request_id).set()
            if request['kind'] == 'storage_migration':
                store.update_request(
                    request_id, state='cancelled',
                    finished_at=time.time())
                self._publish_status(force=True)
                result = {'ok': True, 'request_id': request_id}
                result.update(self.get_status())
                return result
            items = store.get_request_items(request_id)
            affected = sorted({
                item['track_id'] for item in items
                if item['state'] in ('queued', 'downloading')})
            store.update_request(
                request_id, state='cancelled', finished_at=time.time())
            store.delete_request_items(
                request_id, ('queued', 'downloading', 'cancelled'))
            self._cleanup_unfinished_tracks(request_id, affected)
        self._wake.set()
        self._publish_status(force=True)
        result = {'ok': True, 'request_id': request_id}
        result.update(self.get_status())
        return result

    def _cleanup_unfinished_tracks(self, request_id, track_ids):
        if not track_ids:
            return
        store = self._store
        needed = store.active_track_ids(exclude_request=request_id)
        for track_id in track_ids:
            if track_id in needed:
                continue
            _unlink(store.partial_path(track_id))
            track = store.get_track(track_id)
            if track is not None and track['state'] not in PLAYABLE_STATES:
                store.remove_track(track_id)

    @plugs.tag
    def remove_items(self, content_uris):
        """Delete offline files and index entries for the given URIs."""
        if not isinstance(content_uris, (list, tuple)) or not content_uris:
            return self._error('invalid_content_uri',
                               'At least one content URI is required')
        with self._lock:
            store = self._store
            if store is None:
                return self._error(
                    'storage_unavailable', 'The offline storage is not available')
            removed = set()
            albums = set()
            for uri in content_uris:
                kind, item_id = parse_content_uri(uri)
                if kind is None:
                    return self._error(
                        'invalid_content_uri', f'Invalid content URI: {uri!r}')
                if kind == 'album':
                    albums.add(item_id)
                    removed.update(store.remove_album(item_id))
                else:
                    track = store.get_track(item_id)
                    if track is not None:
                        removed.add(item_id)
                        if track.get('album_id'):
                            albums.add(str(track['album_id']))
                    store.remove_track(item_id)
            for album_id in albums:
                self._unpin_album_cover(album_id)
            self._cancel_removed_assignments(removed)
        self._wake.set()
        self._publish_status(force=True)
        result = {'ok': True}
        result.update(self.get_status())
        return result

    def _cancel_removed_assignments(self, removed):
        if not removed:
            return
        store = self._store
        for request in store.list_requests(ACTIVE_REQUEST_STATES):
            items = store.get_request_items(request['id'])
            affected = {item['track_id'] for item in items} & removed
            if not affected:
                continue
            for track_id in affected:
                store.update_request_item(
                    request['id'], track_id, 'cancelled', error='removed')
            store.delete_request_items(request['id'], ('cancelled',))
            if not any(item['state'] in ('queued', 'downloading')
                       for item in store.get_request_items(request['id'])):
                self._finalize_request(request['id'])

    @plugs.tag
    def clear_all(self):
        """Cancel all requests and empty the offline store."""
        with self._lock:
            store = self._store
            if store is None:
                return self._error(
                    'storage_unavailable', 'The offline storage is not available')
            for request in store.list_requests(ACTIVE_REQUEST_STATES):
                self._cursor_event(request['id']).set()
                store.update_request(
                    request['id'], state='cancelled', finished_at=time.time())
            for album in store.list_albums():
                self._unpin_album_cover(album['album_id'])
            store.clear()
        self._publish_status(force=True)
        result = {'ok': True}
        result.update(self.get_status())
        return result

    @plugs.tag
    def set_auto_sync_cards(self, enabled):
        """Persist the card auto-sync switch and run it immediately."""
        self._settings.set_auto_sync_cards(bool(enabled))
        if enabled:
            self.auto_sync_cards()
        self._publish_status(force=True)
        result = {'ok': True}
        result.update(self.get_status())
        return result

    @plugs.tag
    def verify_offline(self, priority=None):
        """Queue a background verification of the offline tracks."""
        with self._lock:
            store = self._store
            if store is None:
                return self._error(
                    'storage_unavailable', 'The offline storage is not available')
            request_id = store.create_request(
                'verify',
                priority=(REQUEST_PRIORITIES['verify']
                          if priority is None else int(priority)),
                state='queued')
        self._wake.set()
        self._publish_status(force=True)
        result = {'ok': True, 'request_id': request_id}
        result.update(self.get_status())
        return result

    # ------------------------------------------------------------------
    # Storage target changes
    # ------------------------------------------------------------------

    def _migration_active(self):
        store = self._store
        if store is None:
            return False
        return any(request['kind'] == 'storage_migration'
                   and request['state'] in ACTIVE_REQUEST_STATES
                   for request in store.list_requests(ACTIVE_REQUEST_STATES))

    def _busy_requests(self):
        store = self._store
        if store is None:
            return []
        return store.list_requests(ACTIVE_REQUEST_STATES)

    @staticmethod
    def _validate_storage_change(target, action):
        if target != 'internal' and not (
                isinstance(target, str) and target.startswith('usb:')
                and _valid_item_id(target[4:])):
            return JellyfinOffline._error(
                'invalid_target', 'Invalid storage target')
        if action not in ('migrate', 'leave', 'delete'):
            return JellyfinOffline._error(
                'invalid_action', 'Invalid storage action')
        return None

    @plugs.tag
    def change_storage_target(self, target, action):
        """Switch the offline target with migrate, leave or delete."""
        validation = self._validate_storage_change(target, action)
        if validation is not None:
            return validation
        with self._lock:
            if self._busy_requests():
                return self._error(
                    'busy', 'There are active offline requests')
            if target == self._settings.target:
                return self._ok_status()
            new_root, error = self._resolve_target_root(target)
            if error:
                return self._error(
                    'storage_unavailable' if error == 'unavailable'
                    else error, 'The destination target is not usable')
            old_store = self._store
            if old_store is None and action != 'leave':
                return self._error(
                    'storage_unavailable',
                    'The current offline storage is not available')
            if not self._store_has_data(old_store):
                self._switch_target(target)
                return self._ok_status()
            old_bytes = old_store.used_bytes() if old_store else 0
            if action == 'migrate':
                return self._start_migration(
                    target, old_store, old_bytes, new_root)
            if action == 'delete':
                self._delete_old_store(old_store)
            self._switch_target(target)
        return self._ok_status()

    @staticmethod
    def _store_has_data(store):
        return bool(store and (store.list_tracks() or store.list_albums()))

    def _start_migration(self, target, old_store, old_bytes, new_root):
        free = self._free_bytes(new_root)
        if (free is not None
                and old_bytes + self._settings.min_free_bytes > free):
            return self._error(
                'not_enough_space',
                'Not enough free space on the destination target')
        if self._target_has_data(new_root):
            return self._error(
                'target_not_empty',
                'The destination target already contains offline data')
        request_id = old_store.create_request(
            'storage_migration', target=target,
            priority=REQUEST_PRIORITIES['storage_migration'],
            state='queued', total_bytes=old_bytes)
        self._wake.set()
        self._publish_status(force=True)
        result = {'ok': True, 'request_id': request_id}
        result.update(self.get_status())
        return result

    def _delete_old_store(self, old_store):
        for album in old_store.list_albums():
            self._unpin_album_cover(album['album_id'])
        old_store.clear()

    def _ok_status(self):
        result = {'ok': True}
        result.update(self.get_status())
        return result

    @staticmethod
    def _target_has_data(root):
        store = OfflineStore(root)
        return bool(store.list_tracks() or store.list_albums())

    def _switch_target(self, target):
        self._settings.set_target(target)
        self._store = None
        self._store_target = target
        self._refresh_storage(force=True)
        self._publish_status(force=True)

    # ------------------------------------------------------------------
    # Cover pinning
    # ------------------------------------------------------------------

    def _album_image_tag(self, album):
        metadata = (album or {}).get('metadata') or album or {}
        tags = metadata.get('ImageTags')
        if isinstance(tags, dict):
            return str(tags.get('Primary') or '')
        return ''

    def _cover_fetcher(self, album_id):
        def fetch():
            return self._api.get_coverart(
                album_id, max_size=self._cover_max_size)
        return fetch

    def _pin_album_cover(self, album_id, metadata):
        cover_cache = self._cover_cache
        if cover_cache is None or not album_id:
            return
        image_tag = ''
        if isinstance(metadata, dict):
            tags = metadata.get('ImageTags')
            if isinstance(tags, dict):
                image_tag = str(tags.get('Primary') or '')
        try:
            if hasattr(cover_cache, 'pin'):
                cover_cache.pin(
                    'jellyfin', f'jellyfin:album:{album_id}', image_tag,
                    self._cover_fetcher(album_id))
            else:
                cover_cache.resolve(
                    'jellyfin', f'jellyfin:album:{album_id}', image_tag,
                    self._cover_fetcher(album_id))
        except Exception as error:
            logger.warning(
                "Could not pin the cover of Jellyfin album %s: %s",
                album_id, error)

    def _unpin_album_cover(self, album_id):
        cover_cache = self._cover_cache
        if cover_cache is None or not album_id:
            return
        unpin = getattr(cover_cache, 'unpin', None)
        if not callable(unpin):
            return
        try:
            unpin('jellyfin', f'jellyfin:album:{album_id}')
        except Exception as error:
            logger.warning(
                "Could not unpin the cover of Jellyfin album %s: %s",
                album_id, error)

    # ------------------------------------------------------------------
    # Dispatcher and workers
    # ------------------------------------------------------------------

    def _dispatcher_loop(self):
        while not self._stop.is_set():
            try:
                self._tick()
            except Exception:
                logger.exception("Jellyfin offline dispatcher failed")
            self._wake.wait(self._poll_interval)
            self._wake.clear()

    def _tick(self):
        try:
            self._dispatch_preparations()
            self._dispatch_special()
            self._dispatch_requests()
            self._dispatch_tracks()
            self._run_card_debounce()
            self._publish_status()
        except sqlite3.OperationalError:
            # A removable target can disappear before the USB status event
            # reaches the manager. Re-check the target instead of reporting
            # the missing index as a dispatcher failure.
            _root, error = self._resolve_target_root(
                self._settings.target, prepare=False)
            if error is None:
                raise
            self._refresh_storage(force=True)

    def _dispatch_preparations(self):
        store = self._store
        if store is None:
            return
        downloadable = ('preparing', 'queued')
        for request in store.list_requests(downloadable):
            if request['kind'] not in DOWNLOAD_KINDS:
                continue
            if store.get_request_items(request['id']):
                continue
            with self._lock:
                if request['id'] in self._preparing_requests:
                    continue
                self._preparing_requests.add(request['id'])
            future = self._preparer.submit(
                self._prepare_request_worker, request['id'])
            self._track_future(future, self._preparer_futures)

    def _track_future(self, future, collection):
        with self._lock:
            collection.add(future)

        def done(_future):
            with self._lock:
                collection.discard(future)
            self._wake.set()

        future.add_done_callback(done)

    def _dispatch_special(self):
        store = self._store
        if store is None:
            return
        for request in store.list_requests(('queued',)):
            if request['kind'] not in SPECIAL_KINDS:
                continue
            with self._lock:
                if request['id'] in self._special_requests:
                    continue
                self._special_requests.add(request['id'])
            store.update_request(
                request['id'], state='running',
                started_at=time.time())
            if request['kind'] == 'verify':
                future = self._special_executor.submit(
                    self._verify_request_worker, request['id'])
            else:
                future = self._special_executor.submit(
                    self._migrate_request_worker, request['id'])
            self._track_future(future, self._special_futures)

    def _dispatch_requests(self):
        store = self._store
        if store is None:
            return
        for request in store.list_requests(('queued', 'running')):
            if request['kind'] not in DOWNLOAD_KINDS:
                continue
            current = request
            if request['id'] not in self._reconciled_requests:
                self._reconciled_requests.add(request['id'])
                if self._complete_ready_request_items(store, request['id']):
                    self._after_item_finished(request['id'])
                    current = store.get_request(request['id'])
                    if (current is None
                            or current['state'] not in ('queued', 'running')):
                        continue
            if current['state'] != 'queued':
                continue
            items = store.get_request_items(current['id'])
            if current['total_items'] == 0 and not items:
                continue
            store.update_request(
                current['id'], state='running', started_at=time.time())

    def _complete_ready_request_items(self, store, request_id):
        ready = []
        for item in store.queued_complete_track_files(request_id):
            path = store._find_final_file(
                item['track_id'], item['file_name'])
            if path is not None and path.is_file():
                ready.append(item['track_id'])
        if not ready:
            return 0
        return store.complete_request_items(request_id, ready)

    def _dispatch_tracks(self):
        store = self._store
        if store is None:
            return
        slots = self._settings.download_workers - len(self._download_futures)
        if slots <= 0:
            return
        requests = [
            request for request in store.list_requests(('running',))
            if request['kind'] in DOWNLOAD_KINDS
        ]
        requests.sort(key=lambda item: (-int(item['priority']), item['id']))
        for request in requests:
            while slots > 0:
                track_id = store.next_queued_request_item(request['id'])
                if track_id is None:
                    break
                store.update_request_item(
                    request['id'], track_id, 'downloading')
                future = self._workers.submit(
                    self._download_track_worker, request['id'], track_id)
                self._track_future(future, self._download_futures)
                slots -= 1

    def _prepare_request_worker(self, request_id):
        try:
            self._prepare_request(request_id)
        except OfflineRequestError as error:
            self._fail_request(request_id, error.message)
        except Exception as error:
            logger.warning(
                "Could not prepare Jellyfin offline request %s: %s",
                request_id, error)
            self._fail_request(
                request_id, f'Could not prepare the request: {error}')
        finally:
            with self._lock:
                self._preparing_requests.discard(request_id)
            self._wake.set()

    def _prepare_request(self, request_id):
        store = self._store
        request = store.get_request(request_id)
        if request is None or request['state'] not in (
                'preparing', 'queued'):
            return
        self._refresh_permission(strict=True)
        if self._can_download is False:
            raise OfflineRequestError(
                'Download is not allowed for this Jellyfin user',
                'download_not_allowed')
        uris = self._request_uris(request)
        include_stale = not (
            request['kind'] == 'cards' and request.get('target'))
        tracks, albums = self._fetch_targets(uris)
        for album_id, metadata in albums:
            store.upsert_album(album_id, metadata)
            self._pin_album_cover(album_id, metadata)
        needed = []
        for item in tracks:
            item_id = item.get('Id')
            if not item_id:
                continue
            if item.get('CanDownload') is False:
                raise OfflineRequestError(
                    f'Download is not allowed for track {item_id}',
                    'download_not_allowed')
            if self._needs_download(item, include_stale):
                needed.append(item)
        for item in needed:
            self._store_track(item)
        total_bytes = self._total_bytes(needed)
        self._apply_prepared_request(request, needed, total_bytes)

    def _apply_prepared_request(self, request, needed, total_bytes):
        store = self._store
        request_id = request['id']
        current = store.get_request(request_id)
        if current is None or current['state'] == 'cancelled':
            return
        for item in needed:
            store.add_request_item(request_id, item['Id'])
        if not needed:
            store.update_request(
                request_id, state='complete', total_items=0,
                done_items=0, total_bytes=0, finished_at=time.time())
            self._publish_status(force=True)
            return
        state = ('awaiting_confirmation'
                 if request['kind'] in ('cards', 'library')
                 and not request.get('target') else 'queued')
        store.update_request(
            request_id, state=state, total_items=len(needed),
            done_items=0, total_bytes=total_bytes)
        self._wake.set()
        self._publish_status(force=True)

    @staticmethod
    def _total_bytes(items):
        total = 0
        for item in items:
            size = media_source_size(item)
            if size is None:
                return None
            total += size
        return total

    def _store_track(self, item):
        store = self._store
        track_id = str(item['Id'])
        album_id = item.get('AlbumId') or ''
        existing = store.get_track(track_id)
        fingerprint = track_fingerprint(item)
        if existing is None:
            store.upsert_track(
                track_id, album_id, item, fingerprint=fingerprint,
                expected_bytes=media_source_size(item), state='queued')
            return
        if existing['state'] == 'complete':
            if existing.get('fingerprint') != fingerprint:
                store.set_track_state(track_id, 'stale')
            elif not self._playable_file(store, track_id):
                store.set_track_state(track_id, 'queued')
        elif existing['state'] in ('error', 'orphaned'):
            if not self._playable_file(store, track_id):
                store.set_track_state(track_id, 'queued')

    def _request_uris(self, request):
        kind = request['kind']
        target = request.get('target')
        if target:
            try:
                uris = json.loads(target)
            except (TypeError, ValueError):
                raise OfflineRequestError(
                    'The request target is not a valid content list',
                    'invalid_content_uri')
            if not isinstance(uris, list):
                uris = [uris]
            return [uri for uri in uris if parse_content_uri(uri)[0]]
        if kind == 'cards':
            return self._scan_card_targets()
        if kind == 'library':
            albums = self._api.get_albums() or []
            return [
                f'{ALBUM_URI_PREFIX}{album["Id"]}'
                for album in albums
                if isinstance(album, dict) and album.get('Id')]
        raise OfflineRequestError('Unsupported request kind', 'invalid_request')

    def _fetch_targets(self, uris):
        tracks = []
        albums = []
        for uri in uris:
            kind, item_id = parse_content_uri(uri)
            if kind == 'album':
                self._fetch_album(item_id, tracks, albums)
            elif kind == 'track':
                self._fetch_track(item_id, tracks, albums)
        return tracks, albums

    def _fetch_album(self, album_id, tracks, albums):
        try:
            children = self._api.get_album_children(album_id) or []
        except Exception as error:
            raise OfflineRequestError(
                f'Could not load album {album_id}: {error}',
                'album_unavailable')
        metadata = self._album_metadata(album_id, children)
        metadata['OfflineTrackIds'] = [
            str(child['Id']) for child in children
            if isinstance(child, dict) and child.get('Id')]
        albums.append((album_id, metadata))
        for child in children:
            if isinstance(child, dict) and child.get('Id'):
                tracks.append(child)
                self._ensure_album_for_track(child, albums)

    def _fetch_track(self, item_id, tracks, albums):
        try:
            item = self._api.get_item(item_id)
        except Exception as error:
            raise OfflineRequestError(
                f'Could not load track {item_id}: {error}',
                'track_unavailable')
        if not isinstance(item, dict) or not item.get('Id'):
            existing = self._store.get_track(item_id)
            if existing is not None:
                self._store.set_track_state(
                    item_id, 'orphaned', error='missing_on_server')
            raise OfflineRequestError(
                f'Track {item_id} was not found on the Jellyfin server',
                'track_not_found')
        tracks.append(item)
        self._ensure_album_for_track(item, albums)

    def _album_metadata(self, album_id, children):
        album = None
        try:
            album = self._api.get_item(album_id)
        except Exception:
            album = None
        if not isinstance(album, dict) or not album.get('Id'):
            first = children[0] if children else {}
            album = {
                'Id': album_id,
                'Name': first.get('Album', ''),
                'AlbumArtist': first.get('AlbumArtist') or ', '.join(
                    first.get('Artists') or []),
            }
            if first.get('ImageTags'):
                album['ImageTags'] = first['ImageTags']
        return album

    def _ensure_album_for_track(self, item, albums):
        album_id = item.get('AlbumId')
        if not album_id:
            return
        store = self._store
        if store.get_album(album_id) is not None:
            return
        if any(entry[0] == album_id for entry in albums):
            return
        album = None
        try:
            album = self._api.get_item(album_id)
        except Exception:
            album = None
        if not isinstance(album, dict) or not album.get('Id'):
            album = {
                'Id': album_id,
                'Name': item.get('Album', ''),
                'AlbumArtist': item.get('AlbumArtist') or ', '.join(
                    item.get('AlbumArtists') or item.get('Artists') or []),
            }
            if item.get('ImageTags'):
                album['ImageTags'] = item['ImageTags']
        albums.append((album_id, album))

    def _needs_download(self, item, include_stale):
        store = self._store
        track_id = str(item['Id'])
        existing = store.get_track(track_id)
        if existing is None:
            return True
        fingerprint = track_fingerprint(item)
        complete = (existing['state'] == 'complete'
                    and existing.get('fingerprint') == fingerprint
                    and self._playable_file(store, track_id))
        if complete:
            return False
        if include_stale:
            return True
        return existing['state'] not in ('complete', 'stale', 'orphaned') or (
            existing['state'] == 'complete'
            and not self._playable_file(store, track_id))

    # ------------------------------------------------------------------
    # Track download worker
    # ------------------------------------------------------------------

    def _download_track_worker(self, request_id, track_id):
        try:
            self._download_track_with_retries(request_id, track_id)
        except Exception as error:
            logger.exception(
                "Unexpected Jellyfin offline download failure for %s: %s",
                track_id, error)
            self._finish_download_error(
                request_id, track_id, str(error), orphaned=False)
        finally:
            self._wake.set()

    def _download_track_with_retries(self, request_id, track_id):
        delays = self._retry_delays
        for attempt in range(len(delays) + 1):
            event = self._cursor_event(request_id)
            try:
                self._download_once(request_id, track_id, event)
            except _Cancelled:
                if self._store is not None:
                    if self._store.get_track(track_id) is None:
                        _unlink(self._store.partial_path(track_id))
                return
            except NotEnoughSpaceError as error:
                self._fail_request(request_id, str(error))
                return
            except PermanentDownloadError as error:
                self._finish_download_error(
                    request_id, track_id, error.message,
                    orphaned=error.orphaned)
                return
            except Exception as error:
                if attempt >= len(delays):
                    self._finish_download_error(
                        request_id, track_id, str(error), orphaned=False)
                    return
                logger.warning(
                    "Jellyfin offline download of %s failed (attempt %d): %s",
                    track_id, attempt + 1, error)
                if self._wait_for_retry(
                        delays[attempt], request_id, event):
                    return
            else:
                self._finish_item_success(request_id, track_id)
                return

    def _wait_for_retry(self, delay, request_id, event):
        deadline = self._clock() + max(0.0, float(delay))
        while self._clock() < deadline:
            if self._request_cancelled(request_id, event):
                return True
            time.sleep(min(0.05, max(0.0, deadline - self._clock())))
        return self._request_cancelled(request_id, event)

    def _download_once(self, request_id, track_id, event):
        store = self._store
        if store is None:
            raise _Cancelled()
        if self._request_cancelled(request_id, event):
            raise _Cancelled()
        existing = store.get_track(track_id)
        if (existing is not None and existing['state'] == 'complete'
                and self._playable_file(store, track_id)):
            return
        item = self._fresh_item(track_id)
        if not item:
            raise PermanentDownloadError(
                'Track was not found on the Jellyfin server', orphaned=True)
        if item.get('CanDownload') is False:
            raise PermanentDownloadError(
                'Download is not allowed for this track')
        existing = existing or {}
        old_fingerprint = existing.get('fingerprint') or ''
        fingerprint = track_fingerprint(item)
        expected = media_source_size(item)
        album_id = item.get('AlbumId') or existing.get('album_id') or ''
        store.update_track_metadata(
            track_id, album_id, item, fingerprint=fingerprint,
            expected_bytes=expected)
        if existing.get('state') not in PLAYABLE_STATES:
            store.set_track_state(track_id, 'downloading')
        self._check_free_space(expected)
        content_type = self._download_to_partial(
            request_id, track_id, item, fingerprint, expected,
            old_fingerprint, event)
        self._finalize_download(
            request_id, track_id, item, fingerprint, expected,
            content_type, event)

    def _check_free_space(self, expected):
        store = self._store
        if store is None:
            return
        free = self._free_bytes(store.root)
        if free is None:
            return
        needed = (expected or 0) + self._settings.min_free_bytes
        if free < needed:
            raise NotEnoughSpaceError(
                'Not enough free space on the offline storage')

    def _fresh_item(self, track_id):
        try:
            item = self._api.get_item(track_id)
        except Exception as error:
            raise RetryableDownloadError(
                f'Could not resolve the track metadata: {error}')
        return item if isinstance(item, dict) and item.get('Id') else None

    def _download_to_partial(self, request_id, track_id, item, fingerprint,
                             expected, old_fingerprint, event):
        store = self._store
        partial = store.partial_path(track_id)
        part_size = partial.stat().st_size if partial.is_file() else 0
        resume = bool(
            part_size and old_fingerprint == fingerprint
            and (expected is None or part_size <= expected))
        if part_size and not resume:
            _unlink(partial)
            part_size = 0
        for _attempt in range(2):
            if self._request_cancelled(request_id, event):
                raise _Cancelled()
            range_start = (part_size if resume and part_size
                           and (expected is None or part_size < expected)
                           else None)
            response = self._open_download(
                track_id, range_start, item, resume)
            try:
                content_type = _content_type_from_response(response, item)
                outcome = self._handle_response_start(
                    response, track_id, range_start, part_size, expected)
                if outcome == 'already_complete':
                    return content_type
                if outcome == 'restart':
                    _unlink(partial)
                    part_size = 0
                    continue
                self._write_response(response, partial, item, event)
            finally:
                try:
                    response.close()
                except Exception:
                    pass
            return content_type
        raise RetryableDownloadError('Could not resume the partial download')

    def _open_download(self, track_id, range_start, item, resume):
        try:
            return self._api.open_download(
                track_id, range_start=range_start,
                etag=(media_source_etag(item) if resume else None))
        except Exception as error:
            raise RetryableDownloadError(
                f'Could not open the download: {error}')

    def _handle_response_start(self, response, track_id, range_start,
                               part_size, expected):
        status = response.status_code
        if status == 416:
            total = _content_range_total(
                (getattr(response, 'headers', None) or {}).get(
                    'Content-Range'))
            if part_size and (expected in (None, part_size)
                              or total == part_size):
                return 'already_complete'
            return 'restart'
        if status in (401, 403):
            raise PermanentDownloadError(
                'Download is not allowed by the Jellyfin server')
        if status == 404:
            raise PermanentDownloadError(
                'Track is no longer available on the Jellyfin server',
                orphaned=True)
        if status >= 500 or status in (408, 429):
            raise RetryableDownloadError(
                f'Jellyfin returned HTTP {status}')
        if status == 206:
            start = _content_range_start(
                (getattr(response, 'headers', None) or {}).get(
                    'Content-Range'))
            if range_start is None or start != range_start:
                return 'restart'
            return 'resume'
        if status == 200:
            return 'full'
        raise PermanentDownloadError(
            f'Unexpected download response HTTP {status}')

    def _write_response(self, response, partial, item, event):
        status = response.status_code
        mode = 'wb' if status == 200 else 'ab'
        partial.parent.mkdir(parents=True, exist_ok=True)
        try:
            with partial.open(mode) as handle:
                os.chmod(partial, 0o600)
                for chunk in response.iter_content(chunk_size=DOWNLOAD_CHUNK):
                    if self._stop.is_set() or event.is_set():
                        raise _Cancelled()
                    if chunk:
                        handle.write(chunk)
                        handle.flush()
                handle.flush()
                os.fsync(handle.fileno())
        except _Cancelled:
            raise
        except Exception as error:
            raise RetryableDownloadError(
                f'Download stream failed: {error}')
        actual = partial.stat().st_size
        expected = media_source_size(item)
        if expected is not None and actual > expected:
            _unlink(partial)
            raise RetryableDownloadError(
                'Download is larger than the expected size')
        if expected is not None and actual != expected:
            raise RetryableDownloadError(
                f'Incomplete download ({actual} of {expected} bytes)')

    def _finalize_download(self, request_id, track_id, item, fingerprint,
                           expected, content_type, event):
        store = self._store
        partial = store.partial_path(track_id)
        if not partial.is_file():
            raise RetryableDownloadError('The partial download is missing')
        if self._request_cancelled(request_id, event):
            raise _Cancelled()
        if store.get_track(track_id) is None:
            raise _Cancelled()
        actual = partial.stat().st_size
        if expected is not None and actual != expected:
            raise RetryableDownloadError(
                f'Incomplete download ({actual} of {expected} bytes)')
        file_name = track_file_name(
            track_id, content_type, item.get('Container'))
        final_path = store.final_path(
            track_id, content_type, item.get('Container'))
        os.chmod(partial, 0o600)
        os.replace(partial, final_path)
        store.update_track_metadata(
            track_id, item.get('AlbumId') or '', item,
            fingerprint=fingerprint, expected_bytes=expected)
        store.mark_track_complete(
            track_id, file_name, content_type, actual, fingerprint)

    def _finish_item_success(self, request_id, track_id):
        store = self._store
        if store is None:
            return
        store.update_request_item(request_id, track_id, 'complete')
        self._after_item_finished(request_id)
        self._publish_status()

    def _finish_download_error(self, request_id, track_id, message,
                               orphaned=False):
        store = self._store
        if store is None:
            return
        request = store.get_request(request_id)
        if request is None or request['state'] == 'cancelled':
            return
        store.update_request_item(
            request_id, track_id, 'error', error=message)
        track = store.get_track(track_id)
        if track is not None and track['state'] not in PLAYABLE_STATES:
            store.set_track_state(
                track_id, 'orphaned' if orphaned else 'error',
                error=message)
        self._after_item_finished(request_id)
        self._publish_status()

    def _after_item_finished(self, request_id):
        store = self._store
        request = store.get_request(request_id)
        if request is None:
            return
        counts = store.request_item_counts(request_id)
        done = sum(
            count for state, count in counts.items()
            if state in ('complete', 'error', 'cancelled'))
        store.update_request(request_id, done_items=done)
        if request['state'] not in ('queued', 'running'):
            return
        if counts.get('queued') or counts.get('downloading'):
            return
        self._finalize_request(request_id)

    def _finalize_request(self, request_id):
        store = self._store
        request = store.get_request(request_id)
        if request is None or request['state'] in (
                'complete', 'error', 'cancelled'):
            return
        items = store.get_request_items(request_id)
        errors = [item for item in items if item['state'] == 'error']
        if errors:
            message = errors[0].get('error') or 'Download failed'
            if len(errors) > 1:
                message = f'{message} ({len(errors)} tracks failed)'
            store.update_request(
                request_id, state='error', error=message,
                finished_at=time.time())
        else:
            store.update_request(
                request_id, state='complete', finished_at=time.time())

    def _fail_request(self, request_id, message):
        store = self._store
        if store is None:
            return
        request = store.get_request(request_id)
        if request is None or request['state'] in (
                'complete', 'error', 'cancelled'):
            return
        store.update_request(
            request_id, state='error', error=message,
            finished_at=time.time())
        for item in store.get_request_items(request_id):
            if item['state'] in ('queued', 'downloading'):
                store.update_request_item(
                    request_id, item['track_id'], 'cancelled', error=message)
        self._publish_status(force=True)

    # ------------------------------------------------------------------
    # Verification and migration workers
    # ------------------------------------------------------------------

    def _verify_request_worker(self, request_id):
        try:
            self._verify_request(request_id)
        except OfflineRequestError as error:
            self._fail_request(request_id, error.message)
        except Exception as error:
            logger.warning(
                "Jellyfin offline verification failed: %s", error)
            self._fail_request(
                request_id, f'Verification failed: {error}')
        finally:
            with self._lock:
                self._special_requests.discard(request_id)
            self._wake.set()

    def _verify_request(self, request_id):
        store = self._store
        request = store.get_request(request_id)
        if request is None or request['state'] != 'running':
            return
        tracks = store.list_tracks(
            states=('complete', 'stale', 'orphaned', 'error'))
        item_ids = [track['track_id'] for track in tracks]
        store.update_request(
            request_id, total_items=len(tracks), done_items=0)
        verified = 0
        for start in range(0, len(item_ids), 100):
            if self._stop.is_set():
                return
            batch = item_ids[start:start + 100]
            items = self._api.get_items_by_ids(
                batch, fields='MediaSources')
            by_id = {
                str(item.get('Id')): item
                for item in items or []
                if isinstance(item, dict) and item.get('Id')}
            for track_id in batch:
                self._verify_track(track_id, by_id.get(track_id))
                verified += 1
                store.update_request(request_id, done_items=verified)
            self._publish_status()
        store.update_request(
            request_id, state='complete', done_items=verified,
            finished_at=time.time())
        self._publish_status(force=True)

    def _verify_track(self, track_id, item):
        store = self._store
        track = store.get_track(track_id)
        if track is None:
            return
        if item is None:
            store.set_track_state(
                track_id, 'orphaned', error='missing_on_server')
            return
        fingerprint = track_fingerprint(item)
        if track.get('fingerprint') and track['fingerprint'] != fingerprint:
            store.set_track_state(
                track_id, 'stale', error='metadata_changed')
        elif track['state'] == 'stale':
            store.set_track_state(track_id, 'complete', error=None)
        elif track['state'] == 'orphaned':
            store.set_track_state(track_id, 'complete', error=None)

    def _migrate_request_worker(self, request_id):
        try:
            self._migrate_request(request_id)
        except _Cancelled:
            self._cancel_migration(request_id)
        except Exception as error:
            logger.warning(
                "Jellyfin offline migration failed: %s", error)
            self._fail_migration(request_id, str(error))
        finally:
            with self._lock:
                self._special_requests.discard(request_id)
            self._wake.set()

    def _migrate_request(self, request_id):
        store = self._store
        request = store.get_request(request_id)
        if request is None or request['state'] != 'running':
            return
        target = request.get('target') or None
        if not target:
            raise OfflineRequestError('Migration target is missing')
        new_root, error = self._resolve_target_root(target)
        if error:
            raise OfflineRequestError(
                f'The destination target is not usable: {error}')
        old_tracks = store.list_tracks()
        total = len(old_tracks)
        store.update_request(
            request_id, total_items=total, done_items=0)
        switched = False
        try:
            _migrated_root, copied = self._copy_store(
                store, new_root, request_id, total)
            if self._migration_cancelled(request_id):
                raise _Cancelled()
            self._verify_migrated(old_tracks, new_root, copied)
            if self._migration_cancelled(request_id):
                raise _Cancelled()
            self._settings.set_target(target)
            self._store = None
            self._store_target = target
            self._refresh_storage(force=True)
            switched = True
            new_store = self._store
            if new_store is not None:
                new_request = new_store.get_request(request_id)
                if (new_request is not None
                        and new_request['state'] != 'cancelled'
                        and not self._migration_cancelled(request_id)):
                    new_store.update_request(
                        request_id, state='complete', done_items=total,
                        finished_at=time.time())
            store.clear()
        except (_Cancelled, Exception):
            if not switched:
                shutil.rmtree(new_root, ignore_errors=True)
            raise
        self._publish_status(force=True)

    def _migration_cancelled(self, request_id):
        if self._stop.is_set():
            return True
        event = self._cancel_events.get(request_id)
        if event is not None and event.is_set():
            return True
        store = self._store
        if store is None:
            return False
        request = store.get_request(request_id)
        return request is None or request['state'] == 'cancelled'

    def _copy_store(self, old_store, new_root, request_id, total):
        new_root = Path(new_root)
        new_root.mkdir(parents=True, exist_ok=True)
        files_dir = new_root / 'files'
        partial_dir = new_root / 'partial'
        files_dir.mkdir(exist_ok=True)
        partial_dir.mkdir(exist_ok=True)
        copied = {}
        for index, track in enumerate(old_store.list_tracks(), start=1):
            if self._stop.is_set() or self._cancel_events.get(
                    request_id, threading.Event()).is_set():
                shutil.rmtree(new_root, ignore_errors=True)
                raise _Cancelled()
            source = old_store._find_final_file(
                track['track_id'], track['file_name'])
            if source is not None and source.is_file():
                destination = files_dir / source.name
                shutil.copy2(source, destination)
                os.chmod(destination, 0o600)
                copied[track['track_id']] = destination
            partial = old_store.partial_path(track['track_id'])
            if partial.is_file():
                shutil.copy2(partial, partial_dir / partial.name)
            if index % 10 == 0 or index == total:
                old_store.update_request(request_id, done_items=index)
                self._publish_status(force=True)
        index_path = new_root / 'index.sqlite'
        shutil.copy2(old_store.index_path, index_path)
        os.chmod(index_path, 0o600)
        return new_root, copied

    def _verify_migrated(self, old_tracks, new_root, copied):
        for track in old_tracks:
            if track['state'] not in PLAYABLE_STATES:
                continue
            destination = copied.get(track['track_id'])
            source = self._store.final_file(track['track_id'])
            if source is None or destination is None:
                raise OfflineRequestError(
                    'The migration did not copy every offline file')
            if source.stat().st_size != destination.stat().st_size:
                raise OfflineRequestError(
                    'The migrated offline file has a different size')
        index_path = Path(new_root) / 'index.sqlite'
        if not index_path.is_file():
            raise OfflineRequestError('The migration did not copy the index')
        migrated = OfflineStore(new_root)
        migrated_ids = {
            track['track_id'] for track in migrated.list_tracks()}
        expected_ids = {
            track['track_id'] for track in old_tracks
            if track['state'] in PLAYABLE_STATES}
        if not expected_ids <= migrated_ids:
            raise OfflineRequestError(
                'The migration did not copy every index entry')
        for track_id in expected_ids:
            track = migrated.get_track(track_id)
            path = migrated._find_final_file(
                track_id, track['file_name'] if track else None)
            if path is None or not path.is_file():
                raise OfflineRequestError(
                    'The migration did not copy every offline file')

    def _fail_migration(self, request_id, message):
        store = self._store
        if store is None:
            return
        request = store.get_request(request_id)
        if request is not None and request['state'] == 'cancelled':
            self._publish_status(force=True)
            return
        store.update_request(
            request_id, state='error', error=message,
            finished_at=time.time())
        self._publish_status(force=True)

    def _cancel_migration(self, request_id):
        store = self._store
        if store is None:
            return
        request = store.get_request(request_id)
        if request is not None and request['state'] != 'complete':
            store.update_request(
                request_id, state='cancelled', error=None,
                finished_at=time.time())
        self._publish_status(force=True)

    # ------------------------------------------------------------------
    # Error helper
    # ------------------------------------------------------------------

    @staticmethod
    def _error(code, message):
        return {'ok': False, 'error': code, 'message': message}


# The RPC methods carry the plugs marker explicitly so the facade stays
# reachable through the player package regardless of import order.
_RPC_METHODS = (
    'get_status', 'download_items', 'prepare_cards', 'prepare_library',
    'confirm_download', 'cancel_download', 'remove_items', 'clear_all',
    'set_auto_sync_cards', 'verify_offline', 'get_storage_targets',
    'change_storage_target',
)
for _rpc_method in _RPC_METHODS:
    setattr(getattr(JellyfinOffline, _rpc_method), 'plugs_callable', True)
