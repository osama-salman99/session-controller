"""A session given a bigger context window for a big task gets it, and only it.

launch() passes --autocompact for a session named in context-limits.json, and
remembers what each session was launched with. context_check() restarts a
session whose window should change: a raise at once (even mid-step, told to
carry on), a reset only after it has sat idle, and never twice in a row.
Run: python3 tests/test_context_window.py
"""
import importlib.util
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location('server', os.path.join(HERE, '..', 'server.py'))
server = importlib.util.module_from_spec(spec)
spec.loader.exec_module(server)

bad = 0


def check(name, ok, got=''):
    global bad
    bad += not ok
    print(('ok   ' if ok else 'FAIL ') + name + ('' if ok else f': {got!r}'))


wanted = {}
written = []
server.wanted_windows = lambda: dict(wanted)
server.docker_exec = lambda *a, **k: (written.append((a, k.get('input'))) or
                                      subprocess.CompletedProcess(a, 0, '', ''))
server.fleet_pin = lambda: ('claude-opus-5-5', 'high')
server.claude_binary = lambda: '/x/claude'
server._CTX_RUNNING = {}
argvs = []
server.subprocess.run = lambda args, **k: (argvs.append(args) or
                                           subprocess.CompletedProcess(args, 0, '', ''))

# launch
wanted['Deploy'] = 400_000
server.launch('11111111-1111-1111-1111-111111111111', 'Deploy')
a = argvs[-1]
check('a raised session launches with --autocompact 400k',
      '--autocompact' in a and a[a.index('--autocompact') + 1] == '400k', a)
check('and is remembered as running at 400k', server.window_for('Deploy') == 400_000,
      server.running_windows())
server.launch('22222222-2222-2222-2222-222222222222', 'Garden')
check('any other session launches without it', '--autocompact' not in argvs[-1], argvs[-1])
check('and shows the normal window', server.window_for('Garden') == 200_000)

# window_tokens
for v, want in (('400k', 400_000), ('1M', 1_000_000), (300000, 300_000), ('50k', None),
                ('2M', None), ('lots', None), (True, None)):
    check(f'window_tokens({v!r})', server.window_tokens(v) == want, server.window_tokens(v))

# context_check
now = 10_000_000.0
sid = '33333333-3333-3333-3333-333333333333'
path = f'{server.PROJECT_DIR}/{sid}.jsonl'
server._CTX_RUNNING = {}
server._CTX_TRIED.clear()
busy = {sid: {'name': 'Home Control', 'status': 'busy', 'commands': 1}}
got = server.context_check(now, busy, {'Home Control': 400_000})
check('a raise restarts the session at once, even mid-step, and it carries on with nothing in the chat',
      got == [(sid, 'Home Control', 400_000, server.CONTINUE_HIDDEN)], got)
got = server.context_check(now + 60, busy, {'Home Control': 400_000})
check('and is not tried again a minute later', got == [], got)

server._CTX_RUNNING = {'Home Control': 400_000}
server._CTX_TRIED.clear()
server._LAST_CACHE[path] = now - 60
idle = {sid: {'name': 'Home Control', 'status': 'idle', 'commands': 0}}
check('equal windows: nothing to do', server.context_check(now, idle, {'Home Control': 400_000}) == [])
check('a reset waits while the session is busy', server.context_check(now, busy, {}) == [])
check('a reset waits until it has been idle 10 minutes', server.context_check(now, idle, {}) == [])
server._LAST_CACHE[path] = now - 700
got = server.context_check(now, idle, {})
check('then restarts it at 200k with no message', got == [(sid, 'Home Control', 200_000, None)], got)
check('helpers are never touched',
      server.context_check(now, {sid: {'name': 'x', 'helper': True}}, {'x': 400_000}) == [])

# Two launches at once must not interleave their writes of the record.
import threading, time as _t
server._CTX_RUNNING = {}
inside, worst = [0], [0]
def slow_exec(*a, **k):
    if k.get('input') is not None:
        inside[0] += 1
        worst[0] = max(worst[0], inside[0])
        _t.sleep(0.05)
        inside[0] -= 1
    return subprocess.CompletedProcess(a, 0, '', '')
server.docker_exec = slow_exec
ts = [threading.Thread(target=server.note_running_window, args=(n, 400_000)) for n in 'ab']
[t.start() for t in ts]; [t.join() for t in ts]
check('two records written at once are written one after the other', worst[0] == 1, worst[0])

sys.exit(1 if bad else 0)
