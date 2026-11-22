"""Read-only, identity-gated HTTP forwarding for Tailnet previews."""
from contextlib import closing
from http.client import HTTPConnection, HTTPException, HTTPSConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import secrets
import shutil
import threading

from ltc_service_runtime import CHECK_TIMEOUT, HOST


GATE_HEADER = 'X-LTC-Preview-Gate'
PROBE_PATH = '/.well-known/ltc-preview-ready'
RESPONSE_HEADERS = {
    'content-type', 'content-length', 'content-encoding', 'content-range', 'accept-ranges', 'location',
}
REQUEST_HEADERS = ('Accept', 'Accept-Encoding', 'Range')


class PreviewGate(ThreadingHTTPServer):
    """Only the owned Serve route knows the upstream path prefix."""

    def __init__(self, origin, reviewers, preview_port):
        self.origin = origin
        self.authority = origin.split('://', 1)[1]
        self.reviewers = frozenset(reviewers)
        self.preview_port = preview_port
        self.prefix = '/' + secrets.token_hex(24)
        super().__init__((HOST, 0), PreviewRequest)
        self.target = f'http://{HOST}:{self.server_port}{self.prefix}'
        self.thread = threading.Thread(target=self.serve_forever, args=(0.1,), daemon=True)
        self.thread.start()

    def close(self):
        self.shutdown()
        self.server_close()
        self.thread.join()


class PreviewRequest(BaseHTTPRequestHandler):
    timeout = CHECK_TIMEOUT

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
        if (self.single('Tailscale-User-Login') not in server.reviewers
                or ('Origin' in self.headers and self.single('Origin') != server.origin)
                or ('Sec-Fetch-Site' in self.headers and self.single('Sec-Fetch-Site') not in ('same-origin', 'none'))):
            self.reject(403, verified=True)
            return
        if 'Upgrade' in self.headers or 'Transfer-Encoding' in self.headers:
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
        headers = {field: self.single(field) for field in REQUEST_HEADERS if self.single(field) is not None}
        # Preserve the reviewed authority for local frameworks with Host validation.
        headers['Host'] = server.authority
        with closing(HTTPConnection(HOST, server.preview_port, timeout=CHECK_TIMEOUT)) as upstream:
            try:
                upstream.request(self.command, path, headers=headers)
                response = upstream.getresponse()
            except (OSError, HTTPException, ValueError):
                self.reject(502, verified=True)
                return
            with response:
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

    do_HEAD = do_GET


def gate_probe(name, address, port, *, tls):
    """Verify that the advertised route reaches the guard, even if this node is denied."""
    connection = HTTPSConnection(name, port, timeout=CHECK_TIMEOUT) if tls else HTTPConnection(address, port, timeout=CHECK_TIMEOUT)
    with closing(connection):
        connection.request('HEAD', PROBE_PATH, headers={'Host': f'{name}:{port}'})
        with connection.getresponse() as response:
            if response.status not in (204, 403) or response.getheader(GATE_HEADER) != '1':
                raise ValueError('Tailnet request did not reach the protected preview endpoint')
