"""HTTP client for the Jellyfin REST API.

The client is a pure HTTP wrapper: username/password login, authenticated
catalog queries, stream URL generation and cover-art downloads. It holds no
player state and never logs the password, the access token or a stream URL.

The login token is bound to the user's library permissions, so a restricted
user only ever sees the content that user is allowed to access.
"""

import logging
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import Optional
from urllib.parse import quote, urlunsplit

import requests

import jukebox
from jukebox.covercache import CoverImage, CoverNotFound
from .endpoint_resolver import (
    JellyfinEndpointResolver,
    normalize_jellyfin_host,
)


logger = logging.getLogger('jb.player.jellyfin')

#: Default request timeout in seconds for all Jellyfin API calls.
DEFAULT_TIMEOUT = 30.0

#: Client identification reported in the Authorization header. Jellyfin 12
#: reads client, device, device id and version from that header only; a login
#: request without these fields is rejected.
CLIENT_NAME = 'Phoniebox'
DEVICE_NAME = 'Phoniebox'

#: Application version reported to Jellyfin for this device entry. It is
#: derived from jukebox.version() so the reported version cannot drift from
#: the shipped one.
CLIENT_VERSION = jukebox.version()

#: Device id used when no per-installation id is configured. Jellyfin keys
#: devices by (DeviceId, user), so configure_jellyfin() resolves a
#: per-installation id from the token store instead of relying on this
#: constant.
DEFAULT_DEVICE_ID = 'phoniebox'

#: Authorization header without and with a user token. The scheme must be
#: MediaBrowser; the Emby scheme is a legacy form.
AUTH_HEADER_TEMPLATE = (
    'MediaBrowser Client="{client}", Device="{device}", '
    'DeviceId="{device_id}", Version="{version}"'
)
AUTH_HEADER_WITH_TOKEN_TEMPLATE = (
    'MediaBrowser Client="{client}", Device="{device}", '
    'DeviceId="{device_id}", Version="{version}", Token="{token}"'
)

#: Standard Jellyfin ports probed when an address carries no explicit port,
#: mirroring the Jellyfin Android app (8096 = HTTP, 8920 = HTTPS).
JELLYFIN_DEFAULT_PORTS = (8096, 8920)

#: (scheme, port) pairs tried for an incomplete address, most likely first:
#: a server is usually plain HTTP on 8096, HTTPS on 8920 or a cross combo.
JELLYFIN_ADDRESS_COMBINATIONS = (
    ('http', 8096),
    ('https', 8920),
    ('http', 8920),
    ('https', 8096),
)

#: Default port of a URL whose scheme is given without an explicit port.
SCHEME_DEFAULT_PORTS = {
    'http': 80,
    'https': 443,
}

#: HTTP status codes that indicate a gateway failure of one address. The
#: request is repeated against the next configured address.
RETRYABLE_STATUS_CODES = frozenset({502, 503, 504})

#: Transport failures that make trying the next configured address useful.
_TRANSPORT_ERRORS = (
    requests.ConnectionError,
    requests.Timeout,
    requests.exceptions.ChunkedEncodingError,
)

#: Userinfo component of a base URL; it is removed before an address is logged.
_USERINFO_PATTERN = re.compile(r'(?<=//)[^/@]+@')


class JellyfinAuthError(requests.RequestException):
    """Raised when the login is not configured or the server rejected it.

    Subclasses requests.RequestException so call sites that already handle
    transport failures keep working unchanged.
    """


def _auth_header(device_id, token=None):
    """Build the Authorization header value, with or without a token."""
    values = {
        'client': CLIENT_NAME,
        'device': DEVICE_NAME,
        'device_id': device_id or DEFAULT_DEVICE_ID,
        'version': CLIENT_VERSION,
    }
    if token is None:
        return AUTH_HEADER_TEMPLATE.format(**values)
    return AUTH_HEADER_WITH_TOKEN_TEMPLATE.format(token=token, **values)


def _parse_port(value):
    """Return ``value`` as a valid port number, or ``None`` when invalid."""
    try:
        port = int(value)
    except (TypeError, ValueError):
        return None
    return port if 0 < port < 65536 else None


def _split_netloc(netloc):
    """Return ``(netloc, port)``, splitting off an explicit port.

    Handles plain ``host:port`` and bracketed IPv6 ``[addr]:port``. A bare
    IPv6 literal (e.g. ``::1``) is wrapped in brackets so the result can be
    used in a URL.
    """
    if netloc.startswith('['):
        addr = netloc[1:]
        if ']:' in addr:
            addr, _, port_str = addr.partition(']:')
            return f'[{addr}]', _parse_port(port_str)
        return f'[{addr}]', None
    if netloc.count(':') == 1:
        addr, _, port_str = netloc.partition(':')
        parsed = _parse_port(port_str)
        if parsed is not None:
            return addr, parsed
    if ':' in netloc:
        return f'[{netloc}]', None
    return netloc, None


def expand_jellyfin_host(host):
    """Expand a possibly incomplete server address into probe candidates.

    Mirrors the Jellyfin Android app: an address without a scheme is tried
    over both ``http`` and ``https``, an address without a port with the
    standard Jellyfin ports 8096 and 8920. An explicit scheme also tries its
    default port first (443 for https, 80 for http), so a reverse-proxy URL
    without a port reaches the server. An explicitly given scheme or port
    narrows the candidate list. Returns the candidate URLs (most likely
    first) without duplicates, or an empty list for empty input.
    """
    host = (host or '').strip()
    if not host:
        return []

    scheme = None
    netloc = host
    path = ''
    if '://' in host:
        scheme, _, netloc = host.partition('://')
        scheme = scheme.lower()
    netloc = netloc.rstrip('/')
    if '/' in netloc:
        netloc, _, path = netloc.partition('/')
        path = f'/{path}'

    # Split off an explicit port and bracket bare IPv6 literals.
    netloc, port = _split_netloc(netloc)
    if not netloc:
        return []

    if port is not None:
        schemes = (scheme,) if scheme else ('http', 'https')
        pairs = [(candidate_scheme, port)
                 for candidate_scheme in schemes]
    else:
        pairs = JELLYFIN_ADDRESS_COMBINATIONS
        if scheme:
            pairs = [pair for pair in pairs if pair[0] == scheme]
            default_port = SCHEME_DEFAULT_PORTS.get(scheme)
            if default_port is not None:
                pairs = [(scheme, default_port)] + pairs

    candidates = []
    for candidate_scheme, candidate_port in pairs:
        candidate = urlunsplit((
            candidate_scheme, f'{netloc}:{candidate_port}', path, '', ''))
        if candidate not in candidates:
            candidates.append(candidate)
    return candidates


def _probe_jellyfin_candidate(candidate, session, timeout, owns_session):
    try:
        try:
            response = session.get(
                f'{candidate}/System/Info/Public', timeout=timeout)
        except requests.RequestException:
            return None
        if not response.ok:
            return None
        try:
            info = response.json()
        except ValueError:
            return None
        if isinstance(info, dict) and 'Version' in info:
            return candidate
        return None
    finally:
        if owns_session:
            session.close()


def _probe_jellyfin_sequential(candidates, timeout, session):
    for candidate in candidates:
        found = _probe_jellyfin_candidate(
            candidate, session, timeout, False)
        if found:
            return found
    return None


def _probe_jellyfin_parallel(candidates, timeout, session_factory,
                             max_workers):
    def run(candidate):
        if session_factory is not None:
            return _probe_jellyfin_candidate(
                candidate, session_factory(), timeout, False)
        return _probe_jellyfin_candidate(
            candidate, requests.Session(), timeout, True)

    workers = min(max(1, max_workers), len(candidates))
    if workers == 1:
        for candidate in candidates:
            found = run(candidate)
            if found:
                return found
        return None

    executor = ThreadPoolExecutor(
        max_workers=workers, thread_name_prefix='jellyfin-probe')
    futures = []
    try:
        futures = [executor.submit(run, candidate)
                   for candidate in candidates]
        for future in futures:
            found = future.result()
            if found is not None:
                return found
        return None
    finally:
        for future in futures:
            future.cancel()
        executor.shutdown(wait=False, cancel_futures=True)


def probe_jellyfin_host(candidates, timeout=3.0, session=None,
                        session_factory=None, max_workers=4):
    """Return the first candidate URL that answers as a Jellyfin server.

    Each candidate is queried at its public ``/System/Info/Public`` endpoint
    (no authentication required); a JSON payload carrying a ``Version``
    field marks a reachable Jellyfin server. Up to four candidates are probed
    in parallel and the first successful candidate in the input order wins.

    When ``session`` is given, it is used sequentially (tests and callers that
    supply a single session). Without it, every worker creates and closes its
    own session. ``session_factory`` is an optional test hook that returns one
    session per worker.
    """
    candidates = list(candidates)
    if not candidates:
        return None
    if session is not None:
        return _probe_jellyfin_sequential(candidates, timeout, session)
    return _probe_jellyfin_parallel(
        candidates, timeout, session_factory, max_workers)


class JellyfinApiClient:
    """Small authenticated client for the Jellyfin 12 REST API.

    :param host: Base URL of the Jellyfin server (e.g. http://jellyfin.local:8096).
    :param fallback_host: Optional second base URL for the same Jellyfin server.
        It is used when the preferred address cannot be reached on the
        transport layer.
    :param username: Jellyfin user name used for the login flow.
    :param password: Password belonging to username.
    :param session: Optional requests.Session; tests inject a fake one.
    :param timeout: Request timeout in seconds.
    :param token_store: Optional store that keeps the login token, the
        identity it was issued for and the device id across daemon restarts.
    :param device_id: Per-installation Jellyfin device id; falls back to
        DEFAULT_DEVICE_ID when omitted.
    """

    def __init__(self, host, username='', password='', *, fallback_host='',
                 session=None, timeout=DEFAULT_TIMEOUT, token_store=None,
                 device_id=None, stream_session_factory=None):
        self.host = normalize_jellyfin_host(host)
        self.fallback_host = normalize_jellyfin_host(fallback_host)
        self._resolver = JellyfinEndpointResolver(
            self.host, self.fallback_host)
        self._has_fallback = len(self._resolver.addresses) > 1
        self.username = username or ''
        self.password = password or ''
        self._access_token = None
        self._user_id = None
        self._auth_lock = threading.Lock()
        self._token_store = token_store
        self._device_id = device_id or DEFAULT_DEVICE_ID
        self.timeout = timeout
        self._session = session if session is not None else requests.Session()
        self._stream_session_factory = (
            stream_session_factory or requests.Session)
        self._stream_local = threading.local()
        self._session.headers.update({
            'Content-Type': 'application/json',
            'Authorization': _auth_header(self._device_id),
        })
        if token_store is not None:
            token, user_id = token_store.load(
                self.username, self._device_id, self.host)
            if token:
                # A stored token keeps the device entry and the previously
                # queued stream URLs valid and skips the login round trip. It
                # is verified on first use: a rejected token triggers a fresh
                # login (see _get_json). The store never returns a token that
                # was issued for another user or device.
                self._set_token(token, user_id)

    def _set_token(self, token, user_id=None):
        """Use token for every subsequent request."""
        self._access_token = token
        self._user_id = user_id
        self._session.headers['Authorization'] = _auth_header(
            self._device_id, token)

    @property
    def user_id(self):
        """Return the id of the authenticated user, if known."""
        return self._user_id

    # ------------------------------------------------------------------
    # Request address selection
    # ------------------------------------------------------------------

    def _request_timeout(self):
        """Return the timeout for one request attempt.

        With a fallback address, the connection attempt is bounded so an
        unreachable preferred address cannot hold up the first request for
        the full read timeout. Without one, the configured timeout is used
        unchanged.
        """
        if self._has_fallback:
            return (min(3.0, self.timeout), self.timeout)
        return self.timeout

    @staticmethod
    def _discard_response(response):
        """Close a response that will not be returned to the caller."""
        if response is None:
            return
        try:
            response.close()
        except Exception:
            pass

    @staticmethod
    def _masked_address(base_url):
        """Return a base URL without a userinfo component for log output."""
        if not base_url:
            return ''
        return _USERINFO_PATTERN.sub('', base_url)

    def _walk_candidates(self, send, *, read_body=False):
        """Run ``send`` against the candidate addresses until one answers.

        ``send`` receives a base URL and returns a response. Connection
        failures, timeouts, gateway status codes and, for buffered responses,
        a transport failure while reading the body move on to the next
        candidate. A response that is not retried is returned unchanged so
        the caller can handle its status as before.
        """
        last_error = None
        last_response = None
        for base_url in self._resolver.candidates():
            if base_url != self.host:
                logger.info(
                    'Jellyfin fallback address %s is used',
                    self._masked_address(base_url))
            response = None
            try:
                response = send(base_url)
                if response.status_code in RETRYABLE_STATUS_CODES:
                    self._resolver.mark_unreachable(base_url)
                    self._discard_response(last_response)
                    last_response = response
                    last_error = None
                    continue
                if read_body:
                    response.content
            except _TRANSPORT_ERRORS as error:
                self._resolver.mark_unreachable(base_url)
                self._discard_response(last_response)
                self._discard_response(response)
                last_response = None
                last_error = error
                continue
            self._resolver.mark_reachable(base_url)
            self._discard_response(last_response)
            return response
        if last_error is not None:
            self._discard_response(last_response)
            raise last_error
        if last_response is not None:
            return last_response
        raise requests.ConnectionError(
            'No Jellyfin server address is configured')

    def _get_buffered(self, path, params=None):
        """GET ``path`` and read the buffered body through the send layer."""
        def send(base_url):
            return self._session.get(
                f'{base_url}{path}',
                params=params,
                timeout=self._request_timeout(),
            )
        return self._walk_candidates(send, read_body=True)

    def _get_stream(self, path, session, headers):
        """GET ``path`` with a streamed body through the send layer.

        The address selection ends when the response headers arrive; a
        transport failure after the first body byte is not retried.
        """
        def send(base_url):
            return session.get(
                f'{base_url}{path}',
                headers=headers,
                stream=True,
                timeout=self._request_timeout(),
            )
        return self._walk_candidates(send)

    # ------------------------------------------------------------------
    # Authentication
    # ------------------------------------------------------------------

    def authenticate_user(self) -> bool:
        """Log in with the configured user and store the resulting token.

        The token is scoped to the user's library permissions, so catalog and
        playback requests only ever return content that user may access.
        Returns ``False`` when the server rejects the credentials (HTTP
        401/403). Network and transport failures are raised as
        ``requests.RequestException``. Credentials are never logged.
        """
        with self._auth_lock:
            return self._login()

    def _login(self) -> bool:
        """Perform the login request; the caller holds _auth_lock."""
        if not self.username or not self.password:
            logger.error('Jellyfin login requires a username and a password')
            return False
        response = self._walk_candidates(
            lambda base_url: self._session.post(
                f'{base_url}/Users/AuthenticateByName',
                json={'Username': self.username, 'Pw': self.password},
                timeout=self._request_timeout(),
            ),
            read_body=True,
        )
        if response.status_code in (401, 403):
            logger.error(
                'Jellyfin rejected the credentials (HTTP %s)',
                response.status_code)
            return False
        response.raise_for_status()
        data = response.json()
        token = str(data.get('AccessToken') or '').strip()
        if not token:
            logger.error('Jellyfin login response contained no access token')
            return False
        user_id = str((data.get('User') or {}).get('Id') or '')
        self._set_token(token, user_id)
        if self._token_store is not None:
            try:
                self._token_store.save(
                    token, user_id, self.username, self._device_id, self.host)
            except OSError as error:
                # The login itself succeeded. Failing to persist the token
                # only costs a second login after the next restart, so it must
                # not propagate into the playback path.
                logger.warning(
                    "Could not persist the Jellyfin token in '%s': %s",
                    self._token_store.path, error)
        logger.info('Jellyfin user logged in')
        return True

    def _ensure_auth(self):
        """Ensure a valid user token is available, logging in on first use.

        Authentication is lazy so that an unreachable server or bad
        credentials cannot block daemon startup. Raises JellyfinAuthError when
        the login flow is not configured or fails.
        """
        if self._access_token:
            return
        if not self.username or not self.password:
            raise JellyfinAuthError(
                'Jellyfin requires a username and a password for the login flow')
        with self._auth_lock:
            if self._access_token:
                # Another thread logged in while this one waited.
                return
            if not self._login():
                raise JellyfinAuthError('Jellyfin login failed')

    def _refresh_auth(self, rejected_token) -> bool:
        """Log in again after HTTP 401; the caller retries once when True."""
        # Concurrent callers can both see a 401 for the same token. Without
        # the generation check below, the second caller would log in again and
        # replace the device and the session the first caller has just
        # created. Only the caller whose token is still the current one
        # performs the login; the others merely retry with the newer token.
        with self._auth_lock:
            if self._access_token != rejected_token:
                return True
            self._access_token = None
            if self._token_store is not None:
                try:
                    self._token_store.clear()
                except OSError as error:
                    # A token file that cannot be written costs at most a
                    # second login after the next restart and must not
                    # propagate out of the request path.
                    logger.warning(
                        "Could not clear the Jellyfin token file '%s': %s",
                        self._token_store.path, error)
            if not self.username or not self.password:
                return False
            return self._login()

    # ------------------------------------------------------------------
    # Catalog
    # ------------------------------------------------------------------

    def _catalog_params(self, **extra):
        """Query parameters shared by every catalog list request.

        Per-item user data and all image types except the primary tag are
        dropped so catalog payloads stay small on resource-constrained
        hardware. userId is sent explicitly: Jellyfin falls back to the
        token's own user when it is omitted, and stating it keeps the user
        scope visible in every request.
        """
        params = {
            'EnableUserData': 'false',
            'EnableImageTypes': 'Primary',
            'ImageTypeLimit': '1',
        }
        if self._user_id:
            params['userId'] = self._user_id
        params.update(extra)
        return params

    def _get_json(self, path: str, params=None) -> dict:
        """Run a GET request and return the decoded JSON body."""
        self._ensure_auth()
        rejected_token = self._access_token
        response = self._get_buffered(path, params=params)
        if response.status_code == 401 and self._refresh_auth(rejected_token):
            # The token was revoked server side or came from a stale token
            # file; retry once with a fresh one.
            response = self._get_buffered(path, params=params)
        response.raise_for_status()
        return response.json()

    def get_items_in_folder(self, parent_id: str) -> list:
        """Return the direct children of a Jellyfin folder/item."""
        params = self._catalog_params(parentId=parent_id, Recursive='false')
        data = self._get_json('/Items', params=params)
        return data.get('Items') or []

    def get_albums_page(self, limit: Optional[int] = None,
                        start_index: Optional[int] = None) -> dict:
        """Return one catalog page including its QueryResult metadata."""
        params = self._catalog_params(
            includeItemTypes='MusicAlbum',
            Recursive='true',
        )
        if limit is not None:
            params['Limit'] = limit
        if start_index is not None:
            params['StartIndex'] = start_index
        data = self._get_json('/Items', params=params)
        if not isinstance(data, dict):
            data = {}
        return {
            'Items': data.get('Items') or [],
            'TotalRecordCount': data.get('TotalRecordCount'),
            'StartIndex': data.get('StartIndex', start_index),
        }

    def get_albums(self, limit: Optional[int] = None,
                   start_index: Optional[int] = None) -> list:
        """Return all music albums on the server (recursive query)."""
        return self.get_albums_page(limit, start_index).get('Items') or []

    def get_album_children(self, album_id: str) -> list:
        """Return the audio items directly inside an album."""
        params = self._catalog_params(
            parentId=album_id,
            Recursive='false',
            includeItemTypes='Audio',
        )
        data = self._get_json('/Items', params=params)
        return data.get('Items') or []

    def get_items_by_ids(self, item_ids, fields=None) -> list:
        """Return the metadata of several items in one list query."""
        ids = [str(item_id) for item_id in item_ids if item_id]
        if not ids:
            return []
        params = self._catalog_params(
            Ids=','.join(ids), Recursive='false')
        if fields:
            params['Fields'] = fields
        data = self._get_json('/Items', params=params)
        return data.get('Items') or []

    def get_item(self, item_id: str) -> dict:
        """Return the metadata for a single item.

        Falls back to the equivalent /Items?Ids=... list query when the
        single-item route is rejected by the server.
        """
        try:
            return self._get_json(f'/Items/{item_id}')
        except JellyfinAuthError:
            # A failed login cannot be recovered through the fallback route.
            raise
        except requests.RequestException:
            params = self._catalog_params(Ids=item_id, Recursive='false')
            data = self._get_json('/Items', params=params)
            items = data.get('Items') or []
            return items[0] if items else {}

    def search(self, query: str, limit: Optional[int] = None, start_index: Optional[int] = None) -> list:
        """Search the library and return the hint results."""
        params = {'searchTerm': query}
        if limit is not None:
            params['Limit'] = limit
        if start_index is not None:
            params['StartIndex'] = start_index
        data = self._get_json('/Search/Hints', params=params)
        return data.get('SearchHints') or []

    # ------------------------------------------------------------------
    # Playback and cover art
    # ------------------------------------------------------------------

    def _stream_headers(self, range_header=None):
        headers = {
            'Authorization': _auth_header(
                self._device_id, self._access_token),
        }
        if range_header:
            headers['Range'] = range_header
        return headers

    def _stream_session(self):
        session = getattr(self._stream_local, 'session', None)
        if session is None:
            session = self._stream_session_factory()
            self._stream_local.session = session
        return session

    def open_stream(self, item_id: str, *, range_header=None):
        """Open a streamed GET response for an audio item.

        The returned response is streamed, so callers must close it. Every
        thread uses its own request session; the access token stays in the
        client and never appears in a URL or log message.
        """
        self._ensure_auth()
        path = (
            f'/Audio/{quote(item_id, safe="")}/stream'
            '?static=true')
        session = self._stream_session()
        rejected_token = self._access_token
        response = self._get_stream(
            path, session, self._stream_headers(range_header))
        if response.status_code == 401 and self._refresh_auth(rejected_token):
            first_response = response
            response = self._get_stream(
                path, session, self._stream_headers(range_header))
            first_response.close()
        return response

    def get_current_user(self) -> dict:
        """Return the authenticated user including the policy flags."""
        user = self._get_json('/Users/Me')
        if not isinstance(user, dict):
            return {}
        policy = user.get('Policy')
        if isinstance(policy, dict):
            user = dict(user)
            user['Policy'] = dict(policy)
        return user

    def user_can_download(self):
        """Return whether the current user may download, or None if unknown."""
        try:
            user = self.get_current_user()
        except requests.RequestException:
            return None
        policy = user.get('Policy') if isinstance(user, dict) else None
        if not isinstance(policy, dict):
            return None
        value = policy.get('EnableContentDownloading')
        if isinstance(value, bool):
            return value
        return None

    def open_download(self, item_id: str, *,
                      range_start: Optional[int] = None,
                      etag: Optional[str] = None):
        """Open a streamed GET response for the original item file.

        The access token stays in the Authorization header. A partial
        download can resume with a Range header; ``etag`` turns it into an
        ``If-Range`` request so a changed server file is sent completely
        instead of being appended to the old partial file.
        """
        self._ensure_auth()
        path = f'/Items/{quote(item_id, safe="")}/Download'
        session = self._stream_session()
        rejected_token = self._access_token
        response = self._get_stream(
            path, session, self._download_headers(range_start, etag))
        if response.status_code == 401 and self._refresh_auth(rejected_token):
            first_response = response
            response = self._get_stream(
                path, session, self._download_headers(range_start, etag))
            first_response.close()
        return response

    def _download_headers(self, range_start=None, etag=None):
        headers = {
            'Authorization': _auth_header(
                self._device_id, self._access_token),
        }
        if range_start is not None:
            headers['Range'] = f'bytes={int(range_start)}-'
        if etag:
            headers['If-Range'] = str(etag)
        return headers

    def close_stream_session(self):
        """Close the streaming session belonging to the calling thread."""
        session = getattr(self._stream_local, 'session', None)
        if session is None:
            return
        try:
            session.close()
        finally:
            self._stream_local.session = None

    def get_coverart(self, item_id: str, max_size: int = 300) -> CoverImage:
        """Download the primary cover image of an item."""
        self._ensure_auth()
        path = (
            f'/Items/{item_id}/Images/Primary'
            f'?maxHeight={max_size}&maxWidth={max_size}'
        )
        rejected_token = self._access_token
        response = self._get_buffered(path)
        if response.status_code == 401 and self._refresh_auth(rejected_token):
            response = self._get_buffered(path)
        if response.status_code == 404:
            raise CoverNotFound(f'Item {item_id} has no cover art')
        response.raise_for_status()
        headers = getattr(response, 'headers', None) or {}
        return CoverImage(response.content, headers.get('Content-Type', ''))

    def get_coverart_bytes(self, item_id: str, max_size: int = 300) -> bytes:
        """Download the primary cover image of an item."""
        return self.get_coverart(item_id, max_size).data

    def close(self) -> None:
        """Close the underlying HTTP session."""
        self._session.close()
