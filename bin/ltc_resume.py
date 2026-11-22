#!/usr/bin/env python3
"""Resume a recorded Cook in the same worktree after its terminal has finished."""
import argparse
from uuid import uuid4
from dataclasses import asdict, replace
import json
import os
from pathlib import Path

from ltc_claude_session import confirm_transcript
from ltc_endpoint import verify_callback
from ltc_harness import CookRoute, resolve_route
from ltc_pilot_evidence import (record_acknowledgment, record_dispatch, record_inputs,
                                verify_profile_rollback, verify_short_assignment)
from ltc_prompt import cook_instructions, previous_short_brief, record_short_brief, short_brief, short_recovery_context
from ltc_routing import ESCALATION_REASONS, RoutingDecision
from ltc_worktree import verify_resume_origin
from ltc_workspace import member_for_run, member_label_matches, member_prompt
from ltc_registry import cook_reporting_context, ensure_runs, format_task, get_brief, start_run, terminal_name
import sqlite3
import subprocess
import sys

ROOT = Path(__file__).resolve().parent.parent


def verify_handoff(conn, run, member):
    if run['task_status'] in ('done', 'cancelled'):
        raise ValueError('A finished or cancelled task cannot be resumed')
    if run['space'] != run['current_space']:
        raise ValueError('Project Space changed; inspect before resuming')
    if (os.environ.get('HC_SESSION') or 'default') != run['hc_session']:
        raise ValueError('Chef is not in the recorded Herdr session')
    latest = conn.execute('SELECT MAX(id) FROM cook_runs WHERE worktree = ?', (run['worktree'],)).fetchone()[0]
    if latest != run['id']:
        raise ValueError('A newer run exists for this worktree; inspect it instead')
    if not run['terminal']:
        raise ValueError('No recorded terminal; cannot prove the previous Cook stopped')
    env = dict(os.environ, HC_SESSION=run['hc_session'])
    previous = json.loads(subprocess.run(['hc', 'get', run['terminal']], env=env, capture_output=True,
                                          text=True, check=True, timeout=10).stdout)
    expected = {'ltc.registry': run['token'], 'ltc.run': str(run['id']), 'ltc.task': str(run['task_id']),
                'ltc.project': str(run['project_id']), 'herdr.space': run['space']}
    labels = previous.get('labels') if isinstance(previous, dict) else None
    if (not isinstance(labels, dict) or previous.get('address') != run['terminal'] or not member_label_matches(run, labels)
            or any(labels.get(key) != value for key, value in expected.items())):
        raise ValueError('Previous terminal identity does not match the run')
    old_session = run.get('claude_session_id')
    if labels.get('ltc.claude.session') != old_session:
        raise ValueError('Previous terminal conversation identity does not match the run')
    if previous.get('state') != 'finished':
        raise ValueError('Previous terminal is not confirmed finished')
    project = Path(member['path'] if member else run['project_path']).resolve(strict=True)
    worktree = Path(run['worktree']).resolve(strict=True)
    if Path(run['worktree']) != worktree or worktree == project or not worktree.is_dir():
        raise ValueError('Recorded worktree is invalid')
    listed = subprocess.run(['git', '-C', str(project), 'worktree', 'list', '--porcelain', '-z'],
                            capture_output=True, check=True).stdout.split(b'\0')
    worktrees = [Path(os.fsdecode(field[9:])).resolve() for field in listed if field.startswith(b'worktree ')]
    if worktree not in worktrees:
        raise ValueError('Recorded worktree is not registered to this project')
    current_root = subprocess.run(['git', '-C', str(worktree), 'rev-parse', '--show-toplevel'], capture_output=True, text=True, check=True).stdout.strip()
    if Path(current_root).resolve() != worktree:
        raise ValueError('Recorded worktree is not its own Git root')
    return worktree, env, old_session


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', default=os.environ.get('LTC_DB', str(ROOT / '.letthemcook' / 'registry.sqlite3')))
    parser.add_argument('--config', default=str(ROOT / 'config.json'))
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--native', action='store_true', help='Require the exact recorded Claude conversation')
    mode.add_argument('--fresh', action='store_true', help='Intentionally start a fresh conversation')
    parser.add_argument('--profile', help='Switch profile in the verified worktree with --fresh')
    parser.add_argument('--escalation-reason', choices=ESCALATION_REASONS)
    parser.add_argument('--routing-note', help='Concrete justification for the profile change')
    parser.add_argument('--baseline-prompts', action='store_true',
                        help='Leave short-v1 and start a fresh conversation with baseline instructions')
    parser.add_argument('run_id', type=int, help='Most recent recorded run for the worktree')
    args = parser.parse_args()
    profile_rollback = args.baseline_prompts and args.profile is not None
    if args.profile:
        if not args.fresh or not args.escalation_reason or not (args.routing_note or '').strip():
            parser.error('Changing profile requires --fresh, --escalation-reason and a concrete --routing-note')
    elif args.escalation_reason or args.routing_note is not None:
        parser.error('Escalation options require --profile')
    if profile_rollback and args.escalation_reason != 'model_unavailable':
        parser.error('--baseline-prompts with --profile requires --escalation-reason model_unavailable')
    chef = os.environ.get('HC_TERMINAL_ID')
    if not chef:
        raise ValueError('Run from the Chef Herdr terminal (HC_TERMINAL_ID missing)')
    if os.environ.get('HC_SOCKET'):
        raise ValueError('Cannot verify the Chef session with HC_SOCKET override; inspect it first')
    db = Path(args.db).expanduser().resolve()
    if not db.is_file():
        raise ValueError('Registry not found')
    config_path = Path(args.config).resolve()
    config = json.loads(config_path.read_text())
    conn = sqlite3.connect(db, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA foreign_keys = ON')
    conn.execute('BEGIN IMMEDIATE')
    row = conn.execute('''SELECT cook_runs.*, tasks.title, tasks.description, tasks.status AS task_status,
        projects.path AS project_path, projects.space AS current_space, projects.name AS project_name, registry_identity.token
        FROM cook_runs JOIN tasks ON tasks.id = cook_runs.task_id
        JOIN projects ON projects.id = cook_runs.project_id AND tasks.project_id = projects.id
        CROSS JOIN registry_identity WHERE cook_runs.id = ? AND registry_identity.id = 1''', (args.run_id,)).fetchone()
    if row is None:
        raise ValueError('Run or registry identity not found')
    run = dict(row)
    role = run.get('role', 'generic')
    member = member_for_run(conn, run)
    verify_callback(conn, run['project_id'], chef)
    name = terminal_name(run['title'])
    harness = run.get('harness') or 'codex'
    decision = RoutingDecision(args.profile or run['profile'], harness, 'escalation' if args.profile else 'resume',
                               args.escalation_reason or 'resume_same_profile', args.profile is not None)
    route = None
    failure = 'route_resolution'
    try:
        if args.profile or run.get('harness') is None:
            # Old runs recorded only the Codex profile name.
            route = resolve_route(config, decision.profile, harness)
        else:
            route = CookRoute(run['profile'], harness, run['model'], run['reasoning_effort'])
        failure = 'handoff_unverified'
        worktree, env, old_session = verify_handoff(conn, run, member)
        if args.profile == run['profile']:
            raise ValueError('The profile is unchanged; omit the escalation options to resume')
        origin_verified = verify_resume_origin(conn, run, worktree, required=bool(args.profile))
        decision = replace(decision, previous_run_id=run['id'], worktree_origin_verified=origin_verified)
        failure = 'conversation_preparation'
        previous_hash = previous_short_brief(conn, run['id'])
        short = previous_hash is not None and not args.baseline_prompts
        if args.native and (previous_hash is not None or args.baseline_prompts):
            raise ValueError('short-v1 recovery or rollback requires a fresh conversation')
        if args.baseline_prompts and previous_hash is None:
            raise ValueError('--baseline-prompts requires a short-v1 predecessor')
        if args.native and (harness != 'claude' or old_session is None):
            raise ValueError('Native recovery requires a recorded Claude conversation UUID. Choose --fresh to start again.')
        if old_session is not None and harness != 'claude':
            raise ValueError('Recorded conversation does not match the harness')
        native = old_session is not None and not args.fresh and previous_hash is None
        session_id = None
        if native:
            confirm_transcript(old_session, worktree)
            session_id = old_session
        elif harness == 'claude':
            session_id = str(uuid4())
        failure = 'prompt_preparation'
        prompt_base = cook_instructions(config, config_path.parent, role, short=short)
        task = {'id': run['task_id'], 'title': run['title'], 'description': run['description'],
                'brief': get_brief(conn, run['task_id'])}
        recovery_brief = short_brief(task) if short or profile_rollback else None
        task_brief = recovery_brief if short else format_task(task)
        if short:
            verify_short_assignment(conn, run['project_id'], run['task_id'], config, route, role, prompt_base)
        elif profile_rollback:
            verify_profile_rollback(conn, run, prompt_base)
        evidence = (short_recovery_context(conn, run['id'], recovery_brief, previous_hash)
                    if recovery_brief is not None else '')
        context = ('Continue the recorded Claude conversation.' if native else
                   'This is a fresh session continuing the same task in the existing worktree.')
        prompt = (prompt_base + '\n\n# Resumed task\n' + task_brief
                  + '\n\n' + context + ' Inspect existing changes and prior context before editing; preserve the work. Do not assume the task is complete.'
                  + '\nPrevious run ID: ' + str(run['id']) + evidence + '\nYour worktree: ' + str(worktree)
                  + cook_reporting_context(db, ROOT, run['project_name']))
        if member:
            prompt += member_prompt(member, run['project_path'])
        failure = 'harness_preparation'
        harness_cmd = route.command(prompt, claude_session_id=session_id, resume=native)
    except (OSError, KeyError, TypeError, ValueError, subprocess.SubprocessError):
        decision.record(conn, run['task_id'], route, failure=failure)
        conn.commit()
        raise
    ensure_runs(conn)
    new_id = start_run(conn, run['task_id'], run['project_id'], run['space'], worktree,
                       run['base'], run['hc_session'], name, route, session_id, role=role)
    decision.record(conn, run['task_id'], route, run_id=new_id)
    if short:
        record_short_brief(conn, new_id, task_brief)
    measured = record_inputs(conn, new_id, run['task_id'], config, route, role,
                             prompt_base, harness_cmd[-1], 'native' if native else 'fresh')
    conn.execute('UPDATE cook_runs SET resumed_from=? WHERE id=?', (run['id'], new_id))
    if member:
        conn.execute('UPDATE cook_runs SET member_id = ? WHERE id = ?', (member['id'], new_id))
    conn.commit()

    def record(state, terminal=None, detail=None, first_message=None):
        conn.execute('UPDATE cook_runs SET launch_state = ?, terminal = ?, detail = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?', (state, terminal, detail, new_id))
        if measured and terminal:
            record_acknowledgment(conn, new_id, first_message)
        conn.commit()

    cmd = ['hc', 'run', '--bg', '--no-notify', '--name', name, '--cwd', str(worktree), '--parent', chef,
           '--label', 'herdr.space=' + run['space'], '--label', 'ltc.registry=' + run['token'],
           '--label', 'ltc.run=' + str(new_id), '--label', 'ltc.task=' + str(run['task_id']),
           '--label', 'ltc.project=' + str(run['project_id'])]
    if session_id:
        cmd += ['--label', 'ltc.claude.session=' + session_id]
    if member:
        cmd += ['--label', 'ltc.member=' + str(member['id'])]
    cmd += ['--', *harness_cmd]
    if measured:
        record_dispatch(conn, new_id)
    try:
        launch = subprocess.run(cmd, env=env, text=True, capture_output=True, check=True)
    except (OSError, subprocess.CalledProcessError) as error:
        state = 'failed' if isinstance(error, FileNotFoundError) else 'unknown'
        record(state, detail=str(error))
        print(json.dumps({'error': 'launch_failed', 'run_id': new_id, 'worktree': str(worktree), 'detail': str(error), 'stderr': getattr(error, 'stderr', None)}), file=sys.stderr)
        return 1
    try:
        herdr = json.loads(launch.stdout)
        if not isinstance(herdr, dict) or not isinstance(herdr.get('address'), str) or not herdr['address']:
            raise ValueError('Launch response has no terminal address')
    except (ValueError, TypeError) as error:
        record('unknown', detail=str(error))
        print(json.dumps({'error': 'launch_response_unknown', 'run_id': new_id, 'worktree': str(worktree), 'response': launch.stdout}), file=sys.stderr)
        return 1
    first = herdr.get('first_message')
    state = 'delivery_failed' if isinstance(first, dict) and first.get('sent') is False else 'started'
    try:
        record(state, herdr['address'], json.dumps(first) if first is not None else None, first)
    except sqlite3.Error as error:
        print(json.dumps({'error': 'registry_update_failed', 'run_id': new_id, 'worktree': str(worktree), 'herdr': herdr, 'detail': str(error)}), file=sys.stderr)
        return 1
    recovery = {'conversation': 'native_requested' if native else 'fresh', 'claude_session_id': session_id}
    if native:
        recovery['readiness'] = 'Exact UUID requested. Inspect the Claude terminal to confirm recovery. Use --fresh only intentionally.'
    print(json.dumps({**recovery, 'run_id': new_id, 'previous_run_id': run['id'], 'member': member['name'] if member else None, 'role': role, **asdict(route), 'worktree': str(worktree), 'herdr': herdr}))
    return 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except (OSError, ValueError, KeyError, TypeError, sqlite3.Error, subprocess.SubprocessError) as error:
        print(f'ltc-resume: {error}', file=sys.stderr)
        sys.exit(1)
