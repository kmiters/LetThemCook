"""Owned subprocesses, loopback endpoints and Tailnet Serve sessions."""
from __future__ import annotations

from contextlib import suppress
from dataclasses import dataclass
from http.client import HTTPConnection, HTTPSConnection
import ipaddress
import json
import os
import re
import selectors
import signal
import socket
import socketserver
import subprocess
import sys
import threading
import time


HOST = '127.0.0.1'
LOOPBACK = {HOST, '[::1]'}
CHECK_TIMEOUT = 2
FONT_SIGNATURES = {b'wOFF', b'wOF2', b'OTTO', b'ttcf', b'true', b'typ1', b'\0\1\0\0'}


def keeper(argv):
    """A private process group whose lifetime is tied to the manager's pipe."""
    signal.signal(signal.SIGINT, lambda *_: None)
    signal.signal(signal.SIGTERM, lambda *_: None)
    try:
        with subprocess.Popen(argv, stdin=subprocess.DEVNULL) as child, selectors.DefaultSelector() as poll:
            try:
                poll.register(sys.stdin, selectors.EVENT_READ)
                while child.poll() is None and not poll.select(0.2):
                    pass
            finally:
                os.killpg(os.getpgrp(), signal.SIGTERM)
                time.sleep(0.3)
                os.killpg(os.getpgrp(), signal.SIGKILL)
    except OSError as error:
        print(error, file=sys.stderr)
        raise SystemExit(1)


class Owned:
    def __init__(self, argv, cwd, env, log, lock, *, hold=()):
        with log.open('ab') as output:
            self.process = subprocess.Popen(
                [sys.executable, __file__, *argv], cwd=cwd, env=env, stdin=subprocess.PIPE,
                stdout=output, stderr=output, start_new_session=True, pass_fds=(lock, *hold))
        self.log = log

    def alive(self):
        return self.process.poll() is None

    def close(self):
        self.process.stdin.close()
        self.process.wait(timeout=5)


def http_ok(host, port, paths, *, fonts=(), tls=False):
    connection = HTTPSConnection if tls else HTTPConnection
    for path in paths:
        with_request = connection(host, port, timeout=CHECK_TIMEOUT)
        try:
            with_request.request('GET', path)
            with with_request.getresponse() as response:
                if response.status != 200:
                    raise ValueError(f'{path} returned HTTP {response.status}, expected 200')
                if path in fonts and response.read(4) not in FONT_SIGNATURES:
                    raise ValueError(f'{path} returned HTTP 200 without a recognized web font')
        finally:
            with_request.close()


def listeners(*filters):
    result = subprocess.run(['lsof', '-nP', '-a', *filters, '-sTCP:LISTEN', '-Fgn'],
                            capture_output=True, text=True, timeout=CHECK_TIMEOUT)
    if result.returncode not in (0, 1) or result.stderr.strip():
        raise ValueError('Could not inspect TCP listener ownership with lsof')
    group = None
    for line in result.stdout.splitlines():
        if line.startswith('g'):
            group = int(line[1:])
        elif line.startswith('n'):
            address, port = line[1:].rsplit(':', 1)
            yield group, address, int(port)


def check_listener(worker, port):
    group = worker.process.pid
    owned = list(listeners('-g', str(group), '-iTCP'))
    if any(owner != group or address not in LOOPBACK for owner, address, _ in owned):
        raise ValueError('Server process group has a non-loopback listener')
    current = [entry for entry in listeners(f'-iTCP:{port}') if entry[2] == port]
    if (group, HOST, port) not in current or any(owner != group for owner, _, _ in current) or not worker.alive():
        raise ValueError(f'Expected an owned IPv4 loopback listener on port {port}')


class Endpoint(socketserver.ThreadingTCPServer):
    """A stable, owned loopback socket forwards streams to the current healthy backend."""

    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, port):
        self.backend = None
        self.clients = set()
        self.clients_lock = threading.Lock()
        super().__init__((HOST, port), Relay)
        self.port = self.server_address[1]
        self.thread = threading.Thread(target=self.serve_forever, args=(0.1,), daemon=True)
        self.thread.start()

    def switch(self, backend):
        with self.clients_lock:
            self.backend = backend
            # Existing connections (including WebSockets) belong to the old revision.
            for client in self.clients:
                with suppress(OSError):
                    client.shutdown(socket.SHUT_RDWR)

    def close(self):
        self.switch(None)
        self.shutdown()
        self.server_close()
        self.thread.join()


class Relay(socketserver.BaseRequestHandler):
    def handle(self):
        with self.server.clients_lock:
            backend = self.server.backend
            if backend is None:
                return
            self.server.clients.add(self.request)
        try:
            with socket.create_connection((HOST, backend.port), CHECK_TIMEOUT) as upstream:
                # Verify after connecting so a replacement listener cannot inherit our route.
                check_listener(backend.worker, backend.port)
                upstream.settimeout(None)
                with selectors.DefaultSelector() as poll:
                    poll.register(self.request, selectors.EVENT_READ, upstream)
                    poll.register(upstream, selectors.EVENT_READ, self.request)
                    while events := poll.select():
                        for key, _ in events:
                            data = key.fileobj.recv(65536)
                            if not data:
                                return
                            key.data.sendall(data)
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
        finally:
            with self.server.clients_lock:
                self.server.clients.discard(self.request)


def tailscale_json(binary, *args, allow_empty=False):
    try:
        result = subprocess.run([binary, *args], stdin=subprocess.DEVNULL,
                                capture_output=True, text=True, timeout=5, check=True)
        data = json.loads(result.stdout)
        if allow_empty and data is None:
            return {}
        if not isinstance(data, dict):
            raise ValueError('expected an object')
        return data
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        raise ValueError(f'Tailscale CLI or daemon unavailable ({args[0]}): {type(error).__name__}') from error


@dataclass(frozen=True)
class TailnetNode:
    name: str
    has_https: bool
    native_tunnel: bool
    address: str | None


def tailnet_node(binary, approved):
    status = tailscale_json(binary, 'status', '--json')
    if status.get('BackendState') != 'Running':
        raise ValueError(f"Tailscale is not running (BackendState={status.get('BackendState', 'unknown')})")
    tailnet = status.get('CurrentTailnet') or {}
    node = status.get('Self') or {}
    name = (node.get('DNSName') or '').rstrip('.').lower()
    if tailnet.get('Name') != approved:
        raise ValueError('Tailscale is connected to a different tailnet')
    suffix = (tailnet.get('MagicDNSSuffix') or '').rstrip('.').lower()
    if (not node.get('Online') or not tailnet.get('MagicDNSEnabled')
            or not re.fullmatch(r'[a-z0-9-]+(?:\.[a-z0-9-]+)+\.ts\.net', name)
            or not suffix or not name.endswith('.' + suffix)):
        raise ValueError('Tailscale node is offline or has no verified MagicDNS name')
    networks = (ipaddress.ip_network('100.64.0.0/10'), ipaddress.ip_network('fd7a:115c:a1e0::/48'))
    addresses = [ipaddress.ip_address(value) for value in (status.get('TailscaleIPs') or [])]
    address = next((str(ip) for ip in addresses if any(ip in network for network in networks)), None)
    return TailnetNode(name, name in (status.get('CertDomains') or []), status.get('TUN') is True, address)


def tailnet_config(binary):
    # Include foreground sessions (serve status historically omitted them).
    return tailscale_json(binary, 'debug', 'localapi', 'GET', 'serve-config', allow_empty=True)


def route_entries(config, port):
    """Find every use of this port, including Funnel and other foreground sessions."""
    scopes = [(None, config)]
    scopes.extend((key, value) for key, value in (config.get('Foreground') or {}).items())
    for key, scope in scopes:
        tcp = (scope.get('TCP') or {}).get(str(port))
        web = {host: handler for host, handler in (scope.get('Web') or {}).items()
               if host.endswith(f':{port}')}
        public = any(enabled and host.endswith(f':{port}')
                     for host, enabled in (scope.get('AllowFunnel') or {}).items())
        if tcp is not None or web or public:
            yield key, tcp, web, public


def verified_route(config, name, port, upstream, *, scheme='https'):
    entries = list(route_entries(config, port))
    if len(entries) != 1:
        raise ValueError(f'Expected a single foreground Serve session on port {port}')
    session, tcp, web, public = entries[0]
    target = f'http://{HOST}:{upstream}' if isinstance(upstream, int) else upstream
    handler = {f'{name}:{port}': {'Handlers': {'/': {'Proxy': target}}}}
    if not session or public or tcp != {scheme.upper(): True} or web != handler:
        raise ValueError(f'Serve session on port {port} does not match the private {scheme.upper()} route')
    return session


if __name__ == '__main__':
    keeper(sys.argv[1:])
