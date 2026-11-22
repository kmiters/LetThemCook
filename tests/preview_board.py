"""Review both task board renderers on the same disposable workspace registry."""
import argparse
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'bin'))
from ltc_board import BoardServer
from ltc_registry import ensure_reports


def fixture(root, port):
    db = root / 'registry.sqlite'
    workspace = root / 'atlas'
    for name in ['maps', 'print']:
        subprocess.run(['git', 'init', '-q', workspace / name], check=True)
    atlas = json.loads((ROOT / 'panels/fixtures/project.json').read_text())
    subprocess.run([ROOT / 'bin/ltc-db', '--db', db, 'project', 'add', atlas['name'], workspace,
                    '--member', 'maps', '--member', 'print', '--space', 'atlas',
                    '--description', atlas['description']], stdout=subprocess.DEVNULL, check=True)
    with closing(sqlite3.connect(db)) as conn:
        ensure_reports(conn)
        conn.execute("INSERT INTO projects (id,name,path) VALUES (2,'Archive',?), (3,'Field notes',?)",
                     (str(root / 'archive'), str(root / 'field')))
        conn.executemany("""INSERT INTO tasks (id,project_id,member_id,title,status,description,updated_at)
            VALUES (:id,1,:member,:title,:status,:description,'2026-11-20 09:30:00')""",
                         [dict(t, member=1 if t['id'] % 2 == 0 else 2) for t in atlas['tasks']])
        conn.execute("INSERT INTO tasks (id,project_id,title) VALUES (19,2,'Archive inventory')")
        conn.execute("""INSERT INTO task_briefs (task_id,intent,scope,checks) VALUES (18,?,?,?)""",
                     ('Verify the coastline tiles for the offline edition.',
                      'Compare the map index and the printed legend.\n- Preserve station labels.\n- Inspect the coastline.',
                      'Run the local checks.\n```sh\nnpm test\n```'))
        conn.execute("""INSERT INTO cook_runs (task_id,project_id,member_id,space,worktree,base,hc_session,name,profile,launch_state)
            VALUES (18,1,1,'atlas','private-run-path','base','session','map-check','routine','started')""")
        conn.execute("""INSERT INTO cook_reports (run_id,outcome,validation,review_url) VALUES (1,?,?,?)""",
                     ('Coastline tiles are ready for review.', 'Checked the tile count and all 12 station labels.',
                      f'http://127.0.0.1:{port}/projects/1/tasks/18'))
        conn.commit()
    return db


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--port', type=int, default=30288)
    parser.add_argument('--no-open', action='store_true', help='The fixture always runs in the foreground')
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix='ltc-board88-') as tmp:
        db = fixture(Path(tmp).resolve(), args.port)
        with BoardServer(db, args.port) as server:
            print(f'http://127.0.0.1:{server.server_port}/projects/1?renderer=shared', flush=True)
            server.serve_forever()


if __name__ == '__main__':
    try:
        main()
    except KeyboardInterrupt:
        pass
