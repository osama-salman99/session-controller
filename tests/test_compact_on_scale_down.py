"""Scaling down compacts first: a session going back to 200k with more than that in it is compacted while it is stopped.

Covers which restarts
ask for it (a lowering, never a raise), the order stop -> compact -> resume, no compaction when the
context fits or has just compacted, the safety checks (never on a running session, never without
memory, resume refused meanwhile), the command (headless, no self-update, the hourly sweep's lock),
and the size read through a real shell.
Run: python3 tests/test_compact_on_scale_down.py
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


for need in ('context_restarts', 'compact_stopped', 'context_now'):
    if not hasattr(server, need):
        print(f'FAIL the server has no {need}: scaling down does not compact')
        sys.exit(1)

server.log = lambda m: None
server.time.sleep = lambda s: None
server.list_sessions_cached = lambda: []

# which restarts compact first
handed = []
got = server.context_restarts(
    start=lambda *a: handed.append(a),
    checked=[('s1', 'A', 200_000, None), ('s2', 'B', 400_000, server.CTX_RAISE_PROMPT)])
check('a lowering compacts anything over the new window', handed[0][4] == 200_000, handed)
check('a raise never compacts', handed[1][4] is None, handed)

# the order inside a restart
steps = []
server.stop = lambda sid: steps.append('stop') or (True, '')
server.live_sessions = lambda: {}
server.resume = lambda sid, title, prompt=None: steps.append('resume') or (True, '')
server.compact_stopped = lambda sid, why: steps.append('compact') or True
for tokens, want, name in ((300_000, ['stop', 'compact', 'resume'], 'over 200k: stop, compact, then resume'),
                           (150_000, ['stop', 'resume'], 'under 200k: no compaction'),
                           (server.CTX_COMPACTED, ['stop', 'resume'], 'just compacted: not again')):
    steps.clear()
    server.context_now = lambda sid, t=tokens: t
    server.restart_session('s9', 'A', None, 'test', 200_000)
    check(name, steps == want, steps)
steps.clear()
server.context_now = lambda sid: 900_000
server.restart_session('s9', 'A', server.CTX_RAISE_PROMPT, 'test')
check('a restart that asks for no compaction does none', steps == ['stop', 'resume'], steps)

# the compaction itself
spec.loader.exec_module(server)          # fresh copy: the fakes above replaced the real ones
server.log = lambda m: None
calls = []
server.docker_exec = lambda *a, **k: calls.append(a) or subprocess.CompletedProcess(a, 0, '', '')
server.claude_binary = lambda: '/bin/claude'
server.memory_gate = lambda: None
server.live_sessions = lambda: {'s9': {}}
check('a session that is running is never compacted', server.compact_stopped('s9', 't') is False and not calls, calls)
server.live_sessions = lambda: {}
server.memory_gate = lambda: 'Only 100MB free'
check('nor one there is no memory for', server.compact_stopped('s9', 't') is False and not calls, calls)
server.memory_gate = lambda: None
sid = '11111111-1111-1111-1111-111111111111'
seen = {}
real = server.docker_exec
server.docker_exec = lambda *a, **k: seen.update(r=server.resume(sid, 'A')) or real(*a, **k)
ok = server.compact_stopped(sid, 't')
check('it compacts a stopped session', ok is True, ok)
check('the session cannot be resumed while it compacts', seen.get('r', (True,))[0] is False and 'compacted' in seen['r'][1], seen)
check('and can be once it is done', sid not in server._COMPACTING)
cmd = ' '.join(calls[-1])
for part, why in (('DISABLE_AUTOUPDATER=1', 'it never updates itself'),
                  (server.COMPACT_LOCK, "it holds the hourly sweep's lock"),
                  ('flock -w', 'it waits for that lock, briefly'),
                  (server.COMPACT_CWD, 'it runs in the home project'),
                  ('--resume', 'it resumes the session headlessly'),
                  ('-p /compact', 'and compacts it')):
    check(why, part in cmd, cmd)
check('the session and binary are passed, not quoted into the script', calls[-1][-2:] == ('/bin/claude', sid), calls[-1])
server.docker_exec = lambda *a, **k: subprocess.CompletedProcess(a, 1, '', 'flock: timeout')
check('a failed compaction is reported, not believed', server.compact_stopped(sid, 't') is False)

# the command, through a real shell and a real flock
tmp = tempfile.mkdtemp()
fake = os.path.join(tmp, 'claude')
with open(fake, 'w') as f:
    f.write('#!/bin/sh\necho "$DISABLE_AUTOUPDATER $PWD $*" > "$(dirname "$0")/ran"\n')
os.chmod(fake, 0o755)
server.COMPACT_LOCK = os.path.join(tmp, 'lock')
server.COMPACT_CWD = tmp
server.claude_binary = lambda: fake
server.docker_exec = lambda *a, **k: subprocess.run(list(a), capture_output=True, text=True)
check('the command runs as written', server.compact_stopped(sid, 't') is True)
ran = open(os.path.join(tmp, 'ran')).read().strip() if os.path.exists(os.path.join(tmp, 'ran')) else ''
check('claude got exactly: --resume <id> -p /compact, from the home project, no self-update',
      ran == f'1 {tmp} --resume {sid} -p /compact', ran)

# the size, through a real shell
server.PROJECT_DIR = tmp
server.docker_exec = lambda *a, **k: subprocess.run(list(a), capture_output=True, text=True)
turn = lambda n: json.dumps({'type': 'assistant', 'message': {'model': 'm', 'usage': {
    'input_tokens': 1, 'cache_read_input_tokens': n - 1}}, 'timestamp': '2026-11-16T10:00:00.000Z'},
    separators=(',', ':')) + '\n'
with open(os.path.join(tmp, f'{sid}.jsonl'), 'w') as f:
    f.write(turn(150_000) + turn(312_000))
check('the size is the last turn, read now', server.context_now(sid) == 312_000, server.context_now(sid))
with open(os.path.join(tmp, f'{sid}.jsonl'), 'a') as f:
    f.write('{"type":"user","isCompactSummary":true}\n')
check('a compaction since then reads as compacted', server.context_now(sid) == server.CTX_COMPACTED,
      server.context_now(sid))

sys.exit(1 if bad else 0)
