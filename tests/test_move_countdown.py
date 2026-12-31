"""A card the held list is about to move shows a bar that runs out when it moves.

The list holds still for 1 s after a touch or a new order, then cards slide or fold away. This runs
the page's own code in node on a clock turned by hand: which cards are marked, how much of their
outline is lit through touches, dialogs, requests and changes that overlap, and that the cards move
exactly when it has run out.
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

if 'function holdOn(' not in page:
    print('FAIL: the held cards have no single wait (no holdOn()): outlines and moves can disagree')
    sys.exit(1)

parts = [take(x) for x in (
    'function justUp(', 'const booting =', 'const running =', 'function groups(', 'function heldOrder(',
    'function matched(', 'const rank =', 'function movers(', 'const HOLD_MS =', 'const REFILL_MS =',
    'const REFILL_EASE =', 'let wait =', 'let moveT =', 'let fingers =', 'let ringed =', 'const still =',
    'function ringLevel(', 'function holdOn(', 'function letGo(', 'function checkStill(', 'function holding(',
    'let serverOrder =', 'function newOrder(', 'function touched(', 'function tickSoon(')]
parts += ['const isOld = () => false;', 'let showOld = false, settled = new Map();',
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
    'two': [run(2), stop(8, session_id='r0'), stop(9, session_id='r1')] + [stop(i) for i in range(6)],
    # The lowest running one stopped: the same order, another part of the page.
    'lowest': [run(0), run(1), stop(9, session_id='r2')] + [stop(i) for i in range(6)],
    # Two neighbours trade places: the one that was used is the one that moves.
    'swap': base[:3] + [stop(1, mtime=9), stop(0)] + [stop(i) for i in range(2, 6)],
    'swapBack': base[:3] + [stop(1), stop(0, mtime=-9)] + [stop(i) for i in range(2, 6)],
    'starting': [dict(run(1), starting=True, bridged=False), run(0), run(2)] + [stop(i) for i in range(6)],
}

js = '\n'.join(parts) + f"""
Date.now = () => 1e13;
const base = {json.dumps(base)}, cases = {json.dumps(cases)};
const settle = l => {{ settled = new Map(l.map(s => [s.session_id, rank(s)])); }};
""" + """
// A clock the test turns by hand.
let t = 1000, timers = [], open = false;
globalThis.performance = {now: () => t};
globalThis.setTimeout = (fn, ms) => { timers.push({fn, at: t + ms}); return timers[timers.length - 1]; };
globalThis.clearTimeout = x => { timers = timers.filter(y => y !== x); };
globalThis.requestAnimationFrame = fn => fn();
globalThis.document = {querySelector: () => open || null};
const run = to => { for (;;) { const n = timers.filter(x => x.at <= to).sort((a, b) => a.at - b.at)[0]; if (!n) break; timers = timers.filter(x => x !== n); t = n.at; n.fn(); } t = to; };
const calm = () => false, pending = new Set();
let busy = false, soonT = 0, lastSessions = [], drawnOrder = base.map(s => s.session_id), moved = [];
let drawnGroup = new Map(base.map(s => [s.session_id, s.live ? 'run' : 'stop']));
const render = () => moved.push(t);
const made = [];
const bars = [0, 1].map(() => ({querySelector() { return this.path; }, path: {animate(k, o) { made.push([k, o]); return this.a = {k, o, cancel() {}}; }}}));
const list = {querySelectorAll: () => bars};
const lit = bar => {   // what the outline shows now, from the keyframes the page gave it
  const {k, o, startTime} = bar.path.a, x = Math.min(1, (t - startTime) / o.duration), v = f => 1 - f.strokeDashoffset;
  const n = k.findIndex((f, i) => i && x <= (f.offset ?? (i === k.length - 1 ? 1 : 0))), a = k[n - 1], b = k[n], from = a.offset ?? 0;
  const y = (x - from) / ((b.offset ?? 1) - from); return v(a) + (v(b) - v(a)) * (a.easing && a.easing !== 'linear' ? 2 * y - y * y : y); };
const out = {marked: {}};

const mark = raw => { const held = heldOrder(raw), g = groups(held); return [...movers(raw, byGroup(held, g), g)].sort(); };
wait.end = 1e9;   // held
for (const [name, raw] of Object.entries(cases)) { settle(base); out.marked[name] = mark(raw); }
wait.end = 0; out.marked.free = mark(cases.stopped);

// A new order: one second, then the cards go.
newOrder(base); out.sameList = holding(); newOrder(cases.stopped); const t0 = t;
out.held = holding(); ringed = new Set(['r1']); run(t0 + 700); out.at700 = ringLevel(t);
// A second change then: the outline grows back from where it is, and both cards go together.
newOrder(cases.two); out.again = [ringLevel(t), ringLevel(t + 320), ringLevel(t + 820)]; const t1 = t;
run(t1 + 5000); out.movedAt = moved.map(x => x - t1); moved = [];
// The lowest running session stops: the list keeps its order, only its part changes.
wait.end = 0; serverOrder = null; newOrder(base); newOrder(cases.lowest); out.lowest = holding();
// A card that starts goes at once and holds nobody up.
ringed = new Set(); clearTimeout(moveT); wait.end = 0; wait.still = false; serverOrder = null; newOrder(base); newOrder(cases.starting); out.starting = holding();
// A dialog, a finger or a request: full and waiting; a full second once it is over.
newOrder(base); holdOn(); ringed = new Set(['r1']); moved = []; run(t + 600);
open = true; checkStill(); run(t + 9000); out.dialog = [ringLevel(t), moved.length];
open = false; checkStill(); const t2 = t; run(t2 + 3000); out.afterDialog = moved.map(x => x - t2);
for (const [name, on, off] of [['finger', () => fingers = 1, () => fingers = 0], ['request', () => pending.add('x'), () => pending.delete('x')]]) {
  ringed = new Set(); holdOn(); ringed = new Set(['r1']); moved = []; run(t + 300); on(); checkStill(); run(t + 4000);
  out[name] = [ringLevel(t), moved.length]; off(); checkStill(); const t3 = t; run(t3 + 3000); out[name].push(...moved.map(x => x - t3)); }
// What is drawn is that same wait, for every card alike.
ringed = new Set(); holdOn(); ringed = new Set(['r1', 'r2']); run(t + 750); made.length = 0; touched({pointerType: 'touch'}); tickSoon();
out.refill = [made[0][0].map(f => f.strokeDashoffset), made[0][1].duration];
out.alike = JSON.stringify(made[0]) === JSON.stringify(made[1]);
out.drawn = [];
for (const d of [100, 320, 900, 1300]) { for (const b of bars) b.path._wait = null; t += d; tickSoon(); out.drawn.push(Math.abs(lit(bars[0]) - ringLevel(t)) < .01 && lit(bars[0]) === lit(bars[1])); t -= d; }
out.hold = HOLD_MS;
console.log(JSON.stringify(out));
"""
res = subprocess.run(['node', '-e', js], capture_output=True, text=True)
if res.returncode:
    print('FAIL: the page code did not run\n' + res.stderr)
    sys.exit(1)
out = json.loads(res.stdout)


def expect(what, got, want):
    near = got == want or (isinstance(got, list) and isinstance(want, list) and len(got) == len(want) and
                           all(isinstance(g, (int, float)) and abs(g - w) < .011 for g, w in zip(got, want)))
    if not near:
        problems.append(f'{what}: {got}, want {want}')


for k, v in {'stopped': ['r1'], 'reused': ['s4'], 'same': [], 'free': [], 'two': ['r0', 'r1'],
             'lowest': ['r2'], 'swap': ['s1'], 'swapBack': ['s0']}.items():
    expect(f'cards marked when {k}', out['marked'][k], v)
expect('the wait, in ms', out['hold'], 1000)
expect('held by an unchanged list', out['sameList'], False)
expect('held by a new order', out['held'], True)
expect('lit 0.7 s in', [out['at700']], [.3])
expect('lit at a second change, after the refill, half a second later', out['again'], [.3, 1, .5])
expect('the cards move once, when the outlines have run out', out['movedAt'], [1320])
expect('the lowest running session stopping is held too', out['lowest'], True)
expect('a starting card holds the others up', out['starting'], False)
expect('behind a dialog (lit, moves)', out['dialog'], [1, 0])
expect('moves after the dialog closed', out['afterDialog'], [1000])
expect('a finger resting (lit, moves), then lifted', out['finger'], [1, 0, 1000])
expect('a request on its way (lit, moves), then answered', out['request'], [1, 0, 1000])
expect('a touch with a quarter lit', out['refill'], [['0.75', '0', '1'], 1320])
expect('every outline the same', out['alike'], True)
expect('drawn as the wait says', out['drawn'], [True] * 4)
render = take('function render(')
for what in ('movers(raw, found, group, words)', 'paintSoon(soon)', 'newOrder(sessions)', 'checkStill()'):
    if what not in render:
        problems.append(f'render() does not mark the cards: missing {what!r}')
if ".classList?.contains('soon')" not in take('function morph('):
    problems.append('new figures on a card take its outline away and start it again')
if page.count('checkStill()') < 9:
    problems.append('something that holds the cards still does not say when it begins or ends')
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
if problems:
    print('FAIL: ' + '\n  '.join(problems))
    sys.exit(1)
print('PASS')
