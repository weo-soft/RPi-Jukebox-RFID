import base64
import http.client
import logging
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlsplit

import pytest
import requests

from components.jellyfin.jellyfin_api_client import JellyfinApiClient
from components.jellyfin.jellyfin_token_store import JellyfinTokenStore
from components.jellyfin.stream_proxy import (
    JellyfinStreamProxy,
    LegacyQueueCleanup,
    legacy_stream_item_id,
)
from jukebox.secretstore import SecretStore


LEGACY_URL = (
    'http://jellyfin.local:8096/Audio/{item_id}/stream'
    '?static=true&ApiKey=secret-token'
)


class FakeUpstreamResponse:
    def __init__(self, status=200, headers=None, body=b'', chunks=None):
        self.status_code = status
        self.headers = headers or {}
        self._chunks = list(chunks) if chunks is not None else [body]
        self.closed = False
        self._closed_event = threading.Event()

    def iter_content(self, chunk_size=1):
        for chunk in self._chunks:
            yield chunk

    def close(self):
        self.closed = True
        self._closed_event.set()

    def wait_closed(self, timeout=2.0):
        return self._closed_event.wait(timeout)


class FakeApi:
    def __init__(self):
        self.calls = []
        self.responses = []
        self.response_factory = None
        self.closed_sessions = 0

    def open_stream(self, item_id, *, range_header=None):
        self.calls.append((item_id, range_header))
        if self.response_factory is not None:
            return self.response_factory(item_id, range_header)
        return self.responses.pop(0)

    def close_stream_session(self):
        self.closed_sessions += 1


def free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


@pytest.fixture
def running_proxy(tmp_path):
    port = free_port()
    api = FakeApi()
    proxy = JellyfinStreamProxy(
        api,
        bind_address='127.0.0.1',
        port=port,
        public_url=f'http://127.0.0.1:{port}',
        secret_store=SecretStore('jellyfin', tmp_path / 'secrets'),
        upstream_retry_window=0.05,
        upstream_retry_delay=0.01,
    )
    proxy.start()
    yield proxy, api
    proxy.stop()


def http_request(proxy, method, url, headers=None):
    parsed = urlsplit(url)
    connection = http.client.HTTPConnection(
        parsed.hostname, parsed.port, timeout=5)
    try:
        connection.request(method, parsed.path, headers=headers or {})
        response = connection.getresponse()
        body = response.read()
        response_headers = {
            name.lower(): value for name, value in response.getheaders()}
        return response.status, response_headers, body
    finally:
        connection.close()


def wait_for_closed_sessions(api, count, timeout=2.0):
    deadline = time.monotonic() + timeout
    while api.closed_sessions < count and time.monotonic() < deadline:
        time.sleep(0.01)
    assert api.closed_sessions == count


def test_signed_url_round_trip_and_stable_key(tmp_path):
    store = SecretStore('jellyfin', tmp_path / 'secrets')
    proxy = JellyfinStreamProxy(
        object(), public_url='http://127.0.0.1:5557',
        secret_store=store)

    url = proxy.url_for_item('track-1')

    assert url.startswith('http://127.0.0.1:5557/stream/')
    assert 'ApiKey' not in url
    assert 'secret-token' not in url
    assert proxy.item_id_from_url(url) == 'track-1'
    assert store.get('stream_key')
    restarted = JellyfinStreamProxy(
        object(), public_url='http://127.0.0.1:5557',
        secret_store=store)
    assert restarted.url_for_item('track-1') == url
    assert restarted.item_id_from_url(url) == 'track-1'

    with pytest.raises(ValueError):
        proxy.url_for_item('bad/id')
    assert proxy.item_id_from_url(url + 'x') is None
    assert proxy.item_id_from_url('http://127.0.0.1:5557/stream/bad') is None
    assert proxy.item_id_from_url('http://127.0.0.1:5557/other') is None


def test_signed_invalid_item_id_is_rejected(tmp_path):
    store = SecretStore('jellyfin', tmp_path / 'secrets')
    proxy = JellyfinStreamProxy(
        object(), public_url='http://127.0.0.1:5557',
        secret_store=store)
    encoded = base64.urlsafe_b64encode(
        b'track/1').decode('ascii').rstrip('=')
    token = f'{encoded}.{proxy._sign(encoded)}'

    assert proxy.item_id_from_url(
        f'http://127.0.0.1:5557/stream/{token}') is None


def test_get_and_head_forward_status_and_headers(running_proxy):
    proxy, api = running_proxy
    api.responses = [
        FakeUpstreamResponse(
            headers={'Content-Type': 'audio/mpeg', 'Content-Length': '10'},
            body=b'audio-data'),
        FakeUpstreamResponse(
            headers={'Content-Type': 'audio/mpeg', 'Content-Length': '10'}),
    ]
    url = proxy.url_for_item('track-1')

    status, headers, body = http_request(proxy, 'GET', url)

    assert status == 200
    assert body == b'audio-data'
    assert headers['content-type'] == 'audio/mpeg'
    assert headers['content-length'] == '10'

    status, headers, body = http_request(proxy, 'HEAD', url)

    assert status == 200
    assert body == b''
    assert headers['content-length'] == '10'
    assert api.calls == [('track-1', None), ('track-1', None)]
    wait_for_closed_sessions(api, 2)


def test_range_request_passes_through(running_proxy):
    proxy, api = running_proxy
    api.response_factory = lambda item_id, range_header: FakeUpstreamResponse(
        status=206,
        headers={
            'Content-Type': 'audio/mpeg',
            'Content-Length': '2',
            'Content-Range': 'bytes 2-3/10',
        },
        body=b'23',
    )
    url = proxy.url_for_item('track-1')

    status, headers, body = http_request(
        proxy, 'GET', url, headers={'Range': 'bytes=2-3'})

    assert status == 206
    assert body == b'23'
    assert headers['content-range'] == 'bytes 2-3/10'
    assert api.calls == [('track-1', 'bytes=2-3')]


def test_unsatisfiable_range_passes_through(running_proxy):
    proxy, api = running_proxy
    api.responses = [FakeUpstreamResponse(
        status=416,
        headers={'Content-Range': 'bytes */10', 'Content-Length': '0'},
    )]
    url = proxy.url_for_item('track-1')

    status, headers, body = http_request(
        proxy, 'GET', url, headers={'Range': 'bytes=99-'})

    assert status == 416
    assert body == b''
    assert headers['content-range'] == 'bytes */10'


def test_invalid_signature_and_item_id_return_404(running_proxy):
    proxy, api = running_proxy
    encoded = base64.urlsafe_b64encode(
        b'track/1').decode('ascii').rstrip('=')
    invalid_id_token = f'{encoded}.{proxy._sign(encoded)}'

    for bad_url in (
        f'{proxy.public_url}/stream/not-a-token',
        f'{proxy.public_url}/stream/abc.0000',
        f'{proxy.public_url}/stream/{invalid_id_token}',
    ):
        status, _, _ = http_request(proxy, 'GET', bad_url)
        assert status == 404
    assert api.calls == []


def test_parallel_range_requests_are_served_concurrently(running_proxy):
    proxy, api = running_proxy
    barrier = threading.Barrier(2)

    def response_for_range(item_id, range_header):
        barrier.wait(timeout=2)
        body = b'ab' if range_header == 'bytes=0-1' else b'cd'
        return FakeUpstreamResponse(
            status=206,
            headers={
                'Content-Type': 'audio/mpeg',
                'Content-Length': str(len(body)),
                'Content-Range': (
                    f'bytes {0 if body == b"ab" else 2}-'
                    f'{1 if body == b"ab" else 3}/4'),
            },
            body=body,
        )

    api.response_factory = response_for_range
    url = proxy.url_for_item('track-1')

    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(
            http_request, proxy, 'GET', url, {'Range': 'bytes=0-1'})
        second = executor.submit(
            http_request, proxy, 'GET', url, {'Range': 'bytes=2-3'})
        responses = [first.result(timeout=5), second.result(timeout=5)]

    assert sorted(body for _, _, body in responses) == [b'ab', b'cd']
    assert all(status == 206 for status, _, _ in responses)


def test_client_abort_closes_the_upstream_response(running_proxy):
    proxy, api = running_proxy
    upstream = FakeUpstreamResponse(
        headers={'Content-Type': 'audio/mpeg'},
        chunks=[b'x' * 4096] * 1024,
    )
    api.responses = [upstream]
    parsed = urlsplit(proxy.url_for_item('track-1'))
    sock = socket.create_connection(('127.0.0.1', parsed.port), timeout=5)
    try:
        sock.sendall(
            f'GET {parsed.path} HTTP/1.0\r\nHost: localhost\r\n\r\n'.encode())
        sock.recv(16)
    finally:
        sock.close()

    assert upstream.wait_closed(timeout=5)


def test_upstream_failure_returns_bad_gateway(running_proxy, caplog):
    proxy, api = running_proxy

    def fail(item_id, range_header):
        raise RuntimeError('upstream unavailable')

    api.response_factory = fail

    with caplog.at_level(logging.WARNING):
        status, _, body = http_request(
            proxy, 'GET', proxy.url_for_item('track-1'))

    assert status == 502
    assert body == b''
    assert len(api.calls) > 1
    assert 'upstream unavailable' in caplog.text
    assert 'secret-token' not in caplog.text


def test_upstream_failure_is_retried_until_it_recovers(running_proxy):
    proxy, api = running_proxy
    attempts = []

    def flaky(item_id, range_header):
        attempts.append(item_id)
        if len(attempts) == 1:
            raise RuntimeError('temporary upstream failure')
        return FakeUpstreamResponse(
            headers={'Content-Type': 'audio/mpeg', 'Content-Length': '5'},
            body=b'audio')

    api.response_factory = flaky

    status, headers, body = http_request(
        proxy, 'GET', proxy.url_for_item('track-1'))

    assert status == 200
    assert headers['content-type'] == 'audio/mpeg'
    assert body == b'audio'
    assert len(attempts) == 2


def test_upstream_server_error_is_retried(running_proxy):
    proxy, api = running_proxy
    first = FakeUpstreamResponse(status=502)
    second = FakeUpstreamResponse(
        headers={'Content-Type': 'audio/mpeg', 'Content-Length': '5'},
        body=b'audio')
    api.responses = [first, second]

    status, headers, body = http_request(
        proxy, 'GET', proxy.url_for_item('track-1'))

    assert status == 200
    assert body == b'audio'
    assert first.closed is True
    assert len(api.calls) == 2


def test_upstream_body_failure_does_not_retry(running_proxy):
    proxy, api = running_proxy

    class BreakingResponse(FakeUpstreamResponse):
        def iter_content(self, chunk_size=1):
            yield b'audio'
            raise ConnectionError('connection lost')

    api.responses = [BreakingResponse(
        headers={'Content-Type': 'audio/mpeg', 'Content-Length': '5'})]

    status, headers, body = http_request(
        proxy, 'GET', proxy.url_for_item('track-1'))

    assert status == 200
    assert headers['content-type'] == 'audio/mpeg'
    assert body == b'audio'
    assert len(api.calls) == 1


def test_proxy_opens_a_stream_through_the_fallback_address(
        tmp_path, caplog):
    host = 'http://jellyfin.local:8096'
    fallback = 'https://jellyfin.example.org'
    token_store = JellyfinTokenStore(tmp_path / 'jellyfin_token.json')
    token_store.save('user-token', 'user-id', 'user', 'device', host)

    class StreamSession:
        def __init__(self):
            self.calls = []

        def get(self, url, headers=None, stream=False, timeout=None):
            self.calls.append({
                'url': url,
                'headers': headers or {},
                'stream': stream,
                'timeout': timeout,
            })
            if len(self.calls) == 1:
                raise requests.ConnectionError('primary down')
            return FakeUpstreamResponse(
                headers={'Content-Type': 'audio/mpeg', 'Content-Length': '5'},
                body=b'audio')

        def close(self):
            pass

    class BufferedSession:
        def __init__(self):
            self.headers = {}

        def close(self):
            pass

    stream_session = StreamSession()
    api = JellyfinApiClient(
        host, username='user', password='pw',
        fallback_host=fallback,
        session=BufferedSession(),
        token_store=token_store,
        device_id='device',
        stream_session_factory=lambda: stream_session,
    )
    port = free_port()
    proxy = JellyfinStreamProxy(
        api,
        bind_address='127.0.0.1',
        port=port,
        public_url=f'http://127.0.0.1:{port}',
        secret_store=SecretStore('jellyfin', tmp_path / 'secrets'),
    )
    proxy.start()
    try:
        with caplog.at_level(logging.INFO, logger='jb.player.jellyfin'):
            status, headers, body = http_request(
                proxy, 'GET', proxy.url_for_item('track-1'),
                headers={'Range': 'bytes=0-3'})
    finally:
        proxy.stop()
        api.close()

    assert status == 200
    assert headers['content-type'] == 'audio/mpeg'
    assert body == b'audio'
    assert [call['url'] for call in stream_session.calls] == [
        f'{host}/Audio/track-1/stream?static=true',
        f'{fallback}/Audio/track-1/stream?static=true',
    ]
    assert stream_session.calls[0]['headers']['Range'] == 'bytes=0-3'
    assert 'user-token' not in caplog.text
    assert 'user-token' not in proxy.url_for_item('track-1')


def test_not_found_response_is_forwarded_without_retry(running_proxy):
    proxy, api = running_proxy
    api.responses = [FakeUpstreamResponse(status=404)]

    status, headers, body = http_request(
        proxy, 'GET', proxy.url_for_item('track-1'))

    assert status == 404
    assert len(api.calls) == 1


def test_upstream_retry_window_exceeds_the_watchdog_start_timeout():
    from components.jellyfin.jellyfin_backend import STREAM_START_TIMEOUT
    from components.jellyfin.stream_proxy import STREAM_UPSTREAM_RETRY_WINDOW

    assert STREAM_UPSTREAM_RETRY_WINDOW > STREAM_START_TIMEOUT


@pytest.mark.parametrize(
    ('url', 'expected'),
    [
        (LEGACY_URL.format(item_id='track-1'), 'track-1'),
        ('http://proxy:5557/stream/token', None),
        ('/music/Audio/not-a-url.mp3', None),
    ],
)
def test_legacy_stream_url_detection(url, expected):
    assert legacy_stream_item_id(url) == expected


class FakeMPDClient:
    def __init__(self, playlist=None, status=None, connect_error=None):
        self.playlist = list(playlist or [])
        self.mpd_status = dict(status or {})
        self.connect_error = connect_error
        self.calls = []
        self.cleared = False

    def connect(self, host, port):
        self.calls.append(('connect', host, port))
        if self.connect_error is not None:
            raise self.connect_error

    def disconnect(self):
        self.calls.append(('disconnect',))

    def playlistinfo(self):
        self.calls.append(('playlistinfo',))
        return list(self.playlist)

    def status(self):
        self.calls.append(('status',))
        return dict(self.mpd_status)

    def clear(self):
        self.calls.append(('clear',))
        self.cleared = True

    def add(self, file_url):
        self.calls.append(('add', file_url))

    def play(self, position):
        self.calls.append(('play', position))

    def seek(self, position, elapsed):
        self.calls.append(('seek', position, elapsed))

    def pause(self, state):
        self.calls.append(('pause', state))


class FakeProxy:
    def __init__(self):
        self.fail = False

    def url_for_item(self, item_id):
        if self.fail:
            raise RuntimeError('key unavailable')
        return f'http://proxy:5557/stream/{item_id}'


def legacy_queue():
    return [
        {'file': LEGACY_URL.format(item_id='track-1'), 'pos': '0'},
        {'file': 'music/local.mp3', 'pos': '1'},
        {'file': LEGACY_URL.format(item_id='track-2'), 'pos': '2'},
    ]


def test_legacy_queue_is_rebuilt_with_signed_urls_and_position():
    client = FakeMPDClient(
        playlist=legacy_queue(),
        status={'state': 'play', 'song': '2', 'elapsed': '12.5'},
    )
    cleanup = LegacyQueueCleanup(
        FakeProxy(), client_factory=lambda: client)

    assert cleanup.run_once() is True

    adds = [call[1] for call in client.calls if call[0] == 'add']
    assert adds == [
        'http://proxy:5557/stream/track-1',
        'music/local.mp3',
        'http://proxy:5557/stream/track-2',
    ]
    assert ('play', 2) in client.calls
    assert ('seek', 2, 12.5) in client.calls
    assert all('ApiKey' not in file_url for file_url in adds)
    assert ('disconnect',) in client.calls


def test_legacy_queue_restores_pause_state():
    client = FakeMPDClient(
        playlist=legacy_queue(),
        status={'state': 'pause', 'song': '0', 'elapsed': '3'},
    )
    cleanup = LegacyQueueCleanup(
        FakeProxy(), client_factory=lambda: client)

    cleanup.run_once()

    assert ('play', 0) in client.calls
    assert ('seek', 0, 3.0) in client.calls
    assert ('pause', 1) in client.calls


def test_legacy_queue_is_cleared_without_a_proxy(caplog):
    client = FakeMPDClient(playlist=legacy_queue())
    cleanup = LegacyQueueCleanup(None, client_factory=lambda: client)

    with caplog.at_level(logging.WARNING):
        assert cleanup.run_once() is True

    assert client.cleared
    assert not any(call[0] == 'add' for call in client.calls)
    assert 'stream proxy is unavailable' in caplog.text


def test_legacy_queue_is_cleared_when_no_proxy_url_can_be_created(caplog):
    proxy = FakeProxy()
    proxy.fail = True
    client = FakeMPDClient(playlist=legacy_queue())
    cleanup = LegacyQueueCleanup(proxy, client_factory=lambda: client)

    with caplog.at_level(logging.WARNING):
        assert cleanup.run_once() is True

    assert client.cleared
    assert not any(call[0] == 'add' for call in client.calls)
    assert 'no local stream URL could be created' in caplog.text


def test_queue_without_legacy_urls_is_left_untouched():
    playlist = [{'file': 'music/local.mp3'}]
    client = FakeMPDClient(playlist=playlist)
    cleanup = LegacyQueueCleanup(
        FakeProxy(), client_factory=lambda: client)

    assert cleanup.run_once() is True

    assert not client.cleared
    assert not any(call[0] == 'add' for call in client.calls)


def test_unreachable_mpd_is_retried_in_the_background():
    failing = FakeMPDClient(connect_error=ConnectionError('mpd offline'))
    client = FakeMPDClient(
        playlist=legacy_queue(), status={'state': 'stop'})
    clients = [failing, client]
    cleanup = LegacyQueueCleanup(
        FakeProxy(),
        retry_interval=0.01,
        client_factory=lambda: clients.pop(0),
    )

    cleanup.start()
    deadline = time.monotonic() + 3.0
    while not client.cleared and time.monotonic() < deadline:
        time.sleep(0.01)

    assert client.cleared
    assert len([call for call in client.calls if call[0] == 'add']) == 3
    cleanup.stop()


class FakeOffline:
    def __init__(self, files=None):
        self.files = files or {}
        self.errors = []

    def local_file(self, item_id):
        return self.files.get(item_id)

    def mark_local_error(self, item_id):
        self.errors.append(item_id)


@pytest.fixture
def local_proxy(tmp_path):
    port = free_port()
    api = FakeApi()
    offline = FakeOffline()
    proxy = JellyfinStreamProxy(
        api,
        bind_address='127.0.0.1',
        port=port,
        public_url=f'http://127.0.0.1:{port}',
        offline=offline,
        secret_store=SecretStore('jellyfin', tmp_path / 'secrets'),
        upstream_retry_window=0.05,
        upstream_retry_delay=0.01,
    )
    proxy.start()
    yield proxy, api, offline, tmp_path
    proxy.stop()


def test_local_file_is_served_without_contacting_the_server(local_proxy):
    proxy, api, offline, tmp_path = local_proxy
    path = tmp_path / 'offline.mp3'
    path.write_bytes(b'0123456789')
    offline.files['track-1'] = (path, 'audio/mpeg')

    status, headers, body = http_request(proxy, 'GET', proxy.url_for_item('track-1'))

    assert status == 200
    assert body == b'0123456789'
    assert headers['content-type'] == 'audio/mpeg'
    assert headers['accept-ranges'] == 'bytes'
    assert api.calls == []
    assert offline.errors == []


def test_local_file_serves_byte_ranges_and_head(local_proxy):
    proxy, api, offline, tmp_path = local_proxy
    path = tmp_path / 'offline.mp3'
    path.write_bytes(b'0123456789')
    offline.files['track-1'] = (path, 'audio/mpeg')
    url = proxy.url_for_item('track-1')

    status, headers, body = http_request(
        proxy, 'GET', url, headers={'Range': 'bytes=2-5'})
    assert status == 206
    assert body == b'2345'
    assert headers['content-range'] == 'bytes 2-5/10'
    assert headers['content-length'] == '4'

    status, headers, body = http_request(proxy, 'HEAD', url)
    assert status == 200
    assert body == b''
    assert headers['content-length'] == '10'
    assert api.calls == []

    status, headers, body = http_request(
        proxy, 'GET', url, headers={'Range': 'bytes=20-'})
    assert status == 416
    assert headers['content-range'] == 'bytes */10'
    assert body == b''
    assert api.calls == []


def test_missing_local_file_falls_back_to_the_server(local_proxy):
    proxy, api, _offline, _tmp_path = local_proxy
    api.responses.append(FakeUpstreamResponse(
        headers={'Content-Type': 'audio/mpeg'}, body=b'remote'))

    status, _headers, body = http_request(
        proxy, 'GET', proxy.url_for_item('track-1'))

    assert status == 200
    assert body == b'remote'
    assert api.calls == [('track-1', None)]


def test_unreadable_local_file_is_marked_and_falls_back(local_proxy):
    proxy, api, offline, tmp_path = local_proxy
    offline.files['track-1'] = (tmp_path, 'audio/mpeg')
    api.responses.append(FakeUpstreamResponse(
        headers={'Content-Type': 'audio/mpeg'}, body=b'remote'))

    status, _headers, body = http_request(
        proxy, 'GET', proxy.url_for_item('track-1'))

    assert status == 200
    assert body == b'remote'
    assert offline.errors == ['track-1']
    assert api.calls == [('track-1', None)]
