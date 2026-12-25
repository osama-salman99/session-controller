"""A context-window restart never kills a session's helpers.

Helpers (subagents) run inside their session's process, so a session can look idle while ten of
them work, and a restart kills them and loses their work. context_check() leaves such a session
alone and asks again on a later pass; a finished helper, or one silent for hours, does not count.
Run: python3 tests/test_restart_spares_helpers.py
"""
import importlib.util
import os
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location('server', os.path.join(HERE, '..', 'server.py'))
server = importlib.util.module_from_spec(spec)
spec.loader.exec_module(server)

bad = 0


def check(name, ok, got=''):
    global bad
    bad += not ok
    print(('ok   ' if ok else 'FAIL ') + name + ('' if ok else f': {got!r}'))


if not hasattr(server, 'helpers_running'):
    print('FAIL the server has no helpers_running: a restart can kill working helpers')
    sys.exit(1)

tmp = tempfile.mkdtemp()
server.PROJECT_DIR = tmp
server.CTX_PAUSE_DIR = os.path.join(tmp, "ctx-pause")
# input always given: without it the pause request's `cat` waits for the terminal the test runs in.
server.docker_exec = lambda *a, **k: subprocess.run(list(a), capture_output=True, text=True, input=k.get('input') or '')
server._CTX_RUNNING = {}
sid = '44444444-4444-4444-4444-444444444444'
sub = os.path.join(tmp, sid, 'subagents')
os.makedirs(sub)


def helper(name, finished, age=0):
    meta = os.path.join(sub, f'agent-{name}.meta.json')
    log = os.path.join(sub, f'agent-{name}.jsonl')
    with open(meta, 'w') as f:
        f.write('{"agentType":"general-purpose","requestShape":"background"'
                + (',"finished":true' if finished else '') + '}')
    with open(log, 'w') as f:
        f.write('{}\n')
    t = time.time() - age
    os.utime(log, (t, t))
    os.utime(meta, (t, t))


def raise_now():
    server._CTX_TRIED.clear()
    server._CTX_TRIES.clear()
    live = {sid: {'name': 'Worker', 'status': 'idle', 'commands': 0}}
    return server.context_check(time.time(), live, {'Worker': 400_000})


check('no helpers: nothing holds the restart', server.helpers_running(sid) == 0, server.helpers_running(sid))
helper('done', True)
helper('dead', False, age=7 * 3600)
check('finished helpers and long-silent ones do not count', server.helpers_running(sid) == 0,
      server.helpers_running(sid))
check('so the raise restarts the session', len(raise_now()) == 1)
helper('busy1', False)
helper('busy2', False, age=600)
check('two working helpers are counted', server.helpers_running(sid) == 2, server.helpers_running(sid))
check('and the raise waits instead of killing them', raise_now() == [], raise_now())
helper('busy1', True)
helper('busy2', True)
check('once they finish, the restart goes ahead', len(raise_now()) == 1)
check('a session with no helper folder at all counts none',
      server.helpers_running('55555555-5555-5555-5555-555555555555') == 0)

print('PASS' if not bad else f'{bad} FAILED')
sys.exit(1 if bad else 0)
