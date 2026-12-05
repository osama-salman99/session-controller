"""A session ending its turn to wait on another session shows On hold, not Idle.

A session waiting for a signal from another session used to show as Idle, which misleads:
an idle session looks like one that can be closed. A session
that ends its turn to wait now runs `claims.py wait "<what>"`; the claims board is read with the
registry on every refresh, and the page shows On hold with what it waits for, and Stop asks first.
Run: python3 tests/test_on_hold.py
"""
import importlib.util
import json
import os
import sys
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


vps, other = 'a' * 8 + '-1111-1111-1111-111111111111', 'b' * 8 + '-2222-2222-2222-222222222222'
board = getattr(server, 'CLAIMS_DIR', '/home/coder/.claude/shared/claims')
check('the refresh reads the claims board', board in server.LIVE_SCRIPT and '===CLAIMS' in server.LIVE_SCRIPT)
lines = ['===REG',
         '--/home/coder/.claude/sessions/101.json',
         json.dumps({'sessionId': vps, 'name': 'VPS', 'status': 'idle', 'pid': 101}),
         '--/home/coder/.claude/sessions/102.json',
         json.dumps({'sessionId': other, 'name': 'Apps', 'status': 'idle', 'pid': 102}),
         '===CLAIMS',
         f'--{board}/{vps}.json',
         json.dumps({'session': vps, 'task': 'Upgrade check', 'status': 'idle',
                     'waiting': {'what': "Security session's go", 'since': int(time.time()) - 600, 'stops': 3}}),
         f'--{board}/{other}.json',
         json.dumps({'session': other, 'task': 'Cart fix', 'status': 'idle'}),
         '===PROC',
         '101 1000 1 claude --name VPS',
         '102 1000 1 claude --name Apps']
live = server.parse_live(lines)
check('both sessions are live', set(live) == {vps, other}, sorted(live))
check('the waiting session is marked on hold, with since when',
      (live.get(vps) or {}).get('waiting', {}).get('since'), live.get(vps))
# The reason never fit on the card and said too little in two words:
# it no longer leaves the server.
check('what it waits for is not passed on', 'what' not in ((live.get(vps) or {}).get('waiting') or {}),
      live.get(vps))
check('a claim with no wait is plain idle', not (live.get(other) or {}).get('waiting'), live.get(other))
stale = [json.dumps({'session': vps, 'task': 'Report', 'status': 'idle',
                     'waiting': {'what': "the reviewer's answer", 'since': int(time.time()) - 7 * 3600, 'stops': 0}})
         if x.startswith('{"session": "' + vps) else x for x in lines]
old_wait = server.parse_live(stale)
check('a hold seven hours old is a wait on the outside world: back to Idle',
      not (old_wait.get(vps) or {}).get('waiting'), old_wait.get(vps))

path = f'{server.PROJECT_DIR}/{vps}.jsonl'
server.scan = lambda: ({path: (1000.0, 0)}, live)
server.live_sessions = lambda: live
server._TITLE_CACHE.clear()
server._TITLE_CACHE[path] = (0, [('VPS', vps)])
rows = {r['session_id']: r for r in server.list_sessions()}
check('the named row says it is waiting', (rows.get(vps) or {}).get('waiting'), rows.get(vps))
check('the unnamed row passes it on too', 'waiting' in (rows.get(other) or {}), rows.get(other))

page = server.PAGE
check('the page shows On hold for an idle session that is waiting',
      "if (s.status === 'idle' && s.waiting)" in page and '>On hold</span>' in page)
check('the page no longer shows what it waits for', 'when why' not in page and 'waiting.what' not in page)
check('an On hold card shows how long it has waited, like Idle',
      "if (s.status !== 'idle') return '';\n    const a = ago(s.mtime);" in page)
check('Stop asks first on a session on hold', "!s.commands && !s.waiting)" in page)

print('all good' if not bad else f'{bad} failed')
sys.exit(1 if bad else 0)
