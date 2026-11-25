"""Persist consent and reconcile the local effects of closing an integrated Cook."""
from contextlib import closing, contextmanager
import json
from pathlib import Path
import re
import select
import sqlite3
import subprocess

from ltc_cook_control import (ERRORS, checked_terminal, close_terminal, ensure_closed, get_run, has_table, hc_action, is_closed,
                              open_registry, pending_legacy_close, receipt_close, refusal_reason,
                              remove_worktree, removal_boundary, run_identity, select_checkout, verify_close)
from ltc_launch import lookup, task_lock
from ltc_operation_fence import install as install_operation_fences
from ltc_space_migration import no_pending_reviews, retained_worktree, valid_edge
from ltc_managed_cache import location, manage, read_cache, verify
from ltc_review_records import check_acceptance
from ltc_services import deploy_integrated_branch, preview_withdrawn
from ltc_worktree import (changed_paths_match, git, project_identity, registered_worktrees,
                          removal_verified, verify_managed_tree, verify_removable_history, verify_tracked_files)

CACHE_COMMANDS = ('cache-create', 'cache-use', 'cache-seal')
COMMANDS = ('authorize', 'finalize', 'finalization-status', *CACHE_COMMANDS)


def migrate(conn):
    # The version applies to these additive tables, not the shared registry.
    with conn:
        conn.execute('BEGIN IMMEDIATE')
        setup_tables(conn)


def setup_tables(conn):
    """Install finalization tables within the caller's transaction."""
    conn.execute("""CREATE TABLE IF NOT EXISTS finalization_schema (
        id INTEGER PRIMARY KEY CHECK(id=1), version INTEGER NOT NULL)""")
    conn.execute('INSERT OR IGNORE INTO finalization_schema VALUES (1,1)')
    if conn.execute('SELECT version FROM finalization_schema WHERE id=1').fetchone()[0] != 1:
        raise ValueError('Unsupported finalization schema')
    conn.execute("""CREATE TABLE IF NOT EXISTS cook_finalizations (
        run_id INTEGER PRIMARY KEY REFERENCES cook_runs(id),
        report_id INTEGER NOT NULL REFERENCES cook_reports(id),
        approval TEXT NOT NULL, identity TEXT NOT NULL, source_head TEXT NOT NULL,
        source_tree TEXT NOT NULL, target TEXT NOT NULL, target_before TEXT NOT NULL,
        authorized_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        source_commit TEXT, target_after TEXT, integrated_at TEXT, removal_target_tip TEXT,
        terminal_intent_at TEXT, terminal_closed_at TEXT,
        removal_intent_at TEXT, worktree_removed_at TEXT, cache_intent_at TEXT, cache_removed_at TEXT,
        completed_at TEXT, problem TEXT, problem_at TEXT)""")
    columns = {row[1] for row in conn.execute('PRAGMA table_info(cook_finalizations)')}
    if 'retained_at' not in columns:
        conn.execute('ALTER TABLE cook_finalizations ADD COLUMN retained_at TEXT')
    conn.execute("""CREATE TABLE IF NOT EXISTS managed_caches (
        run_id INTEGER PRIMARY KEY REFERENCES cook_runs(id), identity TEXT NOT NULL,
        manifest TEXT, recipe TEXT, sealed_at TEXT)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS managed_cache_uses (
        run_id INTEGER NOT NULL REFERENCES managed_caches(run_id), approval TEXT NOT NULL,
        command_hash TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 1,
        last_attempt_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY(run_id,approval))""")
    conn.execute("""CREATE TABLE IF NOT EXISTS finalization_acceptance_history (
        run_id INTEGER NOT NULL REFERENCES cook_runs(id),
        report_id INTEGER NOT NULL REFERENCES cook_reports(id),
        superseded_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, evidence TEXT NOT NULL,
        PRIMARY KEY(run_id, report_id))""")
    conn.execute("""CREATE TABLE IF NOT EXISTS refused_terminal_closures (
        run_id INTEGER NOT NULL REFERENCES cook_runs(id), generation INTEGER NOT NULL,
        identity TEXT NOT NULL, intent_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        closed_at TEXT, PRIMARY KEY(run_id,generation))""")
    install_operation_fences(conn)


def receipt(conn, run_id):
    if has_table(conn, 'cook_finalizations'):
        return conn.execute('SELECT * FROM cook_finalizations WHERE run_id=?', (run_id,)).fetchone()
    return None


def show(run, saved):
    result = {'run_id': run['id'], 'task_id': run['task_id'], 'worktree': run['worktree']}
    if not saved:
        return {**result, 'state': 'not_authorized'}
    evidence = {key: saved[key] for key in saved.keys() if key != 'identity'}
    return {**result, **evidence, 'state': (
        'completed' if saved['completed_at'] else 'blocked' if saved['problem'] else
        'closing' if saved['integrated_at'] else 'authorized')}


def oid(project, revision, kind='commit'):
    return git(project, 'rev-parse', '--verify', '--end-of-options', f'{revision}^{{{kind}}}').stdout.decode().strip()


def exact_oid(project, revision, kind='commit'):
    if not re.fullmatch(r'(?:[0-9a-f]{40}|[0-9a-f]{64})', revision) or oid(project, revision, kind) != revision:
        raise ValueError(f'Expected a full Git {kind} object ID')
    return revision


def ancestor(project, older, newer, message):
    if git(project, 'merge-base', '--is-ancestor', older, newer, check=False).returncode != 0:
        raise ValueError(message)


def target_tip(project, target):
    if (not target.startswith('refs/heads/')
            or git(project, 'check-ref-format', target, check=False).returncode != 0
            or git(project, 'symbolic-ref', '--quiet', '--no-recurse', target, check=False).returncode != 1):
        raise ValueError('Expected an exact local branch ref under refs/heads/')
    commit = git(project, 'show-ref', '--verify', '--hash', target).stdout.decode().strip()
    return exact_oid(project, commit)


@contextmanager
def pinned_refs(project, refs, fd):
    """Hold Git's native ref locks through removal without changing the refs."""
    with subprocess.Popen(['git', '-C', project, 'update-ref', '--stdin'],
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          bufsize=0, pass_fds=(fd,)) as process:
        def expect(commands, response):
            process.stdin.write(commands)
            if not select.select([process.stdout], [], [], 5)[0] or process.stdout.readline() != response:
                raise ValueError('Cannot pin the target and retained refs for cleanup; inspect ref movement or locks')

        try:
            expect(b'start\n', b'start: ok\n')
            checks = ''.join(f'option no-deref\nverify {ref} {commit}\n' for ref, commit in refs.items())
            expect((checks + 'prepare\n').encode(), b'prepare: ok\n')
            # The removing child keeps the pipe open even if its parent exits.
            yield process.stdin.fileno()
            expect(b'abort\n', b'abort: ok\n')
        finally:
            process.stdin.close()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


def verify_target_checkout(project, target):
    for worktree in registered_worktrees(project):
        ref = git(worktree, 'symbolic-ref', '--quiet', 'HEAD', check=False)
        if ref.returncode not in (0, 1):
            raise ValueError('Cannot verify the branch of a registered worktree')
        if ref.stdout.rstrip(b'\n').decode() == target and git(
                worktree, 'status', '--porcelain=v1', '-z', '--untracked-files=all').stdout:
            raise ValueError('The approved target checkout has local changes')


def managed_identity(conn, run, project):
    if run['id'] <= removal_boundary(conn, run['worktree']) or pending_legacy_close(conn, run['worktree']):
        raise ValueError('Worktree has an older removal or close in progress')
    launch = lookup(conn, run['id']) if has_table(conn, 'cook_launches') else None
    if not launch or not launch['ack_at'] or launch['blocked']:
        raise ValueError('Managed finalization requires an acknowledged launch')
    if has_table(conn, 'cleanup_intents') and conn.execute(
            'SELECT 1 FROM cleanup_intents WHERE run_id=?', (run['id'],)).fetchone():
        raise ValueError('Resolve the earlier legacy operation before using managed finalization')
    runs = [dict(row) for row in conn.execute("""SELECT * FROM cook_runs WHERE task_id=? AND id>?
        ORDER BY id""", (run['task_id'], removal_boundary(conn, run['worktree'])))]
    if not runs or runs[-1]['id'] != run['id']:
        raise ValueError('Use the latest Cook run for this task')
    by_id = {row['id']: row for row in runs}
    original = run
    visited = {run['id']}
    while original.get('resumed_from'):
        previous = original['resumed_from']
        if previous in visited or previous not in by_id:
            raise ValueError('Managed worktree lineage cannot be verified')
        if original['space'] != by_id[previous]['space'] and not valid_edge(conn, by_id[previous], original):
            raise ValueError('Cook Space migration receipt cannot be verified')
        visited.add(previous)
        original = by_id[previous]
    terminals = []
    for row in runs:
        if (any(row.get(key) != run.get(key) for key in ('project_id', 'member_id', 'worktree', 'base'))
                or (row['space'] != run['space'] and row['id'] not in visited)):
            raise ValueError('Worktree run ownership or base is inconsistent')
        row_launch = lookup(conn, row['id'])
        if not row['terminal']:
            if row['launch_state'] == 'failed' and (not row_launch or not row_launch['terminal_intent_at']):
                continue
            raise ValueError(f"Cannot verify the terminal allocation for run {row['id']}")
        if not row_launch or not row_launch['terminal_intent_at']:
            raise ValueError(f"Run {row['id']} has no verified terminal receipt")
        terminals.append({'run': run_identity(row | {'token': run['token']}, project),
                          'generation': row_launch['generation'], 'delivery': row_launch['delivery']})
    if conn.execute('SELECT 1 FROM cook_runs WHERE worktree=? AND task_id<>?',
                    (run['worktree'], run['task_id'])).fetchone():
        raise ValueError('Another task has a recorded claim to this worktree')
    creation = lookup(conn, original['id'])
    origin = conn.execute('SELECT token FROM worktree_origins WHERE run_id=?', (original['id'],)).fetchone() \
        if has_table(conn, 'worktree_origins') else None
    if not creation or not origin or not creation['git_ready_at'] or origin['token'] != creation['delivery']:
        raise ValueError('Legacy worktree requires the existing retention policy')
    project_admin = project_identity(project)
    if (json.loads(creation['repository']) != project_admin or json.loads(launch['repository']) != project_admin
            or creation['git_admin'] != launch['git_admin'] or creation['git_tree'] != launch['git_tree']):
        raise ValueError('Managed worktree launch identity changed')
    return {
        'run': run_identity(run, project), 'terminals': terminals, 'origin_run_id': original['id'],
        'project_admin': project_admin, 'admin': json.loads(creation['git_admin']),
        'worktree': json.loads(creation['git_tree']), 'origin': origin['token'],
    }


def authorize(conn, run, identity, args):
    saved = receipt(conn, run['id'])
    approval = args.approval.strip()
    if not approval or len(approval) > 2048:
        raise ValueError('Provide the reference for the explicit user acceptance')
    request = (args.report_id, approval, args.source_tree, args.target, args.target_before)
    if saved:
        keys = ('report_id', 'approval', 'source_tree', 'target', 'target_before')
        if json.loads(saved['identity']) != identity:
            raise ValueError('Authorization belongs to a different Cook or launch identity')
        if tuple(saved[key] for key in keys) == request:
            return
        if (saved['integrated_at'] or args.supersedes != saved['report_id']
                or args.report_id <= saved['report_id'] or approval == saved['approval']):
            raise ValueError('A new explicit acceptance must supersede the previous report before integration')
    elif args.supersedes is not None:
        raise ValueError('There is no prior acceptance to supersede')
    if not has_table(conn, 'cook_reports') or not conn.execute(
            'SELECT 1 FROM cook_reports WHERE id=? AND run_id=?', (args.report_id, run['id'])).fetchone():
        raise ValueError('The reviewed report must belong to the selected Cook run')
    if has_table(conn, 'cleanup_reports') and conn.execute(
            'SELECT 1 FROM cleanup_reports WHERE report_id=?', (args.report_id,)).fetchone():
        raise ValueError('A cleanup report is not a Cook result')
    project, worktree = identity['run']['checkout'], run['worktree']
    verify_managed_tree(project, worktree, identity)
    target_before = exact_oid(project, args.target_before)
    if target_tip(project, args.target) != target_before:
        raise ValueError('Approved target moved before acceptance was recorded')
    verify_target_checkout(project, args.target)
    source_tree = exact_oid(project, args.source_tree, 'tree')
    source_head = oid(worktree, 'HEAD')
    ancestor(project, run['base'], source_head, 'Cook revision does not descend from its registered base')
    if (git(worktree, 'diff-index', '--quiet', '--cached', source_tree, '--', check=False).returncode != 0
            or git(worktree, 'diff-files', '--quiet', '--', check=False).returncode != 0):
        raise ValueError('Cook index or tracked checkout differs from the approved source tree')
    with conn:
        conn.execute('BEGIN IMMEDIATE')
        check_acceptance(conn, run['project_id'], args.report_id, source_tree, run['base'])
        if saved:
            conn.execute('INSERT INTO finalization_acceptance_history(run_id,report_id,evidence) VALUES (?,?,?)',
                         (run['id'], saved['report_id'], json.dumps(dict(saved))))
            conn.execute("""UPDATE cook_finalizations SET report_id=?,approval=?,source_tree=?,target=?,
                target_before=?,source_head=?,authorized_at=CURRENT_TIMESTAMP,problem=NULL,problem_at=NULL
                WHERE run_id=?""", (*request, source_head, run['id']))
        else:
            conn.execute("""INSERT INTO cook_finalizations
                (run_id,report_id,approval,source_tree,target,target_before,identity,source_head)
                VALUES (?,?,?,?,?,?,?,?)""", (run['id'], *request, json.dumps(identity), source_head))


def confirm_integration(saved, run, identity, source, target_after, *, absent):
    project, worktree = identity['run']['checkout'], run['worktree']
    exact_oid(project, source)
    exact_oid(project, target_after)
    tip = target_tip(project, saved['target'])
    ancestor(project, target_after, tip, 'Target no longer descends from the confirmed integration commit')
    if not saved['integrated_at'] and tip != target_after:
        # A side parent can contain the source even if its merge omitted the
        # approved content. Only the target's first-parent history can supply
        # an integration snapshot that was not recorded while at the tip.
        commits = git(project, 'rev-list', '--first-parent', f'{target_after}..{tip}').stdout.splitlines()
        if not commits or oid(project, commits[-1].decode() + '^1') != target_after:
            raise ValueError('Historical integration commit is outside the target first-parent history')
    if oid(project, source, 'tree') != saved['source_tree']:
        raise ValueError('Integrated source tree differs from the user-approved tree')
    approved_head = saved['source_head']
    if oid(project, approved_head, 'tree') == saved['source_tree']:
        if source != approved_head:
            raise ValueError('Integrated source commit differs from the approved commit')
    elif git(project, 'rev-list', '--parents', '-n', '1', source).stdout.decode().split() != [source, approved_head]:
        raise ValueError('Integrated source commit must commit the approved snapshot directly')
    ancestor(project, saved['target_before'], target_after, 'Target changed by a non-fast-forward update')
    ancestor(project, source, target_after, 'Target does not contain the exact Cook commit')
    ancestor(project, run['base'], source, 'Cook revision does not descend from its registered base')
    if not changed_paths_match(project, run['base'], source, target_after):
        raise ValueError('The integration commit must contain the approved content on every changed path')
    if not absent:
        verify_managed_tree(project, worktree, identity)
        if oid(worktree, 'HEAD') != source:
            raise ValueError('Cook HEAD differs from the confirmed source commit')
    return tip


def verify_clean_tree(project, worktree, identity, target, source):
    retained = verify_removable_history(project, worktree, identity['admin'][0], target, source,
                                        base=identity['run']['base'])
    if git(worktree, 'status', '--porcelain=v1', '-z', '--untracked-files=all', '--ignored=matching').stdout:
        raise ValueError('Cook worktree contains tracked, untracked or ignored changes')
    verify_tracked_files(worktree)
    return retained


def update(conn, saved, clause, *values):
    # SQL fragments are fixed by the caller. Each successful external phase has
    # its own short transaction so a different task can record progress.
    with conn:
        conn.execute('UPDATE cook_finalizations SET ' + clause + ' WHERE run_id=?', (*values, saved['run_id']))
    return receipt(conn, saved['run_id'])


def terminal_run(conn, entry, owner):
    run = get_run(conn, entry['run']['id'])
    launch = run.get('launch', {})
    project = select_checkout(conn, owner)
    if (entry not in managed_identity(conn, owner, project)['terminals']
            or run_identity(run, project) != entry['run']
            or launch.get('generation') != entry['generation'] or launch.get('delivery') != entry['delivery']):
        raise ValueError(f"Terminal identity changed for run {run['id']}")
    return run


def refused_attempts(conn, owner, identity, *, task_status='done'):
    """Resolve earlier, definitively unstarted generations for these runs."""
    recorded = set()
    if has_table(conn, 'refused_terminal_closures'):
        for entry in identity['terminals']:
            for row in conn.execute('SELECT generation FROM refused_terminal_closures WHERE run_id=?',
                                    (entry['run']['id'],)):
                if row['generation'] >= entry['generation']:
                    raise ValueError('Earlier terminal generation no longer precedes the current launch')
                recorded.add((entry['run']['id'], row['generation']))
    if not has_table(conn, 'cook_start_attempts'):
        if recorded:
            raise ValueError('Earlier terminal attempt evidence is missing')
        return []
    if not any(conn.execute('SELECT 1 FROM cook_start_attempts WHERE run_id=? AND generation<? LIMIT 1',
                            (entry['run']['id'], entry['generation'])).fetchone()
               for entry in identity['terminals']):
        if recorded:
            raise ValueError('Earlier terminal attempt evidence is missing')
        return []
    owner = get_run(conn, owner['id'])
    project = select_checkout(conn, owner)
    if owner['task_status'] != task_status or run_identity(owner, project) != identity['run']:
        raise ValueError('Finalization owner identity changed')
    result = []
    for entry in identity['terminals']:
        current = get_run(conn, entry['run']['id'])
        launch = current.get('launch', {})
        if (current['task_id'] != owner['task_id'] or run_identity(current, project) != entry['run']
                or launch.get('generation') != entry['generation'] or launch.get('delivery') != entry['delivery']):
            raise ValueError(f"Terminal identity changed for run {current['id']}")
        rows = conn.execute('''SELECT generation,delivery,terminal,state FROM cook_start_attempts
            WHERE run_id=? AND generation<? ORDER BY generation''', (current['id'], entry['generation']))
        for row in rows:
            if (row['state'] != 'refused_unstarted' or not row['terminal'] or not row['delivery']):
                raise ValueError(f"Earlier terminal attempt is unverified for run {current['id']}")
            previous = current | {'terminal': row['terminal']}
            result.append({'run': run_identity(previous, project), 'generation': row['generation'],
                           'delivery': row['delivery']})
    if recorded - {(entry['run']['id'], entry['generation']) for entry in result}:
        raise ValueError('Earlier terminal attempt evidence is missing')
    return result


def refused_attempt_run(conn, owner, identity, entry, *, task_status='done'):
    if entry not in refused_attempts(conn, owner, identity, task_status=task_status):
        raise ValueError('Earlier terminal attempt identity changed')
    run = get_run(conn, entry['run']['id'])
    run['terminal'] = entry['run']['terminal']
    run['launch'] = {'generation': entry['generation'], 'delivery': entry['delivery']}
    if '_operation_fd' in owner:
        run['_operation_fd'] = owner['_operation_fd']
    return run


def refused_attempt_state(run):
    status, terminal = checked_terminal(run, run['token'], verify_absent=True, with_terminal=True)
    if status['state'] == 'absent':
        return 'absent'
    if status['state'] != 'finished' or terminal.get('cwd', run['worktree']) != run['worktree']:
        raise ValueError(f"Earlier terminal attempt is not verified finished for run {run['id']}")
    return 'finished'


def finish_refused_attempts(conn, owner, identity, *, task_status='done'):
    # Recovery only advances the generation after verifying the refused
    # terminal was finished. Preserve a separate per-generation intent before
    # removing it, so an interruption after Herdr rm can be reconciled.
    entries = refused_attempts(conn, owner, identity, task_status=task_status)
    # Inspect the complete set before removing any terminal. An unrelated or
    # active terminal must not leave a partly processed batch by itself.
    for entry in entries:
        run = refused_attempt_run(conn, owner, identity, entry, task_status=task_status)
        saved = conn.execute('SELECT identity,closed_at FROM refused_terminal_closures WHERE run_id=? AND generation=?',
                             (run['id'], entry['generation'])).fetchone()
        if saved and saved['identity'] != json.dumps(entry, sort_keys=True):
            raise ValueError('Earlier terminal closure belongs to a different identity')
        state = refused_attempt_state(run)
        if not saved and state == 'absent':
            raise ValueError('Earlier terminal is missing before a closure intent; inspect the recorded session')
        if saved and saved['closed_at'] and state != 'absent':
            raise ValueError('Previously closed terminal attempt still exists')
    for entry in entries:
        run = refused_attempt_run(conn, owner, identity, entry, task_status=task_status)
        saved = conn.execute('SELECT * FROM refused_terminal_closures WHERE run_id=? AND generation=?',
                             (run['id'], entry['generation'])).fetchone()
        encoded = json.dumps(entry, sort_keys=True)
        if saved and saved['identity'] != encoded:
            raise ValueError('Earlier terminal closure belongs to a different identity')
        state = refused_attempt_state(run)
        if not saved and state == 'absent':
            raise ValueError('Earlier terminal is missing before a closure intent; inspect the recorded session')
        if saved and saved['closed_at']:
            if state != 'absent':
                raise ValueError('Previously closed terminal attempt still exists')
            continue
        if not saved:
            with conn:
                conn.execute('INSERT INTO refused_terminal_closures(run_id,generation,identity) VALUES (?,?,?)',
                             (run['id'], entry['generation'], encoded))
        # Recheck the registry and the terminal after recording the intent.
        run = refused_attempt_run(conn, owner, identity, entry, task_status=task_status)
        if refused_attempt_state(run) != 'absent':
            hc_action(run, 'rm')
            if refused_attempt_state(run) != 'absent':
                raise ValueError('Herdr still lists the earlier terminal attempt after removal')
        with conn:
            conn.execute('UPDATE refused_terminal_closures SET closed_at=CURRENT_TIMESTAMP WHERE run_id=? AND generation=?',
                         (run['id'], entry['generation']))
    return len(entries)


def finish_terminals(conn, run, project, identity, saved):
    terminals = [terminal_run(conn, entry, run) | {'_operation_fd': run['_operation_fd']}
                 for entry in identity['terminals']]
    if not saved['terminal_intent_at']:
        for terminal in terminals:
            if not is_closed(conn, terminal['id']):
                verify_close(conn, terminal, project)
    finish_refused_attempts(conn, run, identity)
    if not saved['terminal_intent_at']:
        with conn:
            conn.execute('BEGIN IMMEDIATE')
            ensure_closed(conn)
            conn.execute('UPDATE cook_finalizations SET terminal_intent_at=CURRENT_TIMESTAMP WHERE run_id=?',
                         (saved['run_id'],))
    for terminal in terminals:
        if is_closed(conn, terminal['id']):
            if checked_terminal(terminal, terminal['token'], verify_absent=True)['state'] != 'absent':
                raise ValueError(f"Previously closed terminal for run {terminal['id']} still exists")
            continue
        _, boundary = close_terminal(conn, terminal, project, {'legacy_boundary': None})
        with conn:
            receipt_close(conn, terminal, boundary)
    return update(conn, saved, 'terminal_closed_at=CURRENT_TIMESTAMP')


def verify_terminal_absence(conn, identity):
    owner = get_run(conn, identity['run']['id'])
    for entry in refused_attempts(conn, owner, identity):
        run = refused_attempt_run(conn, owner, identity, entry)
        saved = conn.execute('SELECT identity,closed_at FROM refused_terminal_closures WHERE run_id=? AND generation=?',
                             (run['id'], entry['generation'])).fetchone()
        if (not saved or saved['identity'] != json.dumps(entry, sort_keys=True) or not saved['closed_at']
                or refused_attempt_state(run) != 'absent'):
            raise ValueError(f"Earlier terminal absence is unverified for run {run['id']}")
    for entry in identity['terminals']:
        run = terminal_run(conn, entry, owner)
        if not is_closed(conn, run['id']) or checked_terminal(run, run['token'], verify_absent=True)['state'] != 'absent':
            raise ValueError(f"Terminal absence is unverified for run {run['id']}")


def finish(conn, db, run, identity, saved, args):
    if json.loads(saved['identity']) != identity:
        raise ValueError('Finalization belongs to a different Cook or launch identity')
    if saved['integrated_at'] and (saved['source_commit'], saved['target_after']) != (
            args.source_commit, args.target_after):
        raise ValueError('Retry with the already confirmed source and target commits')
    if run['task_status'] != 'done':
        raise ValueError('Mark the explicitly accepted and integrated task done before finalization')
    project, worktree = identity['run']['checkout'], run['worktree']
    for path in (Path(worktree), Path(identity['admin'][0])):
        if path.resolve() != path:
            raise ValueError('Managed checkout or administrative path is redirected')
    cache_run = run | {'id': identity['origin_run_id']}
    cache, path = read_cache(conn, cache_run['id']), location(db, cache_run)
    absent = removal_verified(project, identity)
    if absent and not saved['removal_intent_at']:
        raise ValueError('Worktree disappeared before a removal intent was recorded')
    tip = confirm_integration(saved, run, identity, args.source_commit, args.target_after, absent=absent)
    if not saved['integrated_at']:
        saved = update(conn, saved, 'source_commit=?,target_after=?,integrated_at=CURRENT_TIMESTAMP',
                       args.source_commit, args.target_after)
    retain = retained_worktree(conn, worktree)
    if retain:
        if absent or saved['terminal_intent_at'] or saved['removal_intent_at'] or saved['cache_intent_at']:
            raise ValueError('Retained worktree has an earlier removal or closure in progress')
        no_pending_reviews(conn, run['id'])
        for entry in identity['terminals']:
            terminal = terminal_run(conn, entry, run)
            if not is_closed(conn, terminal['id']):
                verify_close(conn, terminal, project)
        current = get_run(conn, run['id'])
        if current['task_status'] != 'done' or managed_identity(conn, current, select_checkout(conn, current)) != identity:
            raise ValueError('Task or Cook identity changed before retained finalization')
        confirm_integration(saved, run, identity, args.source_commit, args.target_after, absent=False)
    deploy_integrated_branch(conn, db, run, saved['target'], args.target_after, tip)
    if not absent:
        preview_withdrawn(db, run['project_id'], run['task_id'], request=True)
    if retain:
        with conn:
            conn.execute('''UPDATE cook_finalizations SET retained_at=CURRENT_TIMESTAMP,
                completed_at=CURRENT_TIMESTAMP, problem=NULL, problem_at=NULL WHERE run_id=?''', (run['id'],))
        return
    if not absent:
        retained = verify_clean_tree(project, worktree, identity, tip, args.source_commit)
    verify(cache, path, pending=bool(saved['cache_intent_at']))
    if not saved['terminal_closed_at']:
        saved = finish_terminals(conn, run, project, identity, saved)
    else:
        # An older interrupted finalization may already have closed the
        # current terminals before per-generation receipts were introduced.
        finish_refused_attempts(conn, run, identity)
    if not saved['worktree_removed_at']:
        if not saved['removal_intent_at']:
            saved = update(conn, saved, 'removal_intent_at=CURRENT_TIMESTAMP')
        if not absent:
            fd = run['_operation_fd']
            tip = target_tip(project, saved['target'])
            with pinned_refs(project, {saved['target']: tip, **retained}, fd) as ref_fd:
                confirm_integration(saved, run, identity, args.source_commit, args.target_after, absent=False)
                if verify_clean_tree(project, worktree, identity, tip, args.source_commit) != retained:
                    raise ValueError('Cook history or retained refs changed before removal')
                verify_terminal_absence(conn, identity)
                verify(cache, path)
                saved = update(conn, saved, 'removal_target_tip=?', tip)
                current = get_run(conn, run['id'])
                if current['task_status'] != 'done' or managed_identity(
                        conn, current, select_checkout(conn, current)) != identity:
                    raise ValueError('Task or Cook identity changed before removal')
                if oid(worktree, 'HEAD') != args.source_commit:
                    raise ValueError('Cook HEAD changed before removal')
                remove_worktree(project, worktree, discarded=False, pass_fds=(fd, ref_fd))
                if not removal_verified(project, identity):
                    raise ValueError('Git still lists the worktree after removal')
        saved = update(conn, saved, 'worktree_removed_at=CURRENT_TIMESTAMP')
    if not saved['cache_removed_at']:
        if not saved['cache_intent_at']:
            verify(cache, path)
            saved = update(conn, saved, 'cache_intent_at=CURRENT_TIMESTAMP')
        if cache:
            verify_terminal_absence(conn, identity)
        verify(cache, path, pending=True, delete=True)
        saved = update(conn, saved, 'cache_removed_at=CURRENT_TIMESTAMP')
    # Record the lifecycle boundary with completion. Legacy lookups can then
    # reconcile the removed path without confusing it with a later launch.
    with conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS removed_worktrees (
            run_id INTEGER PRIMARY KEY REFERENCES cook_runs(id), worktree TEXT NOT NULL,
            removed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
        install_operation_fences(conn)
        conn.execute('INSERT INTO removed_worktrees(run_id,worktree) VALUES (?,?)', (run['id'], worktree))
        conn.execute("""UPDATE cook_finalizations SET completed_at=CURRENT_TIMESTAMP,problem=NULL,problem_at=NULL
                        WHERE run_id=?""", (run['id'],))


def run_command(db, args):
    if args.command == 'finalization-status':
        with closing(open_registry(db, write=False)) as conn:
            run = get_run(conn, args.run_id)
            select_checkout(conn, run)
            return show(run, receipt(conn, args.run_id)), 0
    with closing(open_registry(db)) as conn:
        conn.execute('PRAGMA foreign_keys=ON')
        run = get_run(conn, args.run_id)
        with task_lock(db, run['task_id']) as fd:
            if fd is None:
                return {**show(run, receipt(conn, run['id'])), 'state': 'busy',
                        'reason': 'Another operation is active for this task'}, 1
            run = get_run(conn, args.run_id)
            run['_operation_fd'] = fd
            migrate(conn)
            saved = receipt(conn, run['id'])
            try:
                project = select_checkout(conn, run)
                if args.command == 'finalize' and not saved:
                    raise ValueError('Record explicit acceptance with cook_authorize before finalization')
                if saved and saved['completed_at'] and args.command == 'finalize':
                    if (args.source_commit, args.target_after) != (saved['source_commit'], saved['target_after']):
                        raise ValueError('This Cook run was finalized for a different integration')
                    if not saved['retained_at']:
                        finish_refused_attempts(conn, run, json.loads(saved['identity']))
                    return show(run, saved), 0
                if saved and saved['completed_at'] and args.command == 'authorize':
                    authorize(conn, run, json.loads(saved['identity']), args)
                    return show(run, saved), 0
                identity = managed_identity(conn, run, project)
                if args.command in CACHE_COMMANDS:
                    if (saved and saved['integrated_at']) or is_closed(conn, run['id']):
                        raise ValueError('Cache administration is closed for this Cook run')
                    verify_managed_tree(project, run['worktree'], identity)
                    cache_run = run | {'id': identity['origin_run_id']}
                    return manage(conn, db, cache_run, args.command, fd, recipe=getattr(args, 'recipe', None),
                                  argv=getattr(args, 'argv', None), approval=getattr(args, 'approval', None)), 0
                if args.command == 'authorize':
                    authorize(conn, run, identity, args)
                else:
                    finish(conn, db, run, identity, saved, args)
                return show(run, receipt(conn, run['id'])), 0
            except ERRORS as error:
                reason = refusal_reason(error)
                if saved and not saved['completed_at'] and args.command == 'finalize':
                    try:
                        saved = update(conn, saved, 'problem=?,problem_at=CURRENT_TIMESTAMP', reason[:4000])
                    except sqlite3.Error:
                        # Keep the last committed phase and expose the failed write.
                        reason += '; could not save finalization problem'
                return {**show(run, saved), 'state': 'blocked', 'reason': reason}, 1
