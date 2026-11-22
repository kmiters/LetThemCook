"""Project-scoped registry measurements that never read report or transcript content."""
from collections import Counter, defaultdict
from datetime import datetime, timezone
import math
import re
import statistics

from ltc_registry import cleanup_report_condition


def elapsed(start, end):
    if not start or not end:
        return None

    def parse(value):
        parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
        return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed

    try:
        seconds = (parse(end) - parse(start)).total_seconds()
        return seconds if seconds >= 0 else None
    except (AttributeError, TypeError, ValueError, OverflowError):
        return None


def summary(values):
    values = list(values)
    observed = sorted(value for value in values if value is not None)
    count = len(observed)
    return {
        'count': count, 'missing': len(values) - count,
        'median_seconds': statistics.median(observed) if count else None,
        'p90_seconds': observed[math.ceil(count * .9) - 1] if count else None,
    }


def tables_in(conn):
    return {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def columns_in(conn, table):
    return {row[1] for row in conn.execute(f'PRAGMA table_info({table})')}


def project_id(conn, name):
    row = conn.execute('SELECT id FROM projects WHERE name=?', (name,)).fetchone()
    if row is None:
        raise ValueError('Project not found')
    return row[0]


def project_tasks(conn, project):
    tables = tables_in(conn)
    task_member = 'member_id' if 'member_id' in columns_in(conn, 'tasks') else 'NULL'
    tasks = {row['task_id']: dict(row) | {'runs': [], 'routing_preflight_failures': [], 'first_marked_done_at': None} for row in conn.execute(f'''
        SELECT id AS task_id, created_at AS registered_at, status, {task_member} AS member_id
        FROM tasks WHERE project_id=? ORDER BY id''', (project,))}
    if 'task_status_events' in tables:
        for row in conn.execute('''SELECT task_id, MIN(created_at) FROM task_status_events
                WHERE project_id=? AND to_status='done' GROUP BY task_id''', (project,)):
            if row[0] in tasks:
                tasks[row[0]]['first_marked_done_at'] = row[1]
    routing = {}
    if 'cook_routing_receipts' in tables:
        for row in conn.execute('''SELECT e.* FROM cook_routing_receipts e
                JOIN tasks t ON t.id=e.task_id WHERE t.project_id=? ORDER BY e.id''', (project,)):
            receipt = dict(row)
            task_id, run_id = receipt.pop('task_id'), receipt.pop('run_id')
            receipt['justification_supplied'] = bool(receipt['justification_supplied'])
            if receipt['worktree_origin_verified'] is not None:
                receipt['worktree_origin_verified'] = bool(receipt['worktree_origin_verified'])
            if run_id is None:
                receipt.update(observed_model=None, observed_reasoning_effort=None,
                               task_attributed_cost_usd=None)
                tasks[task_id]['routing_preflight_failures'].append(receipt)
            else:
                routing[run_id] = receipt
    if 'cook_runs' not in tables:
        return tasks

    reports = {}
    if 'cook_reports' in tables:
        reports = {row[0]: (row[1], row[2]) for row in conn.execute(f'''
            SELECT r.id, MIN(item.created_at), COUNT(*) FROM cook_reports item
            JOIN cook_runs r ON r.id=item.run_id WHERE r.project_id=?
            AND NOT ({cleanup_report_condition(conn)}) GROUP BY r.id''', (project,))}
    closings = {}
    if 'closed_runs' in tables:
        closings = dict(conn.execute('''SELECT c.run_id, c.closed_at FROM closed_runs c
            JOIN cook_runs r ON r.id=c.run_id WHERE r.project_id=?''', (project,)))

    evidence = {}
    if 'pilot_launch_receipts' in tables:
        evidence = {row['run_id']: dict(row) for row in conn.execute('''
            SELECT e.run_id, e.fingerprint_version, e.prompt_hash, e.routing_hash, e.argv_prompt_bytes,
                e.route_matches_mapping, e.continuation, e.dispatch_requested_at,
                e.terminal_acknowledged_at, e.first_message_sent
            FROM pilot_launch_receipts e JOIN cook_runs r ON r.id=e.run_id WHERE r.project_id=?''', (project,))}

    available = columns_in(conn, 'cook_runs')
    optional_fields = ('harness', 'profile', 'role', 'model', 'reasoning_effort', 'resumed_from', 'member_id', 'base')
    fields = ', '.join(f'r.{field}' if field in available else f'NULL AS {field}' for field in optional_fields)
    for row in conn.execute(f'''SELECT r.id AS run_id, r.task_id, r.created_at AS allocated_at, r.launch_state, {fields}
            FROM cook_runs r JOIN tasks t ON r.task_id=t.id AND r.project_id=t.project_id
            WHERE r.project_id=? ORDER BY r.id''', (project,)):
        run = dict(row)
        run_id = run['run_id']
        run['requested_model'] = run.pop('model')
        run['requested_reasoning_effort'] = run.pop('reasoning_effort')
        base = run.pop('base')
        run['worktree_base_commit'] = base if isinstance(base, str) and re.fullmatch(r'(?:[0-9a-f]{40}|[0-9a-f]{64})', base) else None
        run['observed_model'] = None
        run['observed_reasoning_effort'] = None
        run['task_attributed_cost_usd'] = None
        run['routing_receipt'] = routing.get(run_id)
        run['first_report_at'], run['report_count'] = reports.get(run_id, (None, 0))
        run['verified_close_recorded_at'] = closings.get(run_id)
        launch = evidence.get(run_id)
        run['launch_receipt'] = launch
        if launch:
            launch.pop('run_id')
            launch['route_matches_mapping'] = bool(launch['route_matches_mapping'])
            if launch['first_message_sent'] is not None:
                launch['first_message_sent'] = bool(launch['first_message_sent'])
        tasks[run.pop('task_id')]['runs'].append(run)
    return tasks


def summarize(tasks):
    runs = [run for task in tasks for run in task['runs']]
    preflight = [item for task in tasks for item in task['routing_preflight_failures']]
    routing = [run['routing_receipt'] or {} for run in runs] + preflight
    intervals = defaultdict(list)
    for task in tasks:
        attempts = task['runs']
        first_run = attempts[0] if attempts else {}
        acknowledged = [
            run['launch_receipt']['terminal_acknowledged_at']
            for run in attempts if (run['launch_receipt'] or {}).get('terminal_acknowledged_at')
        ]
        first_report = min((run['first_report_at'] for run in attempts if run['first_report_at']), default=None)
        intervals['registration_to_first_allocation'].append(elapsed(task['registered_at'], first_run.get('allocated_at')))
        intervals['registration_to_first_herdr_ack'].append(elapsed(task['registered_at'], min(acknowledged, default=None)))
        intervals['registration_to_task_first_report'].append(elapsed(task['registered_at'], first_report))
        intervals['first_report_to_first_marked_done'].append(elapsed(first_report, task['first_marked_done_at']))
        for run in attempts:
            intervals['first_marked_done_to_verified_close_record'].append(
                elapsed(task['first_marked_done_at'], run['verified_close_recorded_at']))
    for run in runs:
        receipt = run['launch_receipt'] or {}
        acknowledgment = receipt.get('terminal_acknowledged_at')
        intervals['allocation_to_first_report'].append(elapsed(run['allocated_at'], run['first_report_at']))
        intervals['dispatch_to_herdr_ack'].append(elapsed(receipt.get('dispatch_requested_at'), acknowledgment))
        # Registry report timestamps have second precision.
        ack_second = acknowledgment.split('.')[0] if acknowledgment else None
        intervals['herdr_ack_to_first_report'].append(elapsed(ack_second, run['first_report_at']))

    timing_names = ('registration_to_first_allocation', 'registration_to_first_herdr_ack', 'registration_to_task_first_report',
                    'first_report_to_first_marked_done', 'allocation_to_first_report',
                    'dispatch_to_herdr_ack', 'herdr_ack_to_first_report', 'first_marked_done_to_verified_close_record')
    acknowledged_count = sum(bool((run['launch_receipt'] or {}).get('terminal_acknowledged_at')) for run in runs)
    return {
        'task_count': len(tasks),
        'run_count': len(runs),
        'routing_preflight_failure_count': len(preflight),
        'known_attempt_count': len(runs) + len(preflight),
        'routing_reasons': dict(Counter(item['reason'] for item in routing if item.get('reason'))),
        'attempts_with_unknown_routing_reason': sum(not item.get('reason') for item in routing),
        'allocated_profile_changes_with_verified_handoff': sum(
            (run['routing_receipt'] or {}).get('profile_source') == 'escalation'
            and (run['routing_receipt'] or {}).get('verified_previous_run_id') == run['resumed_from']
            and run['resumed_from'] is not None
            and run['routing_receipt']['worktree_origin_verified'] is True for run in runs),
        'profile_change_preflight_failures': sum(item['profile_source'] == 'escalation' for item in preflight),
        'tasks_without_run': sum(not task['runs'] for task in tasks),
        'tasks_cancelled': sum(task['status'] == 'cancelled' for task in tasks),
        'tasks_with_multiple_runs': sum(len(task['runs']) > 1 for task in tasks),
        'runs_without_report': sum(run['report_count'] == 0 for run in runs),
        'closed_runs_without_report': sum(run['report_count'] == 0 and bool(run['verified_close_recorded_at'])
                                          for run in runs),
        'uncertain_launches': sum(run['launch_state'] not in ('started', 'delivery_failed', 'failed') for run in runs),
        'known_launch_failures': sum(run['launch_state'] == 'failed' for run in runs),
        'delivery_failures': sum(run['launch_state'] == 'delivery_failed' for run in runs),
        'runs_with_herdr_ack_timestamp': acknowledged_count,
        'runs_without_herdr_ack_timestamp': len(runs) - acknowledged_count,
        'timings': {name: summary(intervals[name]) for name in timing_names},
    }


LIMITATIONS = [
    'Herdr acknowledgment records a terminal address. Model readiness and prompt delivery require separate evidence.',
    'First report includes questions and blockers. Elapsed intervals include human waiting and idle time.',
    'A marked-done event records a registry transition. User acceptance, first-pass quality and revision counts are unknown.',
    'Multiple attempts include resumes. Duplicates, abandonment and historical escalations remain unknown.',
    'Observed model, task-attributed token usage and costs, active work, and human waiting are unknown.',
]
