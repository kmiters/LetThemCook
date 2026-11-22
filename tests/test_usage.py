from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

BIN = Path(__file__).resolve().parents[1] / 'bin'
sys.path.insert(0, str(BIN))
from ltc_usage import FIELDS, UsageIndex
from ltc_usage_attribution import record_range
from ltc_usage_prices import STANDARD, estimate

STAMP = '2026-10-25T00:15:00Z'
SECRET = 'fixture conversation text must never escape'


def line(kind, p, timestamp=STAMP):
    return {'timestamp': timestamp, 'type': kind, 'payload': p}


def usage(inp=50, read=10, write=2, out=8, reasoning=3):
    return dict(input_tokens=inp, cached_input_tokens=read, cache_write_input_tokens=write,
                output_tokens=out, reasoning_output_tokens=reasoning)


class UsageTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.codex = root / 'sessions'
        self.claude = root / 'projects'
        self.codex.mkdir()
        self.claude.mkdir()
        self.index = UsageIndex({'Codex': [self.codex], 'Claude Code': [self.claude]}, ttl=0)
        env = patch.dict(os.environ, TZ='Europe/Warsaw')
        self.addCleanup(time.tzset)
        self.addCleanup(env.stop)
        env.start()
        time.tzset()

    @staticmethod
    def append(path, *events):
        with path.open('a') as f:
            for event in events:
                f.write(json.dumps(event) + '\n')

    def response(self, key, **extra):
        return line('token_usage_record', dict(response_id=key, turn_id='a', usage=usage(), **extra))

    def test_project_attribution_partition_reconciles_across_resume_fork_and_rotation(self):
        db = self.codex.parent / 'registry.sqlite3'
        self.index.attribution_db = db
        first = '2026-10-25T00:00:00Z'
        resume = '2026-10-25T01:00:00Z'
        fork = '2026-10-25T02:00:00Z'
        end = '2026-10-25T03:00:00Z'
        path = self.codex / 'source.jsonl'
        parent = line('token_usage_record', {'response_id': 'r1', 'thread_id': 'parent', 'usage': usage()}, first)
        self.append(path, line('session_meta', {'id': 'parent'}, first), parent,
                    line('token_usage_record', {'response_id': 'r2', 'thread_id': 'parent', 'usage': usage()}, resume),
                    line('token_usage_record', {'response_id': 'tie', 'thread_id': 'parent', 'usage': usage()}, resume),
                    self.response('inferred'), self.response('no-evidence', thread_id='loose'),
                    self.response(None, thread_id='parent'))
        self.append(self.codex / 'fork.jsonl', line('session_meta', {'id': 'child', 'forked_from_id': 'parent'}, fork),
                    parent, line('token_usage_record', {'response_id': 'r3', 'thread_id': 'child',
                                                         'usage': usage()}, fork))
        message = {'type': 'assistant', 'timestamp': first, 'sessionId': 'parent',
                   'message': {'id': 'r1', 'model': 'gpt-6.2-sol', 'usage': {'input_tokens': 0, 'output_tokens': 0},
                               'content': SECRET}}
        self.append(self.claude / 'live.jsonl', message)
        self.append(self.claude / 'copy.jsonl', message,
                    {**message, 'sessionId': None, 'message': {**message['message'], 'id': 'missing-session'}},
                    {**message, 'message': {**message['message'], 'id': 'missing-counter', 'usage': None}})
        # An old registry and an unavailable database both preserve the accounting rows.
        unavailable = self.index.snapshot()
        self.assertEqual(unavailable['attribution']['evidence'], 'unavailable')
        with closing(sqlite3.connect(db)) as conn:
            conn.execute('CREATE TABLE projects (id INTEGER PRIMARY KEY, name TEXT)')
            conn.execute('CREATE TABLE project_members (id INTEGER PRIMARY KEY, project_id INTEGER)')
            conn.execute('CREATE TABLE tasks (id INTEGER PRIMARY KEY, title TEXT)')
            conn.executemany('INSERT INTO projects VALUES (?, ?)', [(1, 'A'), (2, 'B')])
            conn.execute('INSERT INTO project_members VALUES (3, 2)')
            conn.execute("INSERT INTO tasks VALUES (97, 'history')")
            conn.commit()
            before = self.index.snapshot()
            self.assertEqual(before['attribution']['evidence'], 'no_evidence')
            self.assertEqual(unavailable['rows'], before['rows'])
            conn.execute('BEGIN IMMEDIATE')

            def record(receipt, project, harness, thread, key, start, stop, predecessor=None, member=None):
                record_range(conn, receipt=receipt, project_id=project, member_id=member, harness=harness,
                             session=thread, generation=receipt, predecessor=predecessor,
                             first_response=key, starts_at=start, ends_before=stop)

            record('g1', 1, 'Codex', 'parent', 'r1', first, resume)
            record('g1', 1, 'Codex', 'parent', 'r1', first, resume)
            with self.assertRaisesRegex(ValueError, 'different metadata'):
                record('g1', 2, 'Codex', 'parent', 'r1', first, resume)
            with self.assertRaisesRegex(ValueError, 'Unverified project membership'):
                record('wrong-member', 1, 'Codex', 'parent', 'r2', resume, end, member=3)
            record('g2', 1, 'Codex', 'parent', 'r2', resume, end, predecessor='g1')
            record('g3', 2, 'Codex', 'child', 'r3', fork, end, predecessor='g1', member=3)
            record('g4', 2, 'Claude Code', 'parent', 'r1', first, end)
            record('conflict', 2, 'Codex', 'child', 'r3', fork, end)
            conn.commit()
            self.assertEqual(conn.execute('SELECT * FROM tasks').fetchall(), [(97, 'history')])
            self.assertEqual(conn.execute('SELECT count(*) FROM usage_attribution_v1').fetchone(), (5,))
        result = self.index.snapshot()
        self.assertEqual(before['rows'], result['rows'])
        self.assertEqual(before['sources'], result['sources'])
        partition = result['attribution']['rows']
        totals = {}
        for row in partition:
            group = totals.setdefault((row['day'], row['harness'], row['model']), dict.fromkeys(FIELDS, 0))
            for field in FIELDS:
                group[field] += row[field]
        self.assertEqual(totals, {(r['day'], r['harness'], r['model']): {f: r[f] for f in FIELDS}
                                  for r in result['rows']})
        counts = {(r['harness'], r['project_id'], r['reason']): r['observations'] for r in partition}
        self.assertEqual(counts, {('Codex', 1, None): 2, ('Codex', None, 'conflicting_evidence'): 1,
                                  ('Codex', None, 'missing_session_identity'): 1,
                                  ('Codex', None, 'no_verified_range'): 1,
                                  ('Codex', None, 'unverified_boundary'): 1,
                                  ('Claude Code', 2, None): 1,
                                  ('Claude Code', None, 'missing_session_identity'): 1})
        self.assertEqual([tuple(r[f] for f in FIELDS) for r in partition if r['harness'] == 'Claude Code'],
                         [(0,) * len(FIELDS)] * 2)
        self.assertIn('missing_identity', result['sources']['Codex']['gaps']['2026-10-25'])
        self.assertIn('missing_counters', result['sources']['Claude Code']['gaps']['2026-10-25'])
        self.assertNotIn(SECRET, json.dumps(result))
        self.assertNotIn('"parent"', json.dumps(result))
        path.rename(self.codex / 'rotated.jsonl')
        self.assertEqual(self.index.snapshot()['attribution'], result['attribution'])
        self.assertEqual(UsageIndex(self.index.roots, attribution_db=db).snapshot()['attribution'],
                         result['attribution'])

    def test_progression_that_crosses_verified_boundary_keeps_global_volume(self):
        db = self.codex.parent / 'registry.sqlite3'
        self.index.attribution_db = db
        first = '2026-10-25T00:00:00Z'
        end = '2026-10-25T01:00:00Z'
        with closing(sqlite3.connect(db)) as conn, conn:
            conn.execute('CREATE TABLE projects (id INTEGER PRIMARY KEY, name TEXT)')
            conn.execute("INSERT INTO projects VALUES (1, 'A')")
            record_range(conn, receipt='range', project_id=1, member_id=None, harness='Claude Code',
                         session='session', generation='gen', first_response='first', starts_at=first, ends_before=end)
        event = {'type': 'assistant', 'sessionId': 'session', 'requestId': 'req', 'timestamp': first,
                 'message': {'id': 'first', 'usage': {'input_tokens': 50, 'output_tokens': 2}}}
        self.append(self.claude / 'records.jsonl', event)
        self.assertEqual(self.index.snapshot()['attribution']['rows'][0]['project_id'], 1)
        self.append(self.claude / 'records.jsonl', {**event, 'timestamp': end, 'message': {
            **event['message'], 'usage': {'input_tokens': 50, 'output_tokens': 4}}})
        result = self.index.snapshot()
        row, = result['attribution']['rows']
        self.assertIsNone(row['project_id'])
        self.assertEqual(row['reason'], 'unverified_boundary')
        self.assertEqual(row['output'], result['rows'][0]['output'])
        self.assertEqual(row['latest_source_at'], end.replace('Z', '+00:00'))

    def test_components_dedup_across_copies_turns_and_streamed_blocks(self):
        path = self.codex / '1.jsonl'
        self.append(path, line('session_meta', {'id':'session1'}),
                    line('turn_context', {'turn_id':'a', 'model':'model-a'}),
                    line('turn_context', {'turn_id':'b', 'model':'model-b'}),
                    line('response_item', {'text': SECRET}),
                    self.response('one', thread_token_usage=usage(8000)), self.response('one'),
                    line('event_msg', {'type':'token_count', 'info':{'total_token_usage':usage(),
                                                                    'last_token_usage':usage()}}))
        (self.codex / 'copy.jsonl').write_bytes(path.read_bytes())
        msg = dict(id='one', model='model-c', content=[{'text':SECRET}], usage={
            'input_tokens':7, 'cache_read_input_tokens':100, 'cache_creation_input_tokens':5,
            'output_tokens':8, 'output_tokens_details':{'thinking_tokens':3}})
        self.append(self.claude / 'c.jsonl', {'type':'assistant', 'message':msg, 'timestamp':STAMP})
        msg['usage']['output_tokens'] = 12
        self.append(self.claude / 'c.jsonl', {'type':'assistant', 'message':msg, 'timestamp':STAMP})
        result = self.index.snapshot()
        self.assertNotIn(SECRET, json.dumps(result))
        self.assertNotIn(SECRET, repr(self.index.files))
        rows = {r['model']: tuple(r[k] for k in FIELDS) for r in result['rows']}
        self.assertEqual(rows, {'model-a':(38,10,2,8,3), 'model-c':(7,100,5,12,3)})

    def test_legacy_fork_baselines_boundary_repeats_and_reset(self):
        def snap(n, last, date):
            def totals(x):
                return usage(x,0,0,x,0)
            return line('event_msg', {'type':'token_count','info':{
                'total_token_usage':totals(n),'last_token_usage':totals(last)}}, date)
        path = self.codex / 'history.jsonl'
        self.append(path, line('session_meta', {'id':'child', 'forked_from_id':'parent'}),
                    snap(1000,300,'2026-10-24T21:50:00Z'),
                    line('event_msg', {'type':'thread_settings_applied', 'thread_id':'child'}),
                    snap(1010,10,'2026-10-24T21:59:59Z'),
                    snap(1010,10,'2026-10-24T22:00:00Z'),
                    snap(1025,15,'2026-10-24T22:00:01Z'),
                    snap(500,50,'2026-10-25T00:15:00Z'),
                    snap(508,8,'2026-10-25T01:15:00Z'))
        rows = self.index.snapshot()['rows']
        self.assertEqual([(r['day'],r['fresh']) for r in rows], [('2026-10-24',10),('2026-10-25',23)])
        self.append(path, snap(512,4,'2026-10-25T23:00:00Z'))
        self.assertEqual(self.index.snapshot()['rows'][-1]['day'], '2026-10-26')

    def test_mixed_codex_copies_from_task_90(self):
        count = usage(40, 8, 2, 7, 0)
        meta = line('session_meta', {'id': 'thread-a'})
        turn = line('turn_context', {'turn_id': 'a', 'model': 'gpt-6.2-sol'})
        snapshot = line('event_msg', {'type': 'token_count', 'info': {
            'total_token_usage': count, 'last_token_usage': count}})
        response = line('token_usage_record', {'response_id': 'r1', 'turn_id': 'a', 'usage': count})
        rollout, archive = self.codex / 'rollout.jsonl', self.codex / 'archive.jsonl'
        self.append(rollout, meta, turn, response)
        self.append(archive, meta, turn, snapshot)
        result = self.index.snapshot()
        self.assertEqual(result['rows'][0]['fresh'], 30)
        self.assertEqual(result['rows'][0]['assumed_write_tokens'], 2)
        self.assertEqual(result['sources']['Codex']['gaps'], {'2026-10-25': ['mixed_codex']})
        response['payload']['thread_token_usage'] = count
        self.append(archive, response)
        result = self.index.snapshot()
        self.assertEqual(tuple(result['rows'][0][key] for key in FIELDS), (30, 8, 2, 7, 0))
        self.assertEqual(result['sources']['Codex']['gaps'], {})
        self.assertEqual(result['rows'], UsageIndex(self.index.roots).snapshot()['rows'])

    def test_linked_legacy_prefix_and_unpriced_sparse_observation(self):
        meta = line('session_meta', {'id': 'thread'})
        path = self.codex / 'legacy.jsonl'

        def snapshot(total, last, hour):
            return line('event_msg', {'type': 'token_count', 'info': {
                'total_token_usage': usage(total, 0, 0, total, 0),
                'last_token_usage': usage(last, 0, 0, last, 0)}}, f'2026-10-25T{hour}:00:00Z')

        self.append(path, meta, line('turn_context', {'turn_id': 'a', 'model': 'gpt-6.2-sol'}),
                    snapshot(10, 10, '01'), snapshot(35, 4, '02'))
        self.append(self.codex / 'resumed.jsonl', meta, line('token_usage_record', {
            'response_id': 'new', 'thread_id': 'thread', 'model': 'gpt-6.2-astra',
            'usage': usage(12, 0, 0, 12, 0), 'thread_token_usage': usage(47, 0, 0, 47, 0)},
            '2026-10-25T03:00:00Z'))
        result = self.index.snapshot()
        rows = {row['model']: row for row in result['rows']}
        self.assertEqual({model: row['fresh'] for model, row in rows.items()},
                         {'Model nieznany': 25, 'gpt-6.2-sol': 10, 'gpt-6.2-astra': 12})
        self.assertIsNone(rows['Model nieznany']['usd'])
        self.assertEqual(result['sources']['Codex']['gaps'], {})
        self.append(self.codex / 'fork.jsonl', line('session_meta', {'id': 'fork', 'forked_from_id': 'thread'}),
                    meta, snapshot(10, 10, '01'), snapshot(35, 4, '02'))
        fork = self.index.snapshot()
        self.assertEqual(fork['rows'], result['rows'])
        self.assertEqual(fork['sources']['Codex']['gaps'], {'2026-10-25': ['legacy_fork']})

    def test_legacy_overlapping_observations_across_copies(self):
        meta = line('session_meta', {'id': 'legacy'})

        def snapshot(total, last, hour):
            return line('event_msg', {'type': 'token_count', 'info': {
                'total_token_usage': usage(total, 0, 0, total, 0),
                'last_token_usage': usage(last, 0, 0, last, 0)}}, f'2026-10-25T{hour}:00:00Z')

        a = self.codex / 'a.jsonl'
        self.append(a, meta, snapshot(10, 10, '01'), snapshot(20, 10, '02'))
        self.append(self.codex / 'copied-tail.jsonl', meta, snapshot(20, 10, '02'))
        result = self.index.snapshot()
        self.assertEqual(result['rows'][0]['fresh'], 20)
        self.assertEqual(result['sources']['Codex']['gaps'], {})
        self.append(self.codex / 'sparse.jsonl', meta, snapshot(10, 10, '01'), snapshot(30, 5, '03'))
        result = self.index.snapshot()
        self.assertEqual(result['rows'][0]['fresh'], 10)
        self.assertEqual(result['sources']['Codex']['gaps'], {'2026-10-25': ['snapshot_conflict']})

    def test_claude_task_90_replay_growth_then_conflict(self):
        def block(key, model, inp, out, stamp=STAMP, **extra):
            return {'type': 'assistant', 'timestamp': stamp, 'sessionId': 'session',
                    'message': {'id': key, 'model': model, 'content': SECRET,
                                'usage': {'input_tokens': inp, 'output_tokens': out}}, **extra}

        a, b = self.claude / 'a.jsonl', self.claude / 'b.jsonl'
        sonnet, haiku = 'claude-sonnet-5-5', 'claude-haiku-5-5'
        early = block('m1', sonnet, 25, 2)
        later = '2026-10-25T01:00:00Z'
        self.append(a, early, block('m1', sonnet, 25, 9, later), block('m2', haiku, 39, 3, later))
        self.append(b, early)
        result = self.index.snapshot()
        rows = {row['model']: row for row in result['rows']}
        self.assertEqual((rows[sonnet]['fresh'], rows[sonnet]['output'], rows[sonnet]['usd']), (25, 9, None))
        self.assertIsNotNone(rows[haiku]['usd'])
        self.assertEqual(result['sources']['Claude Code']['gaps'], {'2026-10-25': ['stream_incomplete']})
        self.append(b, block('m1', haiku, 20, 12, later))
        result = self.index.snapshot()
        self.assertEqual([(row['model'], row['fresh'], row['output']) for row in result['rows']], [(haiku, 39, 3)])
        self.assertEqual(result['sources']['Claude Code']['gaps'], {'2026-10-25': ['response_conflict']})
        self.assertNotIn(SECRET, repr(self.index.files))
        self.assertEqual(result['rows'], UsageIndex(self.index.roots).snapshot()['rows'])
        b.unlink()
        self.assertEqual(len(self.index.snapshot()['rows']), 2)

    def test_claude_conflicting_request_or_cache_and_missing_id(self):
        def block(key, request='request', ttl='5m'):
            return {'type': 'assistant', 'timestamp': STAMP, 'sessionId': 'same', 'requestId': request,
                    'message': {'id': key, 'model': 'claude-sonnet-5-5', 'usage': {
                        'input_tokens': 2, 'output_tokens': 1, 'cache_creation_input_tokens': 10,
                        'cache_creation': {f'ephemeral_{ttl}_input_tokens': 10}}}}

        a, b = self.claude / 'a.jsonl', self.claude / 'b.jsonl'
        self.append(a, block('cache'), block('request'), block(None), block('known', ttl='1h'))
        self.append(b, block('cache', ttl='1h'), block('request', request='other'), block(None))
        result = self.index.snapshot()
        self.assertEqual(result['sources']['Claude Code']['gaps'],
                         {'2026-10-25': ['missing_identity', 'response_conflict']})
        (row,) = result['rows']
        self.assertEqual((row['write'], row['usd']['write'], row['assumed_write_tokens']), (10, .00004, 0))

    def test_codex_unknown_context_and_identity_do_not_create_price(self):
        path = self.codex / 'unknown.jsonl'
        self.append(path, line('session_meta', {'id': 'one'}),
                    line('turn_context', {'turn_id': 'unrelated', 'model': 'gpt-6.2-sol'}),
                    self.response('m1'), self.response(None))
        result = self.index.snapshot()
        (row,) = result['rows']
        self.assertEqual((row['model'], row['fresh'], row['usd']), ('Model nieznany', 38, None))
        self.assertEqual(result['sources']['Codex']['gaps'], {'2026-10-25': ['missing_identity']})

    def test_claude_progression_across_files_requires_shared_request(self):
        path, tail = self.claude / 'original.jsonl', self.claude / 'tail.jsonl'
        initial = {'type': 'assistant', 'timestamp': STAMP, 'sessionId': 'one',
                   'message': {'id': 'm1', 'model': 'claude-sonnet-5-5',
                               'usage': {'input_tokens': 25, 'output_tokens': 2}}}
        later = dict(initial, timestamp='2026-10-25T01:00:00Z',
                     message=dict(initial['message'], usage={'input_tokens': 25, 'output_tokens': 9}))
        self.append(path, initial)
        self.append(tail, later)
        result = self.index.snapshot()
        self.assertEqual(result['rows'], [])
        self.assertEqual(result['sources']['Claude Code']['gaps'], {'2026-10-25': ['response_conflict']})
        for file, row in [(path, initial), (tail, later)]:
            file.write_text(json.dumps(dict(row, requestId='same')) + '\n')
        result = self.index.snapshot()
        self.assertEqual(result['rows'][0]['output'], 9)
        self.assertEqual(result['sources']['Claude Code']['gaps'], {'2026-10-25': ['stream_incomplete']})

    def test_reported_zero_and_missing_counters_are_distinct(self):
        path = self.claude / 'partial.jsonl'
        row = {'type': 'assistant', 'timestamp': STAMP, 'message': {
            'id': 'zero', 'model': 'claude-sonnet-5-5', 'usage': {'input_tokens': 0, 'output_tokens': 0}}}
        self.append(path, row)
        row['message'].update(id='partial', usage={'input_tokens': 0})
        self.append(path, row)
        result = self.index.snapshot()
        self.assertEqual(result['rows'][0]['usd'], dict.fromkeys(('fresh', 'read', 'write', 'output'), 0))
        self.assertEqual(result['sources']['Claude Code']['gaps'], {'2026-10-25': ['invalid_record']})

    def test_partial_append_resume_rotation_and_disappearance(self):
        path = self.codex / 'tail.jsonl'
        self.append(path, self.response('a'))
        with path.open('ab') as f:
            partial = json.dumps(self.response('b')).encode()
            f.write(partial[:30])
        pending = self.index.snapshot()
        self.assertEqual(pending['rows'][0]['output'], 8)
        self.assertEqual(pending['sources']['Codex']['undated_gaps'], ['pending_tail'])
        with patch('ltc_usage.FileState.parse', side_effect=AssertionError('reread')):
            self.assertEqual(self.index.snapshot()['rows'][0]['output'], 8)
        with path.open('ab') as f:
            f.write(partial[30:] + b'\n{broken\n')
        snapshot = self.index.snapshot()
        self.assertEqual(snapshot['rows'][0]['output'],16)
        self.assertEqual(snapshot['sources']['Codex']['skipped'],1)
        self.assertEqual(snapshot['sources']['Codex']['undated_gaps'], ['invalid_record'])
        self.assertEqual(snapshot['rows'],UsageIndex(self.index.roots).snapshot()['rows'])
        path.rename(self.codex / 'rotated.jsonl')
        self.append(path, self.response('b'),self.response('c'))
        self.assertEqual(self.index.snapshot()['rows'][0]['output'],24)
        path.write_text('')
        self.assertEqual(self.index.snapshot()['rows'][0]['output'],16)
        (self.codex / 'rotated.jsonl').unlink()
        self.assertEqual(self.index.snapshot()['rows'],[])
        self.claude.rmdir()
        self.assertFalse(self.index.snapshot()['sources']['Claude Code']['available'])

    def test_refresh_cache_and_same_inode_rewrite(self):
        path = self.codex / 'append.jsonl'
        self.append(path, self.response('a'))
        self.index.ttl = 60
        with patch('ltc_usage.time.monotonic', return_value=100):
            first = self.index.snapshot()
            self.append(path, self.response('b'))
            self.assertIs(first, self.index.snapshot())
        with patch('ltc_usage.time.monotonic', return_value=161):
            self.assertEqual(self.index.snapshot()['rows'][0]['output'], 16)
        path.write_text('')
        self.append(path, self.response('c'), self.response('d'), self.response('e'))
        with patch('ltc_usage.time.monotonic', return_value=222):
            self.assertEqual(self.index.snapshot()['rows'][0]['output'], 24)

    def test_matching_snapshot_before_first_structured_response(self):
        snap = line('event_msg', {'type':'token_count','info':{
            'last_token_usage':usage(), 'total_token_usage':usage()}})
        path = self.codex / 'transition.jsonl'
        self.append(path, line('session_meta', {'id':'one'}), snap)
        self.assertEqual(self.index.snapshot()['rows'][0]['output'], 8)
        self.append(path, self.response('a', thread_token_usage=usage()))
        self.assertEqual(self.index.snapshot()['rows'][0]['output'], 8)

    def test_all_gpt_prices_and_thresholds(self):
        # Integer nano-USD per token, independently listed published Standard rates.
        prices = {
            'gpt-6.2-astra': (8000, 400, 10000, 20000, 40000),
            'gpt-6.2-sol': (2000, 100, 2500, 5000, 10000),
            'gpt-6-astra': (10000, 1000, 12500, 25000, 50000),
            'gpt-6.1-sol': (2000, 100, 2500, 5000, 10000),
            'gpt-6.1-terra': (1000, 50, 1250, 2500, 5000),
            'gpt-6-luna': (100, 10, 125, 250, 500),
        }
        self.assertEqual(len(STANDARD), 9)
        for model, (fresh, read, short, long, out) in prices.items():
            with self.subTest(model=model):
                self.assertEqual(estimate(model, (1000,270998,2,10,7), (1,1)),
                                 (1000*fresh,270998*read,short+long,10*out))
                self.assertEqual(estimate(model, (1000,270999,2,10,7), (1,1)),
                                 (2000*fresh,2*270999*read,2*(short+long),15*out))
        self.assertIsNone(estimate('codex-auto-review', (100,100,0,5,2)))
        self.assertIsNone(estimate('Model nieznany', (100,100,0,5,2)))
        self.assertIsNone(estimate('gpt-6.2-sol', (400000,0,0,5,2), single=False))

    def test_haiku_request_boundaries_and_ttl_in_daily_aggregate(self):
        def block(key, read, details):
            return {'type':'assistant', 'timestamp':STAMP, 'message':{
                'id':key, 'model':'claude-haiku-5-5','usage':{'input_tokens':5,
                'cache_read_input_tokens':read, 'cache_creation_input_tokens':10, 'cache_creation':details,
                'output_tokens':20, 'output_tokens_details':{'thinking_tokens':12}}}}
        first = block('first',99985, {'ephemeral_5m_input_tokens':3,'ephemeral_1h_input_tokens':7})
        second = block('second',99986, {})
        self.append(self.claude / 'c.jsonl', first, first, second)
        row = self.index.snapshot()['rows'][0]
        self.assertEqual(row['priced_tokens'],200041)
        self.assertEqual(row['assumed_write_tokens'],10)
        self.assertEqual(row['usd'],dict(fresh=3e-6,read=(99985*10+99986*50)/1e9,
                                         write=(3*125+7*200+10*625)/1e9,output=60000/1e9))
        for model, rates in [('claude-opus-5-5',(4000,200,5000,8000,20000)),
                             ('claude-sonnet-5-5',(2000,100,2500,4000,10000))]:
            f,r,w,l,o = rates
            self.assertEqual(estimate(model,(300000,3,5,7,6),(2,3)),(300000*f,3*r,2*w+3*l,7*o))

    def test_priced_and_unpriced_models_remain_separate(self):
        self.append(self.codex / 'c.jsonl',self.response('a',model='codex-auto-review'),
                    self.response('b',model='gpt-6.2-sol',prompt_cache_retention='12h'))
        rows = {r['model']:r for r in self.index.snapshot()['rows']}
        self.assertIsNone(rows['codex-auto-review']['usd'])
        self.assertEqual(rows['codex-auto-review']['priced_tokens'],0)
        self.assertEqual(rows['gpt-6.2-sol']['usd']['write'],.00001)
        self.assertEqual(rows['gpt-6.2-sol']['assumed_write_tokens'],0)

    def test_spring_dst_and_local_midnight(self):
        events = []
        for i, stamp in enumerate(['2026-03-28T22:59:59Z', '2026-03-28T23:00:00Z',
                                  '2026-03-29T00:59:59Z', '2026-03-29T01:00:00Z',
                                  '2026-03-29T22:00:00Z']):
            event = self.response(str(i))
            event['timestamp'] = stamp
            events.append(event)
        self.append(self.codex / 'dst.jsonl', *events)
        rows = self.index.snapshot()['rows']
        self.assertEqual([(r['day'], r['output']) for r in rows],
                         [('2026-03-28',8),('2026-03-29',24),('2026-03-30',8)])


if __name__ == '__main__':
    unittest.main()
