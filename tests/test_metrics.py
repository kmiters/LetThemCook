from contextlib import closing
import json
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


class MetricsTest(unittest.TestCase):
    def test_scoped_read_only_baseline_and_uncertainty(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / 'registry.sqlite3'
            with closing(sqlite3.connect(db)) as conn, conn:
                conn.executescript('''
                    CREATE TABLE projects(id INTEGER PRIMARY KEY, name TEXT);
                    CREATE TABLE tasks(id INTEGER PRIMARY KEY, project_id INTEGER, created_at TEXT, status TEXT);
                    CREATE TABLE cook_runs(id INTEGER PRIMARY KEY, task_id INTEGER, project_id INTEGER,
                        created_at TEXT, launch_state TEXT, terminal TEXT);
                    CREATE TABLE cook_reports(id INTEGER PRIMARY KEY, run_id INTEGER, created_at TEXT);
                    CREATE TABLE cleanup_reports(report_id INTEGER);
                    CREATE TABLE closed_runs(run_id INTEGER, closed_at TEXT);
                    CREATE TABLE task_status_events(project_id INTEGER, task_id INTEGER, created_at TEXT, to_status TEXT);
                    INSERT INTO projects VALUES (1,'app'),(2,'other');
                    INSERT INTO tasks VALUES (1,1,'2026-01-01 00:00:00','in_progress'),
                        (2,2,'2026-01-01 00:00:00','in_progress');
                    INSERT INTO cook_runs VALUES (1,1,1,'2026-01-01 00:01:00','started','t1'),
                        (2,1,1,'2026-01-01 00:04:00','unknown',NULL),
                        (3,2,2,'2026-01-01 00:01:00','started','t3');
                    INSERT INTO cook_reports VALUES (1,1,'2026-01-01 00:01:30'),
                        (2,1,'2026-01-01 00:03:00'),(3,3,'2026-01-01 00:01:01');
                    INSERT INTO cleanup_reports VALUES (1);
                    INSERT INTO closed_runs VALUES (1,'2026-01-01 00:07:00');
                    INSERT INTO task_status_events VALUES (1,1,'2026-01-01 00:05:00','done'),
                        (2,1,'2026-01-01 00:02:00','done');
                ''')
            before = db.read_bytes()
            result = subprocess.run(['python3', str(ROOT / 'bin/ltc-metrics'), '--db', str(db), 'app'],
                                    capture_output=True, text=True, check=True)
            result = json.loads(result.stdout)
            self.assertEqual(result['run_count'], 2)
            timings = result['timings']
            self.assertEqual(timings['registration_to_first_allocation']['median_seconds'], 60)
            self.assertEqual(timings['allocation_to_first_report'],
                             {'count': 1, 'missing': 1, 'median_seconds': 120, 'p90_seconds': 120})
            self.assertEqual(timings['first_report_to_first_marked_done']['median_seconds'], 120)
            self.assertEqual(timings['first_marked_done_to_verified_close_record']['median_seconds'], 120)
            self.assertEqual(timings['dispatch_to_herdr_ack'],
                             {'count': 0, 'missing': 2, 'median_seconds': None, 'p90_seconds': None})
            self.assertEqual(result['runs_without_report'], 1)
            self.assertEqual(result['uncertain_launches'], 1)
            self.assertEqual(result['tasks_with_multiple_runs'], 1)
            self.assertEqual(db.read_bytes(), before)


if __name__ == '__main__':
    unittest.main()
