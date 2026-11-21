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
