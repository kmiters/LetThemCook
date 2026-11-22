"""Read local token counters incrementally. Only accounting metadata survives parsing."""
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from hashlib import blake2s
import json
import os
from pathlib import Path
import re
import threading
import time
from typing import Optional

from ltc_usage_attribution import Attribution, identifier, instant, timestamp
from ltc_usage_prices import COMPONENTS, VERSION, estimate

UNKNOWN = 'Model nieznany'
FIELDS = ('fresh', 'read', 'write', 'output', 'reasoning')
# Skip the common content-heavy envelope before decoding the body. Other
# layouts still take the normal JSON parser path.
CONTENT_ROW = re.compile(rb'^\s*\{\s*"timestamp"\s*:\s*"[^"\\]*"\s*,\s*(?:"ordinal"\s*:\s*\d+\s*,\s*)?"type"\s*:\s*"response_item"\s*,')


def source_roots():
    codex = Path(os.environ.get('CODEX_HOME') or Path.home() / '.codex')
    claude = Path(os.environ.get('CLAUDE_CONFIG_DIR') or Path.home() / '.claude')
    return {'Codex': [codex / 'sessions', codex / 'archived_sessions'],
            'Claude Code': [claude / 'projects']}


def model_name(value):
    if isinstance(value, str) and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}(?:\[[0-9]+[kKmM]\])?', value):
        return value
    return UNKNOWN


def counters(usage, claude=False):
    if not isinstance(usage, dict):
        raise ValueError('missing usage')
    inp, out = usage['input_tokens'], usage['output_tokens']
    if claude:
        read = usage.get('cache_read_input_tokens', 0)
        write = usage.get('cache_creation_input_tokens', 0)
        reasoning = (usage.get('output_tokens_details') or {}).get('thinking_tokens', 0)
    else:
        read = usage.get('cached_input_tokens', 0)
        write = usage.get('cache_write_input_tokens', 0)
        reasoning = usage.get('reasoning_output_tokens', 0)
    if not all(type(n) is int and n >= 0 for n in (inp, read, write, out, reasoning)):
        raise ValueError('invalid token count')
    fresh = inp if claude else inp - read - write
    if fresh < 0 or reasoning > out:
        raise ValueError('invalid token subsets')
    return (fresh, read, write, out, reasoning)


def optional_id(value):
    return identifier(value) if value is not None else b''


def event_day(stamp):
    return datetime.fromtimestamp(stamp).date().isoformat()


@dataclass(frozen=True)
class Observation:
    stamp: float
    model: str
    counts: tuple
    split: tuple = (0, 0)
    owner: bytes = b''
    request: bytes = b''
    total: tuple = ()
    reported_model: bool = False
    single: bool = True
    explicit_owner: bool = False


@dataclass(frozen=True)
class AttributionKey:
    response: bytes
    owner: bytes
    latest_stamp: float


@dataclass
class FileState:
    identity: tuple
    offset: int = 0
    size: int = -1
    mtime: int = 0
    anchor: bytes = b''
    thread: bytes = b''
    model: str = UNKNOWN
    turns: dict = field(default_factory=dict)
    previous: tuple = ()
    previous_stamp: Optional[float] = None
    fork: bool = False
    skipped: int = 0
    pending_tail: bool = False
    responses: dict = field(default_factory=lambda: defaultdict(dict))
    snapshots: dict = field(default_factory=lambda: defaultdict(set))
    structured: set = field(default_factory=set)
    uncertain_threads: set = field(default_factory=set)
    gaps: set = field(default_factory=set)

    def codex(self, row):
        kind = row.get('type')
        p = row.get('payload')
        if not isinstance(p, dict):
            if kind == 'token_usage_record':
                raise ValueError('missing response payload')
            return
        if kind == 'session_meta':
            thread = identifier(p.get('id') or p.get('session_id'))
            # A copied fork can contain additional headers from its source.
            # These do not establish a new owner for legacy snapshots.
            if self.thread:
                if thread != self.thread and not self.fork:
                    self.gaps.add((instant(row['timestamp']), 'missing_identity'))
                    self.previous = ()
                    self.previous_stamp = None
                    self.thread = b''
                    self.turns.clear()
                    self.model = UNKNOWN
                return
            self.thread = thread
            self.fork = bool(p.get('forked_from_id') or p.get('forked_from_thread_id') or
                             p.get('history_base') or p.get('parent_thread_id'))
        elif kind == 'turn_context':
            self.model = model_name(p.get('model'))
            if p.get('turn_id'):
                turn = identifier(p['turn_id'])
                self.turns.setdefault(turn, set()).add(self.model)
        elif kind == 'token_usage_record':
            owner = optional_id(p.get('thread_id'))
            explicit_owner = bool(owner)
            stamp = instant(row['timestamp'])
            if self.fork and not owner:
                self.structured.add(b'')
                self.uncertain_threads.add(b'')
                self.gaps.add((stamp, 'missing_identity'))
                return
            owner = owner or self.thread
            self.structured.add(owner)
            turn = optional_id(p.get('turn_id'))
            models = self.turns.get(turn, set()) - {UNKNOWN}
            context = next(iter(models)) if len(models) == 1 else UNKNOWN
            counts = counters(p['usage'])
            retention = p['usage'].get('prompt_cache_retention') or p.get('prompt_cache_retention')
            split = {'30m': (counts[2], 0), '12h': (0, counts[2])}.get(retention, (0, 0)) if isinstance(retention, str) else (0, 0)
            try:
                total = counters(p['thread_token_usage']) if p.get('thread_token_usage') is not None else ()
                if total and any(a < b for a, b in zip(total, counts)):
                    raise ValueError('invalid checkpoint')
            except (AttributeError, ValueError, KeyError, TypeError):
                total = ()
                self.gaps.add((stamp, 'invalid_checkpoint'))
            reported = p.get('model') is not None
            model = model_name(p['model']) if reported else context
            key = optional_id(p.get('response_id'))
            if not key:
                self.uncertain_threads.add(owner)
                self.gaps.add((stamp, 'missing_identity'))
                return
            self.responses[key][Observation(stamp, model, counts, split, owner, turn, total, reported,
                                            explicit_owner=explicit_owner)] = None
        elif kind == 'event_msg' and p.get('type') == 'token_count':
            info = p.get('info')
            if isinstance(info, dict) and info.get('total_token_usage') is not None:
                self.snapshot(row['timestamp'], info)
        elif kind == 'event_msg' and p.get('type') == 'thread_settings_applied' and self.fork:
            if optional_id(p.get('thread_id')) == self.thread:
                self.fork = False
                self.model = UNKNOWN

    def snapshot(self, timestamp, info):
        stamp = instant(timestamp)
        total = counters(info['total_token_usage'])
        if self.previous_stamp is not None and stamp < self.previous_stamp:
            self.gaps.add((stamp, 'snapshot_conflict'))
            return
        previous = self.previous
        if previous == total:
            return
        last = counters(info['last_token_usage']) if info.get('last_token_usage') else None
        self.previous = total
        self.previous_stamp = stamp
        if not self.thread:
            self.gaps.add((stamp, 'missing_identity'))
            return
        if self.fork:
            # The same cumulative series can appear in the copied prefix.
            self.gaps.add((stamp, 'legacy_fork'))
            return
        if previous and all(a >= b for a, b in zip(total, previous)):
            delta = tuple(a - b for a, b in zip(total, previous))
        elif total == last:
            delta = last
        else:
            # Retain the checkpoint. A complete copy may establish its delta.
            self.snapshots[self.thread, total].add(Observation(stamp, UNKNOWN, (), total=total))
            return
        if delta[4] > delta[3]:
            self.gaps.add((stamp, 'snapshot_baseline'))
            return
        single = delta == last
        self.snapshots[self.thread, total].add(
            Observation(stamp, self.model if single else UNKNOWN, delta, total=total, single=single))

    def claude(self, row):
        msg = row.get('message') or {}
        if msg.get('model') == '<synthetic>':
            return
        if msg.get('usage') is None:
            if msg.get('id') or msg.get('model'):
                self.gaps.add((instant(row['timestamp']), 'missing_counters'))
            return
        stamp = instant(row['timestamp'])
        counts = counters(msg['usage'], claude=True)
        split = msg['usage'].get('cache_creation')
        writes = (0, 0)
        if split is not None:
            parts = (split.get('ephemeral_5m_input_tokens', 0), split.get('ephemeral_1h_input_tokens', 0))
            if not all(type(n) is int and n >= 0 for n in parts) or sum(parts) > counts[2]:
                raise ValueError('invalid cache split')
            writes = parts
        key = optional_id(msg.get('id'))
        if not key:
            self.gaps.add((stamp, 'missing_identity'))
            return
        owner = optional_id(row.get('sessionId'))
        event = Observation(stamp, model_name(msg.get('model')), counts, writes,
                            owner, optional_id(row.get('requestId')), explicit_owner=bool(owner))
        self.responses[key][event] = None

    def parse(self, line, harness):
        if harness == 'Codex' and CONTENT_ROW.match(line, 0, 256):
            return
        row = None
        try:
            row = json.loads(line)
            if not isinstance(row, dict):
                raise ValueError('invalid row')
            if harness == 'Codex':
                self.codex(row)
            elif harness == 'Claude Code' and row.get('type') == 'assistant':
                self.claude(row)
        except (AttributeError, ValueError, KeyError, TypeError, OverflowError, RecursionError):
            self.skipped += 1
            if isinstance(row, dict) and row.get('type') == 'token_usage_record':
                payload = row.get('payload')
                try:
                    owner = optional_id(payload.get('thread_id')) or self.thread
                except (AttributeError, ValueError):
                    owner = b''
                self.structured.add(owner)
                self.uncertain_threads.add(owner)
            try:
                stamp = instant(row['timestamp'])
            except (AttributeError, ValueError, KeyError, TypeError, OverflowError):
                stamp = None
            self.gaps.add((stamp, 'invalid_record'))


def known_value(events, field, missing):
    values = {getattr(event, field) for event in events} - {missing}
    if len(values) > 1:
        raise ValueError('conflicting observations')
    return next(iter(values), missing)


def grows_in_order(events):
    return all(a.counts[3] <= b.counts[3] and a.counts[4] <= b.counts[4]
               for a, b in zip(events, events[1:]))


def resolve_response(events, claude, copies):
    if len(events) == 1:
        return next(iter(events))
    earliest = min(event.stamp for event in events)
    owner = known_value(events, 'owner', b'')
    request = known_value(events, 'request', b'')
    total = known_value(events, 'total', ())
    reported = [event for event in events if event.reported_model]
    model = known_value(reported or events, 'model', UNKNOWN)
    split = known_value(events, 'split', (0, 0))
    counts = {event.counts for event in events}
    single = len(counts) == 1
    final = max(counts)
    if not single:
        ordered = sorted(events, key=lambda event: (event.stamp, event.counts[3:]))
        if not claude or any(item[:3] != final[:3] for item in counts) or not grows_in_order(ordered):
            raise ValueError('incompatible counters')
        same_request = request and all(event.request == request for event in events)
        witnessed = any({event.counts for event in copy} == counts and grows_in_order(list(copy))
                        for copy in copies)
        if not same_request and not witnessed:
            raise ValueError('unproven streaming progression')
    if not any(event.counts == final and event.model == model and event.split == split for event in events):
        raise ValueError('missing coherent final observation')
    # Growing Claude observations have no terminal marker in the transcript.
    return Observation(earliest, model, final, split, owner, request, total, bool(reported), single)


def resolve_snapshots(snapshots, structured, uncertain_threads, responses, gaps):
    checkpoints = defaultdict(list)
    by_thread = defaultdict(list)
    for event, stamps in responses:
        by_thread[event.owner].append(event)
        for stamp in stamps:
            checkpoints[event.owner, event.total, stamp].append(event.counts)
    # A legacy prefix can survive a format change if its last checkpoint is
    # the baseline of the first structured response in this thread.
    prefixes = {}
    if b'' not in structured | uncertain_threads:
        for thread, events in by_thread.items():
            if thread in uncertain_threads:
                continue
            first = min(events, key=lambda event: event.stamp)
            if not first.total or sum(event.stamp == first.stamp for event in events) != 1:
                continue
            baseline = tuple(a - b for a, b in zip(first.total, first.counts))
            if any(not event.total or any(a - b < c for a, b, c in zip(event.total, event.counts, baseline))
                   for event in events):
                continue
            matches = {event.stamp for event in snapshots.get((thread, baseline), ())
                       if event.counts and event.stamp < first.stamp}
            if len(matches) == 1:
                prefixes[thread] = (matches.pop(), baseline)
    legacy = defaultdict(list)
    for (thread, total), observations in snapshots.items():
        events = [event for event in observations if event.counts]
        if not events:
            for event in observations:
                gaps.add((event.stamp, 'snapshot_baseline'))
            continue
        stamp = min(event.stamp for event in events)
        if any(event.stamp != stamp or event.counts != events[0].counts for event in events):
            gaps.update((event.stamp, 'snapshot_conflict') for event in events)
            continue
        models = {event.model for event in events} - {UNKNOWN}
        single = all(event.single for event in events) and len(models) <= 1
        model = next(iter(models)) if single and models else UNKNOWN
        event = Observation(stamp, model, events[0].counts, total=total, single=single)
        if thread in structured or b'' in structured:
            # Coinciding response and checkpoint vectors at the same observation
            # time are redundant. Other mixed ranges have no proven boundary.
            matches = checkpoints.get((thread, total, stamp), ())
            if len(matches) == 1 and event.counts == matches[0]:
                continue
            prefix_stamp, baseline = prefixes.get(thread, (None, ()))
            if prefix_stamp is None or stamp > prefix_stamp or any(a > b for a, b in zip(total, baseline)):
                gaps.add((stamp, 'mixed_codex'))
                continue
        legacy[thread].append(event)

    for events in legacy.values():
        # The scalar projection detects intersecting cumulative intervals even
        # when two partial copies observed different checkpoints of the same span.
        intervals = sorted(
            ((sum(e.total[:4]) - sum(e.counts[:4]), sum(e.total[:4]), e)
             for e in events), key=lambda item: item[:2])
        end = -1
        for i, (start, stop, event) in enumerate(intervals):
            overlaps_next = i + 1 < len(intervals) and intervals[i + 1][0] < stop
            if start < end or overlaps_next:
                gaps.add((event.stamp, 'snapshot_conflict'))
            else:
                yield event
            end = max(end, stop)


def anchor_at(stream, offset):
    length = min(256, offset)
    stream.seek(offset - length)
    return blake2s(stream.read(length), digest_size=16).digest()


def read_file(path, harness, state):
    stat = path.stat()
    if state and (state.identity, state.size, state.mtime) == ((stat.st_dev, stat.st_ino), stat.st_size, stat.st_mtime_ns):
        return state
    with path.open('rb') as stream:
        stat = os.fstat(stream.fileno())
        identity = (stat.st_dev, stat.st_ino)
        if (not state or state.identity != identity or stat.st_size <= state.size
                or anchor_at(stream, state.offset) != state.anchor):
            state = FileState(identity)
        stream.seek(state.offset)
        # Freeze the read boundary so an active writer cannot monopolize refresh.
        while state.offset < stat.st_size:
            line = stream.readline(stat.st_size - state.offset)
            if not line.endswith(b'\n'):
                break
            state.parse(line, harness)
            state.offset += len(line)
        state.anchor = anchor_at(stream, state.offset)
        state.size, state.mtime = stat.st_size, stat.st_mtime_ns
        state.pending_tail = state.offset < stat.st_size
        return state


class UsageIndex:
    def __init__(self, roots=None, ttl=60, attribution_db=None):
        self.roots = source_roots() if roots is None else roots
        self.ttl = ttl
        self.files = {}
        self.lock = threading.Lock()
        self.expires = 0
        self.result = None
        self.attribution_db = Path(attribution_db).expanduser().resolve() if attribution_db else None

    def refresh(self):
        files = {}
        sources = {}
        for harness, roots in self.roots.items():
            errors = []
            seen = 0
            for root in roots:
                if not root.is_dir():
                    continue
                seen += 1
                for parent, dirs, names in os.walk(root, onerror=errors.append):
                    for name in names:
                        if not name.endswith('.jsonl'):
                            continue
                        path = Path(parent) / name
                        if path.is_symlink():
                            continue
                        key = (harness, path)
                        try:
                            files[key] = read_file(path, harness, self.files.get(key))
                        except OSError as error:
                            errors.append(error)
            sources[harness] = {'available': bool(seen), 'errors': len(errors), 'files': 0, 'skipped': 0}
        self.files = files
        rows = []
        project_rows = []
        attribution = Attribution.load(self.attribution_db)
        for harness, status in sources.items():
            responses = defaultdict(list)
            snapshots = defaultdict(set)
            structured = set()
            uncertain_threads = set()
            gaps = set()
            for (source, _), state in files.items():
                if source != harness:
                    continue
                status['files'] += 1
                status['skipped'] += state.skipped
                structured.update(state.structured)
                uncertain_threads.update(state.uncertain_threads)
                gaps.update(state.gaps)
                if state.pending_tail:
                    gaps.add((None, 'pending_tail'))
                for key, events in state.responses.items():
                    responses[key].append(events)
                for key, events in state.snapshots.items():
                    snapshots[key].update(events)
            resolved = []
            response_observations = []
            for key, copies in responses.items():
                events = set().union(*copies) if len(copies) > 1 else copies[0]
                try:
                    event = resolve_response(events, harness == 'Claude Code', copies)
                except ValueError:
                    gaps.update((event.stamp, 'response_conflict') for event in events)
                    uncertain_threads.update(event.owner for event in events)
                    continue
                if harness == 'Codex':
                    stamps = {item.stamp for item in events if item.total and item.total == event.total}
                    response_observations.append((event, stamps))
                elif not event.single:
                    gaps.update((item.stamp, 'stream_incomplete') for item in events)
                owner = event.owner if any(item.explicit_owner for item in events) else b''
                resolved.append((event, AttributionKey(key, owner, max(item.stamp for item in events))))
            if snapshots:
                resolved.extend((event, AttributionKey(b'', b'', event.stamp)) for event in
                                resolve_snapshots(snapshots, structured, uncertain_threads, response_observations, gaps))
            dated = defaultdict(set)
            for stamp, reason in gaps:
                dated[event_day(stamp) if stamp is not None else None].add(reason)
            status['undated_gaps'] = sorted(dated.pop(None, ()))
            status['gaps'] = {day: sorted(reasons) for day, reasons in sorted(dated.items())}
            groups = defaultdict(Counter)
            partitions = defaultdict(Counter)
            latest = {}
            for event, identity in resolved:
                day, model = event_day(event.stamp), event.model
                counts, split, single = event.counts, event.split, event.single
                group = groups[day, model]
                components = dict(zip(FIELDS, counts))
                group.update(components)
                project, reason = attribution.assign(harness, identity.owner, identity.response,
                                                     event.stamp, identity.latest_stamp)
                bucket = (day, model, project, reason)
                partitions[bucket].update(components)
                partitions[bucket]['observations'] += 1
                latest[bucket] = max(latest.get(bucket, identity.latest_stamp), identity.latest_stamp)
                costs = estimate(model, counts, split, single)
                if costs is not None:
                    group['priced_requests'] += 1
                    group['priced_tokens'] += sum(counts[:4])
                    group['assumed_write_tokens'] += counts[2] - sum(split)
                    for key, cost in zip(COMPONENTS, costs):
                        group['nano_' + key] += cost
                else:
                    group['unpriced_observations'] += 1
            for (day, model), counts in sorted(groups.items()):
                usd = None
                if counts['priced_requests']:
                    usd = {key: counts['nano_' + key] / 1_000_000_000 for key in COMPONENTS}
                rows.append(dict(day=day, harness=harness, model=model, usd=usd,
                                 priced_tokens=counts['priced_tokens'], unpriced_observations=counts['unpriced_observations'],
                                 assumed_write_tokens=counts['assumed_write_tokens'],
                                 **{key: counts[key] for key in FIELDS}))
            for bucket, counts in sorted(partitions.items(), key=lambda item: (
                    item[0][0], item[0][1], item[0][2] is None, item[0][2] or 0, item[0][3] or '')):
                day, model, project, reason = bucket
                project_rows.append(dict(day=day, harness=harness, model=model, project_id=project,
                                         reason=reason, latest_source_at=timestamp(latest[bucket]), **counts))
        now = datetime.now().astimezone()
        return dict(pricing_version=VERSION, rows=rows, sources=sources, today=now.date().isoformat(),
                    updated=now.isoformat(timespec='seconds'), zone=now.tzname(),
                    attribution=dict(version=1, evidence=attribution.state, rows=project_rows,
                                     projects={key: attribution.projects[key] for key in sorted({
                                         row['project_id'] for row in project_rows if row['project_id'] is not None})}))

    def snapshot(self):
        with self.lock:
            if self.result is None or time.monotonic() >= self.expires or self.result['today'] != datetime.now().date().isoformat():
                self.result = self.refresh()
                self.expires = time.monotonic() + self.ttl
            return self.result
