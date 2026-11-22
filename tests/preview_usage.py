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
    args = parser.parse_args()
    with TemporaryDirectory(prefix='ltc-usage-review-') as tmp:
        root = Path(tmp)
        today = datetime.now().astimezone().replace(hour=12, minute=0, second=0)
        records = []
        for i, days in enumerate([18, 6, 5, 3, 2, 1, 0, 0]):
            records.append({'type': 'token_usage_record', 'timestamp': (today - timedelta(days=days)).isoformat(),
                            'payload': {'response_id': str(i), 'model': 'model-test' if i == 7 else 'gpt-6.2-sol',
                                        'usage': {'input_tokens': 50000 + 17000 * (i % 3), 'cached_input_tokens': 3500,
                                                  'output_tokens': 19000 + 7900 * (i % 4)}}})
        (root / 'sample.jsonl').write_text(''.join(json.dumps(row) + '\n' for row in records))
        roots = {'Codex': [root], 'Claude Code': [root / 'absent']}
        with patch('ltc_usage.source_roots', return_value=roots), patch.object(
                sys, 'argv', ['ltc-usage', '--serve', '--port', str(args.port)]):
            runpy.run_path(str(BIN / 'ltc-usage'), run_name='__main__')


if __name__ == '__main__':
    main()
