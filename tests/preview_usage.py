"""Review the real Usage launcher over disposable synthetic JSONL, on loopback."""
import argparse
from datetime import datetime, timedelta
import json
from pathlib import Path
import runpy
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

BIN = Path(__file__).resolve().parents[1] / 'bin'
sys.path.insert(0, str(BIN))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--port', type=int, default=30287)
    parser.add_argument('--no-open', action='store_true', help='The preview always runs in the foreground')
    parser.add_argument('--reconciliation', action='store_true', help='Also include overlaps and conflicts from task #91')
    args = parser.parse_args()
    with TemporaryDirectory(prefix='ltc-usage-review-') as tmp:
        root = Path(tmp)
        codex = root / 'codex'
        codex.mkdir()
        today = datetime.now().astimezone().replace(hour=12, minute=0, second=0)
        records = [{'type': 'session_meta', 'timestamp': today.isoformat(), 'payload': {'id': 'fixture-thread'}}]
        for i, days in enumerate([18, 6, 5, 3, 2, 1, 0, 0]):
            records.append({'type': 'token_usage_record', 'timestamp': (today - timedelta(days=days)).isoformat(),
                            'payload': {'response_id': str(i), 'model': 'model-test' if i == 7 else 'gpt-6.2-sol',
                                        'usage': {'input_tokens': 50000 + 17000 * (i % 3), 'cached_input_tokens': 3500,
                                                  'output_tokens': 19000 + 7900 * (i % 4)}}})
        (codex / 'sample.jsonl').write_text(''.join(json.dumps(row) + '\n' for row in records))
        claude = root / 'absent'
        if args.reconciliation:
            # A stale snapshot matches the measured volume but lacks the
            # structured record's checkpoint to prove the relationship.
            response = records[-2]
            snapshot = {'type': 'event_msg', 'timestamp': response['timestamp'],
                        'payload': {'type': 'token_count', 'info': {
                            'total_token_usage': response['payload']['usage'],
                            'last_token_usage': response['payload']['usage']}}}
            (codex / 'legacy-copy.jsonl').write_text(''.join(json.dumps(row) + '\n' for row in [records[0], snapshot]))
            claude = root / 'claude'
            claude.mkdir()
            for file, model, fresh, output in [('source', 'claude-sonnet-5-5', 25, 2),
                                                ('copy', 'claude-haiku-5-5', 20, 12)]:
                row = {'type': 'assistant', 'timestamp': today.isoformat(), 'sessionId': 'fixture-session',
                       'message': {'id': 'm1', 'model': model, 'usage': {
                           'input_tokens': fresh, 'output_tokens': output}}}
                (claude / f'{file}.jsonl').write_text(json.dumps(row) + '\n')
        roots = {'Codex': [codex], 'Claude Code': [claude]}
        with patch('ltc_usage.source_roots', return_value=roots), patch.object(
                sys, 'argv', ['ltc-usage', '--serve', '--port', str(args.port)]):
            runpy.run_path(str(BIN / 'ltc-usage'), run_name='__main__')


if __name__ == '__main__':
    main()
