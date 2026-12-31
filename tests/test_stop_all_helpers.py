"""Stop all stops the running sessions, not the helpers.

The page counts helpers (a hook's headless `claude -p`, mostly the precompact distiller) apart from
Running, yet under "Running 4" Stop all asked "Stop all 5 sessions?", named the distiller and killed
it mid-summary. Checks the server's stop_all() and the page's stopAll().
Run: python3 tests/test_stop_all_helpers.py
"""
import ast
import importlib.util
import json
import os
import re
import subprocess
import sys

os.environ['LOG_FILE'] = os.devnull
HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location('server', os.path.join(HERE, '..', 'server.py'))
server = importlib.util.module_from_spec(spec)
spec.loader.exec_module(server)
server.log = lambda *_: None
bad = []

stopped = []
server.live_sessions = lambda: {'a': {'pid': 1, 'helper': False}, 'b': {'pid': 2},
                                'h': {'pid': 3, 'helper': True}}
server.stop = lambda sid: (stopped.append(sid), (True, 'Stopping…'))[1]
ok, msg = server.stop_all()
if 'h' in stopped:
    bad.append(f'server: Stop all stopped the helper too (stopped {stopped})')
if sorted(stopped) != ['a', 'b'] or '2 sessions' not in msg:
    bad.append(f'server: want the two sessions stopped and counted, got {stopped} / {msg!r}')
stopped.clear()
server.live_sessions = lambda: {'h': {'pid': 3, 'helper': True}}
ok, msg = server.stop_all()
if stopped or ok:
    bad.append(f'server: with only a helper running Stop all still stopped {stopped} ({msg!r})')

src = open(os.path.join(HERE, '..', 'server.py')).read()
page = ast.literal_eval(re.search(r'^PAGE = (r""".*?""")', src, re.S | re.M).group(1))


def block(start):
    i = page.index(start)
    j = page.index('{', i)
    depth = 0
    for k in range(j, len(page)):
        depth += {'{': 1, '}': -1}.get(page[k], 0)
        if depth == 0:
            return page[i:k + 1]


js = block('async function stopAll(') + r"""
const out = {};
let busy = false; const checkStill = () => {};
const stopping = new Set();
const lastSessions = [
  {session_id: 'a', title: 'Health fixes', live: true},
  {session_id: 'b', title: 'Cart polish', live: true},
  {session_id: 'h', title: 'precompact distil', live: true, helper: true},
  {session_id: 'z', title: 'Old', live: false}];
globalThis.window = {};
globalThis.setTimeout = () => 0; globalThis.clearTimeout = () => {};
const esc = s => s;
const render = () => {};
const refresh = () => {};
const holdHeight = () => {};   // the page keeps a stopping card's height; no cards here
const toast = () => {};
const confirmDialog = async (title, body) => { out.title = title; out.body = body; return true; };
const post = async () => ({ok: true, message: 'Stopping 2 sessions…'});
globalThis.fetch = async () => ({status: 200, json: async () => ({ok: true, message: 'Stopping 2 sessions…'})});
(async () => { await stopAll(); out.stopping = [...stopping]; console.log(JSON.stringify(out)); })();
"""
res = subprocess.run(['node', '-e', js], capture_output=True, text=True)
if res.returncode:
    bad.append('page: stopAll did not run: ' + res.stderr[:300])
else:
    out = json.loads(res.stdout)
    if '2 sessions' not in out.get('title', ''):
        bad.append(f'page: the dialog counts the helper: {out.get("title")!r}')
    if 'precompact' in out.get('body', ''):
        bad.append('page: the dialog names the helper among the sessions it stops')
    if 'h' in out.get('stopping', []):
        bad.append('page: the helper card turns "Stopping"')
if bad:
    print('FAIL\n  ' + '\n  '.join(bad))
    sys.exit(1)
print('ok: Stop all stops the running sessions and leaves the helpers alone')
