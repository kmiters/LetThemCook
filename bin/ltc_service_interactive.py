"""Bounded form and WebSocket forwarding for explicitly opted-in previews."""
import base64
import binascii
from contextlib import closing
import hashlib
from http.client import HTTPResponse
import re
import selectors
import socket
import time

from ltc_service_runtime import CHECK_TIMEOUT, HOST


CSRF_PATH = '/.well-known/ltc-preview-csrf'
FORM_TYPE = 'application/x-www-form-urlencoded'
MAX_FORM = 64 * 1024
MAX_STREAM_BYTES = 8 * 1024 * 1024
STREAM_LIFETIME = 300
STREAM_IDLE = 30
SUBPROTOCOL = re.compile(r"[A-Za-z0-9!#$%&'*+.^_~-]{1,64}")
ROUTE = re.compile(r'/[A-Za-z0-9._/-]{0,199}')
GUID = '258EAFA5-E914-47DA-95CA-C5AB0DC85B11'


def validate_interactive(settings):
    """Require exact, canonical paths so the router and gate see the same policy."""
    if not isinstance(settings, dict) or not settings or set(settings) - {'form_paths', 'websocket_paths', 'allow_http'}:
        raise ValueError('interactive must specify form_paths or websocket_paths')
    if type(settings.get('allow_http', False)) is not bool:
        raise ValueError('interactive.allow_http must be true or false')
    forms = settings.get('form_paths', [])
    streams = settings.get('websocket_paths', {})
    if (not isinstance(forms, list) or not isinstance(streams, dict) or not (forms or streams)
            or len(forms) + len(streams) > 32):
        raise ValueError('Provide up to 32 explicit interactive preview paths')
    for path in [*forms, *streams]:
        if (not isinstance(path, str) or not ROUTE.fullmatch(path) or '//' in path
                or any(part in ('.', '..') for part in path.split('/'))
                or path.startswith('/.well-known/ltc-preview-')):
            raise ValueError('Interactive paths must be canonical literal paths outside gateway endpoints')
    for protocol in streams.values():
        if protocol is not None and (not isinstance(protocol, str) or not SUBPROTOCOL.fullmatch(protocol)):
            raise ValueError('Each WebSocket path must select one exact subprotocol or null')


def accept_key(key):
    try:
        if len(base64.b64decode(key, validate=True)) != 16:
            return None
    except (binascii.Error, ValueError, TypeError):
        return None
    return base64.b64encode(hashlib.sha1((key + GUID).encode('ascii')).digest()).decode('ascii')


class UnbufferedSocket:
    def __init__(self, sock):
        self.socket = sock

    def makefile(self, mode):
        return self.socket.makefile(mode, buffering=0)


def websocket(client, port, path, authority, origin, key, protocol, accepted, track):
    """Relay only a verified handshake and bounded bytes. The app owns WebSocket frames."""
    expected = accept_key(key)
    if not expected:
        raise ValueError('Malformed WebSocket key')
    headers = [
        f'GET {path} HTTP/1.1', f'Host: {authority}', f'Origin: {origin}',
        'Connection: Upgrade', 'Upgrade: websocket', 'Sec-WebSocket-Version: 13',
        f'Sec-WebSocket-Key: {key}',
    ]
    if protocol:
        headers.append(f'Sec-WebSocket-Protocol: {protocol}')
    with closing(socket.create_connection((HOST, port), CHECK_TIMEOUT)) as upstream, track(upstream):
        upstream.sendall(('\r\n'.join(headers) + '\r\n\r\n').encode('ascii'))
        with closing(HTTPResponse(UnbufferedSocket(upstream))) as response:
            response.begin()
            selected = response.headers.get_all('Sec-WebSocket-Protocol', [])
            if (response.status != 101 or response.headers.get_all('Sec-WebSocket-Accept', []) != [expected]
                    or response.headers.get_all('Upgrade', []) != ['websocket']
                    or 'upgrade' not in [item.strip().lower() for item in response.headers.get('Connection', '').split(',')]
                    or selected != ([protocol] if protocol else [])
                    or 'Sec-WebSocket-Extensions' in response.headers
                    or 'Transfer-Encoding' in response.headers or 'Content-Length' in response.headers):
                raise ValueError('Preview backend did not accept the WebSocket handshake')
            accepted(expected, protocol)
            bridge(client, upstream)


def bridge(client, upstream):
    limit = time.monotonic() + STREAM_LIFETIME
    remaining = MAX_STREAM_BYTES
    with selectors.DefaultSelector() as poll:
        poll.register(client, selectors.EVENT_READ, upstream)
        poll.register(upstream, selectors.EVENT_READ, client)
        while remaining and (time_left := limit - time.monotonic()) > 0:
            events = poll.select(min(time_left, STREAM_IDLE))
            if not events:
                return
            for event, _ in events:
                if not remaining:
                    return
                data = event.fileobj.recv(min(65536, remaining))
                if not data:
                    return
                event.data.sendall(data)
                remaining -= len(data)
