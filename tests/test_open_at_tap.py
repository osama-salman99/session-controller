"""A resumed session opens in the Claude app at the tap on its starting card, not after a second tap.

A tap on a starting card means: open this session in the Claude app once it is ready.
On a phone only a finger on a link
reaches the Claude app, so the page lit the card up for a second tap, and it pulsed. A resumed
session keeps its page in the app for life and its transcript names it, so the starting card can be
that link at once. Checks the server reads the page from the transcript's tail, the page links a
starting card to it, a tap ends any wish or light for that card, and leaving the page ends a light.
Run: python3 tests/test_open_at_tap.py
"""
import importlib.util
import json
import os
import re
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


# --- The server: a stopped or starting row carries its page in the Claude app.
tmp = tempfile.mkdtemp()
server.PROJECT_DIR = tmp
sid = 'f0f0f0f0-1111-2222-3333-444444444444'
path = f'{tmp}/{sid}.jsonl'
lines = [{'type': 'bridge-session', 'sessionId': sid, 'bridgeSessionId': 'cse_01AbCdEf', 'lastSequenceNum': 0}]
lines += [{'type': 'user', 'message': {'content': 'x' * 500}}] * 50
lines += [{'type': 'assistant', 'message': {'model': 'claude-opus-5-5', 'usage': {'input_tokens': 5, 'output_tokens': 7}},
           'timestamp': '2026-12-03T19:00:00Z'}]
lines += [{'type': 'system', 'isCompactSummary': True}]
with open(path, 'w') as f:
    f.write('\n'.join(json.dumps(l, separators=(',', ':')) for l in lines) + '\n')
server.docker_exec = lambda *a, timeout=None: subprocess.run(list(a), capture_output=True, text=True)
server._TITLE_CACHE.clear()
server._TITLE_CACHE[path] = (0, [('Orders', sid)])
now = time.time()
server.scan = lambda: ({path: (now - 60, 1)}, {})
server.live_sessions = lambda: {}
server._LAUNCHES.clear()
server._LAUNCHES[sid] = {'started': now, 'error': None}
row = next((r for r in server.list_sessions() if r['session_id'] == sid), {})
check('a resumed session that is starting carries its page in the Claude app',
      row.get('link_id') == 'session_01AbCdEf', row.get('link_id'))
check('...and is starting', row.get('starting'), row)

# --- The page.
page = server.PAGE


def take(start):
    """The page's source from `start` to the end of its first balanced {...} block."""
    if start not in page:
        return ''
    i = page.index(start)
    j = page.index('{', i)
    depth = 0
    for k in range(j, len(page)):
        depth += {'{': 1, '}': -1}.get(page[k], 0)
        if depth == 0:
            return page[i:k + 1]


link_of, open_tap = take('function linkOf('), take('function openTap(')
check('the page has a link for a session before it is up', bool(link_of))
check('a starting card that has a page is that link', bool(re.search(
    r"const link = boot \? \(s\.helper \? '' : linkOf\(s\)\)", page)))
js = (link_of or 'function linkOf() { return ""; }') + '\n' + (open_tap or 'function openTap() {}') + """
let openWhenUp = null, readyToOpen = null;
const misaimed = () => false, meantLink = () => null;
const out = {};
out.resumed = linkOf({session_id: 'a', starting: true, live: false, link_id: 'session_01AbCdEf'});
out.brandNew = linkOf({session_id: 'b', starting: true, live: false, link_id: ''});
out.running = linkOf({session_id: 'c', live: true, bridge_id: 'session_02Xy', link_id: 'session_02Xy'});
out.oddShape = linkOf({session_id: 'd', starting: true, link_id: 'session_1"><b>'});
const classes = new Set(['go']);
const row = {dataset: {id: 'a'}, classList: {remove: c => classes.delete(c)}};
openWhenUp = {id: 'a', at: 0}; readyToOpen = {id: 'a', at: 0};
openTap({currentTarget: {closest: () => row}, preventDefault() {}});
out.tapEnds = openWhenUp === null && readyToOpen === null && !classes.has('go');
console.log(JSON.stringify(out));
"""
r = subprocess.run(['node', '-e', js], capture_output=True, text=True)
out = json.loads(r.stdout.strip().splitlines()[-1]) if r.returncode == 0 else {'err': r.stderr[-300:]}
check('a resumed starting card opens its page in the Claude app',
      out.get('resumed') == 'https://claude.ai/code/session_01AbCdEf', out)
check('a brand-new starting session has no page yet', out.get('brandNew') == '', out)
check('a running card opens its own page', out.get('running') == 'https://claude.ai/code/session_02Xy', out)
check('a page id of the wrong shape is no link', out.get('oddShape') == '', out)
check('a tap on the link ends any wish or light for that card', out.get('tapEnds') is True, out)
m = re.search(r"document\.addEventListener\('visibilitychange', \(\) => \{\n  if \(!document\.hidden\) return;.*?\n\}\);",
              page, re.S)
check('leaving the page ends a lit card', bool(m) and 'readyToOpen = null' in m.group(0))

print('FAILED' if bad else 'all passed')
sys.exit(1 if bad else 0)
