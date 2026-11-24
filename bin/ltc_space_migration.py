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


def attach_mail(conn, db):
    import stat
    from ltc_mail_client import storage_path
    from ltc_message_broker import APPLICATION_ID, VERSION, digest, private

    directory = storage_path(db)
    path = directory / 'messages.sqlite'
    private(directory, stat.S_ISDIR, 0o077)
    private(path, stat.S_ISREG, 0o077)
    if path.lstat().st_nlink != 1:
        raise ValueError('Mailbox storage is unsafe')
    conn.execute('ATTACH DATABASE ? AS migration_mail', (path.as_uri() + '?mode=rw',))
    if (conn.execute('PRAGMA migration_mail.application_id').fetchone()[0],
            conn.execute('PRAGMA migration_mail.user_version').fetchone()[0]) != (APPLICATION_ID, VERSION):
        raise ValueError('Mailbox schema is unavailable')
    token = conn.execute('SELECT token FROM registry_identity WHERE id=1').fetchone()[0]
    row = conn.execute('SELECT identity_hash FROM migration_mail.registry_binding WHERE id=1').fetchone()
    if not row or row[0] != digest(token):
        raise ValueError('Mailbox registry identity is unavailable')


def review_setup(conn):
    conn.execute('''CREATE TABLE IF NOT EXISTS migration_reviews (
        predecessor INTEGER PRIMARY KEY, fingerprint TEXT NOT NULL, chef TEXT NOT NULL,
        session TEXT NOT NULL, space TEXT NOT NULL, next_offset INTEGER NOT NULL,
        total INTEGER NOT NULL, confirmed INTEGER NOT NULL DEFAULT 0)''')


def review_snapshot(conn, run):
    import hashlib
    import json
    import time

    ids = []
    current = run['id']
    child = None
    while current is not None:
        if current in ids:
            raise ValueError('Invalid predecessor lineage')
        row = conn.execute('SELECT * FROM cook_runs WHERE id=?', (current,)).fetchone()
        if not row or any(row[k] != run[k] for k in ('project_id', 'task_id', 'worktree')):
            raise ValueError('Invalid predecessor lineage')
        previous = dict(row)
        if child is not None and previous['space'] != child['space'] and not valid_edge(conn, previous, child):
            raise ValueError('Predecessor Space migration is unverified')
        ids.append(current)
        child = previous
        current = row['resumed_from']
    addresses = ['cook:' + str(i) for i in ids]
    placeholders = ','.join('?' for _ in addresses)
    if conn.execute(f'''SELECT 1 FROM migration_mail.approvals
        WHERE (sender IN ({placeholders}) OR recipient IN ({placeholders}))
        AND used=0 AND expires>? LIMIT 1''', (*addresses, *addresses, int(time.time()))).fetchone():
        raise ValueError('An uninspectable active approval must be resolved before migration review')
    entries = []
    for table, columns in (
            ('messages', 'sequence,id,sender,recipient,request_key,kind,body,approval_id,queued_at,attempts,lease_hash,lease_generation,lease_until,acknowledged_at'),
            ('approvals', 'id,sender,recipient,request_key,payload_hash,expires,used')):
        rows = conn.execute(f'SELECT {columns} FROM migration_mail.{table} WHERE sender IN ({placeholders}) OR recipient IN ({placeholders}) ORDER BY 1', addresses * 2)
        entries.extend({'type': table, 'record': dict(row)} for row in rows)
    marks = ','.join('?' for _ in ids)
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    for table in ('cook_finalizations', 'finalization_acceptance_history', 'managed_cache_uses'):
        if table in tables:
            rows = conn.execute(f'SELECT * FROM {table} WHERE run_id IN ({marks}) ORDER BY run_id', ids)
            entries.extend({'type': table, 'record': dict(row)} for row in rows)
    data = json.dumps({'lineage': ids, 'entries': entries}, sort_keys=True, ensure_ascii=False, separators=(',', ':'))
    fingerprint = hashlib.sha256(data.encode()).hexdigest()
    for entry in entries:
        record = entry['record']
        if entry['type'] == 'messages':
            record.pop('lease_hash', None)
        elif entry['type'] == 'cook_finalizations':
            record.pop('identity', None)
        elif entry['type'] == 'finalization_acceptance_history':
            evidence = json.loads(record['evidence'])
            if not isinstance(evidence, dict):
                raise ValueError('Authorization evidence is malformed')
            evidence.pop('identity', None)
            record['evidence'] = evidence
    pages = []
    for index, entry in enumerate(entries):
        encoded = json.dumps(entry, ensure_ascii=False)
        if len(encoded) <= 50000:
            pages.append(entry)
        else:
            chunks = [encoded[i:i + 6000] for i in range(0, len(encoded), 6000)]
            pages.extend({'type': 'record_fragment', 'record_index': index, 'fragment_index': i,
                          'fragment_count': len(chunks), 'json_fragment': chunk}
                         for i, chunk in enumerate(chunks))
    return fingerprint, pages


def review_page(conn, run, binding, offset):
    fingerprint, entries = review_snapshot(conn, run)
    saved = conn.execute('SELECT * FROM migration_reviews WHERE predecessor=?', (run['id'],)).fetchone()
    if offset == 0:
        conn.execute('''INSERT OR REPLACE INTO migration_reviews VALUES (?,?,?,?,?,?,?,0)''',
                     (run['id'], fingerprint, binding[0], binding[1], binding[2], 0, len(entries)))
    elif (not saved or saved['fingerprint'] != fingerprint or saved['next_offset'] != offset
          or (saved['chef'], saved['session'], saved['space']) != binding[:3]):
        raise ValueError('Review snapshot changed; restart inspection')
    next_offset = min(offset + 1, len(entries))
    conn.execute('UPDATE migration_reviews SET next_offset=? WHERE predecessor=?', (next_offset, run['id']))
    return {'fingerprint': fingerprint, 'entries': entries[offset:next_offset], 'next_offset': next_offset,
            'total': len(entries), 'complete': next_offset == len(entries)}


def confirm_review(conn, run, binding, fingerprint):
    current, entries = review_snapshot(conn, run)
    saved = conn.execute('SELECT * FROM migration_reviews WHERE predecessor=?', (run['id'],)).fetchone()
    if (not saved or fingerprint != current or saved['fingerprint'] != current
            or saved['next_offset'] != len(entries) or saved['total'] != len(entries)
            or (saved['chef'], saved['session'], saved['space']) != binding[:3]):
        raise ValueError('Review is incomplete or changed; restart inspection')
    conn.execute('UPDATE migration_reviews SET confirmed=1 WHERE predecessor=?', (run['id'],))


def require_review(conn, run, binding):
    fingerprint, entries = review_snapshot(conn, run)
    saved = conn.execute('SELECT * FROM migration_reviews WHERE predecessor=?', (run['id'],)).fetchone()
    if (not saved or not saved['confirmed'] or saved['fingerprint'] != fingerprint
            or saved['total'] != len(entries)
            or (saved['chef'], saved['session'], saved['space']) != binding[:3]):
        raise ValueError('Migration review is absent or changed; inspect and confirm again')
