"""Signed local HTTP proxy for Jellyfin audio streams.

Jellyfin access tokens must never reach the MPD queue, its state or a
published status. MPD instead receives a stable local URL whose path carries
a signed item id. The proxy resolves that item id against Jellyfin with the
current API token and streams the response back.
"""

import hashlib
import hmac
import logging
import os
import re
import secrets
import select
import socket
import threading
import time
from base64 import urlsafe_b64decode, urlsafe_b64encode
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

import jukebox.cfghandler
from jukebox.secretstore import get_secret_store


logger = logging.getLogger('jb.player.jellyfin.stream_proxy')

STREAM_KEY_NAME = 'stream_key'
STREAM_PATH = '/stream/'
ITEM_ID_PATTERN = re.compile(r'^[A-Za-z0-9_-]+$')
LEGACY_STREAM_URL_RE = re.compile(
    r'^https?://[^?#]+?/Audio/(?P<item_id>[^/?#]+)/stream(?:\?|$)')
STREAM_CHUNK_SIZE = 64 * 1024
STREAM_UPSTREAM_RETRY_WINDOW = 30.0
STREAM_UPSTREAM_RETRY_DELAY = 1.0
LEGACY_CLEANUP_RETRY_SECONDS = 5.0
RANGE_PATTERN = re.compile(r'^\s*bytes=(\d*)-(\d*)\s*$')
_FORWARDED_HEADERS = (
    'Content-Type', 'Content-Length', 'Content-Range', 'Accept-Ranges')


def legacy_stream_item_id(url):
    """Return the item id of a direct legacy Jellyfin stream URL, if any."""
    if not isinstance(url, str):
        return None
    match = LEGACY_STREAM_URL_RE.match(url)
    return match.group('item_id') if match else None


def _range_values(range_header, size):
    """Return ``(status, start, end)`` for a single byte range request."""
    if not range_header:
        return 200, 0, size - 1
    match = RANGE_PATTERN.match(range_header)
    if not match:
        return 416, 0, 0
    start_text, end_text = match.groups()
    if not start_text and not end_text:
        return 416, 0, 0
    if not start_text:
        suffix = int(end_text)
        if suffix <= 0 or size == 0:
            return 416, 0, 0
        return 206, max(0, size - suffix), size - 1
    start = int(start_text)
    if start >= size:
        return 416, 0, 0
    end = int(end_text) if end_text else size - 1
    if end < start:
        return 416, 0, 0
    return 206, start, min(end, size - 1)


class JellyfinStreamProxy:
    """Threaded loopback HTTP server that streams signed Jellyfin items."""

    def __init__(self, api, *, bind_address='127.0.0.1', port=5557,
                 public_url='http://127.0.0.1:5557', secret_store=None,
                 offline=None,
                 upstream_retry_window=STREAM_UPSTREAM_RETRY_WINDOW,
                 upstream_retry_delay=STREAM_UPSTREAM_RETRY_DELAY):
        self.api = api
        self.bind_address = bind_address
        self.port = int(port)
        self.public_url = public_url.rstrip('/')
        self.offline = offline
        self._public_path = urlsplit(self.public_url).path.rstrip('/')
        self._secret_store = (
            secret_store if secret_store is not None
            else get_secret_store('jellyfin'))
        self._key_lock = threading.Lock()
        self._stream_key = None
        self._state_lock = threading.Lock()
        self.upstream_retry_window = max(
            0.0, float(upstream_retry_window))
        self.upstream_retry_delay = max(
            0.0, float(upstream_retry_delay))
        self._server = None
        self._thread = None

    # ------------------------------------------------------------------
    # Signing and URL handling
    # ------------------------------------------------------------------

    def _stream_key_bytes(self):
        with self._key_lock:
            if self._stream_key is not None:
                return self._stream_key
            key = self._secret_store.get(STREAM_KEY_NAME)
            if not key:
                key = secrets.token_urlsafe(32)
                try:
                    self._secret_store.set(STREAM_KEY_NAME, key)
                except OSError as error:
                    logger.warning(
                        "Could not persist the Jellyfin stream signing key: "
                        "%s", error)
            self._stream_key = str(key).encode('utf-8')
            return self._stream_key

    def _sign(self, encoded_item):
        return hmac.new(
            self._stream_key_bytes(), encoded_item.encode('ascii'),
            hashlib.sha256).hexdigest()

    def _path_token(self, path):
        prefix = f'{self._public_path}{STREAM_PATH}'
        if not path.startswith(prefix):
            return None
        token = path[len(prefix):]
        if not token or '/' in token:
            return None
        return token

    def _decode_token(self, token):
        if '.' not in token:
            return None
        encoded_item, signature = token.split('.', 1)
        if not encoded_item or not signature:
            return None
        if not hmac.compare_digest(signature, self._sign(encoded_item)):
            return None
        try:
            padded = encoded_item + '=' * (-len(encoded_item) % 4)
            item_id = urlsafe_b64decode(
                padded.encode('ascii')).decode('utf-8')
        except (ValueError, UnicodeDecodeError):
            return None
        if not ITEM_ID_PATTERN.match(item_id):
            return None
        return item_id

    def url_for_item(self, item_id):
        """Return the stable signed local URL for an item id."""
        if not isinstance(item_id, str) or not ITEM_ID_PATTERN.match(item_id):
            raise ValueError('Invalid Jellyfin item id')
        encoded_item = urlsafe_b64encode(
            item_id.encode('utf-8')).decode('ascii').rstrip('=')
        token = f'{encoded_item}.{self._sign(encoded_item)}'
        return f'{self.public_url}{STREAM_PATH}{token}'

    def item_id_from_url(self, url):
        """Return the item id of a proxy URL, or None for any other URL."""
        if not isinstance(url, str) or not url:
            return None
        token = self._path_token(urlsplit(url).path)
        return self._decode_token(token) if token is not None else None

    # ------------------------------------------------------------------
    # HTTP server lifecycle
    # ------------------------------------------------------------------

    def start(self):
        """Start serving in a background thread."""
        with self._state_lock:
            if self._server is not None:
                return
            server = _StreamHTTPServer((self.bind_address, self.port), self)
            self.port = server.server_address[1]
            thread = threading.Thread(
                target=server.serve_forever,
                name='jellyfin.stream_proxy',
                daemon=True,
            )
            self._server = server
            self._thread = thread
            thread.start()
        logger.info(
            "Jellyfin stream proxy listening on %s:%s",
            self.bind_address, self.port)

    def stop(self):
        """Shut the HTTP server down and wait for its thread."""
        with self._state_lock:
            server = self._server
            thread = self._thread
            self._server = None
            self._thread = None
        if server is None:
            return
        server.shutdown()
        server.server_close()
        if thread is not None:
            thread.join(timeout=5)
        logger.info("Jellyfin stream proxy stopped")


class _StreamHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address, proxy):
        self.proxy = proxy
        super().__init__(address, _StreamProxyHandler)


class _StreamProxyHandler(BaseHTTPRequestHandler):
    server_version = 'PhonieboxStreamProxy'
    protocol_version = 'HTTP/1.0'

    def do_GET(self):
        self._serve(include_body=True)

    def do_HEAD(self):
        self._serve(include_body=False)

    def log_message(self, format, *args):
        logger.debug("Jellyfin stream proxy request")

    def _serve(self, include_body):
        item_id = self.server.proxy.item_id_from_url(self.path)
        if item_id is None:
            self._send_empty(404)
            return
        local = self._local_file(item_id)
        if local is not None:
            if self._serve_local(local, include_body):
                return
        response = self._open_upstream(item_id)
        if response is None:
            if not self._client_disconnected():
                self._send_empty(502)
            return
        try:
            self._send_upstream(response, include_body)
        finally:
            self._close_upstream(response)

    def _local_file(self, item_id):
        offline = getattr(self.server.proxy, 'offline', None)
        if offline is None:
            return None
        try:
            local = offline.local_file(item_id)
        except Exception as error:
            logger.warning(
                "Could not resolve the offline copy of item '%s': %s",
                item_id, error)
            return None
        if local is None:
            return None
        path, content_type = local
        return path, content_type

    def _mark_local_error(self, item_id):
        offline = getattr(self.server.proxy, 'offline', None)
        mark_error = getattr(offline, 'mark_local_error', None)
        if callable(mark_error):
            try:
                mark_error(item_id)
            except Exception:
                logger.debug(
                    "Could not mark item '%s' as an offline error", item_id)

    def _serve_local(self, local, include_body):
        item_id = self.server.proxy.item_id_from_url(self.path)
        opened = self._open_local_handle(local, item_id)
        if opened is None:
            return False
        handle, size = opened
        status, start, end = _range_values(
            self.headers.get('Range'), size)
        content_type = local[1] or 'application/octet-stream'
        if status == 416:
            self._send_local_headers(
                416, content_type, 0, f'bytes */{size}')
            handle.close()
            return True
        length = end - start + 1
        content_range = (
            f'bytes {start}-{end}/{size}' if status == 206 else None)
        self._send_local_headers(
            status, content_type, length, content_range)
        if not include_body:
            handle.close()
            return True
        self._stream_local(handle, item_id, start, length)
        return True

    def _open_local_handle(self, local, item_id):
        path, _content_type = local
        try:
            handle = open(path, 'rb')
            size = os.fstat(handle.fileno()).st_size
        except OSError as error:
            logger.warning(
                "Could not read the offline file of item '%s': %s",
                item_id, error)
            self._mark_local_error(item_id)
            return None
        return handle, size

    def _send_local_headers(self, status, content_type, length,
                            content_range=None):
        self.send_response(status)
        self.send_header('Content-Type', content_type)
        self.send_header('Accept-Ranges', 'bytes')
        self.send_header('Content-Length', str(length))
        if content_range is not None:
            self.send_header('Content-Range', content_range)
        self.end_headers()

    def _stream_local(self, handle, item_id, start, length):
        try:
            with handle:
                handle.seek(start)
                remaining = length
                while remaining > 0:
                    chunk = handle.read(min(STREAM_CHUNK_SIZE, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            logger.debug("Client closed the offline stream connection")
        except OSError as error:
            logger.warning(
                "Reading the offline file of item '%s' failed: %s",
                item_id, error)
            self._mark_local_error(item_id)

    def _open_upstream(self, item_id):
        """Open the upstream response, retrying while the client waits.

        An immediate HTTP error would make MPD advance to the next queue
        entry. Keeping the request open lets the Jellyfin backend's watchdog
        stop and retry this entry after its start timeout.
        """
        api = self.server.proxy.api
        range_header = self.headers.get('Range')
        deadline = time.monotonic() + self.server.proxy.upstream_retry_window
        warned = False
        while True:
            if self._client_disconnected():
                return None
            try:
                response = api.open_stream(
                    item_id, range_header=range_header)
            except Exception as error:
                self._close_upstream(None)
                if not warned:
                    logger.warning(
                        "Could not open the Jellyfin stream; retrying while "
                        "the client waits: %s", error)
                    warned = True
            else:
                if response.status_code < 500:
                    return response
                if not warned:
                    logger.warning(
                        "Could not open the Jellyfin stream; retrying while "
                        "the client waits: upstream HTTP %s",
                        response.status_code)
                    warned = True
                self._close_upstream(response)
            if time.monotonic() >= deadline:
                return None
            if not self._wait_for_retry(min(
                    self.server.proxy.upstream_retry_delay,
                    max(0.0, deadline - time.monotonic()))):
                return None

    def _wait_for_retry(self, seconds):
        deadline = time.monotonic() + seconds
        while True:
            if self._client_disconnected():
                return False
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return True
            time.sleep(min(0.1, remaining))

    def _client_disconnected(self):
        try:
            readable, _, _ = select.select(
                [self.connection], [], [], 0)
        except (OSError, TypeError, ValueError):
            return True
        if not readable:
            return False
        try:
            return self.connection.recv(1, socket.MSG_PEEK) == b''
        except OSError:
            return True

    def _close_upstream(self, response):
        if response is not None:
            try:
                response.close()
            except Exception:
                pass
        close_session = getattr(
            self.server.proxy.api, 'close_stream_session', None)
        if callable(close_session):
            close_session()

    def _send_empty(self, status):
        self.send_response(status)
        self.send_header('Content-Length', '0')
        self.end_headers()

    def _send_upstream(self, response, include_body):
        self.send_response(response.status_code)
        headers = getattr(response, 'headers', None) or {}
        for name in _FORWARDED_HEADERS:
            value = headers.get(name)
            if value is not None:
                self.send_header(name, value)
        self.end_headers()
        if not include_body:
            return
        try:
            for chunk in response.iter_content(chunk_size=STREAM_CHUNK_SIZE):
                if chunk:
                    self.wfile.write(chunk)
                    self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            logger.debug("Client closed the Jellyfin stream connection")
        except Exception as error:
            logger.warning("Jellyfin stream forwarding failed: %s", error)


class LegacyQueueCleanup:
    """Detect and remove legacy direct Jellyfin stream URLs from the MPD queue."""

    def __init__(self, proxy=None, *, host='localhost', port=6600,
                 retry_interval=LEGACY_CLEANUP_RETRY_SECONDS,
                 client_factory=None):
        self.proxy = proxy
        self.host = host
        self.port = port
        self.retry_interval = retry_interval
        self._client_factory = client_factory or _default_mpd_client
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread = None
        self._connect_warned = False

    def run_once(self):
        """Run one cleanup attempt; return True when no retry is needed."""
        client = self._client_factory()
        try:
            client.connect(self.host, self.port)
        except Exception as error:
            self._warn_connect_failure(error)
            return False
        self._connect_warned = False
        try:
            self._cleanup(client)
            return True
        except Exception as error:
            logger.warning(
                "Could not clean legacy Jellyfin stream URLs from the MPD "
                "queue: %s", error)
            return False
        finally:
            try:
                client.disconnect()
            except Exception:
                pass

    def _warn_connect_failure(self, error):
        if self._connect_warned:
            logger.debug(
                "MPD is still unavailable for the Jellyfin queue cleanup: %s",
                error)
            return
        self._connect_warned = True
        logger.warning(
            "Could not check the MPD queue for legacy Jellyfin stream URLs; "
            "retrying in the background: %s", error)

    def _cleanup(self, client):
        playlist = client.playlistinfo() or []
        legacy = []
        for position, entry in enumerate(playlist):
            if not isinstance(entry, dict):
                continue
            item_id = legacy_stream_item_id(entry.get('file'))
            if item_id is not None:
                legacy.append((position, item_id))
        if not legacy:
            return
        if self.proxy is None:
            client.clear()
            logger.warning(
                "Removed %d legacy Jellyfin stream URL(s) from the MPD queue: "
                "the Jellyfin stream proxy is unavailable", len(legacy))
            return
        replacements = self._proxy_urls(legacy)
        if replacements is None:
            client.clear()
            logger.warning(
                "Removed the MPD queue containing legacy Jellyfin stream "
                "URLs: no local stream URL could be created")
            return
        status = client.status() or {}
        files, position_map = self._rebuild_files(playlist, replacements)
        client.clear()
        for file_url in files:
            client.add(file_url)
        self._restore_playback(client, status, position_map)
        logger.info(
            "Rebuilt the MPD queue with %d signed Jellyfin stream URL(s)",
            len(replacements))

    def _proxy_urls(self, legacy):
        replacements = {}
        for position, item_id in legacy:
            try:
                replacements[position] = self.proxy.url_for_item(item_id)
            except Exception as error:
                logger.warning(
                    "Could not create a local stream URL for item %s: %s",
                    item_id, error)
                return None
        return replacements

    @staticmethod
    def _rebuild_files(playlist, replacements):
        files = []
        positions = {}
        for position, entry in enumerate(playlist):
            file_url = replacements.get(position)
            if file_url is None and isinstance(entry, dict):
                file_url = entry.get('file')
            if not file_url:
                continue
            positions[position] = len(files)
            files.append(file_url)
        return files, positions

    @staticmethod
    def _restore_playback(client, status, positions):
        if not isinstance(status, dict):
            return
        state = status.get('state')
        if state not in ('play', 'pause'):
            return
        try:
            current_position = int(status.get('song'))
        except (TypeError, ValueError):
            return
        new_position = positions.get(current_position)
        if new_position is None:
            return
        try:
            elapsed = float(status.get('elapsed') or 0.0)
        except (TypeError, ValueError):
            elapsed = 0.0
        try:
            client.play(new_position)
            if elapsed > 0:
                client.seek(new_position, elapsed)
            if state == 'pause':
                client.pause(1)
        except Exception as error:
            logger.warning(
                "Could not restore the MPD position after rebuilding the "
                "queue: %s", error)

    def start(self):
        """Run the cleanup in a daemon thread, retrying while MPD is down."""
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_event.clear()
            thread = threading.Thread(
                target=self._run,
                name='jellyfin.legacy_queue',
                daemon=True,
            )
            self._thread = thread
            thread.start()

    def _run(self):
        while not self._stop_event.is_set():
            if self.run_once():
                return
            if self._stop_event.wait(self.retry_interval):
                return

    def stop(self):
        self._stop_event.set()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=5)


def _default_mpd_client():
    import mpd

    return mpd.MPDClient()


def start_legacy_queue_cleanup(proxy=None):
    """Start the player-init cleanup for legacy Jellyfin stream URLs."""
    cfg = jukebox.cfghandler.get_handler('jukebox')
    host = cfg.getn('playermpd', 'host', default='localhost')
    cleanup = LegacyQueueCleanup(proxy, host=host)
    cleanup.start()
    return cleanup
