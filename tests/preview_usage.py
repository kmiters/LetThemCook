"""Review the real Usage launcher over disposable synthetic JSONL, on loopback."""
import argparse
from contextlib import closing
from datetime import datetime, timedelta
import json
from pathlib import Path
import runpy
import sqlite3
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

BIN = Path(__file__).resolve().parents[1] / 'bin'
sys.path.insert(0, str(BIN))

from ltc_usage_attribution import record_range


def project_fixture(registry, codex, claude, today, records):
    for row in records[1:]:
        row['payload']['thread_id'] = 'fixture-thread'
    claude.mkdir(exist_ok=True)
    response = {'type': 'assistant', 'timestamp': today.isoformat(), 'sessionId': 'fixture-claude',
                'message': {'id': 'fixture-message', 'model': 'claude-sonnet-5-5', 'usage': {
                    'input_tokens': 30000, 'cache_read_input_tokens': 29000, 'cache_creation_input_tokens': 2000,
                    'output_tokens': 18000}}}
    (claude / 'sample.jsonl').write_text((json.dumps(response) + '\n') * 2)
    with closing(sqlite3.connect(registry)) as conn, conn:
        conn.execute('CREATE TABLE projects (id INTEGER PRIMARY KEY, name TEXT NOT NULL)')
        conn.executemany('INSERT INTO projects VALUES (?, ?)', [(1, 'LetThemCook'), (2, 'Projekt demonstracyjny')])
        for receipt, project_id, harness, session, first, start, end in [
            ('codex-a', 1, 'Codex', 'fixture-thread', '3', today - timedelta(days=3), today + timedelta(minutes=1)),
            ('codex-overlap', 2, 'Codex', 'fixture-thread', '4', today - timedelta(days=2), today - timedelta(days=1)),
            ('claude-a', 2, 'Claude Code', 'fixture-claude', 'fixture-message', today, today + timedelta(minutes=1)),
        ]:
            record_range(conn, receipt=receipt, project_id=project_id, member_id=None, harness=harness,
                         session=session, generation=receipt, first_response=first, starts_at=start.isoformat(),
                         ends_before=end.isoformat())
    (codex / 'rotated-copy.jsonl').write_text(json.dumps(records[5]) + '\n')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--port', type=int, default=30287)
    parser.add_argument('--no-open', action='store_true', help='The preview always runs in the foreground')
    parser.add_argument('--reconciliation', action='store_true', help='Also include overlaps and conflicts from task #91')
    parser.add_argument('--projects', action='store_true', help='Include synthetic project attribution evidence')
    args = parser.parse_args()
    with TemporaryDirectory(prefix='ltc-usage-review-') as tmp:
        root = Path(tmp)
        codex = root / 'codex'
        codex.mkdir()
        today = datetime.now().astimezone().replace(hour=12, minute=0, second=0, microsecond=0)
        records = [{'type': 'session_meta', 'timestamp': today.isoformat(), 'payload': {'id': 'fixture-thread'}}]
        for i, days in enumerate([18, 6, 5, 3, 2, 1, 0, 0]):
            records.append({'type': 'token_usage_record', 'timestamp': (today - timedelta(days=days)).isoformat(),
                            'payload': {'response_id': str(i), 'model': 'model-test' if i == 7 else 'gpt-6.2-sol',
                                        'usage': {'input_tokens': 50000 + 17000 * (i % 3), 'cached_input_tokens': 3500,
                                                  'output_tokens': 19000 + 7900 * (i % 4)}}})
        registry = root / 'registry.sqlite3'
        claude = root / 'claude'
        if args.reconciliation:
            # A stale snapshot matches the measured volume but lacks the
            # structured record's checkpoint to prove the relationship.
            response = records[-2]
            snapshot = {'type': 'event_msg', 'timestamp': response['timestamp'],
                        'payload': {'type': 'token_count', 'info': {
                            'total_token_usage': response['payload']['usage'],
                            'last_token_usage': response['payload']['usage']}}}
            (codex / 'legacy-copy.jsonl').write_text(''.join(json.dumps(row) + '\n' for row in [records[0], snapshot]))
            claude.mkdir()
            for file, model, fresh, output in [('source', 'claude-sonnet-5-5', 25, 2),
                                                ('copy', 'claude-haiku-5-5', 20, 12)]:
                row = {'type': 'assistant', 'timestamp': today.isoformat(), 'sessionId': 'fixture-session',
                       'message': {'id': 'm1', 'model': model, 'usage': {
                           'input_tokens': fresh, 'output_tokens': output}}}
                (claude / f'{file}.jsonl').write_text(json.dumps(row) + '\n')
        if args.projects:
            project_fixture(registry, codex, claude, today, records)
        (codex / 'sample.jsonl').write_text(''.join(json.dumps(row) + '\n' for row in records))
        roots = {'Codex': [codex], 'Claude Code': [claude]}
        with patch('ltc_usage.source_roots', return_value=roots), patch.object(
                sys, 'argv', ['ltc-usage', '--serve', '--port', str(args.port), '--attribution-db', str(registry)]):
            runpy.run_path(str(BIN / 'ltc-usage'), run_name='__main__')


if __name__ == '__main__':
    main()
