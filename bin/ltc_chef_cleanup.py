"""Expose the project-relevant portion of the weekly cleanup interface."""
import json
import os
import subprocess


def require_split_cleanup(bin_dir):
    # Legacy close also removes the worktree. Never fall back to that operation.
    probe = subprocess.run([str(bin_dir / 'ltc-cook-control'), 'cleanup', '--help'],
                           cwd=bin_dir, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=5)
    if probe.returncode:
        raise ValueError('This installation requires the separate close and cleanup commands from task 41')


def enum_value(value, allowed):
    return value if value in allowed else 'unknown'


def timestamp(value):
    return value if type(value) is int and value >= 0 else None


def project_cleanup_status(bin_dir, conn, db, project_id):
    # Status only reads the schedule and the latest batch. Never forward its
    # raw stdout, stderr, cron diagnostic, global batch error or other projects' results.
    result = subprocess.run([str(bin_dir / 'ltc-cleanup'), '--db', str(db), 'status'],
                            cwd=bin_dir, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                            timeout=15, env=dict(os.environ, PYTHONDONTWRITEBYTECODE='1'))
    if result.returncode:
        raise ValueError('Cleanup status unavailable. Check the installed task 41 helper.')
    status = json.loads(result.stdout)
    if not isinstance(status, dict) or not isinstance(status.get('schedule'), dict):
        raise ValueError('Invalid scheduler status')
    schedule = status['schedule']
    batch = status.get('last_batch')
    if batch is not None and not isinstance(batch, dict):
        raise ValueError('Invalid scheduler batch')
    batch = batch or {}
    shared = {
        'schedule': enum_value(schedule['state'], ('installed', 'not_installed', 'modified_or_duplicate', 'unverified')),
        'execution': enum_value(schedule.get('execution'), ('never_observed', 'recent', 'stale')),
        'worker': enum_value(status['worker'], ('running', 'idle')),
        'last_tick_at': timestamp(schedule.get('last_tick_at')),
        'next_due_at': timestamp(status.get('next_due_at')),
        'last_batch_state': enum_value(batch.get('state'), ('running', 'interrupted', 'failed', 'completed'))
                            if batch else None,
    }
    # Read the project's rows in SQL. Batch result or refusal text from other
    # projects must never enter a Chef response, even on a scheduler failure.
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    items = []
    if 'cleanup_items' in tables and type(batch.get('id')) is int:
        rows = conn.execute('''SELECT r.id,t.id,i.result FROM cleanup_items i JOIN cook_runs r ON r.id=i.run_id
            JOIN tasks t ON t.id=r.task_id AND t.project_id=r.project_id
            WHERE r.project_id=? AND i.batch_id=? ORDER BY r.id''', (project_id, batch['id']))
        for run_id, task_id, raw in rows:
            state = enum_value(json.loads(raw)['state'], ('removed', 'already_removed', 'refused')) if raw else 'pending'
            items.append(dict(run_id=run_id, task_id=task_id, state=state))
    refusals = []
    if 'cleanup_reports' in tables:
        refusals = [dict(r) for r in conn.execute('''SELECT p.id AS report_id,r.id AS run_id,t.id AS task_id
            FROM cleanup_reports c JOIN cook_reports p ON p.id=c.report_id JOIN cook_runs r ON r.id=p.run_id
            JOIN tasks t ON t.id=r.task_id AND t.project_id=r.project_id WHERE r.project_id=?
            ORDER BY p.id DESC LIMIT 20''', (project_id,))]
    return json.dumps(dict(shared_scheduler=shared, project_items=items, recent_refusals=refusals))
