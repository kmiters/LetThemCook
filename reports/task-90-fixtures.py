"""Synthetic evidence for task 90. The dashboard only sees explicit temporary roots."""
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'bin'))
from ltc_usage import FIELDS, UsageIndex
from ltc_usage_prices import estimate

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


def codex(root):
    meta = event('session_meta', id='thread-a')
    turn = event('turn_context', turn_id='turn-a', model='gpt-6.2-sol')
    counts = usage(30, 7, read=8, written=2)
    c1 = event('token_usage_record', response_id='r1', turn_id='turn-a', usage=counts)
    c2 = event('token_usage_record', RESUME, response_id='r2', turn_id='turn-b',
               model='gpt-6.2-astra', usage=usage(40, 8))
    index = UsageIndex({'Codex': [root]}, ttl=0)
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
    assert index.snapshot()['rows'][0]['fresh'] == 60
    write(root / 'copy.jsonl', meta, turn, snapshot,
          event('token_usage_record', response_id='r1', turn_id='turn-a',
                usage=counts, thread_token_usage=counts))
    restored = index.snapshot()['rows'][0]
    assert tuple(restored[key] for key in FIELDS) == (30, 8, 2, 7, 0)
    assert restored['assumed_write_tokens'] == 2
    print('Codex: snapshot + response in separate files = 60 fresh, matching transition in one file = 30')


def claude(root):
    def assistant(stamp, model, fresh, output, message_id):
        return dict(type='assistant', timestamp=stamp, sessionId='shared-session',
                    message=dict(id=message_id, model=model, content=MARKER,
                                 usage=dict(input_tokens=fresh, output_tokens=output)))

    first = assistant(START, 'claude-sonnet-5-5', 25, 2, 'm1')
    tail = assistant(RESUME, 'claude-sonnet-5-5', 25, 9, 'm1')
    next_run = assistant(RESUME, 'claude-haiku-5-5', 39, 3, 'm2')
    write(root / 'source.jsonl', first, tail, next_run)
    write(root / 'copy.jsonl', first)
    index = UsageIndex({'Claude Code': [root]}, ttl=0)
    result = index.snapshot()
    assert MARKER not in json.dumps(result) and MARKER not in repr(index.files)
    rows = {row['model']: (row['fresh'], row['output']) for row in result['rows']}
    assert rows == {'claude-sonnet-5-5': (25, 9), 'claude-haiku-5-5': (39, 3)}
    print('Claude: streamed/copy m1 = 25 fresh and 9 output, resumed m2 = 39 fresh and 3 output')

    conflict = assistant(RESUME, 'claude-haiku-5-5', 20, 12, 'm1')
    write(root / 'source.jsonl', first, conflict)
    write(root / 'copy.jsonl', first, conflict)
    result = index.snapshot()['rows']
    assert len(result) == 1
    assert (result[0]['model'], result[0]['fresh'], result[0]['output']) == ('claude-sonnet-5-5', 25, 12)
    print('Claude: conflicting m1 becomes (Sonnet, fresh 25, output 12), absent from both inputs')


def pi(root):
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
    assert UsageIndex({'Pi': [root]}, ttl=0).snapshot()['rows'] == []
    print('Pi: fixture replay gives 51 raw vs 34 fresh by known fixture response IDs, dashboard gives no rows')


def main():
    with TemporaryDirectory(prefix='ltc-task-90-') as directory:
        for probe in (codex, claude, pi):
            root = Path(directory) / probe.__name__
            root.mkdir()
            probe(root)
    assert sum(estimate('gpt-6.2-sol', (30, 8, 2, 7, 0))) == 135800
    assert estimate('gpt-6.2-sol', (30, 8, 2, 7, 0), single=False) is None
    assert estimate('missing-id', (30, 8, 2, 7, 0)) is None
    print('Pricing: 135800 nano-USD Standard for one request, grouped and unlisted requests unpriced')


if __name__ == '__main__':
    main()
