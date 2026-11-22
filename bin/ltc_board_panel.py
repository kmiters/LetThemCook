"""Version-one read model and offline distribution for the opt-in board."""
from hashlib import sha256
from html import escape
import json
from pathlib import Path
import sys

from ltc_supervisor import project_supervisor_role, supervisor_label

ROOT = Path(__file__).resolve().parents[1]
PANEL = ROOT / 'board' / 'panel'
# Exact routes also constrain which files a manifest may read.
FILES = {
    'board.js': ('application/javascript', PANEL / 'board.js'),
    'board.css': ('text/css', PANEL / 'board.css'),
    'InterVariable.woff2': ('font/woff2', ROOT / 'usage/fonts/InterVariable.woff2'),
    'light.png': ('image/png', PANEL / 'light.png'),
    'dark.png': ('image/png', PANEL / 'dark.png'),
    'refresh.js': ('application/javascript', ROOT / 'board/board.js'),
}


def load_panel():
    try:
        manifest = json.loads((PANEL / 'manifest.json').read_bytes())
        assets = {}
        if manifest['version'] != 1 or set(manifest['files']) != set(FILES):
            raise ValueError('incompatible board pack')
        for name, (mime, file) in FILES.items():
            body = file.read_bytes()
            if sha256(body).hexdigest() != manifest['files'][name]:
                raise ValueError('board asset checksum mismatch')
            assets['/board-panel/' + name] = mime, body
        return assets
    except (OSError, KeyError, TypeError, ValueError):
        print('Shared board pack unavailable. Using classic renderer.', file=sys.stderr)
        return {}


def project_ref(project):
    return {'id': str(project['id']), 'name': project['name']}


def catalog(rows):
    return dict(view='projects', title='Projects', projects=[
        dict(project_ref(p), description=p['description'], total=p['total']) for p in rows])


def member_names(conn, project_id):
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='project_members'").fetchone():
        return {}
    return dict(conn.execute('SELECT id, name FROM project_members WHERE project_id=?', (project_id,)))


def member_name(task, members):
    return members.get(task['member_id']) if 'member_id' in task.keys() else None


def excerpt(value, limit):
    return value[:limit] + ('…' if len(value) > limit else '')


def supervisor_fields(project):
    role = project_supervisor_role(project)
    return {'supervisor': role, 'supervisorLabel': supervisor_label(role, project['name'])}


def board(project, projects, tasks, lanes, members):
    cards = {status: [] for status in lanes}
    for task in tasks:
        if task['status'] in cards:
            cards[task['status']].append(dict(
                id=str(task['id']), title=task['title'], updated=task['updated_at'][:10],
                excerpt=excerpt((task['preview'] or task['description']).strip(), 160),
                outcome=excerpt(task['outcome'] or '', 120), member=member_name(task, members)))
    return dict(view='board', title=project['name'], project=project_ref(project),
                description=project['description'], total=len(tasks), lanes=cards,
                space=project['space'] if 'space' in project.keys() else None,
                projects=[project_ref(p) for p in projects], **supervisor_fields(project))


def detail(task, project, projects, fields, reports, formatter, valid_url, members):
    # Only the existing escaped Markdown formatter can populate the markup fields.
    return dict(view='task', title=task['title'], id=str(task['id']), status=task['status'],
                updated=task['updated_at'], project=project_ref(project), member=member_name(task, members),
                projects=[project_ref(p) for p in projects],
                sections=[dict(title=label, markup=formatter(value))
                          for label, value in fields if value and value.strip()],
                reports=[dict(run=str(r['run_id']), created=r['created_at'], outcome=formatter(r['outcome']),
                              validation=formatter(r['validation']),
                              url=r['review_url'] if valid_url(r['review_url']) else None) for r in reports],
                **supervisor_fields(project))


def document(model):
    # A non-executable JSON data block keeps the view and revision in one read transaction.
    payload = json.dumps(model, ensure_ascii=True, separators=(',', ':')).replace('<', r'\u003c')
    revision = sha256(('board-panel-v1:' + payload).encode()).hexdigest()
    return f'''<!doctype html><html lang="en" data-revision="{revision}"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{escape(model['title'])} · LetThemCook</title><link rel="icon" href="data:,">
<link rel="stylesheet" href="/board-panel/board.css"><script type="module" src="/board-panel/board.js"></script></head>
<body><div id="root"><p>Opening board… <a href="?renderer=classic">Open classic view</a></p></div>
<script id="board-model" type="application/json">{payload}</script></body></html>''', revision
