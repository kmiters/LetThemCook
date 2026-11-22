"""Isolated tests of the guarded Tailnet HTTP route and reviewer policy."""
from contextlib import closing
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import socket
from pathlib import Path
import sys
import threading
import unittest
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'bin'))
from ltc_service_http import GATE_HEADER, PROBE_PATH, PreviewGate, gate_probe
from ltc_service_interactive import CSRF_PATH, FORM_TYPE, MAX_FORM, accept_key
from ltc_service_runtime import TailnetNode, verified_route
from ltc_services import Manager, Service, profile


NAME = 'fixture.test.ts.net'
REVIEWER = 'approved@example.test'
KEY = 'dGhlIHNhbXBsZSBub25jZQ=='


class Asset(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.headers.get('Upgrade') == 'websocket':
            self.wfile.write(
                ('HTTP/1.1 101 Switching Protocols\r\nConnection: Upgrade\r\nUpgrade: websocket\r\n'
                 f'Sec-WebSocket-Accept: {accept_key(self.headers["Sec-WebSocket-Key"])}\r\n'
                 'Sec-WebSocket-Protocol: preview-v1\r\n\r\n').encode() + b'\x81\x02ok'
            )
            self.connection.settimeout(3)
            try:
                if not self.connection.recv(64):
                    self.server.websocket_closed.set()
            except OSError:
                pass
            return
        self.server.requests.append((self.path, dict(self.headers)))
        payload = b'wOF2fixture'
        self.send_response(200)
        self.send_header('Content-Type', 'font/woff2')
        self.send_header('Content-Length', str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_POST(self):
        body = self.rfile.read(int(self.headers['Content-Length']))
        self.server.requests.append((self.path, dict(self.headers), body))
        if body == b'redirect=external':
            self.send_response(307)
            self.send_header('Location', 'http://other.example.test/')
        else:
            self.send_response(200)
            self.send_header('Set-Cookie', 'sensitive=fixture')
        self.send_header('Content-Length', '0')
        self.end_headers()

    def log_message(self, *_):
        pass


class GateFixture(unittest.TestCase):
    def setUp(self):
        try:
            backend = ThreadingHTTPServer(('127.0.0.1', 0), Asset)
        except PermissionError as error:
            raise unittest.SkipTest('Tests require loopback socket permission') from error
        backend.requests = []
        backend.websocket_closed = threading.Event()
        self.backend = backend
        thread = threading.Thread(target=backend.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(backend.server_close)
        self.addCleanup(backend.shutdown)
        self.authority = NAME + ':40080'
        self.gate = PreviewGate('http://' + self.authority, [REVIEWER], backend.server_port)
        self.addCleanup(self.gate.close)

    def request(self, *, method='GET', path='/font.woff2', proxy_path=True, headers=(), login=REVIEWER,
                host=None, body=None):
        with closing(HTTPConnection('127.0.0.1', self.gate.server_port, timeout=3)) as conn:
            conn.putrequest(method, (self.gate.prefix if proxy_path else '') + path, skip_host=True)
            conn.putheader('Host', host or self.authority)
            conn.putheader('X-Forwarded-Host', self.authority)
            if login:
                conn.putheader('Tailscale-User-Login', login)
            for key, val in headers:
                conn.putheader(key, val)
            if body is not None and not any(key == 'Content-Length' for key, _ in headers):
                conn.putheader('Content-Length', str(len(body)))
            conn.endheaders(body)
            with conn.getresponse() as result:
                return result.status, result.getheader(GATE_HEADER), result.read()

class PreviewGateTest(GateFixture):
    def test_authorized_user_receives_asset_without_forwarded_identity_or_credentials(self):
        status, _, body = self.request(path='/font.woff2?v=1', headers=(('Cookie', 'id=fixture'),))
        self.assertEqual((status, body), (200, b'wOF2fixture'))
        (path, headers), = self.backend.requests
        self.assertEqual(path, '/font.woff2?v=1')
        self.assertEqual(headers['Host'], self.authority)
        self.assertNotIn('Cookie', headers)
        self.assertNotIn('Tailscale-User-Login', headers)

    def test_route_probe_requires_response_from_the_gate(self):
        # Serve adds the private upstream path and the exact forwarded authority.
        gate = self.gate
        class StandInServe(BaseHTTPRequestHandler):
            def do_HEAD(self):
                with closing(HTTPConnection('127.0.0.1', gate.server_port, timeout=3)) as target:
                    headers = {'Host': gate.authority, 'X-Forwarded-Host': gate.authority}
                    target.request('HEAD', gate.prefix + self.path, headers=headers)
                    with target.getresponse() as response:
                        self.send_response(response.status)
                        self.send_header(GATE_HEADER, response.getheader(GATE_HEADER))
                        self.end_headers()

            def log_message(self, *_):
                pass

        proxy = ThreadingHTTPServer(('127.0.0.1', 0), StandInServe)
        thread = threading.Thread(target=proxy.serve_forever, daemon=True)
        thread.start()
        try:
            gate_probe(NAME, '127.0.0.1', proxy.server_port, tls=False)
            with self.assertRaisesRegex(ValueError, 'protected preview endpoint'):
                gate_probe(NAME, '127.0.0.1', gate.server_port, tls=False)
        finally:
            proxy.shutdown()
            proxy.server_close()
            thread.join()

    def test_funnel_direct_unauthenticated_cross_origin_and_rebinding_are_denied(self):
        for options in (
            {'login': 'other@example.test'}, {'login': None},
            {'proxy_path': False}, {'host': 'other.example.test:40080'},
            {'headers': [('Tailscale-Funnel-Request', '?1')]},
            {'headers': [('Tailscale-User-Login', REVIEWER)]},
            {'headers': [('X-Forwarded-Host', self.authority)]},
            {'headers': [('Origin', 'http://evil.test')]},
            {'headers': [('Sec-Fetch-Site', 'cross-site')]},
        ):
            with self.subTest(options=options):
                self.assertEqual(self.request(**options)[0], 403)
        self.assertEqual(self.request(method='HEAD', path=PROBE_PATH, login=None)[:2], (403, '1'))
        self.assertEqual(self.request(method='HEAD', path=PROBE_PATH)[:2], (204, '1'))
        self.assertNotEqual(self.request(method='POST')[0], 200)
        self.assertEqual(self.request(headers=[('Upgrade', 'websocket')])[0], 405)
        self.assertEqual(self.backend.requests, [])

class InteractiveGateTest(GateFixture):
    def setUp(self):
        super().setUp()
        self.gate = PreviewGate('http://' + self.authority, [REVIEWER, 'second@example.test'],
                                self.backend.server_port,
                                interactive={'allow_http': True, 'form_paths': ['/form'],
                                             'websocket_paths': {'/stream': 'preview-v1'}})
        self.addCleanup(self.gate.close)

    def test_form_requires_same_origin_per_reviewer_token_and_bounded_body(self):
        token = json.loads(self.request(path=CSRF_PATH)[2])['token']
        headers = [('Origin', self.gate.origin), ('X-LTC-Preview-CSRF', token),
                   ('Content-Type', FORM_TYPE + ';charset=UTF-8'), ('Cookie', 'session=fixture'),
                   ('Authorization', 'Bearer fixture')]
        self.assertEqual(self.request(method='POST', path='/form', headers=headers, body=b'name=preview')[0], 200)
        (path, received, body), = self.backend.requests
        self.assertEqual((path, body), ('/form', b'name=preview'))
        for private in ('Cookie', 'Authorization', 'X-LTC-Preview-CSRF', 'Tailscale-User-Login'):
            self.assertNotIn(private, received)
        options = [
            ({'headers': headers[1:]}, 403),
            ({'headers': [('Origin', 'http://evil.example.test'), *headers[1:]]}, 403),
            ({'headers': [headers[0], *headers[2:]]}, 403),
            ({'login': 'other@example.test'}, 403),
            ({'login': 'second@example.test'}, 403),
            ({'path': '/form?unexpected=1'}, 405),
            ({'headers': [*headers, ('Content-Length', str(MAX_FORM + 1))]}, 413),
        ]
        for overrides, expected in options:
            with self.subTest(overrides=overrides):
                parameters = {'method': 'POST', 'path': '/form', 'headers': headers, 'body': b''} | overrides
                self.assertEqual(self.request(**parameters)[0], expected)
        self.assertEqual(len(self.backend.requests), 1)
        self.assertEqual(self.request(method='POST', path='/form', headers=headers, body=b'redirect=external')[0], 502)

    def test_websocket_origin_allowlist_and_withdrawal(self):
        headers = [('Upgrade', 'websocket'), ('Connection', 'Upgrade'),
                   ('Sec-WebSocket-Key', KEY), ('Sec-WebSocket-Version', '13'),
                   ('Sec-WebSocket-Protocol', 'preview-v1')]
        self.assertEqual(self.request(path='/stream', headers=headers)[0], 403)
        same_origin = [*headers, ('Origin', self.gate.origin)]
        self.assertEqual(self.request(path='/stream', headers=same_origin, login='other@example.test')[0], 403)
        self.assertEqual(self.request(path='/elsewhere', headers=same_origin)[0], 405)
        with socket.create_connection(('127.0.0.1', self.gate.server_port), timeout=3) as client:
            wire_headers = [('Host', self.authority), ('X-Forwarded-Host', self.authority),
                            ('Tailscale-User-Login', REVIEWER), *same_origin]
            request = [f'GET {self.gate.prefix}/stream HTTP/1.1', *(f'{k}: {v}' for k, v in wire_headers)]
            client.sendall(('\r\n'.join(request) + '\r\n\r\n').encode())
            with client.makefile('rb') as response:
                self.assertEqual(response.readline(), b'HTTP/1.1 101 Switching Protocols\r\n')
                for _ in range(16):
                    line = response.readline()
                    self.assertTrue(line)
                    if line == b'\r\n':
                        break
                else:
                    self.fail('WebSocket response headers did not terminate')
                self.assertEqual(response.read(4), b'\x81\x02ok')
                self.assertEqual(self.request(path='/stream', headers=same_origin)[0], 429)
                self.gate.close()
                self.assertEqual(response.read(1), b'')
                self.assertTrue(self.backend.websocket_closed.wait(3))



class RoutePolicyTest(unittest.TestCase):
    def test_http_requires_explicit_reviewers_and_distinct_ports(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'preview.json'
            settings = {'argv': ['app', '{port}'], 'port': 32104, 'tailnet': 'fixture.test', 'http_port': 32204}
            for invalid in ({}, {'reviewer_logins': []}, {'reviewer_logins': ['*']},
                            {'reviewer_logins': [REVIEWER], 'https_port': 32204}):
                path.write_text(json.dumps({**settings, **invalid}))
                with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                    profile(path, preview=True)
            path.write_text(json.dumps({**settings, 'reviewer_logins': [REVIEWER]}))
            self.assertEqual(profile(path, preview=True)['reviewer_logins'], [REVIEWER])

    def test_interactive_http_requires_explicit_transport_consent_and_exact_paths(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'profile.json'
            settings = {'argv': ['app', '{port}'], 'port': 32104, 'tailnet': 'fixture.test',
                        'http_port': 32204, 'reviewer_logins': [REVIEWER]}
            for mode in ({'form_paths': ['/form']}, {'form_paths': ['/form?anything'], 'allow_http': True},
                         {'websocket_paths': {'/stream': 'bad protocol'}, 'allow_http': True}):
                path.write_text(json.dumps({**settings, 'interactive': mode}))
                with self.subTest(mode=mode), self.assertRaises(ValueError):
                    profile(path, preview=True)
            mode = {'form_paths': ['/form'], 'websocket_paths': {'/stream': 'preview-v1'}, 'allow_http': True}
            path.write_text(json.dumps({**settings, 'interactive': mode}))
            self.assertEqual(profile(path, preview=True)['interactive'], mode)
            with self.assertRaises(ValueError):
                profile(path, preview=False)

    def test_missing_certificate_does_not_downgrade_interactive_preview(self):
        manager = Manager(None, None, Path('/fixture'), -1, '/fixture/tailscale')
        mode = {'form_paths': ['/form']}
        settings = {'http_port': 32204, 'https_port': 32205, 'tailnet': 'fixture.test',
                    'reviewer_logins': [REVIEWER], 'interactive': mode}
        with (patch('ltc_services.tailnet_node', return_value=TailnetNode(NAME, False, True, '100.64.0.1')),
              patch('ltc_services.Owned') as start):
            with self.assertRaisesRegex(ValueError, 'HTTPS unavailable'):
                manager.share(Service(), {'profile': settings})
            start.assert_not_called()

    def test_exact_private_http_route_and_no_public_route(self):
        target = 'http://127.0.0.1:32001/fixture'
        config = {'Foreground': {'owned': {
            'TCP': {'32204': {'HTTP': True}},
            'Web': {NAME + ':32204': {'Handlers': {'/': {'Proxy': target}}}},
        }}}
        self.assertEqual(verified_route(config, NAME, 32204, target, scheme='http'), 'owned')
        with self.assertRaises(ValueError):
            verified_route(config, NAME, 32204, target)
        config['Foreground']['owned']['AllowFunnel'] = {NAME + ':32204': True}
        with self.assertRaises(ValueError):
            verified_route(config, NAME, 32204, target, scheme='http')

    def test_selects_http_only_when_explicit_and_prefers_https_if_available(self):
        settings = {'http_port': 32204, 'https_port': 32205, 'tailnet': 'fixture.test',
                    'reviewer_logins': [REVIEWER], 'startup_seconds': 1}
        mode = {'allow_http': True, 'form_paths': ['/feedback']}
        settings['interactive'] = mode
        manager = Manager(None, None, Path('/fixture'), -1, '/fixture/tailscale')
        for has_https, expect_scheme, port in ((False, 'http', 32204), (True, 'https', 32205)):
            with self.subTest(has_https=has_https):
                service = Service()
                service.endpoint = Mock(port=32104)
                gate = Mock(target='http://127.0.0.1:32001/fixture')
                worker = Mock()
                self.addCleanup(service.close_route)
                foreign = {'Foreground': {'other': {'TCP': {'32206': {'HTTP': True}}}}}
                config = {'Foreground': {**foreign['Foreground'], 'owned': {
                    'TCP': {str(port): {expect_scheme.upper(): True}},
                    'Web': {f'{NAME}:{port}': {'Handlers': {'/': {'Proxy': gate.target}}}},
                }}}
                with (patch('ltc_services.tailnet_node', return_value=TailnetNode(NAME, has_https, True, '100.64.0.1')),
                      patch('ltc_services.tailnet_config', side_effect=[foreign, config]),
                      patch('ltc_services.listeners', return_value=[]),
                      patch('ltc_services.PreviewGate', return_value=gate) as build_gate,
                      patch('ltc_services.gate_probe') as probe,
                      patch('ltc_services.Owned', return_value=worker) as create):
                    url = manager.share(service, {'profile': settings})
                self.assertEqual(url, f'{expect_scheme}://{NAME}:{port}/')
                self.assertEqual(create.call_args.args[0],
                                 ['/fixture/tailscale', 'serve', f'--{expect_scheme}={port}', gate.target])
                build_gate.assert_called_once_with(url.rstrip('/'), [REVIEWER], 32104, interactive=mode)
                probe.assert_called_once_with(NAME, '100.64.0.1', port, tls=has_https)
                service.close_route()
                worker.close.assert_called_once()
                gate.close.assert_called_once()

    def test_http_refuses_userspace_and_foreign_port_before_start(self):
        service = Service()
        service.endpoint = Mock(port=32104)
        spec = {'profile': {'http_port': 32204, 'tailnet': 'fixture.test',
                            'reviewer_logins': [REVIEWER], 'startup_seconds': 1}}
        manager = Manager(None, None, Path('/fixture'), -1, '/fixture/tailscale')
        with patch('ltc_services.Owned') as create:
            with patch('ltc_services.tailnet_node', return_value=TailnetNode(NAME, False, False, '100.64.0.1')):
                with self.assertRaisesRegex(ValueError, 'native Tailscale tunnel'):
                    manager.share(service, spec)
            with (patch('ltc_services.tailnet_node', return_value=TailnetNode(NAME, False, True, '100.64.0.1')),
                  patch('ltc_services.tailnet_config', return_value={'TCP': {'32204': {'HTTP': True}}})):
                with self.assertRaisesRegex(ValueError, 'already uses port'):
                    manager.share(service, spec)
            with (patch('ltc_services.tailnet_node', return_value=TailnetNode(NAME, False, True, '100.64.0.1')),
                  patch('ltc_services.tailnet_config', return_value={}),
                  patch('ltc_services.listeners', return_value=[(600, '*', 32204)])):
                with self.assertRaisesRegex(ValueError, 'Local TCP listener already uses'):
                    manager.share(service, spec)
            create.assert_not_called()
