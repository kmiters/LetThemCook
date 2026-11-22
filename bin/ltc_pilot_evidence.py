"""Versioned launch inputs and Herdr receipts for enrolled Cook runs."""
from dataclasses import asdict
from hashlib import sha256
import json
import re

from ltc_harness import resolve_route

FINGERPRINT_VERSION = 2
PROFILE_NAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,63}')


def digest(value):
    encoded = json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False)
    return sha256(encoded.encode('utf-8')).hexdigest()


def fingerprints(config, harness, role, instructions):
    mapping = {}
    profiles = config.get('profiles')
    for name, profile in (profiles.items() if isinstance(profiles, dict) else ()):
        if not isinstance(profile, dict):
            continue
        settings = profile if harness == 'codex' else profile.get(harness)
        if isinstance(settings, dict):
            mapping[name] = asdict(resolve_route(config, name, harness))
    return {
        'fingerprint_version': FINGERPRINT_VERSION,
        'prompt_hash': digest({'role': role, 'instructions': instructions}),
        'routing_hash': digest({'harness': harness, 'default_profile': config.get('default_profile'),
                                'profiles': mapping,
                                'declared_policy_version': config.get('pilot_routing_policy_version')}),
    }


def ensure_evidence(conn):
    conn.execute('''CREATE TABLE IF NOT EXISTS pilot_launch_receipts (
        run_id INTEGER PRIMARY KEY REFERENCES cook_runs(id), fingerprint_version INTEGER NOT NULL,
        prompt_hash TEXT NOT NULL, routing_hash TEXT NOT NULL, argv_prompt_bytes INTEGER NOT NULL,
        route_matches_mapping INTEGER NOT NULL, continuation TEXT NOT NULL
            CHECK(continuation IN ('initial','fresh','native')),
        dispatch_requested_at TEXT, terminal_acknowledged_at TEXT, first_message_sent INTEGER)''')


def verify_short_assignment(conn, project_id, task_id, config, route, role, instructions):
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='pilot_enrollments'").fetchone():
        raise ValueError('short-v1 requires a declared prompt candidate enrollment')
    arm = conn.execute('''SELECT a.fingerprint_version, a.harness, a.role, e.planned_profile,
        a.prompt_hash, a.routing_hash FROM pilot_enrollments e JOIN pilot_arms a ON a.id=e.arm_id
        WHERE e.task_id=? AND a.project_id=? AND a.experiment='prompt' AND a.variant='candidate'
        AND EXISTS (SELECT 1 FROM pilot_arms b WHERE b.project_id=a.project_id
            AND b.experiment=a.experiment AND b.variant='baseline' AND b.routing_hash=a.routing_hash)''',
                       (task_id, project_id)).fetchone()
    if arm is None:
        raise ValueError('short-v1 requires a prompt candidate enrollment and paired baseline in this project')
    hashes = fingerprints(config, route.harness, role, instructions)
    expected = (FINGERPRINT_VERSION, route.harness, role, route.profile,
                hashes['prompt_hash'], hashes['routing_hash'])
    if tuple(arm) != expected or resolve_route(config, route.profile, route.harness) != route:
        raise ValueError('short-v1 prompt, route or profile differs from the candidate enrollment')


def verify_profile_rollback(conn, run, instructions):
    """Check the historical candidate and paired baseline without resolving the old route."""
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not {'pilot_arms', 'pilot_enrollments', 'pilot_launch_receipts'} <= tables:
        raise ValueError('Profile rollback requires the recorded prompt cohort and launch receipt')
    baseline = conn.execute('''SELECT b.prompt_hash FROM pilot_enrollments e
        JOIN pilot_arms a ON a.id=e.arm_id
        JOIN pilot_launch_receipts r ON r.run_id=? AND r.fingerprint_version=a.fingerprint_version
            AND r.prompt_hash=a.prompt_hash AND r.routing_hash=a.routing_hash AND r.route_matches_mapping=1
        JOIN pilot_arms b ON b.project_id=a.project_id AND b.experiment=a.experiment AND b.variant='baseline'
            AND b.harness=a.harness AND b.role=a.role AND b.fingerprint_version=a.fingerprint_version
            AND b.routing_hash=a.routing_hash
        WHERE e.task_id=? AND a.project_id=? AND a.experiment='prompt' AND a.variant='candidate'
            AND a.fingerprint_version=? AND a.harness=? AND a.role=? AND e.planned_profile=?''',
                            (run['id'], run['task_id'], run['project_id'], FINGERPRINT_VERSION,
                             run['harness'], run['role'], run['profile'])).fetchone()
    if baseline is None:
        raise ValueError('Profile rollback requires the verified candidate launch and its paired baseline')
    if baseline[0] != digest({'role': run['role'], 'instructions': instructions}):
        raise ValueError('Profile rollback instructions differ from the paired baseline')


def record_inputs(conn, run_id, task_id, config, route, role, instructions, argv_prompt, continuation):
    enrolled = conn.execute("""SELECT 1 FROM sqlite_master
        WHERE type='table' AND name='pilot_enrollments'""").fetchone()
    if not enrolled or not conn.execute('SELECT 1 FROM pilot_enrollments WHERE task_id=?', (task_id,)).fetchone():
        return False
    ensure_evidence(conn)
    result = fingerprints(config, route.harness, role, instructions)
    try:
        matches = resolve_route(config, route.profile, route.harness) == route
    except (KeyError, TypeError, ValueError):
        matches = False
    conn.execute('''INSERT INTO pilot_launch_receipts
        (run_id,fingerprint_version,prompt_hash,routing_hash,argv_prompt_bytes,route_matches_mapping,continuation)
        VALUES (?,?,?,?,?,?,?)''', (run_id, FINGERPRINT_VERSION, result['prompt_hash'], result['routing_hash'],
                                    len(argv_prompt.encode('utf-8')), int(matches), continuation))
    return True


def record_dispatch(conn, run_id):
    conn.execute("""UPDATE pilot_launch_receipts SET dispatch_requested_at=strftime('%Y-%m-%dT%H:%M:%fZ','now')
        WHERE run_id=?""", (run_id,))
    conn.commit()


def record_acknowledgment(conn, run_id, first_message):
    sent = first_message.get('sent') if isinstance(first_message, dict) else None
    conn.execute("""UPDATE pilot_launch_receipts SET terminal_acknowledged_at=strftime('%Y-%m-%dT%H:%M:%fZ','now'),
        first_message_sent=? WHERE run_id=?""", (sent if type(sent) is bool else None, run_id))
