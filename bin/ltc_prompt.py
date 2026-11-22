"""Load role instructions and the shared user rules for agent launches."""
from hashlib import sha256
from pathlib import Path

from ltc_registry import BRIEF_FIELDS, cleanup_report_condition, format_task, has_reports

ROLES = ('generic', 'designer', 'developer', 'reviewer')
PROMPTS = Path(__file__).resolve().parent.parent / 'prompts'
SHORT = PROMPTS / 'short-v1'


def with_user_rules(instructions):
    rules = (PROMPTS / 'user-rules.md').read_text(encoding='utf-8').strip()
    if not rules:
        raise ValueError('The installation user rules are empty')
    return instructions.rstrip() + '\n\n' + rules


def chef_instructions(*, short=False, role='Chef'):
    base = short_instructions('chef') if short else (PROMPTS / 'chef.md').read_text(encoding='utf-8')
    if role == 'Boss':
        base = (PROMPTS / 'boss.md').read_text(encoding='utf-8').rstrip() + '\n\n' + base
    return with_user_rules(base)


def short_instructions(role):
    guide = (SHORT / 'events.md').read_bytes()
    return ('\n\n'.join((SHORT / name).read_text(encoding='utf-8').strip()
                       for name in ('shared.md', role + '.md'))
            + '\n\nEvent guide: prompts/short-v1/events.md in the assigned installation.'
            + '\nEvent guide SHA-256: ' + sha256(guide).hexdigest())


def cook_instructions(config, config_dir, role, *, short=False):
    if role not in ROLES:
        raise ValueError(f'Unknown Cook role {role!r}')
    prompts = config['prompts']
    base_path = config_dir / prompts['cook']
    if short and base_path.resolve(strict=True) != PROMPTS / 'cook.md':
        raise ValueError('short-v1 requires the shipped Cook base path')
    base = short_instructions('cook') if short else base_path.read_text(encoding='utf-8')
    if role == 'generic':
        return with_user_rules(base)
    roles = prompts.get('roles', {})
    if not isinstance(roles, dict):
        raise ValueError('prompts.roles must be an object')
    path = roles.get(role, str(PROMPTS / f'cook-{role}.md'))
    if not isinstance(path, str) or not path.strip():
        raise ValueError(f'prompts.roles.{role} must be a file path')
    specialist = (config_dir / path).read_text(encoding='utf-8')
    return with_user_rules(base.rstrip() + '\n\n' + specialist)


def short_brief(task):
    brief = task.get('brief') or {}
    missing = [key for key in BRIEF_FIELDS if not (brief.get(key) or '').strip()]
    text = format_task(task)
    if missing:
        text += '\n\nMissing structured fields: ' + ', '.join(missing)
    return text


def brief_hash(brief):
    return sha256(brief.encode('utf-8')).hexdigest()


def previous_short_brief(conn, run_id):
    exists = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='short_prompt_runs'").fetchone()
    if exists:
        row = conn.execute('SELECT brief_hash FROM short_prompt_runs WHERE run_id=?', (run_id,)).fetchone()
        if row:
            return row[0]
    return None


def record_short_brief(conn, run_id, brief):
    conn.execute('''CREATE TABLE IF NOT EXISTS short_prompt_runs (
        run_id INTEGER PRIMARY KEY REFERENCES cook_runs(id), brief_hash TEXT NOT NULL)''')
    conn.execute('INSERT INTO short_prompt_runs VALUES (?,?)', (run_id, brief_hash(brief)))


def short_recovery_context(conn, run_id, brief, previous_hash):
    report = None
    if has_reports(conn):
        report = conn.execute(f'''WITH RECURSIVE lineage AS (
            SELECT id, resumed_from, project_id, task_id, worktree, member_id FROM cook_runs WHERE id=?
            UNION ALL
            SELECT r.id, r.resumed_from, r.project_id, r.task_id, r.worktree, r.member_id
            FROM cook_runs r JOIN lineage next ON r.id=next.resumed_from AND r.id<next.id
            AND r.project_id=next.project_id AND r.task_id=next.task_id
            AND r.worktree=next.worktree AND r.member_id IS next.member_id
        )
        SELECT item.id, item.run_id FROM cook_reports item JOIN lineage ON lineage.id=item.run_id
        WHERE NOT ({cleanup_report_condition(conn)}) ORDER BY item.run_id DESC, item.id DESC LIMIT 1''',
                              (run_id,)).fetchone()
    status = 'unchanged' if previous_hash == brief_hash(brief) else 'changed'
    pointer = f'{report[0]} (from run {report[1]})' if report else 'unavailable'
    return f'\nBrief since previous launch: {status}\nLatest prior Cook report ID: {pointer}'
