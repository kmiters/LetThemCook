"""Evidence for an explicitly verified Cook successor in another Space."""


def setup(conn):
    conn.execute('''CREATE TABLE IF NOT EXISTS cook_space_migrations (
        successor INTEGER PRIMARY KEY REFERENCES cook_runs(id),
        predecessor INTEGER NOT NULL UNIQUE REFERENCES cook_runs(id),
        old_space TEXT NOT NULL, new_space TEXT NOT NULL,
        project_id INTEGER NOT NULL, task_id INTEGER NOT NULL, member_id INTEGER,
        worktree TEXT NOT NULL, base TEXT NOT NULL, session TEXT NOT NULL,
        predecessor_delivery TEXT NOT NULL, successor_delivery TEXT NOT NULL,
        repository TEXT NOT NULL, git_admin TEXT NOT NULL, git_tree TEXT NOT NULL,
        chef TEXT NOT NULL, note TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)''')


def record(conn, previous, successor, old_launch, new_launch, chef):
    conn.execute('''INSERT INTO cook_space_migrations
        (successor, predecessor, old_space, new_space, project_id, task_id, member_id,
         worktree, base, session, predecessor_delivery, successor_delivery,
         repository, git_admin, git_tree, chef, note)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
        (successor['id'], previous['id'], previous['space'], successor['space'],
         previous['project_id'], previous['task_id'], previous['member_id'], previous['worktree'],
         previous['base'], previous['hc_session'], old_launch['delivery'], new_launch['delivery'],
         old_launch['repository'], old_launch['git_admin'], old_launch['git_tree'], chef,
         'Resume after project Space reassignment'))


def valid_edge(conn, previous, successor):
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='cook_space_migrations'").fetchone():
        return False
    row = conn.execute('SELECT * FROM cook_space_migrations WHERE successor=? AND predecessor=?',
                       (successor['id'], previous['id'])).fetchone()
    if not row:
        return False
    row = dict(row)
    old = conn.execute('SELECT * FROM cook_launches WHERE run_id=?', (previous['id'],)).fetchone()
    new = conn.execute('SELECT * FROM cook_launches WHERE run_id=?', (successor['id'],)).fetchone()
    if not old or not new:
        return False
    old, new = dict(old), dict(new)
    same = ('project_id', 'task_id', 'member_id', 'worktree', 'base', 'hc_session')
    return (previous['space'] != successor['space'] and successor['resumed_from'] == previous['id']
            and all(previous.get(k) == successor.get(k) for k in same)
            and row['old_space'] == previous['space'] and row['new_space'] == successor['space']
            and all(row[k] == previous.get(k) for k in ('project_id', 'task_id', 'member_id', 'worktree', 'base'))
            and row['session'] == previous['hc_session'] and bool(row['chef']) and bool(row['note'].strip())
            and row['predecessor_delivery'] == old['delivery'] and row['successor_delivery'] == new['delivery']
            and old['ack_at'] is not None and not old['blocked']
            and all(row[k] == old[k] == new[k] for k in ('repository', 'git_admin', 'git_tree')))


def report_ancestors(conn, project):
    """Return historical runs reachable through verified, same-task succession."""
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='cook_space_migrations'").fetchone():
        return set()
    current = [dict(row) for row in conn.execute('''SELECT r.* FROM cook_runs r JOIN projects p ON p.id=r.project_id
        WHERE p.id=? AND r.space=p.space''', (project,))]
    reachable = set()
    for child in current:
        seen = {child['id']}
        while child.get('resumed_from'):
            row = conn.execute('SELECT * FROM cook_runs WHERE id=?', (child['resumed_from'],)).fetchone()
            if not row:
                break
            previous = dict(row)
            keys = ('project_id', 'task_id', 'member_id', 'worktree', 'base', 'hc_session')
            if previous['id'] in seen or any(previous.get(k) != child.get(k) for k in keys):
                break
            if previous['space'] != child['space'] and not valid_edge(conn, previous, child):
                break
            reachable.add(previous['id'])
            seen.add(previous['id'])
            child = previous
    return reachable


def retained_worktree(conn, worktree):
    """A migration preserves the worktree until a future explicit release exists."""
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='cook_space_migrations'").fetchone():
        return False
    return conn.execute('SELECT 1 FROM cook_space_migrations WHERE worktree=? LIMIT 1', (worktree,)).fetchone() is not None


def no_pending_removal(conn, run_id):
    """Never create a successor while an older destructive operation is unresolved."""
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    lineage = '''WITH RECURSIVE lineage(id) AS (
        SELECT ? UNION SELECT r.resumed_from FROM cook_runs r JOIN lineage l ON r.id=l.id
        WHERE r.resumed_from IS NOT NULL) '''
    if 'cleanup_intents' in tables and conn.execute(lineage + '''SELECT 1 FROM cleanup_intents
        WHERE run_id IN (SELECT id FROM lineage) LIMIT 1''', (run_id,)).fetchone():
        raise ValueError('An earlier cleanup or close is unresolved; inspect it before migration')
    if 'cook_finalizations' in tables and conn.execute(lineage + '''SELECT 1 FROM cook_finalizations
        WHERE run_id IN (SELECT id FROM lineage) AND
        (terminal_intent_at IS NOT NULL OR removal_intent_at IS NOT NULL OR cache_intent_at IS NOT NULL)
        LIMIT 1''', (run_id,)).fetchone():
        raise ValueError('An earlier finalization is closing resources; inspect it before migration')


def no_pending_reviews(conn, run_id):
    """Do not strand an ancestor's review or feedback in its original Space."""
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if 'lavish_owners' not in tables:
        return
    lineage = '''WITH RECURSIVE lineage(id) AS (
        SELECT ? UNION SELECT r.resumed_from FROM cook_runs r JOIN lineage l ON r.id=l.id
        WHERE r.resumed_from IS NOT NULL) '''
    if 'lavish_reviews' not in tables or 'lavish_batches' not in tables:
        raise ValueError('Managed review records are incomplete; inspect before migration')
    if conn.execute(lineage + '''SELECT 1 FROM lavish_owners o LEFT JOIN lavish_reviews r ON r.id=o.review
        WHERE o.run_id IN (SELECT id FROM lineage) AND (r.id IS NULL OR r.phase!='ended') LIMIT 1''', (run_id,)).fetchone():
        raise ValueError('An earlier Cook has an unfinished managed review; preserve and resolve it before migration')
    if conn.execute(lineage + '''SELECT 1 FROM lavish_owners o JOIN lavish_batches b ON b.review=o.review
        WHERE o.run_id IN (SELECT id FROM lineage) AND b.ack_at IS NULL LIMIT 1''', (run_id,)).fetchone():
        raise ValueError('An earlier Cook has unacknowledged review feedback; preserve it before migration')
    if 'lavish_listeners' in tables and conn.execute(lineage + '''SELECT 1 FROM lavish_owners o
        JOIN lavish_listeners l ON l.review=o.review WHERE o.run_id IN (SELECT id FROM lineage)
        AND l.state NOT IN ('finished','failed') LIMIT 1''', (run_id,)).fetchone():
        raise ValueError('An earlier managed review receiver is still active or unverified')
