"""Fence registry mutations that could invalidate a pending Cook operation."""


def has_table(conn, name):
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def columns(conn, name):
    return {row[1] for row in conn.execute(f'PRAGMA table_info({name})')}


def install(conn):
    if not has_table(conn, 'cleanup_intents'):
        return
    if not conn.execute('SELECT 1 FROM cleanup_intents LIMIT 1').fetchone():
        return
    # Replacing triggers must be atomic even when a caller is in autocommit.
    conn.execute('SAVEPOINT ltc_operation_fence_setup')
    try:
        _install(conn)
        conn.execute('RELEASE ltc_operation_fence_setup')
    except BaseException:
        conn.execute('ROLLBACK TO ltc_operation_fence_setup')
        conn.execute('RELEASE ltc_operation_fence_setup')
        raise


def _install(conn):
    """Install scoped guards inside the caller's registry write transaction.

    The intent is the durable fence: unrelated tasks may still write while an
    external operation is running. A failed or interrupted operation retains
    its fence until it is reconciled or explicitly cancelled.
    """
    if not has_table(conn, 'cleanup_intents'):
        return

    def affected_task(expression):
        return f'''EXISTS (SELECT 1 FROM cleanup_intents i JOIN cook_runs owner ON owner.id=i.run_id
                          WHERE owner.task_id={expression})'''

    def affected_run(expression):
        return f'''EXISTS (SELECT 1 FROM cleanup_intents i
                    JOIN cook_runs owner ON owner.id=i.run_id
                    JOIN cook_runs candidate ON candidate.id={expression}
                    WHERE owner.task_id=candidate.task_id OR owner.worktree=candidate.worktree)'''

    def trigger(name, table, event, condition, *, body=None):
        full_name = f'ltc_operation_guard_{name}'
        body = body or "SELECT RAISE(ABORT, 'LetThemCook operation pending for this task');"
        definition = f'''CREATE TRIGGER {full_name} BEFORE {event} ON {table}
            WHEN {condition} BEGIN {body} END'''
        existing = conn.execute("SELECT sql FROM sqlite_master WHERE type='trigger' AND name=?", (full_name,)).fetchone()
        if existing and existing[0] == definition:
            return
        conn.execute(f'DROP TRIGGER IF EXISTS {full_name}')
        conn.execute(definition)

    if has_table(conn, 'tasks'):
        task_columns = columns(conn, 'tasks')
        fields = task_columns & {'id', 'status', 'project_id', 'member_id'}
        # An older schema may add member_id while an intent is pending. Until
        # that migration has run, conservatively fence all updates to the task.
        changed = ('1' if 'member_id' not in task_columns else
                   ' OR '.join(f'OLD.{field} IS NOT NEW.{field}' for field in sorted(fields)))
        if changed:
            trigger('task_update', 'tasks', 'UPDATE', f'({changed}) AND {affected_task("OLD.id")}')
        trigger('task_delete', 'tasks', 'DELETE', affected_task('OLD.id'))
        # INSERT OR REPLACE can replace an existing row without firing a
        # DELETE trigger when recursive triggers are disabled.
        trigger('task_replace', 'tasks', 'INSERT', affected_task('NEW.id'))
    if has_table(conn, 'projects'):
        fields = columns(conn, 'projects') & {'id', 'name', 'path', 'space'}
        changed = ' OR '.join(f'OLD.{field} IS NOT NEW.{field}' for field in sorted(fields))
        affected = '''EXISTS (SELECT 1 FROM cleanup_intents i JOIN cook_runs r ON r.id=i.run_id
                             WHERE r.project_id=OLD.id)'''
        if changed:
            trigger('project_update', 'projects', 'UPDATE', f'({changed}) AND {affected}')
        trigger('project_delete', 'projects', 'DELETE', affected)
        project_columns = columns(conn, 'projects')
        keys = ['p.id IS NEW.id', 'p.name IS NEW.name', 'p.path IS NEW.path']
        if 'space' in project_columns:
            keys.append('(NEW.space IS NOT NULL AND p.space IS NEW.space)')
        trigger('project_replace', 'projects', 'INSERT', '''EXISTS (
            SELECT 1 FROM cleanup_intents i JOIN cook_runs r ON r.id=i.run_id
            JOIN projects p ON p.id=r.project_id WHERE ''' + ' OR '.join(keys) + ')')
    if has_table(conn, 'cook_runs'):
        scope = '''EXISTS (SELECT 1 FROM cleanup_intents i JOIN cook_runs owner ON owner.id=i.run_id
                           WHERE owner.id=OLD.id OR owner.task_id=OLD.task_id OR owner.worktree=OLD.worktree)'''
        trigger('run_update', 'cook_runs', 'UPDATE', f'({scope}) OR ({scope.replace("OLD.", "NEW.")})')
        trigger('run_delete', 'cook_runs', 'DELETE', scope)
        trigger('run_insert', 'cook_runs', 'INSERT', scope.replace('OLD.', 'NEW.'))
    for table in ('cook_launches', 'cook_start_attempts', 'worktree_origins', 'closed_runs',
                  'removed_worktrees', 'pending_closes', 'cook_finalizations', 'managed_caches'):
        if has_table(conn, table):
            for event, alias in (('INSERT', 'NEW'), ('UPDATE', 'OLD'), ('DELETE', 'OLD')):
                scope = affected_run(f'{alias}.run_id')
                if event == 'UPDATE':
                    scope = f'({scope}) OR ({affected_run("NEW.run_id")})'
                if table in ('removed_worktrees', 'pending_closes') and 'worktree' in columns(conn, table):
                    worktree_scope = '''EXISTS (SELECT 1 FROM cleanup_intents i
                        JOIN cook_runs owner ON owner.id=i.run_id WHERE owner.worktree=NEW.worktree)'''
                    if event in ('INSERT', 'UPDATE'):
                        scope = f'({scope}) OR ({worktree_scope})'
                trigger(f'{table}_{event.lower()}', table, event, scope)
    if has_table(conn, 'cook_reports'):
        permit = ('''EXISTS (SELECT 1 FROM operation_report_permits p WHERE p.run_id=NEW.run_id
                    AND p.outcome=NEW.outcome AND p.validation=NEW.validation AND p.review_url=NEW.review_url)'''
                  if has_table(conn, 'operation_report_permits') else '0')
        scope = affected_run('NEW.run_id')
        replaced = affected_run('(SELECT run_id FROM cook_reports WHERE id=NEW.id)')
        trigger('report_insert', 'cook_reports', 'INSERT', f'(({scope}) OR ({replaced})) AND NOT ({permit})')
        scope = affected_run('OLD.run_id')
        changed = ' OR '.join(f'OLD.{field} IS NOT NEW.{field}' for field in
                              ('id', 'run_id', 'outcome', 'validation', 'review_url', 'created_at'))
        trigger('report_update', 'cook_reports', 'UPDATE',
                f'({changed}) AND (({scope}) OR ({affected_run("NEW.run_id")}))')
        trigger('report_delete', 'cook_reports', 'DELETE', scope)
    if has_table(conn, 'cleanup_reports') and has_table(conn, 'cook_reports'):
        report_run = '(SELECT run_id FROM cook_reports WHERE id=NEW.report_id)'
        permit = ('''EXISTS (SELECT 1 FROM cook_reports r JOIN operation_report_permits p
                    ON p.run_id=r.run_id AND p.outcome=r.outcome AND p.validation=r.validation
                    AND p.review_url=r.review_url WHERE r.id=NEW.report_id)'''
                  if has_table(conn, 'operation_report_permits') else '0')
        trigger('cleanup_report_insert', 'cleanup_reports', 'INSERT',
                f'({affected_run(report_run)}) AND NOT ({permit})')
        trigger('cleanup_report_delete', 'cleanup_reports', 'DELETE',
                affected_run('(SELECT run_id FROM cook_reports WHERE id=OLD.report_id)'))
        trigger('cleanup_report_update', 'cleanup_reports', 'UPDATE',
                f'({affected_run("(SELECT run_id FROM cook_reports WHERE id=OLD.report_id)")}) OR '
                f'({affected_run(report_run)})')
    if has_table(conn, 'registry_identity'):
        for event in ('UPDATE', 'DELETE'):
            trigger(f'registry_{event.lower()}', 'registry_identity', event, 'EXISTS (SELECT 1 FROM cleanup_intents)')
        # Older initializers use INSERT OR IGNORE with a fresh random token.
        # IGNORE the attempted replacement while a fence is held so those
        # readers keep working without permitting the token to change.
        trigger('registry_replace', 'registry_identity', 'INSERT',
                'NEW.id=1 AND EXISTS (SELECT 1 FROM cleanup_intents)',
                body="""SELECT CASE WHEN EXISTS (SELECT 1 FROM registry_identity WHERE id=1)
                    THEN RAISE(IGNORE) ELSE RAISE(ABORT, 'LetThemCook operation pending for this task') END;""")
    if has_table(conn, 'project_members') and 'member_id' in columns(conn, 'cook_runs'):
        affected = '''EXISTS (SELECT 1 FROM cleanup_intents i JOIN cook_runs r ON r.id=i.run_id
                             WHERE r.member_id=OLD.id)'''
        incoming = '''EXISTS (SELECT 1 FROM cleanup_intents i JOIN cook_runs r ON r.id=i.run_id
                             WHERE r.member_id IS NULL AND r.project_id=NEW.project_id)'''
        trigger('member_update', 'project_members', 'UPDATE', f'({affected}) OR ({incoming})')
        trigger('member_delete', 'project_members', 'DELETE', affected)
        member_columns = columns(conn, 'project_members')
        keys = ['m.id IS NEW.id']
        if {'project_id', 'name'} <= member_columns:
            keys.append('(m.project_id IS NEW.project_id AND m.name IS NEW.name)')
        for key in ('path', 'common_dir'):
            if key in member_columns:
                keys.append(f'm.{key} IS NEW.{key}')
        trigger('member_replace', 'project_members', 'INSERT', f'({incoming}) OR ' + '''EXISTS (
            SELECT 1 FROM cleanup_intents i JOIN cook_runs r ON r.id=i.run_id
            JOIN project_members m ON m.id=r.member_id WHERE ''' + ' OR '.join(keys) + ')')
    if has_table(conn, 'lavish_owners'):
        for event, alias in (('INSERT', 'NEW'), ('UPDATE', 'OLD'), ('DELETE', 'OLD')):
            scope = affected_run(f'{alias}.run_id')
            if event == 'UPDATE':
                scope = f'({scope}) OR ({affected_run("NEW.run_id")})'
            elif event == 'INSERT':
                scope = f'({scope}) OR ({affected_run("(SELECT run_id FROM lavish_owners WHERE review=NEW.review)")})'
            trigger(f'lavish_owner_{event.lower()}', 'lavish_owners', event, scope)
        if has_table(conn, 'lavish_batches'):
            new_scope = affected_run('(SELECT run_id FROM lavish_owners WHERE review=NEW.review)')
            condition = new_scope
            if 'id' in columns(conn, 'lavish_batches'):
                old_scope = affected_run('''(SELECT o.run_id FROM lavish_batches b
                    JOIN lavish_owners o ON o.review=b.review WHERE b.id=NEW.id)''')
                condition = f'({new_scope}) OR ({old_scope})'
            trigger('lavish_batch_insert', 'lavish_batches', 'INSERT', condition)
            old_scope = affected_run('(SELECT run_id FROM lavish_owners WHERE review=OLD.review)')
            trigger('lavish_batch_delete', 'lavish_batches', 'DELETE', old_scope)
            if 'ack_at' in columns(conn, 'lavish_batches'):
                trigger('lavish_batch_reopen', 'lavish_batches', 'UPDATE',
                        f"(OLD.review IS NOT NEW.review OR (OLD.ack_at IS NOT NULL AND NEW.ack_at IS NULL)) AND (({old_scope}) OR ({new_scope}))")
        if has_table(conn, 'lavish_listeners'):
            for event, alias in (('INSERT', 'NEW'), ('UPDATE', 'OLD'), ('DELETE', 'OLD')):
                condition = affected_run(f'(SELECT run_id FROM lavish_owners WHERE review={alias}.review)')
                if event == 'UPDATE':
                    condition = f'({condition}) OR ({affected_run("(SELECT run_id FROM lavish_owners WHERE review=NEW.review)")})'
                trigger(f'lavish_listener_{event.lower()}', 'lavish_listeners', event, condition)
        if has_table(conn, 'lavish_reviews'):
            condition = affected_run('(SELECT run_id FROM lavish_owners WHERE review=OLD.id)')
            trigger('lavish_review_reopen', 'lavish_reviews', 'UPDATE',
                    f"(OLD.id IS NOT NEW.id OR OLD.project_id IS NOT NEW.project_id OR "
                    f"OLD.member_id IS NOT NEW.member_id OR (OLD.phase='ended' AND NEW.phase!='ended')) AND {condition}")
            trigger('lavish_review_delete', 'lavish_reviews', 'DELETE', condition)
            trigger('lavish_review_replace', 'lavish_reviews', 'INSERT',
                    affected_run('(SELECT run_id FROM lavish_owners WHERE review=NEW.id)'))
