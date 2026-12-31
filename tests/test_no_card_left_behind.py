"""A card that leaves the list always goes, however soon the list is drawn again.

A card filtered out by a search was still fading out when the next letter redrew the list. That draw
took it for a new card and faded it in, which cancelled its removal: it stayed on the page, over the
others, until a reload. Runs the page's own code on a small stand-in for the list.
Run: python3 tests/test_no_card_left_behind.py
"""
import importlib.util
import os
import re
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location('server', os.path.join(HERE, '..', 'server.py'))
server = importlib.util.module_from_spec(spec)
spec.loader.exec_module(server)
page = server.PAGE


def take(start):
    m = re.search(r'^' + re.escape(start) + r'.*?^\}$', page, re.S | re.M)
    if not m:
        sys.exit('FAIL not in the page: ' + start)
    return m.group(0)


js = """
let clock = 0, timers = [];
const setTimeout = (f, ms) => timers.push({f, at: clock + ms});
const pass = ms => { clock += ms; const due = timers.filter(t => t.at <= clock); timers = timers.filter(t => t.at > clock); due.forEach(t => t.f()); };
const calm = () => false, swapped = new Set(), SMOOTH = true;
const PAINT = {x: ['--slide-x', 'px'], y: ['--slide-y', 'px'], show: ['--show', ''], size: ['--dip', '']};
const list = {children: [], appendChild(el) { el.remove(); el.parentNode = list; list.children.push(el); }};
function card(id) {
  const names = new Set(['row']);
  const el = {dataset: {id}, style: {}, parentNode: null,
    classList: {add: c => names.add(c), contains: c => names.has(c)},
    remove() { list.children = list.children.filter(x => x !== el); el.parentNode = null; },
    animate(frames, opts) {
      const heard = {}, tell = k => { (heard[k] || []).forEach(f => f()); if (k === 'finish') a.onfinish?.(); };
      const a = {frames, addEventListener: (k, f) => (heard[k] = heard[k] || []).push(f),
                 cancel() { a.off = true; setTimeout(() => tell('cancel'), 0); }};
      setTimeout(() => { if (!a.off) tell('finish'); }, opts.duration);
      return a;
    }};
  return el;
}
PAGE_CODE
const box = {left: 0, top: 0}, spot = {left: 0, top: 50, width: 300, height: 90};
let failed = 0;
const check = (what, ok) => { console.log((ok ? 'ok   ' : 'FAIL ') + what); if (!ok) failed++; };
const draw = (were, now) => {   // what render() does with the cards kept in `were` and wanted in `now`
  const olds = new Map(were.map(el => [el.dataset.id, el]));
  were.forEach(el => { if (!now.includes(el)) el.remove(); });
  now.forEach(el => { if (el.parentNode !== list) list.appendChild(el); });
  enterLeave(new Map(were.map(el => [el.dataset.id, spot])), olds, box);
};
for (const gap of [15, 40, 150, 250]) {
  list.children = []; timers = [];
  const [care, misc, vps, home] = ['care', 'misc', 'vps', 'home'].map(card), back = card('misc');
  [care, misc, vps, home].forEach(el => list.appendChild(el));
  draw([care, misc, vps, home], [care, home]);   // one letter typed
  pass(gap);
  draw([care, home], [care]);                    // another letter
  pass(gap);
  draw([care], [care, back]);                    // cleared: Misc comes back as a card of its own
  check(gap + ' ms apart: the card that comes back fades in', !!back._paint);
  pass(210); pass(210);
  check(gap + ' ms apart: only the cards in the list are left',
        list.children.length === 2 && list.children.includes(care) && list.children.includes(back));
}
process.exit(failed ? 1 : 0);
""".replace('PAGE_CODE', '\n'.join([take('function paintMove('), take('function enterLeave(')]))

r = subprocess.run(['node', '-e', js], capture_output=True, text=True)
print(r.stdout + r.stderr[:800], end='')
sys.exit(r.returncode)
