"""A card the held list is about to move shows a bar that runs out when it moves.

The list holds still for 1 s after a touch or a new order, then cards slide or fold away with no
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
if 'function movers(' not in page or 'function tickSoon(' not in page:
    print('FAIL: the page has no countdown for cards about to move (no movers()/tickSoon())')
    sys.exit(1)

parts = [take('function justUp('), take('const booting ='), take('const running ='),
         take('function groups('), take('function heldOrder('), take('function movers('),
         take('function tickSoon('), (take('function soonShown(') if 'function soonShown(' in page else ''),
         take('const HOLD_MS ='), take('const REFILL_EASE ='), take('const REFILL_MS ='), take('const TOUCH_MS ='), 'const isOld = () => false;',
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
const pending = new Set(); let busy = true, lastTouch = 0, orderSince = 0, t = 0;
globalThis.performance = {{now: () => t}};
globalThis.document = {{querySelector: () => null}};
const calm = () => false;
let looks = '0', made = [];
globalThis.getComputedStyle = () => ({{strokeDashoffset: looks, opacity: '1'}});
const mk = () => ({{currentTime: null, playState: 'running', paused: false,
  pause() {{ this.paused = true; }}, play() {{ this.paused = false; }}, cancel() {{ this.playState = 'idle'; }}}});
let anim = mk();
const line = {{animate: (k, o) => {{ made.push([k, o]); return anim = mk(); }}}};
const bar = {{isConnected: true, querySelector: () => line}};
const list = {{querySelectorAll: () => [bar]}};
lastTouch = 0; t = 500; tickSoon();
const k = made.length ? made[made.length - 1][0] : [];
out.busy = (anim.paused && anim.currentTime === 0) || (k.length && k[k.length - 1].strokeDashoffset === '0');
busy = false; t = TOUCH_MS - 500; tickSoon();
out.counting = [anim.currentTime, anim.paused];
// A finger lands when the bar is a quarter full: it grows back from there all the way to full,
// smoothly, then runs out over the usual 1 s.
looks = '0.75px'; lastTouch = t; made = []; tickSoon();
out.hold = HOLD_MS;
out.refill = made.length ? [made[0][0].map(f => f.strokeDashoffset), made[0][1].duration] : null;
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
if not out['busy']:
    problems.append('while a request is out the bar does not stay full')
# Cards move 1 s after the last change, not 2 s.
if out['hold'] != 1000:
    problems.append(f'cards wait {out["hold"]} ms before they move, want 1000')
if out['counting'] != [500, False]:
    problems.append(f'0.5 s into the countdown the bar is at {out["counting"]}, want [500, false]')
render = take('function render(')
for what in ('movers(raw, sessions, group)', 'paintSoon(soon)'):
    if what not in render:
        problems.append(f'render() does not mark the cards: missing {what!r}')
if 'tickSoon()' not in take('function touched('):
    problems.append('a touch does not restart the countdown')
if '.row>.soon{' not in page:
    problems.append('no style for the bar')
else:
    # The card's outline, lit in its state colour,
    # runs out around the frame; not a flat grey strip along the bottom edge.
    bar_css = page[page.index('.row>.soon{'):page.index('}', page.index('.row>.soon{'))]
    rect_css = page[page.index('.row>.soon path{'):page.index('}', page.index('.row>.soon path{'))] \
        if '.row>.soon path{' in page else ''
    for want, why in (('var(--c)', "in the card's state colour"), ('drop-shadow', 'with a glow'),
                      ('stroke-dasharray', 'as an outline that runs out')):
        if want not in rect_css:
            problems.append(f'the countdown is not drawn {why} around the card (no {want!r})')
want_refill = [['0.75', '0', '1'], 1320]
# The outline starts and ends
# at the tip of the top-left corner (the middle of its curve), not where the top edge begins.
if 'function framePath(' not in page:
    problems.append('the outline does not start at the corner: no framePath() drawing it from there')
else:
    fp = subprocess.run(['node', '-e', take('function framePath(') + '\nconsole.log(framePath(300, 100, 18))'],
                        capture_output=True, text=True).stdout.strip()
    tip = round(18 * (1 - 0.5 ** 0.5), 2)
    nums = re.findall(r'-?[\d.]+', fp)
    if not fp.startswith(f'M{tip} {tip}') or [float(x) for x in nums[-2:]] != [tip, tip]:
        problems.append(f'the outline should start and end at the corner tip ({tip}, {tip}); it is {fp!r}')
if out['refill'] != want_refill:
    problems.append(f'a touch while the bar is a quarter full gives {out["refill"]}, want it to grow '
                    f'from a quarter back to full, then run out over 1 s: {want_refill}')
if problems:
    print('FAIL: ' + '\n  '.join(problems))
    sys.exit(1)
print('PASS')
