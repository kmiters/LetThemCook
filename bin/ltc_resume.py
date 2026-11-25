#!/usr/bin/env python3
"""Resume a recorded Cook in the same worktree after its terminal has finished."""
import argparse
from contextlib import closing
from uuid import uuid4
from dataclasses import replace
import json
import os
from pathlib import Path

from ltc_claude_session import confirm_transcript
from ltc_endpoint import chef_binding, verify_callback
from ltc_launch import (Launch, ack_prompt, add_options, busy, current, lookup, measured_run,
                        matches, recover_prepared_request, recover_refused_attempt, reject, reserve, routed, setup, task_lock, update)
from ltc_message_binding import verify_process_origin
from ltc_harness import CookRoute, resolve_route
from ltc_pilot_evidence import (record_inputs,
                                verify_profile_rollback, verify_short_assignment)
from ltc_prompt import cook_instructions, previous_short_brief, record_short_brief, short_brief, short_recovery_context
from ltc_routing import ESCALATION_REASONS, RoutingDecision
from ltc_worktree import directory_identity, git_dir, project_identity, verify_resume_origin
from ltc_workspace import member_for_run, member_label_matches, member_prompt
import ltc_space_migration as migration
from ltc_registry import cook_reporting_context, ensure_runs, format_task, get_brief, start_run, terminal_name
import sqlite3
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parent.parent


def verify_handoff(conn, run, member, launch, successor_id=None, *, migrate_space=False):
    if run['task_status'] in ('done', 'cancelled'):
        raise ValueError('A finished or cancelled task cannot be resumed')
    if run['space'] != run['current_space'] and not migrate_space:
        raise ValueError('Project Space changed; inspect before resuming')
    if (os.environ.get('HC_SESSION') or 'default') != run['hc_session']:
        raise ValueError('Chef is not in the recorded Herdr session')
    latest = conn.execute('SELECT MAX(id) FROM cook_runs WHERE worktree = ?', (run['worktree'],)).fetchone()[0]
    if latest != (successor_id or run['id']):
        raise ValueError('A newer run exists for this worktree; inspect it instead')
    if conn.execute('SELECT 1 FROM cook_runs WHERE worktree=? AND (task_id!=? OR project_id!=?)',
                    (run['worktree'], run['task_id'], run['project_id'])).fetchone():
        raise ValueError('Recorded worktree is shared by different tasks or projects')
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
    if launch and not matches(previous, run, launch, run['token']):
        raise ValueError('Previous terminal launch generation does not match the run')
    if migrate_space and previous.get('cwd') != run['worktree']:
        raise ValueError('Previous terminal worktree is unverified for Space migration')
    if previous.get('state') != 'finished':
        status = previous.get('status')
        if previous.get('state') == 'live' and isinstance(status, dict) and status.get('state') == 'done':
            raise ValueError('Previous terminal is still live (agent done). '
                             'Queue the follow-up for the same Cook with mail_send. '
                             'See "Resume a Cook" for manual recovery when Herdr cannot wake it. '
                             'Resume requires the previous terminal to exit and report finished.')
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
    if launch and (not launch['git_admin'] or directory_identity(git_dir(worktree)) != json.loads(launch['git_admin'])
                   or directory_identity(worktree) != json.loads(launch['git_tree'])
                   or project_identity(project) != json.loads(launch['repository'])):
        raise ValueError('Previous launch Git identity changed')
    return worktree, old_session


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', default=os.environ.get('LTC_DB', str(ROOT / '.letthemcook' / 'registry.sqlite3')))
    parser.add_argument('--config', default=str(ROOT / 'config.json'))
    add_options(parser)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--native', action='store_true', help='Require the exact recorded Claude conversation')
    mode.add_argument('--fresh', action='store_true', help='Intentionally start a fresh conversation')
    parser.add_argument('--profile', help='Switch profile in the verified worktree with --fresh')
    parser.add_argument('--escalation-reason', choices=ESCALATION_REASONS)
    parser.add_argument('--routing-note', help='Concrete justification for the profile change')
    parser.add_argument('--baseline-prompts', action='store_true',
                        help='Leave short-v1 and start a fresh conversation with baseline instructions')
    parser.add_argument('--review-page', type=int)
    parser.add_argument('--confirm-review')
    parser.add_argument('run_id', type=int, help='Most recent recorded run for the worktree')
    args = parser.parse_args()
    if (args.review_page is not None and (args.review_page < 0 or args.confirm_review)):
        parser.error('Choose a nonnegative review page or confirmation')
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
    with closing(sqlite3.connect(db, timeout=10)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA foreign_keys = ON')
        row = conn.execute('''SELECT cook_runs.*, tasks.title, tasks.description, tasks.status AS task_status,
            projects.path AS project_path, projects.space AS current_space, projects.name AS project_name, registry_identity.token
            FROM cook_runs JOIN tasks ON tasks.id = cook_runs.task_id
            JOIN projects ON projects.id = cook_runs.project_id AND tasks.project_id = projects.id
            CROSS JOIN registry_identity WHERE cook_runs.id = ? AND registry_identity.id = 1''', (args.run_id,)).fetchone()
        if row is None:
            raise ValueError('Run or registry identity not found')
        run = dict(row)
        with task_lock(db, run['task_id']) as fd:
            if fd is None:
                return busy(conn, run['task_id'])
            return resume(conn, fd, args, db, chef, run, profile_rollback)


def resume(conn, fd, args, db, chef, run, profile_rollback):
    role = run.get('role', 'generic')
    member = member_for_run(conn, run)
    project = Path(member['path'] if member else run['project_path']).resolve(strict=True)
    migrating = run['space'] != run['current_space']
    if run['task_status'] in ('done', 'cancelled'):
        raise ValueError('Task is finished or cancelled')
    if migrating and args.native:
        raise ValueError('Space migration requires a fresh conversation')
    if run['hc_session'] != (os.environ.get('HC_SESSION') or 'default'):
        raise ValueError('Chef is not in the recorded Herdr session')
    with conn:
        conn.execute('BEGIN IMMEDIATE')
        ensure_runs(conn)
        setup(conn)
        migration.setup(conn)
        migration.review_setup(conn)
    try:
        if migrating or args.review_page is not None or args.confirm_review:
            binding, terminal = verify_callback(conn, run['project_id'], chef, with_terminal=True)
            if type(terminal.get('pid')) is not int or terminal['pid'] <= 1:
                raise ValueError('Chef terminal process identity is unavailable')
            verify_process_origin(terminal)
        else:
            binding = verify_callback(conn, run['project_id'], chef)
        with conn:
            conn.execute('BEGIN IMMEDIATE')
            if binding[2] != run['current_space'] or chef_binding(conn, run['project_id']) != binding:
                raise ValueError('Chef binding or project Space changed during resume')
    except (OSError, ValueError, subprocess.SubprocessError):
        reject(conn, run['task_id'], 'chef_binding_unverified')
        raise
    if args.review_page is not None or args.confirm_review or migrating:
        if not migrating:
            raise ValueError('Review is only available for a Space migration')
        migration.attach_mail(conn, db)
        with conn:
            conn.execute('BEGIN IMMEDIATE')
            if chef_binding(conn, run['project_id']) != binding or binding[2] != run['current_space']:
                raise ValueError('Chef binding or project Space changed during resume')
            if args.review_page is not None:
                result = migration.review_page(conn, run, binding, args.review_page)
                print(json.dumps(result, ensure_ascii=False))
                return 0
            if args.confirm_review:
                migration.confirm_review(conn, run, binding, args.confirm_review)
                print(json.dumps({'confirmed': True}))
                return 0
            migration.require_review(conn, run, binding)
    latest = current(conn, run['task_id'])
    predecessor = lookup(conn, run['id'])
    successor = lookup(conn, latest['id']) if latest.get('resumed_from') == run['id'] else None
    if latest['id'] != run['id'] and not successor:
        raise ValueError('A newer run exists for this task; inspect it instead')
    if args.recovery_note and not successor:
        raise ValueError('--recovery-note requires an existing successor')
    if migrating:
        migration.no_pending_reviews(conn, run['id'])
        migration.no_pending_removal(conn, run['id'])
    note_recorded = False
    if successor:
        member_for_run(conn, dict(latest, project_path=run['project_path']))
        if any(latest[key] != run[key] for key in ('worktree', 'project_id', 'hc_session')):
            raise ValueError('Successor scope does not match its predecessor')
        if migrating:
            if (latest['space'] != run['current_space'] or not migration.valid_edge(conn, run, latest)
                    or (run.get('claude_session_id') and latest.get('claude_session_id') == run['claude_session_id'])):
                raise ValueError('Migration receipt or retry does not match the successor')
        elif latest['space'] != run['space']:
            raise ValueError('Successor scope does not match its predecessor')
        successor = recover_prepared_request(conn, latest, successor)
        successor, note_recorded = recover_refused_attempt(conn, latest, successor, run['token'], binding, args.recovery_note, chef)
        if successor['terminal_intent_at'] or successor['ack_at']:
            return execute_resume(conn, fd, args, run, latest, successor, project, chef, member, binding=binding)
    else:
        verify_legacy_siblings(conn, run)
        if migrating:
            if not predecessor or not predecessor['ack_at'] or predecessor['blocked']:
                raise ValueError('Space migration requires an acknowledged, unblocked predecessor launch')
    config_path = Path(args.config).resolve()
    config = json.loads(config_path.read_text())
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
        route, decision = routed(args, route, decision)
        failure = 'handoff_unverified'
        worktree, old_session = verify_handoff(conn, run, member, predecessor, latest['id'] if successor else None,
                                               migrate_space=migrating)
        if args.profile == run['profile']:
            raise ValueError('The profile is unchanged; omit the escalation options to resume')
        origin_verified = verify_resume_origin(conn, run, worktree, required=bool(args.profile) or migrating)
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
        native = old_session is not None and not args.fresh and previous_hash is None and not migrating
        session_id = None
        if native:
            confirm_transcript(old_session, worktree)
            session_id = old_session
        elif harness == 'claude':
            session_id = str(uuid4())
        if successor:
            session_id = latest['claude_session_id']
        delivery = successor['delivery'] if successor else uuid4().hex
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
        if migrating:
            context += (' The previous run belonged to another Space. Previous run mail remains in its original '
                        'mailbox and is not automatically delivered here. Previous approvals apply only to their '
                        'specific report, tree and target; request a new authorization for any changed result.')
        prompt = (prompt_base + '\n\n# Resumed task\n' + task_brief
                  + '\n\n' + context + ' Inspect existing changes and prior context before editing; preserve the work. Do not assume the task is complete.'
                  + '\nPrevious run ID: ' + str(run['id']) + evidence + '\nYour worktree: ' + str(worktree)
                  + cook_reporting_context(db, ROOT, run['project_name'], conn, run['project_id'], role=role))
        if member:
            prompt += member_prompt(member, run['project_path'])
        failure = 'harness_preparation'
        harness_cmd = route.command(prompt + ack_prompt(ROOT, db, delivery), claude_session_id=session_id, resume=native)
        template_evidence = evidence.replace('Brief since previous launch: unchanged', 'Brief since previous launch: changed')
        template_prompt = (prompt_base + '\n\n# Resumed task\n' + '\n\n' + context
                           + ' Inspect existing changes and prior context before editing; preserve the work. Do not assume the task is complete.'
                           + '\nPrevious run ID: ' + str(run['id']) + template_evidence + '\nYour worktree: ' + str(worktree)
                           + cook_reporting_context(db, ROOT, run['project_name'], conn, run['project_id'], role=role))
        if member:
            template_prompt += member_prompt(member, run['project_path'])
        template = [route.profile, role, route.command(template_prompt + ack_prompt(ROOT, db, delivery), claude_session_id=session_id, resume=native)]
    except (OSError, KeyError, TypeError, ValueError, subprocess.SubprocessError):
        decision.record(conn, run['task_id'], route, failure=failure)
        reject(conn, run['task_id'], failure)
        raise
    if not successor:
        repository = project_identity(project)
        admin = json.dumps(directory_identity(git_dir(worktree)))
        tree = json.dumps(directory_identity(worktree))
        with conn:
            conn.execute('BEGIN IMMEDIATE')
            if current(conn, run['task_id'])['id'] != run['id']:
                raise ValueError('A newer run was reserved concurrently; retry the same command')
            if binding[2] != run['current_space'] or chef_binding(conn, run['project_id']) != binding:
                raise ValueError('Chef binding or project Space changed during resume')
            if migrating:
                if lookup(conn, run['id']) != predecessor:
                    raise ValueError('Predecessor launch changed during Space migration')
                migration.no_pending_reviews(conn, run['id'])
                migration.no_pending_removal(conn, run['id'])
                migration.require_review(conn, run, binding)
            new_id = start_run(conn, run['task_id'], run['project_id'], run['current_space'], worktree,
                               run['base'], run['hc_session'], name, route, session_id, role=role)
            decision.record(conn, run['task_id'], route, run_id=new_id)
            if short:
                record_short_brief(conn, new_id, task_brief)
            record_inputs(conn, new_id, run['task_id'], config, route, role,
                          prompt_base, harness_cmd[-1], 'native' if native else 'fresh')
            conn.execute('UPDATE cook_runs SET resumed_from=? WHERE id=?', (run['id'], new_id))
            if member:
                conn.execute('UPDATE cook_runs SET member_id=? WHERE id=?', (member['id'], new_id))
            reserve(conn, new_id, delivery, name, repository, harness_cmd,
                    predecessor['generation'] + 1 if predecessor else len(ancestor_ids(conn, run)) + 1, args.route_note, chef, template)
            update(conn, new_id, stage='git_ready', git_ready_at=time.time(), git_admin=admin, git_tree=tree)
            if migrating:
                migration.record(conn, run, current(conn, run['task_id']), predecessor,
                                 lookup(conn, new_id), chef)
        latest = current(conn, run['task_id'])
    return execute_resume(conn, fd, args, run, latest, lookup(conn, latest['id']), project, chef, member,
                          harness_cmd, retry=successor is not None, native=native, binding=binding, note_recorded=note_recorded, template=template,
                          short_brief_text=task_brief if short else None)


def ancestor_ids(conn, run):
    # UNION deduplicates even a malformed historical cycle.
    return {row[0] for row in conn.execute('''WITH RECURSIVE lineage(id) AS (
        SELECT ? UNION SELECT r.resumed_from FROM cook_runs r JOIN lineage ON r.id=lineage.id
        WHERE r.resumed_from IS NOT NULL AND r.task_id=?
    ) SELECT id FROM lineage''', (run['id'], run['task_id']))}


def verify_legacy_siblings(conn, run):
    lineage = ancestor_ids(conn, run)
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name='closed_runs'").fetchone():
        lineage.update(row[0] for row in conn.execute('''SELECT c.run_id FROM closed_runs c
            JOIN cook_runs r ON r.id=c.run_id WHERE r.task_id=?''', (run['task_id'],)))
    if any(row[0] not in lineage for row in conn.execute('SELECT id FROM cook_runs WHERE task_id=?', (run['task_id'],))):
        raise ValueError('Conflicting historical runs for this task; inspect their identities and retain the worktrees')


def execute_resume(conn, fd, args, previous, run, launch, project, chef, member,
                   command=None, *, retry=True, native=None, binding=None, note_recorded=False, template=None, short_brief_text=None):
    result, code = Launch(conn, fd, run, launch, project, previous['token'], chef,
                          measured_run(conn, run['id']), binding=binding, migration_predecessor=previous if previous['space'] != run['space'] else None).execute(command, retry=retry, note=args.recovery_note, note_recorded=note_recorded, template=template, short_brief_text=short_brief_text)
    if native is None:
        native = bool(run['claude_session_id'] and run['claude_session_id'] == previous.get('claude_session_id'))
    result.update(previous_run_id=previous['id'], member=member['name'] if member else None,
                  conversation='native_requested' if native else 'fresh')
    if native:
        result['readiness'] = 'Exact UUID requested. Inspect the Claude terminal to confirm recovery.'
    print(json.dumps(result), file=sys.stderr if code else sys.stdout)
    return code


if __name__ == '__main__':
    try:
        sys.exit(main())
    except (OSError, ValueError, KeyError, TypeError, sqlite3.Error, subprocess.SubprocessError) as error:
        print(f'ltc-resume: {error}', file=sys.stderr)
        sys.exit(1)
