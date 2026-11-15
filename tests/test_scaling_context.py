"""Scaling context: a session that keeps compacting gets a bigger window by itself, and gives it back.

It scales up and down, and no session may ever get stuck. Covers the plan (up after 3 automatic compactions in an hour, down after 2 quiet hours, at
most 3 raised, the hourly timer's manual /compact not counted), the transcript scan run through a
real shell, the cap on restarts for one change, and a restart that keeps bringing a stopped session
back when its first resume is refused.
Run: python3 tests/test_scaling_context.py
"""
import importlib.util
import json
import os
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location('server', os.path.join(HERE, '..', 'server.py'))
server = importlib.util.module_from_spec(spec)
spec.loader.exec_module(server)

bad = 0


def check(name, ok, got=''):
    global bad
    bad += not ok
    print(('ok   ' if ok else 'FAIL ') + name + ('' if ok else f': {got!r}'))


for need in ('scale_plan', 'compactions', '_restart', 'CTX_GIVE_UP'):
    if not hasattr(server, need):
        print(f'FAIL the server has no {need}: scaling context is missing')
        sys.exit(1)

now = 10_000_000.0
live = {f'id{i}': {'name': n} for i, n in enumerate(['A', 'B', 'C', 'D', 'E'])}
live['h'] = {'name': 'helper', 'helper': True}
since = lambda secs_ago: server.time.strftime('%Y-%m-%d %H:%M', server.time.gmtime(now - secs_ago))
busy = [now - 3000, now - 1800, now - 600]

# scale up
up, down = server.scale_plan(now, live, {}, {'A': busy, 'B': [now - 600, now - 300], 'helper': busy})
check('3 automatic compactions in an hour scale a session up', up == ['A'], up)
check('2 do not, and a helper never does', 'B' not in up and 'helper' not in up, up)
up, _ = server.scale_plan(now, live, {}, {'A': [now - 5000, now - 4000, now - 600]})
check('3 spread over more than an hour do not', up == [], up)
limits = {n: {'window': '400k', 'since': since(600)} for n in ('A', 'B', 'C')}
up, _ = server.scale_plan(now, live, limits, {n: busy for n in 'ABCDE'})
check('no more than 3 sessions run scaled up at once', up == [], up)
limits = {n: {'window': '400k', 'since': since(600)} for n in ('A', 'B')}
up, _ = server.scale_plan(now, live, limits, {n: busy for n in 'ABCDE'})
check('the last free place goes to one session', len(up) == 1, up)

# scale down
limits = {'A': {'window': '400k', 'since': since(9000)}, 'B': {'window': '400k', 'since': since(9000)},
          'C': {'window': '400k', 'since': since(600)}, 'Gone': {'window': '400k', 'since': since(9000)}}
_, down = server.scale_plan(now, live, limits, {'A': [now - 8000], 'B': [now - 1200], 'C': []})
check('2 hours without compacting scale a session back down', 'A' in down, down)
check('a recent compaction keeps it up', 'B' not in down, down)
check('so does a raise less than 2 hours old', 'C' not in down, down)
check("a stopped session's old raise is dropped too", 'Gone' in down, down)
_, down = server.scale_plan(now, live, {'D': {'window': '400k', 'since': since(9000)}}, {})
check('a running session not read yet is never scaled down blind', down == [], down)

# the scan, through a real shell
tmp = tempfile.mkdtemp()
path = os.path.join(tmp, 's.jsonl')
rec = lambda trig, ts: json.dumps({'type': 'system', 'subtype': 'compact_boundary',
                                   'compactMetadata': {'trigger': trig}, 'timestamp': ts},
                                  separators=(',', ':')) + '\n'   # compact JSON, as claude writes it
iso = lambda e: server.time.strftime('%Y-%m-%dT%H:%M:%S.000Z', server.time.gmtime(e))
t0 = server.time.time()
with open(path, 'w') as f:
    f.write('{"type":"user","timestamp":"x"}\n' + rec('auto', iso(t0 - 1800)) + rec('manual', iso(t0 - 900)))
server.docker_exec = lambda *a, **k: subprocess.run(list(a), capture_output=True, text=True)
got = server.compactions([path])
check('the scan finds automatic compactions only', len(got.get(path, [])) == 1, got)
with open(path, 'a') as f:
    f.write('x' * 200_000 + '\n' + rec('auto', iso(t0 - 60)))
got = server.compactions([path])
check('the next pass adds new ones without counting the old twice', len(got.get(path, [])) == 2, got)

# never restarted over and over
server._LIMIT_WAITS.clear()
server._CTX_TRIED.clear()
server.running_windows = lambda: {}
server._LAST_CACHE.clear()
started = 0
t = now
for _ in range(10):
    started += len(server.context_check(t, {'s1': {'name': 'A'}}, {'A': 400_000}))
    t += server.CTX_RETRY + 1
check(f'a change that never lands is tried {server.CTX_GIVE_UP} times, then left', started == server.CTX_GIVE_UP, started)
server._CTX_TRIES.clear()
server._CTX_TRIED.clear()
server._LIMIT_WAITS['s1'] = now
check('a session waiting out the usage limit is left to that watcher',
      server.context_check(now, {'s1': {'name': 'A'}}, {'A': 400_000}) == [])

# a restart never leaves a session stopped
calls = []
answers = iter([(False, 'Only 100MB free'), (False, 'Only 100MB free'), (True, '')])
server.stop = lambda sid: (True, '')
server.live_sessions = lambda: {}
server.resume = lambda sid, title, prompt=None: calls.append(sid) or next(answers)
server.time.sleep = lambda s: None
server.list_sessions_cached = lambda: []
server.restart_session('s9', 'A', None, 'test')
check('a refused resume after the stop is tried again until it comes back', len(calls) == 3, calls)
check('and the restart is no longer marked as running', 's9' not in server._RESTARTING)
sys.exit(1 if bad else 0)
