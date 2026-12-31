import json
import logging
import threading
import time

import pytest
import requests

from components.jellyfin.jellyfin_api_client import (
    DEFAULT_DEVICE_ID,
    JellyfinApiClient,
    JellyfinAuthError,
    expand_jellyfin_host,
    probe_jellyfin_host,
)
from components.jellyfin.jellyfin_token_store import JellyfinTokenStore
from jukebox.covercache import CoverImage, CoverNotFound

HOST = 'http://jellyfin.local:8096'
FALLBACK = 'https://jellyfin.example.org'
USERNAME = 'test-user'
PASSWORD = 'secret-password'
USER_TOKEN = 'user-access-token'
USER_ID = 'user-id'


class FakeResponse:
    def __init__(self, payload=None, status=200, content=None, headers=None):
        self.payload = payload
        self.status_code = status
        self.ok = 200 <= status < 300
        self.headers = headers or {}
        self.closed = False
        if content is None:
            content = b'' if payload is None else json.dumps(payload).encode()
        self.content = content
        self.text = self.content.decode()

    def json(self):
        return self.payload

    def raise_for_status(self):
        if not self.ok:
            raise requests.HTTPError(f'HTTP {self.status_code}')

    def close(self):
        self.closed = True


class FakeSession:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []
        self.headers = {}

    def get(self, url, params=None, timeout=None):
        self.calls.append(('GET', url, params, timeout))
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response

    def post(self, url, json=None, headers=None, timeout=None):
        self.calls.append(('POST', url, json, headers, timeout))
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response

    def close(self):
        self.calls.append(('CLOSE', None, None, None))


class FakeStreamResponse:
    def __init__(self, status=200, headers=None, chunks=()):
        self.status_code = status
        self.headers = headers or {}
        self._chunks = list(chunks)
        self.closed = False

    def iter_content(self, chunk_size=1):
        yield from self._chunks

    def close(self):
        self.closed = True


class FakeStreamSession:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []
        self.closed = False

    def get(self, url, headers=None, stream=False, timeout=None):
        self.calls.append({
            'url': url,
            'headers': headers or {},
            'stream': stream,
            'timeout': timeout,
        })
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response

    def close(self):
        self.closed = True


class LoginCountingSession(FakeSession):
    """Answer logins and catalog queries; count the login requests."""

    def __init__(self):
        super().__init__([])
        self.logins = 0
        self._lock = threading.Lock()

    def post(self, url, json=None, headers=None, timeout=None):
        with self._lock:
            self.logins += 1
            self.calls.append(('POST', url, json, timeout))
        # Widen the window in which a second caller could log in as well.
        time.sleep(0.01)
        return FakeResponse(
            {'AccessToken': USER_TOKEN, 'User': {'Id': USER_ID}})

    def get(self, url, params=None, timeout=None):
        with self._lock:
            self.calls.append(('GET', url, params, timeout))
        return FakeResponse({'Items': [{'Id': 'album-1'}]})


class BarrieredExpirySession(FakeSession):
    """Hand the first two GETs a 401 for the same token, then answer."""

    def __init__(self, barrier):
        super().__init__([])
        self.barrier = barrier
        self.logins = 0
        self._lock = threading.Lock()

    def post(self, url, json=None, headers=None, timeout=None):
        with self._lock:
            self.logins += 1
            self.calls.append(('POST', url, json, timeout))
        return FakeResponse(
            {'AccessToken': 'renewed-token', 'User': {'Id': USER_ID}})

    def get(self, url, params=None, timeout=None):
        with self._lock:
            self.calls.append(('GET', url, params, timeout))
            seen = len([call for call in self.calls if call[0] == 'GET'])
        if seen <= 2:
            try:
                self.barrier.wait(timeout=5)
            except threading.BrokenBarrierError:
                pass
            return FakeResponse({}, status=401)
        return FakeResponse({'Items': [{'Id': 'album-1'}]})


class ParallelProbeSession:
    """Delay until at least two candidates are probing at the same time."""

    def __init__(self, state):
        self.state = state

    def get(self, url, params=None, timeout=None):
        with self.state['lock']:
            self.state['active'] += 1
            self.state['max_active'] = max(
                self.state['max_active'], self.state['active'])
            if self.state['active'] >= 2:
                self.state['event'].set()
        self.state['event'].wait(timeout=2)
        with self.state['lock']:
            self.state['active'] -= 1
        return FakeResponse({'Version': '12.4.0'})


@pytest.fixture
def token_store(tmp_path):
    """Return a store that already holds a token for USERNAME."""
    store = JellyfinTokenStore(tmp_path / 'jellyfin_token.json')
    store.save(USER_TOKEN, USER_ID, USERNAME, DEFAULT_DEVICE_ID, HOST)
    return store


@pytest.fixture
def make_client(token_store):
    """Return a factory for clients that are authenticated from the store."""
    def factory(session):
        return JellyfinApiClient(HOST, username=USERNAME, password=PASSWORD,
                                 session=session, token_store=token_store)
    return factory


@pytest.fixture
def make_login_client():
    """Return a factory for clients that have to log in first."""
    def factory(session):
        return JellyfinApiClient(HOST, username=USERNAME, password=PASSWORD,
                                 session=session)
    return factory


# ----------------------------------------------------------------------
# Authentication
# ----------------------------------------------------------------------


def test_authenticate_user_success(make_login_client):
    session = FakeSession([
        FakeResponse({'AccessToken': USER_TOKEN, 'User': {'Id': USER_ID}}),
    ])
    client = make_login_client(session)

    assert client.authenticate_user() is True
    method, url, body, headers, _ = session.calls[0]
    assert method == 'POST'
    assert url == f'{HOST}/Users/AuthenticateByName'
    assert body == {'Username': USERNAME, 'Pw': PASSWORD}
    # The identity travels in the session header, not per request.
    assert headers is None
    assert client._access_token == USER_TOKEN
    assert client._user_id == USER_ID
    assert session.headers['Authorization'].startswith('MediaBrowser ')
    assert f'Token="{USER_TOKEN}"' in session.headers['Authorization']


@pytest.mark.parametrize('status', [401, 403])
def test_authenticate_user_rejected(make_login_client, status):
    session = FakeSession([FakeResponse({}, status=status)])
    client = make_login_client(session)

    assert client.authenticate_user() is False
    assert client._access_token is None


def test_authenticate_user_raises_on_transport_error(make_login_client):
    session = FakeSession([requests.ConnectionError('boom')])
    client = make_login_client(session)

    with pytest.raises(requests.RequestException):
        client.authenticate_user()


def test_authenticate_user_error_does_not_leak_password(make_login_client):
    session = FakeSession([requests.ConnectionError('boom')])
    client = make_login_client(session)

    with pytest.raises(requests.RequestException) as error:
        client.authenticate_user()

    assert PASSWORD not in str(error.value)


def test_missing_login_credentials_returns_false():
    client = JellyfinApiClient(HOST, session=FakeSession([]))

    assert client.authenticate_user() is False


def test_ensure_auth_raises_when_credentials_missing():
    client = JellyfinApiClient(HOST, session=FakeSession([]))

    with pytest.raises(JellyfinAuthError):
        client.get_albums()


def test_ensure_auth_raises_when_login_fails(make_login_client):
    session = FakeSession([FakeResponse({}, status=401)])
    client = make_login_client(session)

    with pytest.raises(JellyfinAuthError):
        client.get_albums()


def test_authorization_header_is_the_only_auth_header(make_client):
    session = FakeSession([FakeResponse({'Items': []})])

    make_client(session)

    assert session.headers['Authorization'].startswith('MediaBrowser ')
    assert f'Token="{USER_TOKEN}"' in session.headers['Authorization']
    assert 'X-MediaBrowser-Token' not in session.headers
    assert not [key for key in session.headers if key.startswith('X-Emby')]


def test_auth_header_carries_the_configured_device_id(tmp_path):
    store = JellyfinTokenStore(tmp_path / 'jellyfin_token.json')
    store.save(USER_TOKEN, USER_ID, USERNAME, 'device-42', HOST)
    session = FakeSession([])

    JellyfinApiClient(HOST, username=USERNAME, password=PASSWORD,
                      session=session, token_store=store, device_id='device-42')

    assert 'DeviceId="device-42"' in session.headers['Authorization']


def test_token_from_store_is_used_without_login(make_client):
    session = FakeSession([FakeResponse({'Items': [{'Id': 'album-1'}]})])
    client = make_client(session)

    assert client.get_albums() == [{'Id': 'album-1'}]
    assert [call[0] for call in session.calls] == ['GET']


def test_stored_token_for_other_user_is_discarded(tmp_path):
    store = JellyfinTokenStore(tmp_path / 'jellyfin_token.json')
    store.save(USER_TOKEN, USER_ID, 'someone-else', DEFAULT_DEVICE_ID, HOST)
    session = FakeSession([
        FakeResponse({'AccessToken': 'fresh-token', 'User': {'Id': USER_ID}}),
        FakeResponse({'Items': [{'Id': 'album-1'}]}),
    ])
    client = JellyfinApiClient(HOST, username=USERNAME, password=PASSWORD,
                               session=session, token_store=store)

    assert client.get_albums() == [{'Id': 'album-1'}]
    assert session.calls[0][0] == 'POST'
    assert client._access_token == 'fresh-token'


def test_stored_token_for_other_host_is_discarded(tmp_path):
    store = JellyfinTokenStore(tmp_path / 'jellyfin_token.json')
    store.save(USER_TOKEN, USER_ID, USERNAME, DEFAULT_DEVICE_ID,
               'http://other-host:8096')
    session = FakeSession([
        FakeResponse({'AccessToken': 'fresh-token', 'User': {'Id': USER_ID}}),
        FakeResponse({'Items': [{'Id': 'album-1'}]}),
    ])
    client = JellyfinApiClient(HOST, username=USERNAME, password=PASSWORD,
                               session=session, token_store=store)

    assert client.get_albums() == [{'Id': 'album-1'}]
    assert session.calls[0][0] == 'POST'
    assert client._access_token == 'fresh-token'


def test_stored_token_for_other_device_is_discarded(tmp_path):
    store = JellyfinTokenStore(tmp_path / 'jellyfin_token.json')
    store.save(USER_TOKEN, USER_ID, USERNAME, 'other-device', HOST)
    session = FakeSession([
        FakeResponse({'AccessToken': 'fresh-token', 'User': {'Id': USER_ID}}),
        FakeResponse({'Items': [{'Id': 'album-1'}]}),
    ])
    client = JellyfinApiClient(HOST, username=USERNAME, password=PASSWORD,
                               session=session, token_store=store)

    assert client.get_albums() == [{'Id': 'album-1'}]
    assert session.calls[0][0] == 'POST'


def test_token_is_persisted_after_login(tmp_path):
    store = JellyfinTokenStore(tmp_path / 'jellyfin_token.json')
    session = FakeSession([
        FakeResponse({'AccessToken': USER_TOKEN, 'User': {'Id': USER_ID}}),
    ])
    client = JellyfinApiClient(HOST, username=USERNAME, password=PASSWORD,
                               session=session, token_store=store)

    assert client.authenticate_user() is True
    payload = json.loads(store.path.read_text(encoding='utf-8'))
    assert payload['access_token'] == USER_TOKEN
    assert payload['user_id'] == USER_ID
    assert payload['token_username'] == USERNAME
    assert payload['token_device_id'] == DEFAULT_DEVICE_ID
    assert payload['token_host'] == HOST


def test_login_survives_unwritable_token_file(tmp_path):
    directory = tmp_path / 'blocked'
    directory.mkdir()
    store = JellyfinTokenStore(directory)
    session = FakeSession([
        FakeResponse({'AccessToken': USER_TOKEN, 'User': {'Id': USER_ID}}),
    ])
    client = JellyfinApiClient(HOST, username=USERNAME, password=PASSWORD,
                               session=session, token_store=store)

    assert client.authenticate_user() is True
    assert client._access_token == USER_TOKEN


def test_login_runs_once_for_concurrent_callers():
    session = LoginCountingSession()
    client = JellyfinApiClient(HOST, username=USERNAME, password=PASSWORD,
                               session=session)
    results = []

    threads = [threading.Thread(target=lambda: results.append(
        client.get_albums())) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5)

    assert results == [[{'Id': 'album-1'}], [{'Id': 'album-1'}]]
    assert session.logins == 1


def test_catalog_relogs_in_when_token_expired(token_store):
    session = FakeSession([
        FakeResponse({}, status=401),
        FakeResponse({'AccessToken': 'renewed-token', 'User': {'Id': USER_ID}}),
        FakeResponse({'Items': [{'Id': 'album-1'}]}),
    ])
    client = JellyfinApiClient(HOST, username=USERNAME, password=PASSWORD,
                               session=session, token_store=token_store)

    assert client.get_albums() == [{'Id': 'album-1'}]
    assert client._access_token == 'renewed-token'
    assert token_store.load(USERNAME, DEFAULT_DEVICE_ID, HOST) == (
        'renewed-token', USER_ID)


def test_second_401_for_an_old_token_does_not_log_in_again(token_store):
    session = FakeSession([
        FakeResponse({'AccessToken': 'renewed-token', 'User': {'Id': USER_ID}}),
    ])
    client = JellyfinApiClient(HOST, username=USERNAME, password=PASSWORD,
                               session=session, token_store=token_store)

    # Two callers hold a 401 for the same token: the first one logs in, the
    # second one merely retries with the newer token.
    assert client._refresh_auth(USER_TOKEN) is True
    assert client._refresh_auth(USER_TOKEN) is True

    assert [call[0] for call in session.calls] == ['POST']


def test_concurrent_401_refreshes_once(token_store):
    session = BarrieredExpirySession(threading.Barrier(2))
    client = JellyfinApiClient(HOST, username=USERNAME, password=PASSWORD,
                               session=session, token_store=token_store)
    results = []

    threads = [threading.Thread(target=lambda: results.append(
        client.get_albums())) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5)

    assert results == [[{'Id': 'album-1'}], [{'Id': 'album-1'}]]
    assert session.logins == 1


def test_coverart_relogs_in_when_token_expired(token_store):
    session = FakeSession([
        FakeResponse({}, status=401),
        FakeResponse({'AccessToken': 'renewed-token', 'User': {'Id': USER_ID}}),
        FakeResponse(content=b'image-bytes'),
    ])
    client = JellyfinApiClient(HOST, username=USERNAME, password=PASSWORD,
                               session=session, token_store=token_store)

    assert client.get_coverart_bytes('track-1') == b'image-bytes'
    assert client._access_token == 'renewed-token'


# ----------------------------------------------------------------------
# Catalog
# ----------------------------------------------------------------------


def test_get_items_in_folder(make_client):
    session = FakeSession([FakeResponse({'Items': [{'Id': 'folder-child'}]})])
    client = make_client(session)

    assert client.get_items_in_folder('folder-1') == [{'Id': 'folder-child'}]
    _, url, params, _ = session.calls[0]
    assert url == f'{HOST}/Items'
    assert params['parentId'] == 'folder-1'
    assert params['Recursive'] == 'false'


def test_get_albums(make_client):
    session = FakeSession([FakeResponse({'Items': [{'Id': 'album-1'}]})])
    client = make_client(session)

    assert client.get_albums() == [{'Id': 'album-1'}]
    _, url, params, _ = session.calls[0]
    assert url == f'{HOST}/Items'
    assert params['includeItemTypes'] == 'MusicAlbum'
    assert params['Recursive'] == 'true'


def test_get_albums_page_returns_the_query_result_envelope(make_client):
    session = FakeSession([FakeResponse({
        'Items': [{'Id': 'album-1'}],
        'TotalRecordCount': 120,
        'StartIndex': 50,
    })])
    client = make_client(session)

    assert client.get_albums_page(limit=50, start_index=50) == {
        'Items': [{'Id': 'album-1'}],
        'TotalRecordCount': 120,
        'StartIndex': 50,
    }


def test_get_albums_page_without_query_result_metadata(make_client):
    session = FakeSession([FakeResponse({})])
    client = make_client(session)

    assert client.get_albums_page(limit=50, start_index=50) == {
        'Items': [],
        'TotalRecordCount': None,
        'StartIndex': 50,
    }


def test_get_albums_returns_the_page_items(make_client):
    client = make_client(FakeSession([]))
    calls = []

    def page(limit=None, start_index=None):
        calls.append((limit, start_index))
        return {
            'Items': [{'Id': 'album-1'}],
            'TotalRecordCount': 1,
            'StartIndex': 0,
        }

    client.get_albums_page = page

    assert client.get_albums(limit=10, start_index=5) == [{'Id': 'album-1'}]
    assert calls == [(10, 5)]


def test_catalog_payload_flags_on_albums(make_client):
    session = FakeSession([FakeResponse({'Items': []})])
    client = make_client(session)

    client.get_albums()
    _, _, params, _ = session.calls[0]

    assert params['EnableUserData'] == 'false'
    assert params['EnableImageTypes'] == 'Primary'
    assert params['ImageTypeLimit'] == '1'
    assert params['userId'] == USER_ID
    assert 'Fields' not in params


def test_get_albums_optional_pagination_params(make_client):
    session = FakeSession([FakeResponse({'Items': []})])
    client = make_client(session)

    client.get_albums(limit=50, start_index=100)
    _, _, params, _ = session.calls[0]

    assert params['Limit'] == 50
    assert params['StartIndex'] == 100


def test_get_album_children(make_client):
    session = FakeSession([FakeResponse({'Items': [{'Id': 'track-1'}]})])
    client = make_client(session)

    assert client.get_album_children('album-1') == [{'Id': 'track-1'}]
    _, url, params, _ = session.calls[0]
    assert url == f'{HOST}/Items'
    assert params['parentId'] == 'album-1'
    assert params['Recursive'] == 'false'
    assert params['includeItemTypes'] == 'Audio'


def test_catalog_payload_flags_on_album_children(make_client):
    session = FakeSession([FakeResponse({'Items': []})])
    client = make_client(session)

    client.get_album_children('album-1')
    _, _, params, _ = session.calls[0]

    assert params['EnableUserData'] == 'false'
    assert params['EnableImageTypes'] == 'Primary'
    assert params['ImageTypeLimit'] == '1'
    assert params['userId'] == USER_ID
    assert 'Fields' not in params


def test_get_item(make_client):
    session = FakeSession([FakeResponse({'Id': 'track-1', 'Type': 'Audio'})])
    client = make_client(session)

    assert client.get_item('track-1') == {'Id': 'track-1', 'Type': 'Audio'}
    _, url, params, _ = session.calls[0]
    assert url == f'{HOST}/Items/track-1'


def test_get_item_falls_back_to_ids_query(make_client):
    session = FakeSession([
        FakeResponse({}, status=400),
        FakeResponse({'Items': [{'Id': 'track-1', 'Type': 'Audio'}]}),
    ])
    client = make_client(session)

    assert client.get_item('track-1') == {'Id': 'track-1', 'Type': 'Audio'}
    assert session.calls[0][1] == f'{HOST}/Items/track-1'
    fallback_url, fallback_params = session.calls[1][1], session.calls[1][2]
    assert fallback_url == f'{HOST}/Items'
    assert fallback_params['Ids'] == 'track-1'
    assert fallback_params['Recursive'] == 'false'


def test_get_item_fallback_returns_empty_when_missing(make_client):
    session = FakeSession([
        FakeResponse({}, status=400),
        FakeResponse({'Items': []}),
    ])
    client = make_client(session)

    assert client.get_item('missing-1') == {}


def test_get_item_does_not_swallow_auth_error():
    client = JellyfinApiClient(HOST, session=FakeSession([]))

    with pytest.raises(JellyfinAuthError):
        client.get_item('track-1')


def test_search(make_client):
    session = FakeSession([FakeResponse({'SearchHints': [{'Id': 'hit-1'}]})])
    client = make_client(session)

    assert client.search('query') == [{'Id': 'hit-1'}]
    _, url, params, _ = session.calls[0]
    assert url == f'{HOST}/Search/Hints'
    assert params['searchTerm'] == 'query'


def test_request_exception_propagates_from_catalog(make_client):
    session = FakeSession([requests.ConnectionError('offline')])
    client = make_client(session)

    with pytest.raises(requests.RequestException):
        client.get_albums()


# ----------------------------------------------------------------------
# Streaming, cover art, lifecycle
# ----------------------------------------------------------------------


def test_open_stream_uses_a_signed_local_stream_request(token_store):
    stream_session = FakeStreamSession([FakeStreamResponse(
        headers={'Content-Type': 'audio/mpeg'}, chunks=[b'audio'])])

    client = JellyfinApiClient(
        HOST, username=USERNAME, password=PASSWORD,
        session=FakeSession([]),
        token_store=token_store,
        stream_session_factory=lambda: stream_session,
    )

    response = client.open_stream('track-1', range_header='bytes=0-3')

    assert response.status_code == 200
    request = stream_session.calls[0]
    assert request['url'] == f'{HOST}/Audio/track-1/stream?static=true'
    assert 'ApiKey' not in request['url']
    assert request['headers']['Range'] == 'bytes=0-3'
    assert f'Token="{USER_TOKEN}"' in request['headers']['Authorization']
    assert request['stream'] is True
    client.close_stream_session()
    assert stream_session.closed


def test_open_stream_without_credentials_raises():
    client = JellyfinApiClient(HOST, session=FakeSession([]))

    with pytest.raises(JellyfinAuthError):
        client.open_stream('track-1')


def test_open_stream_relogs_in_after_an_expired_token(token_store):
    login_session = FakeSession([
        FakeResponse({'AccessToken': 'renewed-token', 'User': {'Id': USER_ID}}),
    ])
    expired = FakeStreamResponse(status=401)
    stream_session = FakeStreamSession([
        expired,
        FakeStreamResponse(headers={'Content-Type': 'audio/mpeg'}),
    ])
    client = JellyfinApiClient(
        HOST, username=USERNAME, password=PASSWORD,
        session=login_session,
        token_store=token_store,
        stream_session_factory=lambda: stream_session,
    )

    response = client.open_stream('track-1')

    assert response.status_code == 200
    assert expired.closed
    assert len(stream_session.calls) == 2
    assert 'Token="renewed-token"' in (
        stream_session.calls[1]['headers']['Authorization'])
    assert login_session.calls[0][0] == 'POST'


def test_open_stream_uses_one_session_per_thread(token_store):
    sessions = []
    lock = threading.Lock()

    def factory():
        with lock:
            session = FakeStreamSession([FakeStreamResponse()])
            sessions.append(session)
            return session

    client = JellyfinApiClient(
        HOST, username=USERNAME, password=PASSWORD,
        session=FakeSession([]),
        token_store=token_store,
        stream_session_factory=factory,
    )
    threads = [
        threading.Thread(target=lambda: client.open_stream('track-1'))
        for _ in range(2)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5)

    assert len(sessions) == 2
    assert all(len(session.calls) == 1 for session in sessions)


def test_get_coverart_bytes(make_client):
    session = FakeSession([FakeResponse(content=b'image-bytes')])
    client = make_client(session)

    assert client.get_coverart_bytes('track-1', max_size=300) == b'image-bytes'
    _, url, params, _ = session.calls[0]
    assert url == f'{HOST}/Items/track-1/Images/Primary?maxHeight=300&maxWidth=300'


def test_get_coverart_returns_image_and_content_type(make_client):
    session = FakeSession([FakeResponse(
        content=b'image-bytes',
        headers={'Content-Type': 'image/jpeg'},
    )])
    client = make_client(session)

    image = client.get_coverart('track-1', max_size=128)

    assert image == CoverImage(b'image-bytes', 'image/jpeg')
    assert session.calls[0][1] == (
        f'{HOST}/Items/track-1/Images/Primary?maxHeight=128&maxWidth=128')


def test_get_coverart_missing_image_raises_not_found(make_client):
    session = FakeSession([FakeResponse(status=404)])
    client = make_client(session)

    with pytest.raises(CoverNotFound):
        client.get_coverart('track-1')


def test_close_closes_session(make_client):
    session = FakeSession([])
    client = make_client(session)

    client.close()

    assert session.calls[-1][0] == 'CLOSE'


def test_host_trailing_slash_is_stripped(make_client):
    session = FakeSession([])
    client = JellyfinApiClient(f'{HOST}/', username=USERNAME,
                               password=PASSWORD, session=session)

    assert client.host == HOST


def test_host_without_scheme_is_prefixed(tmp_path):
    host = 'http://192.168.178.26:8096'
    store = JellyfinTokenStore(tmp_path / 'jellyfin_token.json')
    store.save(USER_TOKEN, USER_ID, USERNAME, DEFAULT_DEVICE_ID, host)
    session = FakeSession([FakeResponse({'Items': []})])
    client = JellyfinApiClient('192.168.178.26:8096', username=USERNAME,
                               password=PASSWORD, session=session,
                               token_store=store)

    assert client.host == host
    client.get_albums()
    assert session.calls[0][1] == f'{host}/Items'


def test_default_timeout_is_thirty_seconds():
    client = JellyfinApiClient(HOST, session=FakeSession([]))

    assert client.timeout == 30.0


def test_timeout_is_applied_to_requests(token_store):
    session = FakeSession([FakeResponse({'Items': []})])
    client = JellyfinApiClient(HOST, username=USERNAME, password=PASSWORD,
                               session=session, timeout=45.0,
                               token_store=token_store)

    client.get_albums()

    assert session.calls[0][3] == 45.0


# ----------------------------------------------------------------------
# Host expansion and probing
# ----------------------------------------------------------------------


def test_expand_host_bare_address_tries_scheme_and_port_combinations():
    assert expand_jellyfin_host('192.168.1.10') == [
        'http://192.168.1.10:8096',
        'https://192.168.1.10:8920',
        'http://192.168.1.10:8920',
        'https://192.168.1.10:8096',
    ]


def test_expand_host_with_port_only_tries_both_schemes():
    assert expand_jellyfin_host('192.168.1.10:8096') == [
        'http://192.168.1.10:8096',
        'https://192.168.1.10:8096',
    ]


def test_expand_host_custom_port_is_kept():
    assert expand_jellyfin_host('192.168.1.10:1234') == [
        'http://192.168.1.10:1234',
        'https://192.168.1.10:1234',
    ]


def test_expand_host_with_scheme_tries_default_and_jellyfin_ports():
    assert expand_jellyfin_host('http://192.168.1.10') == [
        'http://192.168.1.10:80',
        'http://192.168.1.10:8096',
        'http://192.168.1.10:8920',
    ]
    assert expand_jellyfin_host('https://192.168.1.10') == [
        'https://192.168.1.10:443',
        'https://192.168.1.10:8920',
        'https://192.168.1.10:8096',
    ]


def test_expand_host_https_url_keeps_the_default_port_candidate():
    assert expand_jellyfin_host(
        'https://jellyfin.angrytoaster.xyz') == [
        'https://jellyfin.angrytoaster.xyz:443',
        'https://jellyfin.angrytoaster.xyz:8920',
        'https://jellyfin.angrytoaster.xyz:8096',
    ]


def test_expand_host_full_address_is_returned_verbatim():
    assert expand_jellyfin_host('http://192.168.1.10:8096') == [
        'http://192.168.1.10:8096',
    ]


def test_expand_host_strips_trailing_slash_and_keeps_path():
    assert expand_jellyfin_host('192.168.1.10/') == [
        'http://192.168.1.10:8096',
        'https://192.168.1.10:8920',
        'http://192.168.1.10:8920',
        'https://192.168.1.10:8096',
    ]
    assert expand_jellyfin_host('http://host:8096/jellyfin') == [
        'http://host:8096/jellyfin',
    ]


def test_expand_host_ipv6_is_bracketed():
    assert expand_jellyfin_host('::1') == [
        'http://[::1]:8096',
        'https://[::1]:8920',
        'http://[::1]:8920',
        'https://[::1]:8096',
    ]
    assert expand_jellyfin_host('[::1]:8096') == [
        'http://[::1]:8096',
        'https://[::1]:8096',
    ]


@pytest.mark.parametrize('host', ['', '   ', 'http://'])
def test_expand_host_empty_input_returns_no_candidates(host):
    assert expand_jellyfin_host(host) == []


def test_probe_returns_first_candidate_answering_system_info():
    session = FakeSession([
        requests.ConnectionError('refused'),
        FakeResponse({'Version': '12.1.0'}),
    ])

    found = probe_jellyfin_host(
        ['http://host:8096', 'https://host:8920'],
        session=session,
    )

    assert found == 'https://host:8920'
    assert session.calls[0][1] == 'http://host:8096/System/Info/Public'
    assert session.calls[1][1] == 'https://host:8920/System/Info/Public'


def test_probe_ignores_non_jellyfin_responses():
    session = FakeSession([
        FakeResponse({'Server': 'nginx'}),
    ])

    found = probe_jellyfin_host(['http://host:8096'], session=session)

    # The candidate answered but its payload carries no Jellyfin Version,
    # so the probe reports nothing found.
    assert found is None


def test_probe_returns_none_when_all_candidates_fail():
    session = FakeSession([
        requests.ConnectionError('refused'),
        FakeResponse({}, status=404),
    ])

    assert probe_jellyfin_host(
        ['http://host:8096', 'https://host:8920'],
        session=session,
    ) is None


def test_probe_queries_candidates_in_parallel():
    state = {
        'lock': threading.Lock(),
        'active': 0,
        'max_active': 0,
        'event': threading.Event(),
    }
    candidates = [
        'http://a:8096',
        'http://b:8096',
        'http://c:8096',
        'http://d:8096',
    ]

    found = probe_jellyfin_host(
        candidates,
        session_factory=lambda: ParallelProbeSession(state),
    )

    assert found == candidates[0]
    assert state['max_active'] >= 2


def test_probe_returns_first_successful_candidate_despite_delay():
    class SlowFirstSession:
        def get(self, url, params=None, timeout=None):
            if 'a:8096' in url:
                time.sleep(0.1)
            return FakeResponse({'Version': '12.4.0'})

    found = probe_jellyfin_host(
        ['http://a:8096', 'http://b:8096'],
        session_factory=SlowFirstSession,
    )

    assert found == 'http://a:8096'


def test_get_current_user_returns_policy(make_client):
    session = FakeSession([FakeResponse({
        'Id': USER_ID,
        'Policy': {'EnableContentDownloading': True},
    })])
    client = make_client(session)

    user = client.get_current_user()

    assert user['Policy']['EnableContentDownloading'] is True
    assert session.calls[0][1] == f'{HOST}/Users/Me'


def test_user_can_download_reports_policy_values(make_client):
    client = make_client(FakeSession([FakeResponse(
        {'Policy': {'EnableContentDownloading': False}})]))
    assert client.user_can_download() is False

    client = make_client(FakeSession([FakeResponse({'Policy': {}})]))
    assert client.user_can_download() is None

    client = make_client(
        FakeSession([requests.ConnectionError('offline')]))
    assert client.user_can_download() is None


def test_get_items_by_ids_batches_the_ids_and_fields(make_client):
    session = FakeSession([FakeResponse({'Items': [{'Id': 'track-1'}]})])
    client = make_client(session)

    items = client.get_items_by_ids(
        ['track-1', 'track-2'], fields='MediaSources')

    assert items == [{'Id': 'track-1'}]
    _, url, params, _ = session.calls[0]
    assert url == f'{HOST}/Items'
    assert params['Ids'] == 'track-1,track-2'
    assert params['Fields'] == 'MediaSources'
    assert client.get_items_by_ids([]) == []


def test_open_download_requests_the_original_file_with_range(token_store):
    stream_session = FakeStreamSession([FakeStreamResponse(
        status=206,
        headers={
            'Content-Type': 'audio/mpeg',
            'Content-Range': 'bytes 10-19/100',
        },
        chunks=[b'0123456789'])])
    client = JellyfinApiClient(
        HOST, username=USERNAME, password=PASSWORD,
        session=FakeSession([]),
        token_store=token_store,
        stream_session_factory=lambda: stream_session,
    )

    response = client.open_download(
        'track-1', range_start=10, etag='source-etag')

    assert response.status_code == 206
    request = stream_session.calls[0]
    assert request['url'] == f'{HOST}/Items/track-1/Download'
    assert 'ApiKey' not in request['url']
    assert 'secret' not in request['url'].lower()
    assert request['headers']['Range'] == 'bytes=10-'
    assert request['headers']['If-Range'] == 'source-etag'
    assert f'Token="{USER_TOKEN}"' in request['headers']['Authorization']
    assert request['stream'] is True


def test_open_download_relogs_in_after_an_expired_token(token_store):
    login_session = FakeSession([
        FakeResponse({'AccessToken': 'renewed-token', 'User': {'Id': USER_ID}}),
    ])
    expired = FakeStreamResponse(status=401)
    stream_session = FakeStreamSession([
        expired,
        FakeStreamResponse(headers={'Content-Type': 'audio/flac'}),
    ])
    client = JellyfinApiClient(
        HOST, username=USERNAME, password=PASSWORD,
        session=login_session,
        token_store=token_store,
        stream_session_factory=lambda: stream_session,
    )

    response = client.open_download('track-1')

    assert response.status_code == 200
    assert expired.closed
    assert len(stream_session.calls) == 2
    assert 'Token="renewed-token"' in (
        stream_session.calls[1]['headers']['Authorization'])


def test_open_download_passes_http_errors_through(token_store):
    stream_session = FakeStreamSession([
        FakeStreamResponse(status=403),
        FakeStreamResponse(status=404),
    ])
    client = JellyfinApiClient(
        HOST, username=USERNAME, password=PASSWORD,
        session=FakeSession([]),
        token_store=token_store,
        stream_session_factory=lambda: stream_session,
    )

    assert client.open_download('track-1').status_code == 403
    assert client.open_download('track-1').status_code == 404


# ----------------------------------------------------------------------
# Fallback address
# ----------------------------------------------------------------------


class BodyErrorResponse:
    """A response whose buffered body cannot be read."""

    def __init__(self, status=200, error=None):
        self.status_code = status
        self.ok = 200 <= status < 300
        self.headers = {}
        self.closed = False
        self._error = error or requests.ConnectionError('connection reset')

    @property
    def content(self):
        raise self._error

    def close(self):
        self.closed = True


class FakeClock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


def make_fallback_client(session, token_store=None, **kwargs):
    return JellyfinApiClient(
        HOST, username=USERNAME, password=PASSWORD,
        fallback_host=FALLBACK, session=session,
        token_store=token_store, **kwargs)


def test_fallback_host_is_normalized():
    client = JellyfinApiClient(
        f'{HOST}/', fallback_host=f' {FALLBACK}/ ',
        session=FakeSession([]))

    assert client.host == HOST
    assert client.fallback_host == FALLBACK


def test_primary_success_does_not_contact_the_fallback(token_store):
    session = FakeSession([FakeResponse({'Items': [{'Id': 'album-1'}]})])
    client = make_fallback_client(session, token_store, timeout=45.0)

    assert client.get_albums() == [{'Id': 'album-1'}]

    assert len(session.calls) == 1
    assert session.calls[0][1] == f'{HOST}/Items'
    assert session.calls[0][3] == (3.0, 45.0)


def test_duplicate_fallback_keeps_the_single_address_timeout(token_store):
    session = FakeSession([FakeResponse({'Items': []})])
    client = JellyfinApiClient(
        HOST, username=USERNAME, password=PASSWORD,
        fallback_host=f'{HOST}/', session=session,
        token_store=token_store, timeout=45.0)

    client.get_albums()

    assert client._resolver.addresses == (HOST,)
    assert session.calls[0][3] == 45.0


def test_connection_error_uses_the_fallback(token_store):
    session = FakeSession([
        requests.ConnectionError('primary down'),
        FakeResponse({'Items': [{'Id': 'album-1'}]}),
    ])
    client = make_fallback_client(session, token_store)

    assert client.get_albums() == [{'Id': 'album-1'}]

    assert [call[1] for call in session.calls] == [
        f'{HOST}/Items', f'{FALLBACK}/Items']
    assert session.calls[0][3] == (3.0, 30.0)
    assert session.calls[1][3] == (3.0, 30.0)


def test_timeout_before_headers_uses_the_fallback(token_store):
    session = FakeSession([
        requests.Timeout('primary timed out'),
        FakeResponse({'Items': [{'Id': 'album-1'}]}),
    ])
    client = make_fallback_client(session, token_store)

    assert client.get_albums() == [{'Id': 'album-1'}]
    assert session.calls[1][1] == f'{FALLBACK}/Items'


@pytest.mark.parametrize('status', [502, 503, 504])
def test_gateway_status_uses_the_fallback(token_store, status):
    first = FakeResponse({}, status=status)
    session = FakeSession([
        first,
        FakeResponse({'Items': [{'Id': 'album-1'}]}),
    ])
    client = make_fallback_client(session, token_store)

    assert client.get_albums() == [{'Id': 'album-1'}]

    assert [call[1] for call in session.calls] == [
        f'{HOST}/Items', f'{FALLBACK}/Items']
    assert first.closed is True


@pytest.mark.parametrize('status', [403, 404, 429, 500])
def test_application_error_does_not_use_the_fallback(token_store, status):
    session = FakeSession([FakeResponse({}, status=status)])
    client = make_fallback_client(session, token_store)

    with pytest.raises(requests.HTTPError):
        client.get_albums()

    assert len(session.calls) == 1
    assert session.calls[0][1] == f'{HOST}/Items'


def test_401_relogs_in_without_switching_the_address(token_store):
    session = FakeSession([
        FakeResponse({}, status=401),
        FakeResponse({'AccessToken': 'renewed-token', 'User': {'Id': USER_ID}}),
        FakeResponse({'Items': [{'Id': 'album-1'}]}),
    ])
    client = make_fallback_client(session, token_store)

    assert client.get_albums() == [{'Id': 'album-1'}]

    assert [call[1] for call in session.calls] == [
        f'{HOST}/Items',
        f'{HOST}/Users/AuthenticateByName',
        f'{HOST}/Items',
    ]


def test_rejected_login_does_not_switch_the_address():
    session = FakeSession([FakeResponse({}, status=401)])
    client = JellyfinApiClient(
        HOST, username=USERNAME, password=PASSWORD,
        fallback_host=FALLBACK, session=session)

    with pytest.raises(JellyfinAuthError):
        client.get_albums()

    assert len(session.calls) == 1
    assert session.calls[0][1] == f'{HOST}/Users/AuthenticateByName'


def test_buffered_json_body_error_uses_the_fallback(token_store):
    first = BodyErrorResponse()
    session = FakeSession([
        first,
        FakeResponse({'Items': [{'Id': 'album-1'}]}),
    ])
    client = make_fallback_client(session, token_store)

    assert client.get_albums() == [{'Id': 'album-1'}]

    assert [call[1] for call in session.calls] == [
        f'{HOST}/Items', f'{FALLBACK}/Items']
    assert first.closed is True


def test_buffered_cover_body_error_uses_the_fallback(token_store):
    first = BodyErrorResponse()
    session = FakeSession([
        first,
        FakeResponse(content=b'image-bytes',
                     headers={'Content-Type': 'image/jpeg'}),
    ])
    client = make_fallback_client(session, token_store)

    assert client.get_coverart_bytes('track-1') == b'image-bytes'

    assert [call[1] for call in session.calls] == [
        f'{HOST}/Items/track-1/Images/Primary?maxHeight=300&maxWidth=300',
        f'{FALLBACK}/Items/track-1/Images/Primary?maxHeight=300&maxWidth=300',
    ]
    assert first.closed is True


def test_primary_returns_after_the_retry_interval(token_store):
    clock = FakeClock()
    session = FakeSession([
        requests.ConnectionError('primary down'),
        FakeResponse({'Items': []}),
        FakeResponse({'Items': []}),
        FakeResponse({'Items': [{'Id': 'album-1'}]}),
    ])
    client = make_fallback_client(session, token_store)
    client._resolver._clock = clock

    client.get_albums()
    client.get_albums()
    clock.advance(60.0)
    assert client.get_albums() == [{'Id': 'album-1'}]

    assert [call[1] for call in session.calls] == [
        f'{HOST}/Items',
        f'{FALLBACK}/Items',
        f'{FALLBACK}/Items',
        f'{HOST}/Items',
    ]


def test_successful_primary_clears_the_block(token_store):
    clock = FakeClock()
    session = FakeSession([
        requests.ConnectionError('primary down'),
        FakeResponse({'Items': []}),
        FakeResponse({'Items': []}),
        FakeResponse({'Items': []}),
    ])
    client = make_fallback_client(session, token_store)
    client._resolver._clock = clock

    client.get_albums()
    clock.advance(60.0)
    client.get_albums()
    client.get_albums()

    assert [call[1] for call in session.calls] == [
        f'{HOST}/Items',
        f'{FALLBACK}/Items',
        f'{HOST}/Items',
        f'{HOST}/Items',
    ]


def test_both_addresses_unreachable_raise_the_last_error(token_store):
    session = FakeSession([
        requests.ConnectionError('primary down'),
        requests.ConnectionError('fallback down'),
    ])
    client = make_fallback_client(session, token_store)

    with pytest.raises(requests.ConnectionError) as error:
        client.get_albums()

    assert 'fallback down' in str(error.value)
    assert len(session.calls) == 2


def test_gateway_errors_on_both_addresses_raise_for_status(token_store):
    first = FakeResponse({}, status=502)
    second = FakeResponse({}, status=503)
    session = FakeSession([first, second])
    client = make_fallback_client(session, token_store)

    with pytest.raises(requests.HTTPError):
        client.get_albums()

    assert first.closed is True
    assert [call[1] for call in session.calls] == [
        f'{HOST}/Items', f'{FALLBACK}/Items']


def test_login_uses_the_fallback_and_binds_the_token_to_primary(tmp_path):
    store = JellyfinTokenStore(tmp_path / 'jellyfin_token.json')
    session = FakeSession([
        requests.ConnectionError('primary down'),
        FakeResponse({'AccessToken': USER_TOKEN, 'User': {'Id': USER_ID}}),
        FakeResponse({'Items': [{'Id': 'album-1'}]}),
    ])
    client = make_fallback_client(session, store)

    assert client.get_albums() == [{'Id': 'album-1'}]

    assert [call[1] for call in session.calls] == [
        f'{HOST}/Users/AuthenticateByName',
        f'{FALLBACK}/Users/AuthenticateByName',
        f'{FALLBACK}/Items',
    ]
    assert store.load(USERNAME, DEFAULT_DEVICE_ID, HOST) == (
        USER_TOKEN, USER_ID)
    payload = json.loads(store.path.read_text(encoding='utf-8'))
    assert payload['token_host'] == HOST


def test_fallback_log_masks_userinfo_and_credentials(
        token_store, caplog):
    fallback = 'http://user:secret@fallback.local:8096'
    session = FakeSession([
        requests.ConnectionError('primary down'),
        FakeResponse({'Items': []}),
    ])
    client = JellyfinApiClient(
        HOST, username=USERNAME, password=PASSWORD,
        fallback_host=fallback, session=session,
        token_store=token_store)

    with caplog.at_level(logging.INFO, logger='jb.player.jellyfin'):
        client.get_albums()

    assert 'http://fallback.local:8096' in caplog.text
    assert 'secret' not in caplog.text
    assert 'user:secret@' not in caplog.text
    assert USER_TOKEN not in caplog.text
    assert PASSWORD not in caplog.text


def test_open_stream_uses_the_fallback_before_the_headers(token_store):
    stream_session = FakeStreamSession([
        requests.ConnectionError('primary down'),
        FakeStreamResponse(
            headers={'Content-Type': 'audio/mpeg'}, chunks=[b'audio']),
        FakeStreamResponse(
            headers={'Content-Type': 'audio/mpeg'}, chunks=[b'audio']),
    ])
    client = JellyfinApiClient(
        HOST, username=USERNAME, password=PASSWORD,
        fallback_host=FALLBACK, session=FakeSession([]),
        token_store=token_store,
        stream_session_factory=lambda: stream_session,
    )

    response = client.open_stream('track-1', range_header='bytes=0-3')
    assert response.status_code == 200
    assert client.open_stream('track-1').status_code == 200

    assert [call['url'] for call in stream_session.calls] == [
        f'{HOST}/Audio/track-1/stream?static=true',
        f'{FALLBACK}/Audio/track-1/stream?static=true',
        f'{FALLBACK}/Audio/track-1/stream?static=true',
    ]
    assert stream_session.calls[0]['headers']['Range'] == 'bytes=0-3'
    assert stream_session.calls[1]['headers']['Range'] == 'bytes=0-3'
    assert all(call['stream'] is True for call in stream_session.calls)
    assert stream_session.calls[0]['timeout'] == (3.0, 30.0)


def test_started_stream_body_failure_does_not_retry(token_store):
    class BreakingStreamResponse(FakeStreamResponse):
        def iter_content(self, chunk_size=1):
            yield b'first'
            raise requests.ConnectionError('connection lost')

    stream_session = FakeStreamSession([BreakingStreamResponse()])
    client = JellyfinApiClient(
        HOST, username=USERNAME, password=PASSWORD,
        fallback_host=FALLBACK, session=FakeSession([]),
        token_store=token_store,
        stream_session_factory=lambda: stream_session,
    )

    response = client.open_stream('track-1')
    chunks = response.iter_content(chunk_size=1)
    assert next(chunks) == b'first'
    with pytest.raises(requests.ConnectionError):
        next(chunks)

    assert len(stream_session.calls) == 1
    assert stream_session.calls[0]['url'] == (
        f'{HOST}/Audio/track-1/stream?static=true')


def test_open_download_uses_the_fallback(token_store):
    stream_session = FakeStreamSession([
        requests.ConnectionError('primary down'),
        FakeStreamResponse(
            status=206,
            headers={'Content-Range': 'bytes 10-19/100'},
            chunks=[b'0123456789']),
    ])
    client = JellyfinApiClient(
        HOST, username=USERNAME, password=PASSWORD,
        fallback_host=FALLBACK, session=FakeSession([]),
        token_store=token_store,
        stream_session_factory=lambda: stream_session,
    )

    response = client.open_download(
        'track-1', range_start=10, etag='source-etag')

    assert response.status_code == 206
    assert [call['url'] for call in stream_session.calls] == [
        f'{HOST}/Items/track-1/Download',
        f'{FALLBACK}/Items/track-1/Download',
    ]
    assert stream_session.calls[1]['headers']['Range'] == 'bytes=10-'
    assert stream_session.calls[1]['headers']['If-Range'] == 'source-etag'


def test_short_connect_timeout_is_bounded_by_the_configured_timeout(token_store):
    session = FakeSession([FakeResponse({'Items': []})])
    client = make_fallback_client(session, token_store, timeout=2.0)

    client.get_albums()

    assert session.calls[0][3] == (2.0, 2.0)
