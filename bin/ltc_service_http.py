"""Identity-gated HTTP forwarding for Tailnet previews."""
from contextlib import closing, contextmanager, suppress
from http.client import HTTPConnection, HTTPException, HTTPSConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import secrets
import shutil
import socket
import subprocess
import threading
import time
from urllib.parse import urlsplit

from ltc_service_interactive import (CSRF_PATH, FORM_TYPE, MAX_FORM, accept_key, websocket)
from ltc_service_runtime import CHECK_TIMEOUT, HOST


GATE_HEADER = 'X-LTC-Preview-Gate'
PROBE_PATH = '/.well-known/ltc-preview-ready'
RESPONSE_HEADERS = {
    'content-type', 'content-length', 'content-encoding', 'content-range', 'accept-ranges', 'location',
}
REQUEST_HEADERS = ('Accept', 'Accept-Encoding', 'Range')


class PreviewGate(ThreadingHTTPServer):
    """Only the owned Serve route knows the upstream path prefix."""

    def __init__(self, origin, reviewers, preview_port, *, interactive=None, registry_backend=None):
        self.origin = origin
        self.authority = origin.split('://', 1)[1]
        self.reviewers = frozenset(reviewers)
        self.preview_port = preview_port
        self.registry_backend = registry_backend
        self.forms = frozenset((interactive or {}).get('form_paths', []))
        self.streams = (interactive or {}).get('websocket_paths', {})
        self.tokens = {login: secrets.token_urlsafe(24) for login in reviewers} if self.forms else {}
        self.clients = set()
        self.active_streams = set()
        self.stream_sockets = set()
        self.form_times = {}
        self.lock = threading.Lock()
        self.drained = threading.Condition(self.lock)
        self.closing = False
        self.interactive = bool(interactive)
        self.prefix = '/' + secrets.token_hex(24)
        super().__init__((HOST, 0), PreviewRequest)
        self.target = f'http://{HOST}:{self.server_port}{self.prefix}'
        self.thread = threading.Thread(target=self.serve_forever, args=(0.1,), daemon=True)
        self.thread.start()

    def process_request(self, request, client_address):
        with self.lock:
            if self.closing or ((self.interactive or self.registry_backend) and len(self.clients) >= 24):
                self.shutdown_request(request)
                return
            self.clients.add(request)
        try:
            super().process_request(request, client_address)
        except BaseException:
            with self.lock:
                self.clients.discard(request)
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            with self.lock:
                self.clients.discard(request)

    @contextmanager
    def track_stream(self, upstream):
        with self.lock:
            if self.closing:
                raise OSError('Preview withdrawal in progress')
            self.stream_sockets.add(upstream)
        try:
            yield
        finally:
            with self.lock:
                self.stream_sockets.discard(upstream)

    def close(self):
        with self.drained:
            self.closing = True
            for client in self.clients | self.stream_sockets:
                with suppress(OSError):
                    client.shutdown(socket.SHUT_RDWR)
            stopped = self.drained.wait_for(lambda: not self.active_streams, timeout=CHECK_TIMEOUT * 2 + 1)
        self.shutdown()
        self.server_close()
        self.thread.join()
        if not stopped:
            raise ValueError('Interactive preview streams are still closing')


class PreviewRequest(BaseHTTPRequestHandler):
    timeout = CHECK_TIMEOUT
    # An upgraded stream must continue at the first byte after the HTTP headers.
    rbufsize = 0

    def log_message(self, *args):
        # The upstream path contains a private routing token.
        pass

    def single(self, field):
        values = self.headers.get_all(field, [])
        return values[0] if len(values) == 1 else None

    def policy_headers(self):
        self.send_header(GATE_HEADER, '1')
        self.send_header('Cache-Control', 'private, no-store')
        self.send_header('Referrer-Policy', 'no-referrer')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Content-Security-Policy', "frame-ancestors 'none'")

    def reject(self, status, *, verified=False):
        self.send_response(status)
        if verified:
            self.policy_headers()
        self.send_header('Content-Length', '0')
        self.end_headers()

    def do_GET(self):
        server = self.server
        path = self.path
        if (self.single('Host') != server.authority
                or self.single('X-Forwarded-Host') != server.authority
                or 'Tailscale-Funnel-Request' in self.headers
                or not (path == server.prefix or path.startswith((server.prefix + '/', server.prefix + '?')))):
            self.reject(403)
            return
        reviewer = self.single('Tailscale-User-Login')
        if (reviewer not in server.reviewers
                or ('Origin' in self.headers and self.single('Origin') != server.origin)
                or ('Sec-Fetch-Site' in self.headers and self.single('Sec-Fetch-Site') not in ('same-origin', 'none'))):
            self.reject(403, verified=True)
            return
        if 'Transfer-Encoding' in self.headers:
            self.reject(405, verified=True)
            return
        path = path[len(server.prefix):]
        if not path.startswith('/'):
            path = '/' + path
        if self.command == 'HEAD' and path == PROBE_PATH:
            self.reject(204, verified=True)
            return
        if path.startswith('//') or '\\' in path or '#' in path:
            self.reject(400, verified=True)
            return
        if 'Upgrade' in self.headers:
            self.upgrade(path, reviewer)
        elif self.command == 'POST':
            self.submit(path, reviewer)
        elif self.command == 'GET' and path == CSRF_PATH and server.forms:
            self.csrf_token(reviewer)
        else:
            self.forward(path)

    def csrf_token(self, reviewer):
        payload = json.dumps({'token': self.server.tokens[reviewer]}).encode()
        self.send_response(200)
        self.policy_headers()
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def submit(self, path, reviewer):
        server = self.server
        if path not in server.forms:
            self.reject(405, verified=True)
            return
        token = self.single('X-LTC-Preview-CSRF')
        if (self.single('Origin') != server.origin or not token or not token.isascii()
                or not secrets.compare_digest(token, server.tokens[reviewer])):
            self.reject(403, verified=True)
            return
        content_type = self.single('Content-Type')
        length = self.single('Content-Length')
        allowed_types = (FORM_TYPE, FORM_TYPE + ';charset=utf-8', FORM_TYPE + '; charset=utf-8')
        if ((content_type or '').lower() not in allowed_types or not length
                or not length.isascii() or not length.isdecimal() or len(length) > 10):
            self.reject(400, verified=True)
            return
        if int(length) > MAX_FORM:
            self.reject(413, verified=True)
            return
        with server.lock:
            now = time.monotonic()
            recent = [when for when in server.form_times.get(reviewer, []) if now - when < 1]
            allowed = len(recent) < 4
            if allowed:
                server.form_times[reviewer] = [*recent, now]
        if not allowed:
            self.reject(429, verified=True)
            return
        body = bytearray()
        remaining = int(length)
        deadline = time.monotonic() + CHECK_TIMEOUT * 2
        while remaining and time.monotonic() < deadline:
            chunk = self.rfile.read(remaining)
            if not chunk:
                break
            body.extend(chunk)
            remaining -= len(chunk)
        if remaining:
            self.reject(400, verified=True)
            return
        self.forward(path, body=body)

    def upgrade(self, path, reviewer):
        server = self.server
        if self.command != 'GET' or path not in server.streams:
            self.reject(405, verified=True)
            return
        if self.single('Origin') != server.origin:
            self.reject(403, verified=True)
            return
        protocol = server.streams[path]
        key = self.single('Sec-WebSocket-Key')
        if (self.request_version != 'HTTP/1.1' or self.single('Upgrade') != 'websocket'
                or 'upgrade' not in [item.strip().lower() for item in (self.single('Connection') or '').split(',')]
                or self.single('Sec-WebSocket-Version') != '13' or not accept_key(key)
                or self.headers.get_all('Sec-WebSocket-Protocol', []) != ([protocol] if protocol else [])
                or ('Content-Length' in self.headers and self.single('Content-Length') != '0')):
            self.reject(400, verified=True)
            return
        with server.lock:
            allowed = not server.closing and reviewer not in server.active_streams and len(server.active_streams) < 8
            if allowed:
                server.active_streams.add(reviewer)
        if not allowed:
            self.reject(429, verified=True)
            return
        upgraded = False

        def accepted(accept, selected):
            nonlocal upgraded
            upgraded = True
            self.close_connection = True
            self.wfile.write(b'HTTP/1.1 101 Switching Protocols\r\n')
            self.send_header('Connection', 'Upgrade')
            self.send_header('Upgrade', 'websocket')
            self.send_header('Sec-WebSocket-Accept', accept)
            if selected:
                self.send_header('Sec-WebSocket-Protocol', selected)
            self.end_headers()

        try:
            websocket(self.request, server.preview_port, path, server.authority, server.origin,
                      key, protocol, accepted, server.track_stream)
        except (OSError, HTTPException, ValueError):
            if not upgraded:
                self.reject(502, verified=True)
        finally:
            with server.drained:
                server.active_streams.discard(reviewer)
                server.drained.notify_all()

    def forward(self, path, *, body=None):
        server = self.server
        headers = {field: self.single(field) for field in REQUEST_HEADERS if self.single(field) is not None}
        if body is not None:
            headers.update({'Content-Type': FORM_TYPE, 'Origin': server.origin})
        backend = server.registry_backend
        headers['Host'] = f'{HOST}:{backend.port}' if backend else server.authority
        if backend and path.partition('?')[0] in ('/health', PROBE_PATH):
            self.reject(404, verified=True)
            return
        timeout = backend.response_timeout(path) if backend else CHECK_TIMEOUT
        with closing(HTTPConnection(HOST, server.preview_port, timeout=timeout)) as upstream:
            try:
                if backend:
                    backend.verify_registry()
                    upstream.connect()
                    backend.verify_listener()
                upstream.request(self.command, path, body=body, headers=headers)
                response = upstream.getresponse()
            except (OSError, HTTPException, ValueError, subprocess.SubprocessError):
                self.reject(502, verified=True)
                return
            with response:
                if backend:
                    try:
                        backend.verify_registry()
                    except ValueError:
                        self.reject(502, verified=True)
                        return
                if server.interactive and 300 <= response.status < 400:
                    location = response.getheader('Location')
                    if location and not self.same_origin_redirect(location):
                        self.reject(502, verified=True)
                        return
                self.send_response(response.status)
                self.policy_headers()
                for key, value in response.getheaders():
                    if key.lower() in RESPONSE_HEADERS and not (key.lower() == 'content-length' and response.chunked):
                        self.send_header(key, value)
                    if key.lower() == 'content-security-policy':
                        self.send_header(key, value)
                self.end_headers()
                if self.command != 'HEAD':
                    try:
                        shutil.copyfileobj(response, self.wfile, 65536)
                    except (OSError, HTTPException):
                        pass

    def same_origin_redirect(self, location):
        if any(ord(char) < 33 or char == '\\' for char in location):
            return False
        if location.startswith('/') and not location.startswith('//'):
            return True
        try:
            target = urlsplit(location)
        except ValueError:
            return False
        return f'{target.scheme}://{target.netloc}' == self.server.origin

    do_HEAD = do_POST = do_GET


def gate_probe(name, address, port, *, tls):
    """Verify that the advertised route reaches the guard, even if this node is denied."""
    connection = HTTPSConnection(name, port, timeout=CHECK_TIMEOUT) if tls else HTTPConnection(address, port, timeout=CHECK_TIMEOUT)
    with closing(connection):
        connection.request('HEAD', PROBE_PATH, headers={'Host': f'{name}:{port}'})
        with connection.getresponse() as response:
            if response.status not in (204, 403) or response.getheader(GATE_HEADER) != '1':
                raise ValueError('Tailnet request did not reach the protected preview endpoint')
