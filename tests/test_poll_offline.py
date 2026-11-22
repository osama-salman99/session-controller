"""A list that stops coming says so, and the polls back off until one gets through.

With no connection, or while Sessions was down, the page kept showing the last list with nothing
to say it was old, and while a card was changing it retried every second. Runs the
page's own refresh() and nextPoll() in node against a fake fetch.
Run: python3 tests/test_poll_offline.py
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


def stmt(start):
    """A top-level statement that may span lines: up to the first ';' at line end."""
    i = page.index(start)
    return page[i:page.index(';\n', i) + 1]


parts = [block('function nextPoll('), block('async function refresh(')]
for extra in ('let pollFails', 'function connAlert(', 'function early('):
    if extra in page:
        parts.insert(0, stmt(extra) if extra.startswith('let') else block(extra))
js = '\n'.join(parts) + r"""
const out = {delays: [], alerts: []};
globalThis.navigator = {onLine: true};
globalThis.window = {};   // no early answers waiting: every poll asks
globalThis.document = {hidden: false};
globalThis.location = {reload() { out.reloaded = true; }};
globalThis.addEventListener = () => {};
let timer = null, lastSessions = [], cardChanging = true;
globalThis.setTimeout = (f, ms) => { out.delays.push(ms); return 0; };
globalThis.clearTimeout = () => {};
const changing = () => cardChanging;
const render = () => {};
let placed = true; const placeBack = () => {};   // the list's place is tested in test_place_kept.py
let keptText = null, drawnKept = null; const slimList = () => '', keepKept = () => {}, forgetKept = () => {}, nowFresh = () => {};   // the kept copy is tested in test_kept_list.py
const renderSignin = () => {};
const memoryAlert = () => [];
const renderAlerts = items => out.alerts.push(items.map(a => a.title));
const ok = async () => ({ok: true, status: 200, json: async () => ({sessions: [{session_id: 'a'}], alerts: []})});
const down = async () => ({ok: false, status: 502, json: async () => { throw new SyntaxError('Unexpected token <'); }});
const offline = async () => { throw new TypeError('Failed to fetch'); };
(async () => {
  const step = async (f, online = true) => { globalThis.fetch = f; navigator.onLine = online; await refresh(); };
  await step(ok);
  await step(down); await step(down); await step(down);
  await step(ok);
  await step(offline, false);
  await step(ok);
  console.log(JSON.stringify(out));
})();
"""
res = subprocess.run(['node', '-e', js], capture_output=True, text=True)
if res.returncode:
    print('FAIL page code did not run: ' + res.stderr[:400])
    sys.exit(1)
out = json.loads(res.stdout)
al = out['alerts']
d = out['delays']
bad = []
# Steps: ok, down, down, down, ok, offline, ok. A card is drawn on every step from the fix on.
cards = [any(t for t in (al[i] if i < len(al) else []) if t) for i in range(7)]
said = [' '.join(al[i]) if i < len(al) else '' for i in range(7)]
if len(al) < 7:
    bad.append(f'the alerts are not redrawn after a failed poll ({len(al)} draws for 7 polls)')
if said[1]:
    bad.append(f'one missed poll already shows a card: {said[1]!r}')
if 'answering' not in said[2]:
    bad.append(f'two missed polls show no "isn\'t answering" card (shows {said[2]!r})')
if said[4]:
    bad.append(f'the card stays after the list comes back: {said[4]!r}')
if 'No connection' not in said[5]:
    bad.append(f'no "No connection" card at once when offline (shows {said[5]!r})')
if said[6]:
    bad.append(f'the No connection card stays once back: {said[6]!r}')
if len(d) < 7 or d[2] < 15000 or d[3] < 15000:
    bad.append(f'failing polls do not back off to 15 s (waits {d})')
if len(d) >= 7 and d[4] != 1000:
    bad.append(f'after recovery the poll does not go back to its normal pace (waits {d})')
if bad:
    print('FAIL\n  ' + '\n  '.join(bad))
    sys.exit(1)
print('ok: a list that stops coming says so, and failing polls back off to 15 s')
