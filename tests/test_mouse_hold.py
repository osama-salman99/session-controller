"""A mouse moving or clicking does not restart the wait before cards move; a finger still does.

On a desktop every click anywhere on the page restarted the countdown bar of a card about to
move. This runs the page's own touched()
in node with mouse, touch and key events.
Run: python3 tests/test_mouse_hold.py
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


def take(start):
    i = page.index(start)
    j = page.index('{', i)
    depth = 0
    for k in range(j, len(page)):
        depth += {'{': 1, '}': -1}.get(page[k], 0)
        if depth == 0:
            return page[i:k + 1]


js = take('function touched(') + """
const HOLD_MS = 2000, TOUCH_MS = 2320;
let t = 0, lastTouch = 0, settleT = null, soonT = 0, lastSessions = [];
globalThis.performance = {now: () => t};
globalThis.requestAnimationFrame = () => 1;
const render = () => {}, tickSoon = () => {};
const out = {};
for (const [name, e] of Object.entries({
    mouseDown: {type: 'pointerdown', pointerType: 'mouse'},
    mouseMove: {type: 'pointermove', pointerType: 'mouse'},
    finger: {type: 'pointerdown', pointerType: 'touch'},
    pen: {type: 'pointerdown', pointerType: 'pen'},
    fingerStart: {type: 'touchstart'},
    key: {type: 'keydown'},
    wheel: {type: 'wheel'}})) {
  lastTouch = 0; t = 1000; touched(e);
  out[name] = lastTouch === 1000;
}
console.log(JSON.stringify(out));
"""
res = subprocess.run(['node', '-e', js], capture_output=True, text=True)
if res.returncode:
    print('FAIL: the page code did not run\n' + res.stderr)
    sys.exit(1)
out = json.loads(res.stdout)
want = {'mouseDown': False, 'mouseMove': False, 'finger': True, 'pen': True,
        'fingerStart': True, 'key': True, 'wheel': True}
problems = [f'{k}: restarts the wait = {out[k]}, want {v}' for k, v in want.items() if out[k] != v]
if problems:
    print('FAIL: ' + '\n  '.join(problems))
    sys.exit(1)
print('PASS')
