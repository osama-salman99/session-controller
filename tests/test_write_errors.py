"""A press that fails says why in plain words, and its card goes back at once.

With no connection a Resume left its card reading "Starting" until a poll got through, under a
toast saying "Request failed: TypeError: Failed to fetch"; while a deploy restarted Sessions it
said "SyntaxError: Unexpected token '<'". Runs the page's own post() and act() in
node against a fake fetch.
Run: python3 tests/test_write_errors.py
"""
import ast
import json
import os
import re
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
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


js = (block('async function post(') if 'async function post(' in page else '') + '\n' + block('async function act(') + r"""
const out = {};
globalThis.navigator = {onLine: true};
globalThis.location = {reload() { out.reloaded = true; }};
const realTimeout = setTimeout;
globalThis.setTimeout = (f, ms) => (ms > 5000 ? 0 : realTimeout(f, 0));
const checkStill = () => {};
const promoted = new Set(), stopping = new Set(), pending = new Set();
let toTop = false, lastSessions = [];
let toasts = [], draws = [];
const toast = (t, bad) => toasts.push([t, !!bad]);
const render = () => draws.push(promoted.size + stopping.size);
let freshDone = null;   // a list the server answered: the kept copy's wait is tested in test_kept_list.py
const refresh = () => {};
const holdHeight = () => {};   // the page keeps a stopping card's height; no cards here
const esc = s => s;
const confirmDialog = async () => true;
const reply = (status, body) => async () => ({status, json: async () => (typeof body === 'string' ? JSON.parse(body) : body)});
const cases = {
  offline: async () => { throw new TypeError('Failed to fetch'); },
  restarting: reply(502, '<html>Bad gateway</html>'),
  signedOut: reply(401, {ok: false, error: 'not signed in'}),
  refused: reply(409, {ok: false, message: 'Not enough memory to resume.'}),
  errorOnly: reply(400, {ok: false, error: 'bad title'}),
};
(async () => {
  for (const [name, f] of Object.entries(cases)) {
    globalThis.fetch = f; toasts = []; draws = [];
    navigator.onLine = name !== 'offline';
    await act('resume', {session_id: 's-' + name, title: 'Gold'});
    out[name] = {toasts, lastDraw: draws[draws.length - 1], promoted: promoted.has('s-' + name)};
  }
  globalThis.fetch = cases.offline; toasts = []; draws = []; navigator.onLine = false;
  await act('stop', {session_id: 'idle', title: 'Cart', status: 'idle', commands: 0});
  out.stopOffline = {toasts, lastDraw: draws[draws.length - 1], stopping: stopping.has('idle')};
  await new Promise(r => realTimeout(r, 10));
  console.log(JSON.stringify(out));
})();
"""
res = subprocess.run(['node', '-e', js], capture_output=True, text=True)
if res.returncode:
    print('FAIL page code did not run: ' + res.stderr[:400])
    sys.exit(1)
out = json.loads(res.stdout)
bad = []
for name, o in out.items():
    if not isinstance(o, dict):
        continue
    msg = ' '.join(t for t, _ in o['toasts'])
    if not o['toasts'] or not all(b for _, b in o['toasts']):
        bad.append(f'{name}: no error toast ({o["toasts"]})')
    if re.search(r'Request failed|TypeError|SyntaxError|Unexpected token|^Failed\.$', msg):
        bad.append(f'{name}: technical message {msg!r}')
    if o.get('promoted') or o.get('stopping') or o.get('lastDraw') != 0:
        bad.append(f'{name}: the card was not put back after the failure (last draw {o.get("lastDraw")})')
want = {'offline': 'No connection', 'stopOffline': 'No connection', 'restarting': 'restarting',
        'signedOut': 'Signed out', 'refused': 'Not enough memory', 'errorOnly': 'bad title'}
for name, word in want.items():
    msg = ' '.join(t for t, _ in out[name]['toasts'])
    if word not in msg:
        bad.append(f'{name}: says {msg!r}, want it to mention {word!r}')
if not out.get('reloaded'):
    bad.append('signed out: the page never goes to the sign-in')
if bad:
    print('FAIL\n  ' + '\n  '.join(bad))
    sys.exit(1)
print('ok: a failed press says why in plain words and its card goes back at once')
