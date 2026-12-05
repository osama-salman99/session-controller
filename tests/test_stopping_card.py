"""A card keeps its height when Stop is pressed.

On the phone an idle card read "Idle" + "idle 12m" + the model chip on one line. Pressed, "Idle"
became the wider "Stopping" beside the same time chip, the model chip wrapped onto a second line,
and the card grew 104 -> 130 px under the finger, pushing every card below it down. A stopping
card now drops the time chip (as a starting one does), so its facts stay on one line.
Runs the page's own whenChip() in node.
Run: python3 tests/test_stopping_card.py
"""
import json
import os
import re
import subprocess
import sys

os.environ['LOG_FILE'] = os.devnull
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import server  # noqa: E402

page = server.PAGE


def block(start):
    i = page.index(start)
    j = page.index('{', i)
    depth = 0
    for k in range(j, len(page)):
        depth += {'{': 1, '}': -1}.get(page[k], 0)
        if depth == 0:
            return page[i:k + 1]


js = '\n'.join([block('function whenChip('), block('function ago(')]) + r"""
const CLOCK = '';
const esc = t => String(t);
const booting = s => !!s.starting;
const stopping = new Set();
const now = Date.now() / 1000;
const idle = {session_id: 'a', live: true, status: 'idle', mtime: now - 720};
const held = {session_id: 'b', live: true, status: 'idle', mtime: now - 60, waiting: {what: 'the Cart deploy'}};
const out = {idle: whenChip(idle), held: whenChip(held)};
stopping.add('a'); stopping.add('b');
out.idleStopping = whenChip(idle); out.heldStopping = whenChip(held);
out.stoppedRow = whenChip({session_id: 'a', live: false, mtime: now - 720});
console.log(JSON.stringify(out));
"""
res = subprocess.run(['node', '-e', js], capture_output=True, text=True)
if res.returncode:
    print('FAIL page code did not run: ' + res.stderr[:400])
    sys.exit(1)
out = json.loads(res.stdout)
bad = []
if '12m<' not in out['idle'] or 'idle 12m' in out['idle']:
    bad.append('an idle card shows how long it has waited: ' + out['idle'])
# On hold shows how long it has waited, like Idle, not the reason.
if 'Cart deploy' in out['held'] or 'm<' not in out['held']:
    bad.append('a card on hold shows how long it has waited, not what for: ' + out['held'])
if out['idleStopping']:
    bad.append('a stopping card still shows its idle time beside "Stopping": ' + out['idleStopping'])
if out['heldStopping']:
    bad.append('a stopping card still shows what it waited for: ' + out['heldStopping'])
if 'ago' not in out['stoppedRow']:
    bad.append('a stopped row (its stop done) shows when it was last used: ' + out['stoppedRow'])
for b in bad:
    print('FAIL ' + b)
print('ok: a card keeps its height when Stop is pressed' if not bad else 'FAIL')
sys.exit(1 if bad else 0)
