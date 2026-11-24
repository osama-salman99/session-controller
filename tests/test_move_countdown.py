"""A card the held list is about to move shows a bar that runs out when it moves.

The list holds still for 2 s after a touch or a new order, then cards slide or fold away with no
warning. This runs the page's own code in node: which cards are marked, and how
far their bar has run.
Run: python3 tests/test_move_countdown.py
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
    """The page's source from `start` to the end of its first balanced {...} block."""
    i = page.index(start)
    if not start.startswith('function'):
        return page[i:page.index('\n', i)]
    j = page.index('{', i)
    depth = 0
    for k in range(j, len(page)):
        depth += {'{': 1, '}': -1}.get(page[k], 0)
        if depth == 0:
            return page[i:k + 1]


problems = []
PART_ONLY = '''
// A running card that stops with no card passing it starts the hold too.
{function render() {}
 let serverOrder = '', orderSince = 0, orderT = null;
 globalThis.setTimeout = () => 0; globalThis.clearTimeout = () => {};
 hold = false; drawnOrder = [];
 eval(NEWORDER);
 newOrder(BASE); drawnOrder = BASE.map(s => s.session_id); t = 300;
 newOrder(BASE); t = 700;
 newOrder(BASE.map(s => s.session_id === 'r2' ? {...s, live: false} : s));
 out.partOnly = orderSince;}
'''
if 'function movers(' not in page or 'function tickSoon(' not in page:
    print('FAIL: the page has no countdown for cards about to move (no movers()/tickSoon())')
    sys.exit(1)

parts = [take('function justUp('), take('const booting ='), take('const running ='),
         take('function groups('), take('function heldOrder('), take('function movers('),
         take('function tickSoon('), 'const isOld = () => false;',
         'const byGroup = ' + page.split('const byGroup = ', 1)[1].split(';', 1)[0]]

run = lambda i: {'session_id': f'r{i}', 'live': True, 'starting': False, 'bridged': True, 'started': 1}
stop = lambda i, **k: dict({'session_id': f's{i}', 'live': False, 'starting': False}, **k)
base = [run(0), run(1), run(2)] + [stop(i) for i in range(6)]
drawn = [s['session_id'] for s in base]
groups0 = {s['session_id']: ('run' if s['live'] else 'stop') for s in base}
cases = {
    # r1 has stopped: the server now lists it among the stopped ones.
    'stopped': [run(0), run(2), stop(9, session_id='r1')] + [stop(i) for i in range(6)],
    # s4 was used again: the server lists it first among the stopped ones.
    'reused': [run(0), run(1), run(2), stop(4)] + [stop(i) for i in range(6) if i != 4],
    # nothing changed
    'same': base,
}

js = '\n'.join(parts) + f"""
const NEWORDER = {json.dumps(take('function newOrder('))};
const BASE = {json.dumps(base)};
Date.now = () => 1e13;
let hold = true;
const holding = () => hold;
let drawnOrder = {json.dumps(drawn)};
let drawnGroup = new Map(Object.entries({json.dumps(groups0)}));
const out = {{}};
for (const [name, raw] of Object.entries({json.dumps(cases)})) {{
  const held = heldOrder(raw), g = groups(held);
  const shown = byGroup(held, g);
  out[name] = [...movers(raw, shown, g)].sort();
}}
hold = false;
out.free = [...movers({json.dumps(cases['stopped'])}, {json.dumps(cases['stopped'])}, new Map())];
// The bar: full and still while a request is out, then at the time left.
const HOLD_MS = 2000, pending = new Set(); let busy = true, lastTouch = 0, orderSince = 0, t = 0;
globalThis.performance = {{now: () => t}};
globalThis.document = {{querySelector: () => null}};
const calm = () => false;
const anim = {{currentTime: null, playState: 'running', paused: false,
  pause() {{ this.paused = true; }}, play() {{ this.paused = false; }}}};
const bar = {{isConnected: true, animate: () => anim}};
const list = {{querySelectorAll: () => [bar]}};
lastTouch = 0; t = 500; tickSoon();
out.busy = [anim.currentTime, anim.paused];
busy = false; t = 1500; tickSoon();
out.counting = [anim.currentTime, anim.paused];
""" + PART_ONLY + """
console.log(JSON.stringify(out));
"""
res = subprocess.run(['node', '-e', js], capture_output=True, text=True)
if res.returncode:
    print('FAIL: the page code did not run\n' + res.stderr)
    sys.exit(1)
out = json.loads(res.stdout)
want = {'stopped': ['r1'], 'reused': ['s4'], 'same': [], 'free': []}
for k, v in want.items():
    if out[k] != v:
        problems.append(f'{k}: marked {out[k]}, want {v}')
if out['partOnly'] != 700:
    problems.append('a running card that stops with no card passing it is not held (it changes part at once)')
if out['busy'] != [0, True]:
    problems.append(f'while a request is out the bar is at {out["busy"]}, want full and still [0, true]')
if out['counting'] != [1500, False]:
    problems.append(f'1.5 s after the last touch the bar is at {out["counting"]}, want [1500, false]')
render = take('function render(')
for what in ('movers(raw, sessions, group)', 'paintSoon(soon)'):
    if what not in render:
        problems.append(f'render() does not mark the cards: missing {what!r}')
if 'tickSoon()' not in take('function touched('):
    problems.append('a touch does not restart the countdown')
if '.row>.soon{' not in page:
    problems.append('no style for the bar')
if problems:
    print('FAIL: ' + '\n  '.join(problems))
    sys.exit(1)
print('PASS')
