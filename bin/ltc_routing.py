"""Opt-in Paperclip routing decisions and receipts for registered attempts."""
from dataclasses import dataclass
from typing import Optional

from ltc_harness import MODEL_ID
from ltc_pilot_evidence import PROFILE_NAME

POLICY_PROFILES = {
    'small_checked': 'simple',
    'routine_programming': 'routine',
    'design_judgment': 'complex',
    'exceptional_programming': 'complex',
    'user_choice': None,
}
ESCALATION_REASONS = ('scope_changed', 'capability_limit', 'model_unavailable', 'user_choice')


def add_dispatch_options(parser):
    parser.add_argument('--routing-reason', choices=POLICY_PROFILES,
                        help='Opt in to the P0 profile selection policy')
    parser.add_argument('--routing-note', help='Concrete justification for exceptional programming')


@dataclass(frozen=True)
class RoutingDecision:
    profile: str
    harness: str
    source: str
    reason: Optional[str]
    justified: bool = False
    previous_run_id: Optional[int] = None
    worktree_origin_verified: Optional[bool] = None

    @classmethod
    def initial(cls, config, profile, harness, reason, note):
        if reason == 'user_choice' and not profile:
            raise ValueError('user_choice requires an explicit profile')
        if reason == 'exceptional_programming' and not (note or '').strip():
            raise ValueError('exceptional_programming requires a concrete --routing-note')
        if note is not None and reason != 'exceptional_programming':
            raise ValueError('--routing-note requires exceptional_programming')
        selected = POLICY_PROFILES.get(reason)
        return cls(profile or selected or config['default_profile'],
                   harness or config.get('default_harness', 'codex'),
                   'explicit' if profile else 'policy' if selected else 'default',
                   reason, bool((note or '').strip()))

    def record(self, conn, task_id, route, *, run_id=None, failure=None):
        # Preflight failures have no run to supersede. A receipt and its
        # allocated run, when present, are committed in the same transaction.
        conn.execute('''CREATE TABLE IF NOT EXISTS cook_routing_receipts (
            id INTEGER PRIMARY KEY, task_id INTEGER NOT NULL REFERENCES tasks(id),
            run_id INTEGER UNIQUE REFERENCES cook_runs(id),
            verified_previous_run_id INTEGER REFERENCES cook_runs(id),
            worktree_origin_verified INTEGER,
            profile_source TEXT NOT NULL, reason TEXT, justification_supplied INTEGER NOT NULL,
            requested_profile TEXT, requested_harness TEXT, requested_model TEXT,
            requested_reasoning_effort TEXT, preflight_failure TEXT,
            recorded_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            CHECK ((run_id IS NULL) != (preflight_failure IS NULL)))''')
        model = route.model if route else None
        effort = route.reasoning_effort if route else None
        conn.execute('''INSERT INTO cook_routing_receipts
            (task_id, run_id, verified_previous_run_id, worktree_origin_verified, profile_source, reason, justification_supplied,
             requested_profile, requested_harness, requested_model, requested_reasoning_effort, preflight_failure)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)''',
            (task_id, run_id, self.previous_run_id, self.worktree_origin_verified, self.source, self.reason, self.justified,
             identifier(self.profile, PROFILE_NAME), identifier(self.harness, PROFILE_NAME),
             identifier(model, MODEL_ID), identifier(effort, PROFILE_NAME), failure))


def identifier(value, pattern):
    return value if isinstance(value, str) and pattern.fullmatch(value) else None


def requires_handoff(conn, task_id, decision):
    """Keep opted-in tasks on the verified resume path after run allocation."""
    if not conn.execute('SELECT 1 FROM cook_runs WHERE task_id=? LIMIT 1', (task_id,)).fetchone():
        return False
    if decision.reason is not None:
        return True
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if 'cook_routing_receipts' in tables and conn.execute('''SELECT 1 FROM cook_routing_receipts
            WHERE task_id=? AND run_id IS NOT NULL AND reason IS NOT NULL
            AND profile_source IN ('policy', 'explicit', 'escalation') LIMIT 1''', (task_id,)).fetchone():
        return True
    return {'pilot_enrollments', 'pilot_arms'} <= tables and conn.execute('''
        SELECT 1 FROM pilot_enrollments e JOIN pilot_arms a ON a.id=e.arm_id
        WHERE e.task_id=? AND a.experiment='routing' ''', (task_id,)).fetchone() is not None
