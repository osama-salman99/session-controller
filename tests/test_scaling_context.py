"""Scaling context: a session that keeps compacting gets a bigger window by itself, and gives it back.

It scales up and down, and no session may ever get stuck. Covers the plan (up after 3 automatic compactions in an hour,
or 2 within 20 minutes, or 1 when it had such a burst in the last 3 days; down after 2 quiet hours, at most 3 raised, the
hourly timer's manual /compact not counted; a raise dropped when its task ended does not come straight back), the memory of
bursts, the transcript scan run through a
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
check('3 automatic compactions in an hour scale a session up', list(up) == ['A'], up)
check('2 do not, and a helper never does', 'B' not in up and 'helper' not in up, up)
up, _ = server.scale_plan(now, live, {}, {'A': [now - 5000, now - 4000, now - 600]})
check('3 spread over more than an hour do not', not up, up)
limits = {n: {'window': '400k', 'since': since(600)} for n in ('A', 'B', 'C')}
up, _ = server.scale_plan(now, live, limits, {n: busy for n in 'ABCDE'})
check('no more than 3 sessions run scaled up at once', not up, up)
limits = {n: {'window': '400k', 'since': since(600)} for n in ('A', 'B')}
up, _ = server.scale_plan(now, live, limits, {n: busy for n in 'ABCDE'})
check('the last free place goes to one session', len(up) == 1, up)

# scale up early, while it works
work = {'w': {'name': 'W', 'status': 'busy'}, 'x': {'name': 'X', 'status': 'idle'}}
two, one = [now - 700, now - 30], [now - 30]
up, _ = server.scale_plan(now, work, {}, {'W': two, 'X': two})
check('2 within 20 minutes scale up a session that is working', 'W' in up, up)
check('but not one that is done', 'X' not in up, up)
up, _ = server.scale_plan(now, work, {}, {'W': [now - 2400, now - 30]})
check('2 that are 40 minutes apart do not', not up, up)
up, _ = server.scale_plan(now, work, {}, {'W': one, 'X': one})
check('the first compaction alone does not', not up, up)
up, _ = server.scale_plan(now, work, {}, {'W': one, 'X': one}, {'W': now - 2 * 86400, 'X': now - 2 * 86400})
check('it does when the session had a burst 2 days ago', list(up) == ['W'], up)
up, _ = server.scale_plan(now, work, {}, {'W': one}, {'W': now - 4 * 86400})
check('a burst 4 days ago no longer counts', not up, up)
up, _ = server.scale_plan(now, work, {}, {'W': [now - 1500]}, {'W': now - 86400})
check('nor does a compaction it has worked on from for 25 minutes', not up, up)

# a raise dropped at the end of its task stays dropped
files = {server.CTX_LIMITS_PATH: {'W': {'window': '400k', 'since': since(600)}}, server.CTX_BURSTS_PATH: {}}
writes = []
real_read, real_exec, real_scan = server._read_json, server.docker_exec, server.compactions


def fake_exec(*a, **k):
    path = next((x for x in a if x in files), None)
    if path:
        files[path] = json.loads(k['input'])
        writes.append(path)


server._read_json = lambda p: json.loads(json.dumps(files[p]))
server.docker_exec = fake_exec
server.compactions = lambda paths: {p: list(seen) for p in paths}
only = {'w': {'name': 'W', 'status': 'busy'}}
seen = [now - 700, now - 30]
server.scale_context(now, only)
check('a burst is remembered', files[server.CTX_BURSTS_PATH] == {'W': now - 30}, files)
n = len(writes)
server.scale_context(now + 60, only)
check('and written once, not every minute', len(writes) == n, writes)
files[server.CTX_LIMITS_PATH] = {}      # claims.py done
server.scale_context(now + 120, only)
check('the same compactions do not raise it again', files[server.CTX_LIMITS_PATH] == {}, files)
seen.append(now + 150)
server.scale_context(now + 180, only)
check('a new one does', 'W' in files[server.CTX_LIMITS_PATH], files)
server._CTX_LAST_RAISED.clear()
server._read_json, server.docker_exec, server.compactions = real_read, real_exec, real_scan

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

# what a raised session is told: nothing you can see, unless it has to be
def told(entry, paused=False):
    server._LIMIT_WAITS.clear()
    server._CTX_TRIES.clear()
    server._CTX_TRIED.clear()
    server._CTX_PAUSED.clear()
    if paused:
        server._CTX_PAUSED['s1'] = now
    got = server.context_check(now, {'s1': {'name': 'A', **entry}}, {'A': 400_000})
    server._CTX_PAUSED.clear()
    return got[0][3]


check('a working session carries on with nothing in the chat', told({'status': 'busy'}) == server.CONTINUE_HIDDEN)
check('an idle one is told nothing', told({'status': 'idle'}) is None)
check('one waiting for a command gets the message', told({'status': 'idle', 'commands': 1}) == server.CTX_RAISE_PROMPT)
check('so does one whose helpers were paused', 'helpers' in told({'status': 'busy'}, paused=True))
ran = []
real_run, real_model, real_wanted = server.subprocess.run, server.launch_model, server.wanted_windows
server.launch_model = lambda *a: (None, None)
server.wanted_windows = lambda: {}
server.claude_binary = lambda: 'claude'
server.note_running_window = lambda *a: None
server.docker_exec = lambda *a, **k: None
server.subprocess.run = lambda args, **k: ran.append(args) or subprocess.CompletedProcess(args, 0, '', '')
server.launch('s1', 'A', prompt=server.CONTINUE_HIDDEN)
server.launch('s1', 'A', prompt='hello')
server.subprocess.run, server.launch_model, server.wanted_windows = real_run, real_model, real_wanted
flag = 'CLAUDE_CODE_RESUME_INTERRUPTED_TURN=1'
check('the hidden way sets the flag and sends no message', flag in ran[0] and '--' not in ran[0], ran[0][-3:])
check('a message goes without the flag', flag not in ran[1] and ran[1][-2:] == ['--', 'hello'], ran[1][-3:])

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

# the hidden way did not take: it is restarted once more, with the message
sent, state = [], {}
server.stop = lambda sid: state.clear() or (True, '')


def fake_resume(sid, title, prompt=None):
    sent.append(prompt)
    state[sid] = {'status': 'idle' if prompt == server.CONTINUE_HIDDEN and stuck else 'busy'}
    return True, ''


clock = [now]
server.resume = fake_resume
server.live_sessions = lambda: dict(state)
server.time.sleep = lambda s: clock.__setitem__(0, clock[0] + s)
server.time.time = lambda: clock[0]
stuck = True
server.restart_session('s9', 'A', server.CONTINUE_HIDDEN, 'test')
check('a session that stays idle gets the message', sent == [server.CONTINUE_HIDDEN, server.CTX_RAISE_PROMPT], sent)
sent.clear()
stuck = False
server.restart_session('s9', 'A', server.CONTINUE_HIDDEN, 'test')
check('one that works is left alone', sent == [server.CONTINUE_HIDDEN], sent)
sys.exit(1 if bad else 0)
