"""Synthetic evidence for task 90. The dashboard only sees explicit temporary roots."""
import argparse
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

REPO = Path(__file__).resolve().parents[1]
HISTORICAL_BASE = '87a262adfeb88d0b901ea8d1d6c84b38cb510415'
START = '2026-11-19T12:00:00Z'
RESUME = '2026-11-19T13:00:00Z'
MARKER = 'synthetic-content-marker'


def write(path, *rows):
    path.write_text(''.join(json.dumps(row) + '\n' for row in rows), encoding='utf-8')


def event(kind, stamp=START, **payload):
    return dict(type=kind, timestamp=stamp, payload=payload)


def usage(fresh, output, read=0, written=0):
    return dict(input_tokens=fresh + read + written, output_tokens=output,
                cached_input_tokens=read, cache_write_input_tokens=written)


def gap_reasons(result, harness):
    return {reason for reasons in result['sources'][harness]['gaps'].values()
            for reason in reasons}


def codex(root, index, historical):
    meta = event('session_meta', id='thread-a')
    turn = event('turn_context', turn_id='turn-a', model='gpt-6.2-sol')
    counts = usage(30, 7, read=8, written=2)
    c1 = event('token_usage_record', response_id='r1', turn_id='turn-a', usage=counts)
    c2 = event('token_usage_record', RESUME, response_id='r2', turn_id='turn-b',
               model='gpt-6.2-astra', usage=usage(40, 8))
    original = root / 'source.jsonl'
    write(original, meta, turn, c1)
    first = index.snapshot()['rows']
    write(root / 'copy.jsonl', meta, turn, c1, c2)
    resumed = index.snapshot()['rows']
    assert first == [row for row in resumed if row['model'] == 'gpt-6.2-sol']
    assert {row['model']: row['fresh'] for row in resumed} == {'gpt-6.2-sol': 30, 'gpt-6.2-astra': 40}
    print('Codex: copied response counted once, same thread contains 2 models and 70 fresh tokens')

    snapshot = event('event_msg', type='token_count',
                     info=dict(total_token_usage=counts, last_token_usage=counts))
    write(root / 'copy.jsonl', meta, turn, snapshot)
    result = index.snapshot()
    mixed, = result['rows']
    assert mixed['fresh'] == (60 if historical else 30), mixed['fresh']
    if not historical:
        assert gap_reasons(result, 'Codex') == {'mixed_codex'}
    write(root / 'copy.jsonl', meta, turn, snapshot,
          event('token_usage_record', response_id='r1', turn_id='turn-a',
                usage=counts, thread_token_usage=counts))
    result = index.snapshot()
    restored, = result['rows']
    assert tuple(restored[key] for key in ('fresh', 'read', 'write', 'output', 'reasoning')) == (30, 8, 2, 7, 0)
    assert restored['assumed_write_tokens'] == 2
    if not historical:
        assert not gap_reasons(result, 'Codex')
    print(f"Codex: separate snapshot and response = {mixed['fresh']} fresh, "
          f"matching checkpoint = {restored['fresh']} fresh"
          + ('' if historical else ' (mixed_codex gap resolved)'))


def claude(root, index, historical):
    def assistant(stamp, model, fresh, output, message_id):
        return dict(type='assistant', timestamp=stamp, sessionId='shared-session',
                    message=dict(id=message_id, model=model, content=MARKER,
                                 usage=dict(input_tokens=fresh, output_tokens=output)))

    first = assistant(START, 'claude-sonnet-5-5', 25, 2, 'm1')
    tail = assistant(RESUME, 'claude-sonnet-5-5', 25, 9, 'm1')
    next_run = assistant(RESUME, 'claude-haiku-5-5', 39, 3, 'm2')
    write(root / 'source.jsonl', first, tail, next_run)
    write(root / 'copy.jsonl', first)
    result = index.snapshot()
    assert MARKER not in json.dumps(result) and MARKER not in repr(index.files)
    rows = {row['model']: (row['fresh'], row['output']) for row in result['rows']}
    assert rows == {'claude-sonnet-5-5': (25, 9), 'claude-haiku-5-5': (39, 3)}
    if not historical:
        by_model = {row['model']: row for row in result['rows']}
        assert by_model['claude-sonnet-5-5']['usd'] is None
        assert by_model['claude-haiku-5-5']['usd'] is not None
        assert gap_reasons(result, 'Claude Code') == {'stream_incomplete'}
    print('Claude: streamed/copy m1 = 25 fresh and 9 output, resumed m2 = 39 fresh and 3 output')

    conflict = assistant(RESUME, 'claude-haiku-5-5', 20, 12, 'm1')
    write(root / 'source.jsonl', first, conflict)
    write(root / 'copy.jsonl', first, conflict)
    result = index.snapshot()
    if historical:
        hybrid, = result['rows']
        assert (hybrid['model'], hybrid['fresh'], hybrid['output']) == ('claude-sonnet-5-5', 25, 12)
        print('Claude: conflicting m1 becomes (Sonnet, fresh 25, output 12), absent from both inputs')
    else:
        assert result['rows'] == []
        assert gap_reasons(result, 'Claude Code') == {'response_conflict'}
        print('Claude: conflicting m1 produces no row and signals response_conflict')


def pi(root, index):
    inherited = dict(type='message', id='a0000001', parentId=None, timestamp=START,
                     message=dict(role='assistant', provider='openai', api='openai-responses',
                                  model='gpt-6.2-sol', responseId='pi-response-1',
                                  stopReason='stop', timestamp=1795089600000,
                                  usage=dict(input=17, output=5, cacheRead=3, cacheWrite=0,
                                             totalTokens=25, cost=dict(input=0.000034, output=0.00005,
                                                                       cacheRead=0.0000003, cacheWrite=0,
                                                                       total=0.0000843))))
    new = dict(inherited, id='a0000002', parentId=inherited['id'], timestamp=RESUME,
               message=dict(inherited['message'], responseId='pi-response-2', timestamp=1795093200000))
    parent = dict(type='session', version=3, id='pi-parent', timestamp=START, cwd='/synthetic')
    child = dict(parent, id='pi-fork', parentSession='/synthetic/parent.jsonl')
    write(root / 'parent.jsonl', parent, inherited)
    write(root / 'child.jsonl', child, inherited, new)
    rows = [row for path in root.glob('*.jsonl')
            for row in map(json.loads, path.read_text(encoding='utf-8').splitlines())
            if row['type'] == 'message']
    fresh = sum(row['message']['usage']['input'] for row in rows)
    unique = {row['message']['responseId']: row['message']['usage']['input'] for row in rows}
    assert (fresh, sum(unique.values())) == (51, 34)
    assert index.snapshot()['rows'] == []
    print('Pi: fixture replay gives 51 raw vs 34 fresh by known fixture response IDs, dashboard gives no rows')


def run_fixtures(directory, parser_dir, historical):
    sys.path.insert(0, str(parser_dir))
    from ltc_usage import UsageIndex
    from ltc_usage_prices import estimate

    codex_root = directory / 'codex'
    claude_root = directory / 'claude'
    pi_root = directory / 'pi'
    for root in (codex_root, claude_root, pi_root):
        root.mkdir()
    codex(codex_root, UsageIndex({'Codex': [codex_root]}, ttl=0), historical)
    claude(claude_root, UsageIndex({'Claude Code': [claude_root]}, ttl=0), historical)
    pi(pi_root, UsageIndex({'Pi': [pi_root]}, ttl=0))
    assert sum(estimate('gpt-6.2-sol', (30, 8, 2, 7, 0))) == 135800
    assert estimate('gpt-6.2-sol', (30, 8, 2, 7, 0), single=False) is None
    assert estimate('missing-id', (30, 8, 2, 7, 0)) is None
    print('Pricing: 135800 nano-USD Standard for one request, grouped and unlisted requests unpriced')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--historical', action='store_true',
                        help=f'reproduce the original findings using Git revision {HISTORICAL_BASE[:7]}')
    args = parser.parse_args()
    if not __debug__:
        parser.error('Run without Python optimization so fixture assertions are enabled.')

    with TemporaryDirectory(prefix='ltc-task-90-') as directory:
        root = Path(directory)
        parser_dir = REPO / 'bin'
        if args.historical:
            parser_dir = root / 'bin'
            parser_dir.mkdir()
            for name in ('ltc_usage.py', 'ltc_usage_prices.py'):
                try:
                    source = subprocess.check_output(
                        ['git', '-C', str(REPO), 'show', f'{HISTORICAL_BASE}:bin/{name}'],
                        stderr=subprocess.PIPE)
                except (OSError, subprocess.CalledProcessError):
                    parser.exit(1, f'Historical mode requires Git and local revision {HISTORICAL_BASE}.\n')
                (parser_dir / name).write_bytes(source)
            print(f'Historical parser at {HISTORICAL_BASE[:7]} (original #90 findings)')
        else:
            print('Current checkout parser (expected behavior after #91)')
        run_fixtures(root, parser_dir, args.historical)


if __name__ == '__main__':
    main()
