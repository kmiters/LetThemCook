#!/usr/bin/env python3
"""Serve only the synthetic panel fixtures, on loopback. No registry argument."""
import argparse
from contextlib import closing
from hashlib import sha256
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import re
import sqlite3
import sys
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT.parent / 'bin'))
from ltc_board import ASSETS, lookup
from ltc_lavish_report import paragraphs

TYPES = {'.woff2': 'font/woff2', '.png': 'image/png', '.js': 'application/javascript', '.css': 'text/css'}
INTERNAL = {'.vite/manifest.json', 'board.html', 'usage.html', 'report.template.html', 'licenses.txt'}
CSP = ("default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
       "connect-src 'self'; font-src 'self'; frame-ancestors 'none'; form-action 'none'; base-uri 'none'")


def fixture(name):
    return json.loads((ROOT / 'fixtures' / name).read_text())


def fixture_db():
    # Exists only in RAM. Seal it before giving it to a request handler.
    project = fixture('project.json')
    db = sqlite3.connect(':memory:', check_same_thread=False)
    db.row_factory = sqlite3.Row
    db.executescript('''CREATE TABLE projects(id INTEGER PRIMARY KEY, name TEXT, description TEXT);
        CREATE TABLE tasks(id INTEGER PRIMARY KEY, project_id INTEGER, title TEXT, description TEXT,
                           status TEXT, updated_at TEXT);''')
    db.execute('INSERT INTO projects VALUES (:id,:name,:description)', project)
    db.executemany("""INSERT INTO tasks VALUES (:id,:project_id,:title,:description,:status,'2026-04-18 09:30')""",
                   [dict(task, project_id=project['id']) for task in project['tasks']])
    db.commit()
    db.execute('PRAGMA query_only=ON')
    return db


def project_data(db):
    project = dict(db.execute('SELECT id,name,description FROM projects WHERE id=1').fetchone())
    rows = db.execute('SELECT id,title,description,status FROM tasks WHERE project_id=? ORDER BY id DESC',
                      (project['id'],))
    return dict(project, tasks=[dict(row) for row in rows])


def load_bundle(dist):
    """Verify the complete distribution once, then serve those exact bytes."""
    manifest = json.loads((dist / 'manifest.json').read_text())
    if manifest['version'] != 1 or manifest['lock'] != sha256((ROOT / 'package-lock.json').read_bytes()).hexdigest():
        raise ValueError('incompatible manifest or lockfile')
    files = manifest['files']
    if not isinstance(files, dict) or not INTERNAL.issubset(files):
        raise ValueError('incomplete distribution')
    bundle = {}
    for name, expected in files.items():
        if name not in INTERNAL and not re.fullmatch(r'assets/[\w-]+\.(?:css|js|woff2|png)', name):
            raise ValueError('unexpected distribution path')
        body = (dist / name).read_bytes()
        if sha256(body).hexdigest() != expected:
            raise ValueError(f'hash mismatch: {name}')
        bundle[name] = body
    graph = json.loads(bundle['.vite/manifest.json'])
    if not isinstance(graph, dict) or not all(isinstance(node, dict) for node in graph.values()):
        raise ValueError('invalid Vite manifest')
    for entry in ('board.html', 'usage.html'):
        if not graph[entry]['isEntry']:
            raise ValueError(f'missing entry: {entry}')
    for node in graph.values():
        if not all(path in bundle for path in [node['file'], *node.get('css', []), *node.get('assets', [])]):
            raise ValueError('missing Vite asset')
        if not all(key in graph for key in node.get('imports', [])):
            raise ValueError('missing Vite import')
    return bundle


def render_sample(template, data):
    fields = {k: escape(str(data[k])) for k in ('title', 'context', 'task_id', 'report_id', 'run_id', 'date')}
    fields.update((k, paragraphs(k, data[k])) for k in ('outcome', 'validation'))
    fields['date'] += ' UTC'
    # The fictional sample does not have a review link.
    fields['review_link'] = ''
    return re.sub(r'\{\{(\w+)\}\}', lambda m: fields[m[1]], template.decode()).encode()


class Preview(BaseHTTPRequestHandler):
    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        if self.headers.get_all('Host') != [f'127.0.0.1:{self.server.server_port}']:
            self.send_error(403)
            return
        url = urlsplit(self.path)
        path, bundle, db = url.path, self.server.bundle, self.server.db
        shared_requested = path == '/projects/1' and parse_qs(url.query).get('renderer') == ['shared']
        headers = {}
        status, mime, cache, policy = 200, 'text/html', 'no-store', CSP
        if shared_requested and bundle:
            body = bundle['board.html']
        elif path == '/samples/usage' and bundle:
            body = bundle['usage.html']
        elif path == '/samples/report' and bundle:
            body = render_sample(bundle['report.template.html'], fixture('report.json'))
            policy = "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
        elif path in ('/samples/usage', '/samples/report'):
            status = 503
            body = b'<h1>Sample unavailable</h1><a href="/projects/1">Open classic board</a>'
        elif path in ('/samples/project.json', '/samples/usage.json'):
            data = project_data(db) if path.endswith('project.json') else fixture('usage.json')
            body, mime = json.dumps(data).encode(), 'application/json'
        elif path.startswith('/assets/') and path[1:] in bundle:
            body, mime = bundle[path[1:]], TYPES[Path(path).suffix]
            cache = 'public, max-age=31536000, immutable'
        elif path in ('/board.css', '/board.js'):
            body, mime = (ASSETS / path[1:]).read_bytes(), TYPES[Path(path).suffix]
        else:
            status, (page, revision) = lookup(db, path)
            body = page.encode()
            headers['ETag'] = f'"{revision}"'
            if shared_requested:
                headers['X-LTC-Renderer'] = 'classic-fallback'
            if status == 200 and self.headers.get('If-None-Match') == headers['ETag']:
                status, body = 304, b''
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name, value)
        self.send_header('Content-Type', mime + ('; charset=utf-8' if mime.startswith('text/') else ''))
        self.send_header('Cache-Control', cache)
        self.send_header('Content-Security-Policy', policy)
        self.send_header('Referrer-Policy', 'no-referrer')
        self.send_header('X-Content-Type-Options', 'nosniff')
        if status != 304:
            self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        if self.command != 'HEAD':
            self.wfile.write(body)

    def log_message(self, *args):
        pass


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--port', type=int, default=0, help='default: select a free port')
    parser.add_argument('--no-open', action='store_true', help='print the URL (the default)')
    args = parser.parse_args()
    try:
        bundle = load_bundle(ROOT / 'dist')
    except (OSError, ValueError, KeyError, TypeError) as error:
        print(f'Panel bundle unavailable; using classic board: {error}', file=sys.stderr)
        bundle = {}
    with closing(fixture_db()) as db, ThreadingHTTPServer(('127.0.0.1', args.port), Preview) as server:
        server.db, server.bundle = db, bundle
        print(f'http://127.0.0.1:{server.server_port}/projects/1?renderer=shared', flush=True)
        server.serve_forever()


if __name__ == '__main__':
    try:
        main()
    except KeyboardInterrupt:
        pass
