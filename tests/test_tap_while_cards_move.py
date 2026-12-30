"""A tap on a session works while other sessions are leaving the list.

After any card changed place, every tap on the page was ignored for half a second, so while a few
stopped sessions left one by one, tapping another did nothing. Now a tap opens the card it was
aimed at: the one that was under the finger before the move. Stop and Resume still do nothing on
a card that itself just moved. Checks both on a small stand-in for the list, with the page's code.
Run: python3 tests/test_tap_while_cards_move.py
"""
import importlib.util
import json
import os
import re
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location('server', os.path.join(HERE, '..', 'server.py'))
server = importlib.util.module_from_spec(spec)
spec.loader.exec_module(server)
page = server.PAGE


def take(start, optional=False):
    m = re.search(r'^' + re.escape(start) + r'.*?^\}$', page, re.S | re.M)
    if not m and not optional:
        sys.exit('FAIL not in the page: ' + start)
    return m.group(0) if m else ''


# The guard: the whole block where the page has it, else the old page-wide one.
block = re.search(r'^const AIM_MS = .*?^list\.addEventListener\(\'click\'.*?^\}\);$', page, re.S | re.M)
old = re.search(r'^function justMoved\(\).*$', page, re.M)
guard = block.group(0) if block else 'let reorderedAt = 0;\n' + (old.group(0) if old else '')
stop = re.search(r"btn\.onclick = \(\) => (\{ if \(.*?act\('stop', current\(s\)\); \});", page).group(1)

js = """
let clock = 10000;
const performance = {now: () => clock};
const setTimeout = f => later.push(f);
let later = [], swapped = new Set(), opened = [], stopped = [];
let openWhenUp = null, readyToOpen = null;
const calm = () => false, current = s => s, act = (what, s) => stopped.push(s.session_id);
const heard = {};
const addEventListener = (type, f) => (heard[type] = heard[type] || []).push(f);
// Cards of 100 px under each other, a Stop button at the right end of each.
const list = {children: [], heard: [], addEventListener: (type, f) => list.heard.push(f), closest: () => null};
const rect = (top, left, right, h) => ({left, right, top, bottom: top + h});
function card(id, linked = true) {
  const el = {dataset: {id}, animate() {}};
  el.classList = {contains: c => c === 'row', remove() {}};
  el.getBoundingClientRect = () => rect(list.children.indexOf(el) * 100, 0, 400, 90);
  el.button = {session_id: id, getBoundingClientRect: () => rect(list.children.indexOf(el) * 100 + 30, 340, 390, 30)};
  el.button.closest = q => q === 'button' ? el.button : q.includes('.row') ? el : null;
  el.closest = q => q.includes('.row') ? el : null;
  el.link = linked && {href: 'open-' + id, closest: q => q === 'a.open' ? el.link : q.includes('.row') ? el : null,
                       click: () => click(el.link, 0, 0)};
  el.querySelector = () => el.link || null;
  el.querySelectorAll = () => [el.button];
  return el;
}
const paintMove = () => {};   // the slide's looks; where the cards are is what counts here
GUARD
OPEN_TAP
SLIDE
const onStop = s => (() => STOP)();
function click(target, x, y) {
  let prevented = false;
  const e = {target, currentTarget: target, clientX: x, clientY: y, preventDefault: () => { prevented = true; }};
  if (target.href) { openTap(e); if (!prevented) opened.push(target.href); }
  else if (target.session_id) onStop(target);
  list.heard.forEach(f => f(e));
  later.splice(0).filter(f => f.name !== 'look').forEach(f => f());
}
function tap(x, y) {
  const el = list.children[Math.floor(y / 100)];
  const target = !el ? list : x >= 340 ? el.button : el.link || el;
  (heard.pointerdown || []).forEach(f => f({target, clientX: x, clientY: y, pointerType: 'touch'}));
  clock += 60;
  opened = []; stopped = [];
  click(target, x, y);
  return {opened, stopped};
}
// The cards change to this order, as a draw does it.
function move(order) {
  const before = new Map(list.children.map(el => [el.dataset.id, el.getBoundingClientRect()]));
  const were = typeof cardSpots === 'function' ? cardSpots() : null;
  if (typeof reorderedAt !== 'undefined') reorderedAt = clock;
  list.children = order;
  slideFrom(before, were);
}
const [a, b, c, d] = ['a', 'b', 'c', 'd'].map(id => card(id));
const gone = card('gone', false);
const start = () => { clock += 5000; list.children = [a, b, c, d]; };
const out = {};
start(); out.quiet = tap(50, 150);
start(); move([a, b, d, c]); clock += 100; out.stayed = tap(50, 50);
start(); out.stopStayed = (move([a, b, d, c]), clock += 100, tap(350, 50));
start(); move([b, c, d, a]); clock += 100; out.slidIn = tap(50, 150);
out.hrefBack = c.link.href;
start(); move([a, c, d, b]); clock += 700; out.settled = tap(50, 150);
start(); move([a, gone, b, c, d]); clock += 100; out.noLink = tap(50, 150);
start(); move([b, c, d, a]); clock += 100; out.stopSlidIn = tap(350, 150);
start(); move([b, c, d, a]); clock += 400; out.stopJustMoved = tap(350, 150);
start(); move([b, c, d, a]); clock += 700; out.stopSettled = tap(350, 150);
console.log(JSON.stringify(out));
"""
js = (js.replace('GUARD', guard).replace('OPEN_TAP', take('function openTap('))
      .replace('SLIDE', ('let slideEnds = 0, watching = false;\n' if 'let slideEnds' in page else '')
               + take('function slideFrom(')).replace('STOP', stop.replace('s.session_id', 's.session_id')))
r = subprocess.run(['node', '-e', js], capture_output=True, text=True, stdin=subprocess.DEVNULL)
if r.returncode:
    sys.exit('FAIL the page code did not run: ' + r.stderr[-600:])
out = json.loads(r.stdout.strip().splitlines()[-1])
bad = 0


def check(name, key, opened=(), stopped=()):
    global bad
    ok = out[key] == {'opened': ['open-' + i for i in opened], 'stopped': list(stopped)}
    bad += not ok
    print(('ok   ' if ok else 'FAIL ') + name + ('' if ok else f': {out[key]}'))


check('with nothing moving, a tap opens the card under it', 'quiet', 'b')
check('a card that stayed put opens while others move', 'stayed', 'a')
check('its Stop works too', 'stopStayed', stopped='a')
check('when another card slides under the finger, the one aimed at opens', 'slidIn', 'b')
check('also when what slid in has nothing to open', 'noLink', 'b')
check('once the move is over, a tap opens what is there now', 'settled', 'c')
check('Stop never hits a card that slid under the finger', 'stopSlidIn')
check('nor one that moved within half a second', 'stopJustMoved')
check('Stop works again after that', 'stopSettled', stopped='c')
ok = out['hrefBack'] == 'open-c'
bad += not ok
print(('ok   ' if ok else 'FAIL ') + "the card that lent its link has its own address back")
print('FAILED' if bad else 'all passed')
sys.exit(1 if bad else 0)
