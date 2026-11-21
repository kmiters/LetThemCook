import json
from contextlib import closing
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
PILOT = ROOT / 'bin/ltc-pilot'
A, B, C = 'a' * 64, 'b' * 64, 'c' * 64


class PilotTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = Path(self.tmp.name) / 'registry.sqlite3'
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.executescript('''
                CREATE TABLE projects(id INTEGER PRIMARY KEY, name TEXT UNIQUE);
                CREATE TABLE tasks(id INTEGER PRIMARY KEY, project_id INTEGER, status TEXT, created_at TEXT);
                CREATE TABLE cook_runs(id INTEGER PRIMARY KEY, task_id INTEGER, project_id INTEGER,
                    created_at TEXT, launch_state TEXT, harness TEXT, profile TEXT, model TEXT, reasoning_effort TEXT);
                INSERT INTO projects VALUES (1,'app'),(2,'other');
                INSERT INTO tasks VALUES (1,1,'todo','2026-01-01'),(2,1,'todo','2026-01-01'),
                    (3,2,'todo','2026-01-01'),(4,1,'done','2026-01-01');
                INSERT INTO cook_runs VALUES (1,2,1,'2026-01-01','unknown','codex','routine','requested',NULL);
            ''')

    def call(self, *args, ok=True):
        result = subprocess.run([str(PILOT), '--db', str(self.db), *map(str, args)], text=True, capture_output=True)
        self.assertEqual(result.returncode == 0, ok, result.stderr)
        return json.loads(result.stdout) if ok else result.stderr

    def arm(self, variant, prompt=A, routing=B, harness='codex', role='generic', ok=True):
        return self.call('arm', 'app', '--experiment', 'prompt', '--variant', variant,
                         '--harness', harness, '--role', role, '--fingerprint-version', 2,
                         '--prompt-hash', prompt, '--routing-hash', routing, ok=ok)

    def enroll(self, task, variant='baseline', cls='routine', profile='routine', ok=True):
        return self.call('enroll', 'app', task, '--experiment', 'prompt', '--variant', variant,
                         '--class', cls, '--profile', profile, ok=ok)

    def test_immutable_comparable_arms_and_prospective_enrollment(self):
        first = self.arm('baseline')
        self.assertEqual(first, self.arm('baseline'))
        self.arm('baseline', prompt=C, ok=False)
        self.arm('candidate', prompt=C, routing=A, ok=False)
        self.arm('candidate', prompt=A, ok=False)
        self.arm('candidate', prompt=C, harness='claude', ok=False)
        self.arm('candidate', prompt=C, role='developer', ok=False)
        self.arm('candidate', prompt=C)
        self.assertEqual(self.enroll(1), self.enroll(1))
        self.enroll(1, variant='candidate', ok=False)
        self.enroll(1, profile='simple', ok=False)
        self.enroll(2, ok=False)
        self.enroll(3, ok=False)
        self.enroll(4, ok=False)
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("INSERT INTO cook_runs VALUES (2,1,1,'2026-01-02','started','codex','routine','requested',NULL)")
        report = self.call('report', 'app', '--experiment', 'prompt')
        baseline = next(a for a in report['arms'] if a['variant'] == 'baseline')
        attempt = baseline['tasks'][0]['runs'][0]
        self.assertEqual(attempt['requested_model'], 'requested')
        self.assertIsNone(attempt['observed_model'])
        self.assertIsNone(attempt['requested_configuration_matches'])
        self.assertEqual(len(baseline['tasks']), 1)
        self.assertEqual(baseline['strata'][0]['task_class'], 'routine')
        self.assertEqual(baseline['strata'][0]['fixed_profile'], 'routine')
        self.assertEqual(baseline['metrics']['run_count'], 1)
        self.assertIsNone(report['rollout_assessment'])
        self.assertEqual(len(self.call('report', 'other', '--experiment', 'prompt')['arms']), 0)

    def test_reporting_without_setup_is_read_only(self):
        before = self.db.read_bytes()
        self.assertEqual(self.call('report', 'app', '--experiment', 'routing')['arms'], [])
        self.assertEqual(self.db.read_bytes(), before)

    def test_routing_policy_version_can_change_with_the_same_model_mapping(self):
        root = self.db.parent
        (root / 'cook.txt').write_text('Fixture instructions')
        config = {'prompts': {'cook': 'cook.txt'}, 'default_profile': 'routine',
                  'profiles': {'routine': {'model': 'requested'}}}
        for variant in ('baseline', 'candidate'):
            path = root / (variant + '.json')
            path.write_text(json.dumps(config | {'pilot_routing_policy_version': variant}))
            hashes = self.call('fingerprint', '--config', path, '--harness', 'codex')
            self.call('arm', 'app', '--experiment', 'routing', '--variant', variant,
                      '--harness', 'codex', '--fingerprint-version', hashes['fingerprint_version'],
                      '--prompt-hash', hashes['prompt_hash'], '--routing-hash', hashes['routing_hash'])
        baseline, candidate = self.call('report', 'app', '--experiment', 'routing')['arms']
        self.assertEqual(baseline['prompt_hash'], candidate['prompt_hash'])
        self.assertNotEqual(baseline['routing_hash'], candidate['routing_hash'])

    def test_rejects_invalid_hash_and_missing_database(self):
        self.arm('baseline', prompt='not-a-hash', ok=False)
        missing = subprocess.run([str(PILOT), '--db', str(self.db.parent / 'missing'), 'report', 'app', '--experiment', 'prompt'], capture_output=True)
        self.assertNotEqual(missing.returncode, 0)
        self.assertFalse((self.db.parent / 'missing').exists())

    def test_competing_enrollments_cannot_reassign_task(self):
        self.arm('baseline')
        self.arm('candidate', prompt=C)
        commands = [[str(PILOT), '--db', str(self.db), 'enroll', 'app', '1',
                     '--experiment', 'prompt', '--variant', variant, '--class', 'routine', '--profile', 'routine']
                    for variant in ('baseline', 'candidate')]
        processes = [subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                     for command in commands]
        for process in processes:
            process.communicate(timeout=15)
        self.assertEqual(sorted(process.returncode for process in processes), [0, 1])
        with closing(sqlite3.connect(self.db)) as conn, conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM pilot_enrollments').fetchone()[0], 1)


if __name__ == '__main__':
    unittest.main()
