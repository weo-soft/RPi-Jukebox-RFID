"""Jellyfin player backend: Jellyfin catalog with MPD-based audio playback.

The backend owns its catalog and status while active and delegates the actual
audio transport and the coordinator's transport controls to the injected MPD
backend.
"""

import json
import logging
import os
import queue
import threading
import time
import tempfile
from pathlib import Path

import jukebox.multitimer as multitimer
import jukebox.publishing as publishing
from jukebox.covercache import CoverResult

from .stream_proxy import legacy_stream_item_id


ALBUM_URI_PREFIX = 'service:jellyfin:album:'
TRACK_URI_PREFIX = 'service:jellyfin:track:'

#: File that records whether the latest Jellyfin playback action was an
#: explicit stop. The state survives a daemon restart so that an explicit
#: stop is not mistaken for a failed stream start by the restore logic.
PLAYBACK_STATE_FILENAME = 'playback_state.json'

#: Albums fetched per catalog page while building the cache. Keeps every
#: request bounded so large libraries cannot exhaust the request timeout.
ALBUM_PAGE_SIZE = 500

#: Seconds a cover request waits while the metadata of a restored track is
#: still being resolved in the background.
COVER_PENDING_RETRY = 1.0

#: Seconds a failed track metadata lookup is not retried. The status poller
#: asks for the metadata of the stream MPD is on, so a server that cannot
#: answer right now (e.g. while the box is still booting) must not be asked
#: again on every tick. A failed lookup is never cached permanently: the
#: cover and the track metadata recover on their own once it succeeds.
TRACK_RESOLVE_RETRY_DELAY = 60.0

#: Seconds between attempts to claim the playback MPD restored at start-up.
RESTORE_POLL_INTERVAL = 5.0

#: Seconds the start-up restore keeps looking for a restored playback. MPD
#: restores its queue when MPD starts, which can lag this process, and the
#: server may answer only after the network is up.
RESTORE_TIMEOUT = 300.0

#: Seconds a failed catalog fill is not retried. Waiting and concurrent
#: callers get the stale catalog (or an empty list on the very first fill)
#: during this window instead of each starting a new full fetch against a
#: server that just proved unreachable.
CATALOG_RETRY_DELAY = 30.0

#: Seconds without progress before a playing Jellyfin stream is restarted.
STREAM_START_TIMEOUT = 10.0

#: Backoff before each retry of the same failed or hanging queue entry.
STREAM_RETRY_DELAYS = (2.0, 5.0, 15.0)

logger = logging.getLogger('jb.player.jellyfin')


def component_id_from_uri(uri, prefix=None):
    """Extract the Jellyfin item id from a stable ``service:jellyfin:*`` URI.

    With ``prefix`` only that exact URI kind is matched; without it both the
    album and the track prefix are tried.
    """
    if not isinstance(uri, str):
        return None
    if prefix is not None:
        if uri.startswith(prefix):
            return uri[len(prefix):]
        return None
    for candidate in (ALBUM_URI_PREFIX, TRACK_URI_PREFIX):
        if uri.startswith(candidate):
            return uri[len(candidate):]
    return None


class JellyfinBackend:
    """Duck-typed player backend exposing a Jellyfin catalog and MPD playback."""

    def __init__(self, api, mpd, cache_ttl=300.0, catalog_store=None,
                 cover_cache=None, cover_max_size=300, stream_proxy=None,
                 playback_state_file=None, offline=None):
        self._api = api
        self._mpd = mpd
        self._catalog_store = catalog_store
        self._cover_cache = cover_cache
        self._cover_max_size = int(cover_max_size or 300)
        self._stream_proxy = stream_proxy
        self._offline = offline
        catalog_path = getattr(catalog_store, 'path', None)
        if (playback_state_file is None
                and isinstance(catalog_path, (str, os.PathLike))):
            playback_state_file = Path(catalog_path).with_name(
                PLAYBACK_STATE_FILENAME)
        self._playback_state_file = (
            Path(playback_state_file).expanduser()
            if playback_state_file is not None else None)
        self._playback_state_lock = threading.Lock()
        self._watchdog_clock = time.monotonic
        self._watchdog_key = None
        self._watchdog_attempts = 0
        self._watchdog_next_retry_at = None
        self._watchdog_play_elapsed = None
        self._watchdog_play_since = None
        self._watchdog_locked = False
        self._watchdog_warned = False
        self._active = False
        # stream URL -> {uri, title, artist, album, duration, track, item_id}
        self._stream_to_track = {}
        # item id -> track metadata (same entries, keyed by the stable item id
        # so a normalized MPD stream URL can still be resolved to a track).
        self._track_by_item_id = {}
        # Stream URLs that could not be mapped to a track and were masked from
        # the published status (throttles the warning to once per URL/playlist).
        self._unmapped_stream_warnings = set()
        self._catalog_cache = None
        self._catalog_cache_ts = 0.0
        if catalog_store is not None:
            host = getattr(api, 'host', None)
            user_id = getattr(api, 'user_id', None)
            if (isinstance(host, str) and host
                    and isinstance(user_id, str) and user_id):
                stored = catalog_store.load(host, user_id)
                if stored:
                    self._catalog_cache = stored
        self._album_image_tags = self._catalog_image_tags(
            self._catalog_cache or [])
        self._cache_ttl = float(cache_ttl or 300)
        # Catalog cache access is guarded by a condition so a large library is
        # fetched by at most one thread at a time (background warm-up vs. RPC
        # requests) and callers never duplicate the network work.
        self._catalog_cond = threading.Condition()
        self._catalog_fetching = False
        # monotonic() timestamp until which a failed catalog fill is not
        # retried (negative caching, see _get_cached_albums).
        self._catalog_fetch_error_until = 0.0
        self._warmup_started = False
        # Metadata of a track that was not played in this process (MPD
        # restores its queue across a restart) is looked up by a background
        # worker as well, so the status poller never waits for the network.
        self._track_resolve_queue = queue.Queue()
        self._track_resolve_pending = set()
        self._track_resolve_retry_after = {}
        self._track_resolve_worker = threading.Thread(
            target=self._track_resolve_loop,
            name='jellyfin.metadata',
            daemon=True,
        )
        self._track_resolve_worker.start()
        self._last_published_status = None
        self._status_timer = multitimer.GenericEndlessTimerClass(
            'jellyfin.timer_status', 0.25, self._publish_status)
        self._status_timer.start()

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    @property
    def stream_proxy(self):
        """Return the stream proxy used by this backend, if any."""
        return self._stream_proxy

    @property
    def offline_manager(self):
        """Return the offline download service used by this backend."""
        return self._offline

    def _read_playback_state(self):
        path = self._playback_state_file
        if path is None:
            return None
        try:
            with path.open(encoding='utf-8') as stream:
                data = json.load(stream)
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as error:
            logger.warning(
                "Could not read the Jellyfin playback state: %s", error)
            return None
        if not isinstance(data, dict):
            return None
        return data.get('state')

    def _write_playback_state(self, state):
        path = self._playback_state_file
        if path is None:
            return
        with self._playback_state_lock:
            temporary_name = None
            descriptor = None
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                descriptor, temporary_name = tempfile.mkstemp(
                    prefix='.' + path.name + '.', dir=path.parent)
                os.fchmod(descriptor, 0o600)
                with os.fdopen(
                        descriptor, 'w', encoding='utf-8') as stream:
                    descriptor = None
                    json.dump({'state': state}, stream)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temporary_name, path)
                temporary_name = None
                os.chmod(path, 0o600)
            except OSError as error:
                logger.warning(
                    "Could not persist the Jellyfin playback state: %s",
                    error)
            finally:
                if descriptor is not None:
                    try:
                        os.close(descriptor)
                    except OSError:
                        pass
                if temporary_name is not None:
                    try:
                        os.unlink(temporary_name)
                    except OSError:
                        pass

    def exit(self):
        """Stop the stream proxy, the status poller and the HTTP session."""
        if self._offline is not None:
            stop = getattr(self._offline, 'stop', None)
            if callable(stop):
                stop()
        if self._stream_proxy is not None:
            stop = getattr(self._stream_proxy, 'stop', None)
            if callable(stop):
                stop()
        if self._status_timer is not None:
            self._status_timer.close()
            self._status_timer = None
        if self._api is not None:
            self._api.close()
            self._api = None
        self._catalog_cache = None
        self._catalog_cache_ts = 0.0

    # ------------------------------------------------------------------
    # Catalog
    # ------------------------------------------------------------------

    def library_source(self):
        return {
            'id': 'jellyfin',
            'label': 'Jellyfin',
            'views': [
                {'id': 'albums', 'label': 'Albums',
                 'kind': 'items', 'content_types': ['album']},
            ],
        }

    def list_library_items(self, content_types=None):
        if content_types is not None and 'album' not in content_types:
            return []
        albums = self._all_albums()
        offline_fields = {}
        if self._offline is not None:
            offline_fields = self._offline.album_offline_field_map(
                [album.get('Id') for album in albums if album.get('Id')])
        cover_results = self._album_cover_peek_map(albums)
        items = []
        for album in albums:
            album_id = album.get('Id')
            if not album_id:
                continue
            cover = cover_results.get(str(album_id), CoverResult('missing'))
            item = {
                'provider': 'jellyfin',
                'content_type': 'album',
                'content_uri': f'{ALBUM_URI_PREFIX}{album_id}',
                'albumartist': album.get('AlbumArtist', ''),
                'album': album.get('Name', ''),
                'cover_url': cover.url if cover.state == 'ready' else None,
            }
            item.update(offline_fields.get(str(album_id), {}))
            items.append(item)
        return items

    def _all_albums(self):
        albums = list(self._get_cached_albums())
        if self._offline is not None:
            known = {
                str(album.get('Id')) for album in albums
                if isinstance(album, dict) and album.get('Id')}
            for album in self._offline.offline_album_metadata():
                if not isinstance(album, dict) or not album.get('Id'):
                    continue
                if str(album['Id']) in known:
                    continue
                known.add(str(album['Id']))
                albums.append(album)
        return albums

    def _track_offline_fields(self, track_id, item=None):
        if self._offline is None:
            return {}
        can_download = None
        if isinstance(item, dict) and isinstance(
                item.get('CanDownload'), bool):
            can_download = item['CanDownload']
        return self._offline.track_offline_fields(track_id, can_download)

    def list_albums(self):
        """Return the album catalog for the legacy album command."""
        return self.list_library_items(['album'])

    def _get_cached_albums(self):
        """Return the catalog and refresh an expired one in the background."""
        with self._catalog_cond:
            now = time.monotonic()
            if (self._catalog_cache is not None
                    and now - self._catalog_cache_ts < self._cache_ttl):
                return self._catalog_cache
            if now < self._catalog_fetch_error_until:
                return self._catalog_cache or []
            if self._catalog_fetching:
                return self._catalog_cache or []
            self._catalog_fetching = True
            threading.Thread(
                target=self._refresh_albums_worker,
                name='jellyfin.catalog_refresh',
                daemon=True,
            ).start()
            return self._catalog_cache or []

    def _fetch_and_store_albums(self):
        """Fetch the catalog and publish it to the cache (fetcher thread)."""
        try:
            albums = self._fetch_all_albums()
            self._store_catalog(albums)
        except Exception as error:
            with self._catalog_cond:
                self._catalog_fetching = False
                self._catalog_fetch_error_until = (
                    time.monotonic() + CATALOG_RETRY_DELAY)
                self._catalog_cond.notify_all()
            logger.warning(
                "Jellyfin catalog refresh failed; serving cached catalog: %s",
                error)
            if self._catalog_cache is not None:
                return self._catalog_cache
            raise
        with self._catalog_cond:
            self._catalog_cache = albums
            self._catalog_cache_ts = time.monotonic()
            self._album_image_tags = self._catalog_image_tags(albums)
            self._catalog_fetching = False
            self._catalog_fetch_error_until = 0.0
            self._catalog_cond.notify_all()
        self._prune_album_covers(albums)
        return albums

    @staticmethod
    def _primary_image_tag(item):
        """Return the primary image tag of an item DTO, if present."""
        tags = item.get('ImageTags') if isinstance(item, dict) else None
        if not isinstance(tags, dict):
            return ''
        return str(tags.get('Primary') or '')

    @classmethod
    def _catalog_image_tags(cls, albums):
        tags = {}
        for album in albums or []:
            if not isinstance(album, dict) or not album.get('Id'):
                continue
            tags[str(album['Id'])] = cls._primary_image_tag(album)
        return tags

    def _album_image_tag(self, album_id):
        tag = self._album_image_tags.get(str(album_id), '')
        if tag or self._offline is None:
            return tag
        album = self._offline.get_album(album_id)
        if album is None:
            return ''
        tags = (album.get('metadata') or {}).get('ImageTags')
        if isinstance(tags, dict):
            return str(tags.get('Primary') or '')
        return ''

    def _prune_album_covers(self, albums):
        if self._cover_cache is None:
            return
        keep = {
            f'jellyfin:album:{album["Id"]}'
            for album in albums or []
            if isinstance(album, dict) and album.get('Id')
        }
        try:
            self._cover_cache.prune('jellyfin', keep)
        except Exception as error:
            logger.warning(
                "Could not prune the Jellyfin cover cache: %s", error)

    def _refresh_albums_worker(self):
        """Background catalog refresh started when the TTL expired."""
        try:
            self._fetch_and_store_albums()
        except Exception as error:
            logger.warning("Jellyfin catalog background refresh failed: %s", error)

    def _store_catalog(self, albums):
        """Persist the catalog for the authenticated host and user."""
        if self._catalog_store is None:
            return
        host = getattr(self._api, 'host', None)
        user_id = getattr(self._api, 'user_id', None)
        if (not isinstance(host, str) or not host
                or not isinstance(user_id, str) or not user_id):
            logger.warning(
                "Cannot persist the Jellyfin catalog: host or user id unknown")
            return
        try:
            self._catalog_store.save(host, user_id, albums)
        except Exception as error:
            # The freshly fetched catalog is still usable in memory when the
            # disk cannot take it; the next successful save catches up.
            logger.warning(
                "Could not persist the Jellyfin catalog: %s", error)

    def _fetch_all_albums(self):
        """Fetch the full album catalog in bounded pages."""
        albums = []
        start_index = 0
        previous_page = []
        while True:
            page, total = self._fetch_album_page(
                ALBUM_PAGE_SIZE, start_index)
            albums.extend(page)
            try:
                total = int(total) if total is not None else None
            except (TypeError, ValueError):
                total = None
            if total is not None:
                start_index += len(page)
                if not page or start_index >= total:
                    break
            else:
                if len(page) < ALBUM_PAGE_SIZE:
                    break
                start_index += ALBUM_PAGE_SIZE
            if page == previous_page:
                logger.warning(
                    "Jellyfin returned the identical catalog page for "
                    "StartIndex=%d; stopping pagination", start_index)
                break
            previous_page = page
        return albums

    def _fetch_album_page(self, limit, start_index):
        """Fetch one page and its total count when the client provides one."""
        get_page = getattr(self._api, 'get_albums_page', None)
        if callable(get_page):
            data = get_page(limit, start_index)
            if isinstance(data, dict) and isinstance(data.get('Items'), list):
                return data.get('Items') or [], data.get('TotalRecordCount')
        return (self._api.get_albums(
            limit=limit, start_index=start_index) or [], None)

    def start_warmup(self):
        """Prefetch the album catalog in the background at startup.

        With 1000+ albums the initial catalog fetch takes ~18 s on a local
        network. Warm-up runs only once and never on the RPC/plugin-call
        thread; a WebApp ``libraryItems`` request that arrives while the fill
        is still running is served from the catalog available at that time.
        """
        with self._catalog_cond:
            if self._warmup_started:
                return
            self._warmup_started = True
            if self._catalog_fetching:
                return
            self._catalog_fetching = True
        threading.Thread(
            target=self._warmup_worker,
            name='jellyfin.catalog_warmup',
            daemon=True,
        ).start()

    def _warmup_worker(self):
        try:
            albums = self._fetch_and_store_albums()
            logger.info(
                "Jellyfin catalog warmed up (%d album(s))", len(albums))
        except Exception as error:
            logger.warning("Jellyfin catalog warm-up failed: %s", error)

    def _find_album_id(self, albumartist, album):
        """Resolve an album item id from the cached catalog by name/artist."""
        if not album:
            return None
        for candidate in self._all_albums():
            if candidate.get('Name') != album:
                continue
            if not albumartist:
                return candidate.get('Id')
            if (candidate.get('AlbumArtist') or '') == (albumartist or ''):
                return candidate.get('Id')
        return None

    def _content_uri_to_album_id(self, content_uri):
        if not content_uri:
            return None
        return component_id_from_uri(content_uri, prefix=ALBUM_URI_PREFIX)

    def list_songs_by_artist_and_album(
            self, albumartist, album, content_uri=None, provider=None):
        album_id = (self._content_uri_to_album_id(content_uri)
                    or self._find_album_id(albumartist, album))
        if album_id is None:
            return []
        if (self._offline is not None
                and self._offline.album_is_complete(album_id)):
            return [
                self._track_metadata(track)
                for track in self._offline.offline_track_metadata(album_id)
                if track.get('Id')
            ]
        try:
            tracks = self._api.get_album_children(album_id)
        except Exception as error:
            tracks = self._offline_track_list(album_id, error)
        return [
            self._track_metadata(track)
            for track in tracks
            if track.get('Id')
        ]

    def _offline_track_list(self, album_id, error=None):
        if self._offline is None:
            if error is not None:
                logger.error("Jellyfin song list failed: %s", error)
            return []
        if error is not None:
            logger.warning(
                "Jellyfin server unreachable; serving offline tracks of "
                "album '%s': %s", album_id, error)
        return self._offline.offline_track_metadata(album_id)

    def get_song_by_url(self, song_url, provider=None):
        track_id = component_id_from_uri(song_url)
        if track_id is None:
            return []
        try:
            item = self._api.get_item(track_id)
        except Exception as error:
            logger.warning(
                "Jellyfin get_song_by_url failed; using offline metadata: %s",
                error)
            item = self._offline_item(track_id)
        if (not item or item.get('Type') != 'Audio'):
            offline = self._offline_item(track_id)
            if offline is not None:
                item = offline
        if not item or item.get('Type') != 'Audio':
            return []
        return [self._track_metadata(item)]

    def _track_metadata(self, item):
        """Return a unified track dict from a Jellyfin Audio item."""
        metadata = {
            'provider': 'jellyfin',
            'album': item.get('Album', ''),
            'artist': ', '.join(item.get('Artists') or []),
            'title': item.get('Name', ''),
            'file': f'{TRACK_URI_PREFIX}{item["Id"]}',
            'track': item.get('IndexNumber'),
            'duration': (item.get('RunTimeTicks') or 0) // 10_000_000,
            'cover_url': None,
        }
        metadata.update(self._track_offline_fields(str(item.get('Id', '')),
                                                   item))
        return metadata

    def _offline_item(self, track_id):
        if self._offline is None:
            return None
        track = self._offline.get_track(track_id)
        if track is None:
            return None
        metadata = track.get('metadata')
        return dict(metadata) if isinstance(metadata, dict) else None

    def _stream_url_for_item(self, item_id):
        if self._stream_proxy is None:
            raise RuntimeError('Jellyfin stream proxy is not initialized')
        return self._stream_proxy.url_for_item(item_id)

    def _proxy_stream_item_id(self, file_url):
        if self._stream_proxy is None:
            return None
        try:
            return self._stream_proxy.item_id_from_url(file_url)
        except Exception:
            return None

    def _stream_item_id(self, file_url):
        item_id = self._proxy_stream_item_id(file_url)
        if item_id is not None:
            return item_id
        return legacy_stream_item_id(file_url)

    # ------------------------------------------------------------------
    # Playback
    # ------------------------------------------------------------------

    def play_album(self, albumartist, album, content_uri=None, provider=None):
        self._reset_watchdog()
        album_id = (self._content_uri_to_album_id(content_uri)
                    or self._find_album_id(albumartist, album))
        if album_id is None:
            logger.warning("Jellyfin album not found: '%s' by '%s'", album, albumartist)
            return
        tracks, server_reachable = self._album_track_list(album_id)
        return self._play_album_tracks(tracks, server_reachable)

    def _album_track_list(self, album_id):
        if (self._offline is not None
                and self._offline.album_is_complete(album_id)):
            return self._offline.offline_track_metadata(album_id), False
        try:
            tracks = self._api.get_album_children(album_id) or []
            return tracks, True
        except Exception as error:
            if self._offline is None:
                logger.error("Jellyfin play_album failed: %s", error)
                return [], False
            logger.warning(
                "Jellyfin server unreachable; using offline tracks of album "
                "'%s': %s", album_id, error)
            return self._offline.offline_track_metadata(album_id), False

    def _play_album_tracks(self, tracks, server_reachable):
        stream_to_track, skipped = self._queue_stream_map(
            tracks, server_reachable)
        if skipped:
            logger.warning(
                "Skipped %d Jellyfin track(s) that are neither available "
                "offline nor reachable on the server", len(skipped))
        if not stream_to_track:
            logger.warning(
                "No playable Jellyfin track in this album; nothing queued")
            return {'played': 0, 'skipped': skipped}
        self._play_streams(list(stream_to_track), stream_to_track)
        return {'played': len(stream_to_track), 'skipped': skipped}

    def _queue_stream_map(self, tracks, server_reachable):
        stream_to_track = {}
        skipped = []
        for track in tracks or []:
            if not isinstance(track, dict) or not track.get('Id'):
                continue
            track_id = str(track['Id'])
            local_available = (
                self._offline is not None
                and self._offline.local_file(track_id) is not None)
            if not local_available and not server_reachable:
                skipped.append(track_id)
                continue
            try:
                stream_url = self._stream_url_for_item(track_id)
            except Exception as error:
                logger.error(
                    "Could not create the stream URL for track '%s': %s",
                    track_id, error)
                skipped.append(track_id)
                continue
            stream_to_track[stream_url] = self._track_info(track)
        return stream_to_track, skipped

    def play_single(self, song_url, provider=None):
        self._reset_watchdog()
        track_id = component_id_from_uri(song_url)
        if track_id is None:
            logger.warning("Invalid Jellyfin track URI: '%s'", song_url)
            return {
                'error': 'invalid_track_uri',
                'message': f'Invalid Jellyfin track URI: {song_url}',
            }
        offline_item = self._offline_item(track_id)
        offline_playable = (
            offline_item is not None
            and self._offline.local_file(track_id) is not None)
        server_reachable = False
        if offline_playable:
            item = offline_item
        else:
            try:
                item = self._api.get_item(track_id)
                server_reachable = bool(item)
            except Exception as error:
                logger.warning(
                    "Jellyfin play_single failed; using offline metadata: %s",
                    error)
                item = offline_item
        if not item or (not offline_playable and not server_reachable):
            logger.warning("Jellyfin track not found: '%s'", song_url)
            return {
                'error': 'track_unavailable',
                'message': f'Jellyfin track is not available: {song_url}',
            }
        try:
            stream_url = self._stream_url_for_item(track_id)
        except Exception as error:
            logger.error("Jellyfin play_single failed: %s", error)
            return {
                'error': 'stream_unavailable',
                'message': f'Could not create the stream URL: {error}',
            }
        self._play_streams([stream_url], {stream_url: self._track_info(item)})
        return {'played': 1, 'skipped': []}

    def play_folder(self, folder, recursive=False):
        """Play an album or single-track URI supplied by a card swipe."""
        self._reset_watchdog()
        track_id = component_id_from_uri(folder, prefix=TRACK_URI_PREFIX)
        if track_id is not None:
            return self.play_single(folder)
        album_id = component_id_from_uri(folder, prefix=ALBUM_URI_PREFIX)
        if album_id is not None:
            return self.play_album(None, None, content_uri=folder)
        logger.warning("Unrecognized Jellyfin card value: '%s'", folder)

    def is_second_swipe(self, folder):
        """No second-swipe action for Jellyfin content."""
        return False

    def _track_info(self, item):
        """Unified track metadata for the stream->track status map."""
        return {
            'uri': f'{TRACK_URI_PREFIX}{item["Id"]}',
            'title': item.get('Name', ''),
            'artist': ', '.join(item.get('Artists') or []),
            'album': item.get('Album', ''),
            'duration': (item.get('RunTimeTicks') or 0) // 10_000_000,
            'track': item.get('IndexNumber'),
            'item_id': item['Id'],
            # Parent album id: covers are cached per album (one file per album,
            # identical artwork for every track), see _normalize_status and
            # get_track_cover.
            'album_id': item.get('AlbumId', ''),
            'image_tag': self._primary_image_tag(item),
        }

    def _play_streams(self, stream_urls, stream_to_track=None):
        if not stream_urls:
            logger.warning("No Jellyfin streams to play")
            return
        try:
            self._mpd.clear_playlist()
            for url in stream_urls:
                self._mpd.add_to_playlist(url)
            self._mpd.play()
        except Exception as error:
            # Leave the stream->track mapping untouched so a partially built
            # playlist can never masquerade as the Jellyfin playlist.
            logger.error(
                "Jellyfin playback failed while building the MPD playlist: %s",
                error)
            return
        # Remember the stream URL -> track-metadata mapping for playerstatus.
        # Set on every playback path (album and single track) so the
        # normalized status never exposes the raw stream URL (it carries the token).
        self._stream_to_track = stream_to_track or {}
        # Secondary index by item id: if MPD reports a normalized variant of a
        # stream URL (exact match fails), the track metadata can still be
        # recovered from the item id embedded in the URL (see _normalize_status).
        self._track_by_item_id = {}
        for track in self._stream_to_track.values():
            self._remember_track(track)
        self._unmapped_stream_warnings = set()
        logger.info("Playing %d Jellyfin stream(s)", len(stream_urls))

    # ------------------------------------------------------------------
    # Restored playback
    # ------------------------------------------------------------------

    def start_restore(self, on_adopt):
        """Claim the playback MPD restored before this backend was active.

        MPD restores its queue across a restart, so a Jellyfin stream can
        already be playing when the daemon (or the whole box) starts. That
        playback belongs to this backend: only it knows the metadata of the
        track and the artwork, and the WebApp routes the cover lookup by the
        provider of the published status. ``on_adopt`` hands the status
        ownership over; the coordinator switches without stopping MPD, so the
        restored playback keeps running.

        The check runs in the background because neither MPD nor the server
        is guaranteed to answer at plugin start-up.
        """
        thread = threading.Thread(
            target=self._restore_worker,
            args=(on_adopt,),
            name='jellyfin.restore',
            daemon=True,
        )
        thread.start()
        return thread

    def _restore_worker(self, on_adopt):
        """Adopt the playback MPD restored, as soon as MPD reports it."""
        deadline = time.monotonic() + RESTORE_TIMEOUT
        while time.monotonic() < deadline:
            try:
                claimed = self._claim_restored_playback()
            except Exception as error:
                logger.warning(
                    "Could not check the restored Jellyfin playback: %s",
                    error)
                claimed = None
            if claimed is True:
                on_adopt()
                return
            if claimed is False:
                logger.info("No restored Jellyfin playback to claim")
                return
            time.sleep(RESTORE_POLL_INTERVAL)
        logger.info(
            "No restored Jellyfin playback found within %s s",
            RESTORE_TIMEOUT)

    def _claim_restored_playback(self):
        """Return whether the playback MPD restored belongs to this backend.

        ``True`` claims it (the caller adopts the backend), ``False`` means
        MPD is up and plays content of another provider, and ``None`` means
        MPD has not reported a current song yet: its queue is restored when
        MPD starts, which can lag this process.

        The track metadata is not part of the decision. It is looked up by
        the status path like for any other restored stream, so a slow cover
        or metadata request cannot delay taking the status over.
        """
        if self._active:
            # This backend already reports the playback because it started it
            # in this process: nothing was restored.
            return False
        file_url = self._mpd_stream_url()
        if file_url is None:
            return None
        if self._proxy_stream_item_id(file_url) is None:
            if legacy_stream_item_id(file_url) is not None:
                # The queue cleanup replaces direct stream URLs with proxy
                # URLs; claim the playback after that migration.
                return None
            return False
        status = getattr(self._mpd, 'mpd_status', None)
        state = status.get('state') if isinstance(status, dict) else None
        if self._read_playback_state() == 'stopped':
            self._lock_watchdog()
            if state in ('play', 'pause'):
                self._mpd.stop()
        else:
            self._write_playback_state('playing')
        logger.info("Claiming the Jellyfin stream MPD restored after a restart")
        return True

    def _mpd_stream_url(self):
        """Return the file MPD is on, or ``None`` while it reports none.

        MPD restores its queue when MPD starts, which can lag this process,
        so an empty status means 'not yet' rather than 'nothing playing'.
        """
        status = getattr(self._mpd, 'mpd_status', None)
        if not isinstance(status, dict):
            return None
        file_url = status.get('file')
        return file_url if isinstance(file_url, str) and file_url else None

    def _remember_track(self, track):
        """Index resolved track metadata by its item id.

        Playlist playback and a restored queue share these indexes: a track
        resolved from the server is known exactly like one of this session's
        playlist entries.
        """
        item_id = track.get('item_id')
        if not item_id:
            return
        self._track_by_item_id[item_id] = track

    def _request_track_resolution(self, item_id):
        """Look up the metadata of a track that MPD restored, in the background.

        The status poller must never wait for the network, so the lookup runs
        on the metadata worker and the next poll (0.25 s) publishes the
        resolved title, artist, album, duration and cover. A failed lookup is
        not retried for :data:`TRACK_RESOLVE_RETRY_DELAY` seconds.
        """
        if item_id is None or item_id in self._track_by_item_id:
            return
        if item_id in self._track_resolve_pending:
            return
        if time.monotonic() < self._track_resolve_retry_after.get(item_id, 0.0):
            return
        self._track_resolve_pending.add(item_id)
        self._track_resolve_queue.put(item_id)

    def _track_resolve_loop(self):
        """Background worker resolving the metadata of restored tracks."""
        while True:
            item_id = self._track_resolve_queue.get()
            try:
                item = self._offline_item(item_id)
                if item is None:
                    item = self._api.get_item(item_id)
                if not isinstance(item, dict) or not item.get('Id'):
                    raise ValueError('server returned no metadata')
                self._remember_track(self._track_info(item))
            except Exception as error:
                logger.warning(
                    "Could not resolve the metadata of Jellyfin item %s: %s",
                    item_id, error)
                self._track_resolve_retry_after[item_id] = (
                    time.monotonic() + TRACK_RESOLVE_RETRY_DELAY)
            else:
                self._track_resolve_retry_after.pop(item_id, None)
            finally:
                self._track_resolve_pending.discard(item_id)
                self._track_resolve_queue.task_done()

    # ------------------------------------------------------------------
    # Cover art
    # ------------------------------------------------------------------

    def _track_id_from_cover_url(self, song_url):
        track_id = component_id_from_uri(song_url)
        if track_id is None:
            # Defensive: a client may pass the raw MPD stream URL instead of
            # the stable URI — reverse-map it.
            track = self._stream_to_track.get(song_url)
            if track is not None:
                track_id = component_id_from_uri(track['uri'])
        if track_id is None:
            # A raw stream URL for a track not seen this session (e.g. after
            # a restart): resolve its signed item id.
            track_id = self._stream_item_id(song_url)
        return track_id

    def _fetch_cover(self, item_id):
        return self._api.get_coverart(
            item_id, max_size=self._cover_max_size)

    def _resolve_cover(self, source_key, version, item_id):
        if self._cover_cache is None:
            return CoverResult('missing')
        return self._cover_cache.resolve(
            'jellyfin', source_key, version,
            lambda: self._fetch_cover(item_id))

    def _album_cover_result(self, album_id):
        if not album_id:
            return CoverResult('missing')
        return self._resolve_cover(
            f'jellyfin:album:{album_id}',
            self._album_image_tag(album_id), album_id)

    def _track_cover_result(self, track_id, track):
        if not track_id:
            return CoverResult('missing')
        return self._resolve_cover(
            f'jellyfin:track:{track_id}',
            str(track.get('image_tag') or ''), track_id)

    def _peek_album_cover(self, album_id, image_tag=None):
        if not album_id or self._cover_cache is None:
            return CoverResult('missing')
        if image_tag is None:
            image_tag = self._album_image_tag(album_id)
        return self._cover_cache.peek(
            'jellyfin', f'jellyfin:album:{album_id}',
            str(image_tag or ''))

    def _album_cover_peek_map(self, albums):
        if self._cover_cache is None:
            return {}
        keys = {}
        versions = {}
        for album in albums:
            album_id = album.get('Id')
            if not album_id:
                continue
            source_key = f'jellyfin:album:{album_id}'
            keys[str(album_id)] = source_key
            versions[source_key] = str(self._primary_image_tag(album) or '')
        peek_many = getattr(self._cover_cache, 'peek_many', None)
        if callable(peek_many):
            results = peek_many('jellyfin', versions)
        else:
            results = {
                source_key: self._cover_cache.peek(
                    'jellyfin', source_key, version)
                for source_key, version in versions.items()
            }
        return {
            album_id: results.get(source_key, CoverResult('missing'))
            for album_id, source_key in keys.items()
        }

    def _peek_track_cover(self, track_id, image_tag=''):
        if not track_id or self._cover_cache is None:
            return CoverResult('missing')
        return self._cover_cache.peek(
            'jellyfin', f'jellyfin:track:{track_id}',
            str(image_tag or ''))

    def _pending_track_cover(self, track_id):
        if track_id in self._track_resolve_pending:
            return CoverResult('pending', None, COVER_PENDING_RETRY)
        if time.monotonic() < self._track_resolve_retry_after.get(track_id, 0.0):
            return CoverResult('missing')
        self._request_track_resolution(track_id)
        return CoverResult('pending', None, COVER_PENDING_RETRY)

    def _track_cover_for_url(self, song_url):
        track_id = self._track_id_from_cover_url(song_url)
        if track_id is None:
            return CoverResult('missing')
        track = self._track_by_item_id.get(track_id)
        if track is None:
            return self._pending_track_cover(track_id)
        album_id = track.get('album_id')
        if album_id:
            result = self._album_cover_result(album_id)
            if result.state != 'missing':
                return result
        return self._track_cover_result(track_id, track)

    def get_track_cover(self, song_url, provider=None):
        return self._track_cover_for_url(song_url).as_dict()

    def get_album_cover(self, albumartist, album, content_uri=None,
                        provider=None):
        album_id = (self._content_uri_to_album_id(content_uri)
                    or self._find_album_id(albumartist, album))
        if not album_id:
            return CoverResult('missing').as_dict()
        return self._album_cover_result(album_id).as_dict()

    def _cover_url(self, item_id):
        result = self._peek_album_cover(item_id)
        return result.url if result.state == 'ready' else None

    def _status_cover_url(self, track):
        album_id = track.get('album_id')
        if album_id:
            url = self._cover_url(album_id)
            if url:
                return url
        track_id = track.get('item_id')
        if not track_id:
            return None
        result = self._peek_track_cover(
            track_id, track.get('image_tag', ''))
        return result.url if result.state == 'ready' else None

    # ------------------------------------------------------------------
    # Playback start watchdog
    # ------------------------------------------------------------------

    def _reset_watchdog_entry(self):
        self._watchdog_key = None
        self._watchdog_attempts = 0
        self._watchdog_next_retry_at = None
        self._watchdog_play_elapsed = None
        self._watchdog_play_since = None
        self._watchdog_warned = False

    def _reset_watchdog(self):
        self._reset_watchdog_entry()
        self._watchdog_locked = False
        self._write_playback_state('playing')

    def _lock_watchdog(self):
        self._watchdog_locked = True

    def _reset_watchdog_progress(self):
        self._watchdog_play_elapsed = None
        self._watchdog_play_since = None

    @staticmethod
    def _status_elapsed(status):
        try:
            return float(status.get('elapsed'))
        except (TypeError, ValueError):
            return None

    def _watchdog_tick(self, status):
        if not self._active or self._mpd is None:
            return
        file_url = status.get('file')
        item_id = (
            self._stream_item_id(file_url)
            if isinstance(file_url, str) else None)
        if item_id is None:
            if self._watchdog_key is not None:
                if status.get('state') == 'stop':
                    # MPD clears the current song when the queue ends. The
                    # restored queue of a finished playlist is stopped, so
                    # record the stopped intent instead of treating it as a
                    # failed stream start after the next start.
                    self._lock_watchdog()
                    self._write_playback_state('stopped')
                self._reset_watchdog_entry()
            return
        key = (
            item_id,
            status.get('song'),
            status.get('songid'),
            status.get('playlist'),
            status.get('playlistlength'),
        )
        if key != self._watchdog_key:
            self._reset_watchdog_entry()
            self._watchdog_key = key
        if self._watchdog_locked:
            return
        state = status.get('state')
        if state == 'pause':
            self._reset_watchdog_progress()
            return
        if state == 'stop':
            self._watchdog_failed_start(item_id, status)
        elif state == 'play':
            self._watchdog_progress(item_id, status)

    def _watchdog_failed_start(self, item_id, status):
        self._reset_watchdog_progress()
        if self._watchdog_attempts >= len(STREAM_RETRY_DELAYS):
            self._warn_watchdog_exhausted(item_id)
            return
        now = self._watchdog_clock()
        if self._watchdog_next_retry_at is None:
            self._watchdog_next_retry_at = (
                now + STREAM_RETRY_DELAYS[self._watchdog_attempts])
            return
        if now < self._watchdog_next_retry_at:
            return
        position = status.get('song')
        if position is None:
            return
        try:
            position = int(position)
        except (TypeError, ValueError):
            return
        try:
            self._mpd.play(position)
        except Exception as error:
            logger.warning(
                "Could not restart the Jellyfin stream for item '%s' "
                "(provider 'jellyfin'): %s", item_id, error)
        self._watchdog_attempts += 1
        self._watchdog_next_retry_at = None

    def _watchdog_progress(self, item_id, status):
        elapsed = self._status_elapsed(status)
        if elapsed is None:
            self._reset_watchdog_progress()
            return
        now = self._watchdog_clock()
        if (self._watchdog_play_elapsed is None
                or elapsed != self._watchdog_play_elapsed):
            self._watchdog_play_elapsed = elapsed
            self._watchdog_play_since = now
            return
        if now - self._watchdog_play_since < STREAM_START_TIMEOUT:
            return
        self._watchdog_handle_hang(item_id)

    def _watchdog_handle_hang(self, item_id):
        self._reset_watchdog_progress()
        try:
            self._mpd.stop()
        except Exception as error:
            logger.warning(
                "Could not stop the hanging Jellyfin stream for item '%s' "
                "(provider 'jellyfin'): %s", item_id, error)
        if self._watchdog_attempts >= len(STREAM_RETRY_DELAYS):
            self._warn_watchdog_exhausted(item_id)
            return
        self._watchdog_next_retry_at = (
            self._watchdog_clock()
            + STREAM_RETRY_DELAYS[self._watchdog_attempts])

    def _warn_watchdog_exhausted(self, item_id):
        if self._watchdog_warned:
            return
        self._watchdog_warned = True
        logger.warning(
            "Jellyfin playback for item '%s' (provider 'jellyfin') failed "
            "after %d retry attempts; leaving the queue entry stopped",
            item_id, self._watchdog_attempts)

    # ------------------------------------------------------------------
    # Status
    # ------------------------------------------------------------------

    def set_active(self, active):
        self._active = active
        if active:
            self._last_published_status = None
            self._publish_status()
        else:
            self._lock_watchdog()

    def _publish_status(self):
        try:
            if not self._active or self._mpd is None:
                return
            mpd_status = dict(self._mpd.mpd_status)
            self._watchdog_tick(mpd_status)
            status = self._normalize_status(mpd_status)
            if status == self._last_published_status:
                return
            self._last_published_status = status
            publishing.get_publisher().send('playerstatus', status)
        except Exception as error:
            # Never let a failing status poll kill the endless timer worker
            # (the timer framework has no error handling around callbacks).
            logger.exception("Jellyfin status publish failed: %s", error)

    def _normalize_status(self, mpd_status):
        """Build the complete status from MPD state and Jellyfin metadata."""
        file_url = mpd_status.get('file')
        track = self._stream_to_track.get(file_url)
        stream_item_id = None
        if track is None and isinstance(file_url, str):
            # MPD may normalize the stream URL (query order, path), so the
            # exact lookup above can miss. Recover the metadata from the
            # signed item id in the proxy URL.
            stream_item_id = self._stream_item_id(file_url)
            if stream_item_id is not None:
                track = self._track_by_item_id.get(stream_item_id)
                if track is None:
                    # A stream this process did not start (MPD restores its
                    # queue across a restart): the metadata is looked up in
                    # the background, so this poller never waits for the
                    # network. The next poll publishes the metadata and the
                    # cover.
                    self._request_track_resolution(stream_item_id)
        if track is None:
            track = {}
            if self._is_stream_url(file_url):
                # A Jellyfin stream URL must never surface on an RPC/publish
                # channel. Mask it; a lookup that is still running resolves
                # on its own, only one that failed is worth a warning.
                if stream_item_id in self._track_resolve_retry_after:
                    self._warn_unmapped_stream(file_url)
                file_url = ''
        return {
            'state': mpd_status.get('state', 'stop'),
            'songid': track.get('uri') or mpd_status.get('songid'),
            'song': mpd_status.get('song', ''),
            'elapsed': mpd_status.get('elapsed', '0.0'),
            'random': mpd_status.get('random', '0'),
            'repeat': mpd_status.get('repeat', '0'),
            'single': mpd_status.get('single', '0'),
            'title': track.get('title', ''),
            'artist': track.get('artist', ''),
            'album': track.get('album', ''),
            'duration': str(track.get('duration', 0)),
            'file': track.get('uri') or file_url,
            'provider': 'jellyfin',
            'cover_url': self._status_cover_url(track),
        }

    def _is_stream_url(self, file_url):
        """Return whether ``file_url`` looks like a Jellyfin stream URL."""
        return self._stream_item_id(file_url) is not None

    def _warn_unmapped_stream(self, file_url):
        """Log a throttled warning for a stream that could not be mapped.

        Called once per URL when looking up the metadata of the playing
        stream failed. The warning never contains the URL itself (it
        carries the token).
        """
        if file_url in self._unmapped_stream_warnings:
            return
        self._unmapped_stream_warnings.add(file_url)
        item_id = self._stream_item_id(file_url) or 'unknown'
        logger.warning(
            "MPD is playing a Jellyfin stream for item '%s' that is not mapped "
            "to a track; hiding the stream URL from the published status",
            item_id)

    def get_player_type_and_version(self):
        return self._mpd.get_player_type_and_version()

    def _unsupported_queue_method(self, method):
        raise NotImplementedError(
            f"Player backend '{self.__class__.__name__}' does not support "
            f"'{method}'")

    def map_filename_to_playlist_pos(self, filename):
        self._unsupported_queue_method('map_filename_to_playlist_pos')

    def remove(self):
        self._unsupported_queue_method('remove')

    def move(self):
        self._unsupported_queue_method('move')

    # ------------------------------------------------------------------
    # Active-backend delegation to MPD
    # ------------------------------------------------------------------

    def stop(self):
        self._lock_watchdog()
        self._write_playback_state('stopped')
        return self._mpd.stop()

    def stop_for_shutdown(self):
        """Stop MPD while keeping the last user-visible playback intent."""
        self._lock_watchdog()
        state = getattr(self._mpd, 'mpd_status', None)
        if isinstance(state, dict) and state.get('state') == 'stop':
            self._write_playback_state('stopped')
        return self._mpd.stop()

    def play(self, pos=None):
        self._reset_watchdog()
        if pos is None:
            return self._mpd.play()
        return self._mpd.play(pos)

    def pause(self, state=1):
        return self._mpd.pause(state)

    def prev(self):
        self._lock_watchdog()
        return self._mpd.prev()

    def next(self):
        self._lock_watchdog()
        return self._mpd.next()

    def seek(self, new_time):
        return self._mpd.seek(new_time)

    def rewind(self):
        return self._mpd.rewind()

    def replay(self):
        """Restart the current Jellyfin track from the beginning."""
        self._reset_watchdog()
        self._mpd.seek(0)
        return self._mpd.play()

    def toggle(self):
        self._reset_watchdog()
        return self._mpd.toggle()

    def replay_if_stopped(self):
        """Restart the current Jellyfin playlist if MPD is stopped."""
        self._reset_watchdog()
        if self._mpd.mpd_status.get('state') == 'stop':
            return self._mpd.rewind()

    def resume(self):
        """Resume the current Jellyfin playlist from the saved position."""
        self._reset_watchdog()
        songpos = self._mpd.mpd_status.get('song', 0)
        elapsed = self._mpd.mpd_status.get('elapsed', '0')
        with self._mpd.mpd_lock:
            self._mpd.mpd_client.seek(songpos, elapsed)
            self._mpd.mpd_client.play()

    def shuffle(self, option='toggle'):
        return self._mpd.shuffle(option)

    def repeat(self, option='toggle'):
        return self._mpd.repeat(option)

    def get_current_song(self, param=None):
        status = self._normalize_status(self._mpd.playerstatus())
        return status.get(param) if param else status

    def playerstatus(self):
        return self._normalize_status(self._mpd.playerstatus())

    def playlistinfo(self):
        return [self._normalize_status(self._mpd.playerstatus())]

    def get_volume(self):
        return self._mpd.get_volume()

    def set_volume(self, volume):
        return self._mpd.set_volume(volume)
