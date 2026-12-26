"""The floating Claude tile steps out of the way while the list scrolls down.

The tile sits bottom right, on the column where every card's Stop and Resume live: on the phone it
covered a Stop at the top of the list and a Resume at every point further down,
so a tap meant for Resume opened the Claude app instead. The rule for floating
buttons: never sit on content's controls; step aside while the list
scrolls down, come back on the way up and near either end. This runs the page's own rule in node on
a stand-in scroller and checks each step.
Run: python3 tests/test_tile_steps_aside.py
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
bad = 0


def check(name, ok, got=''):
    global bad
    bad += not ok
    print(('ok   ' if ok else 'FAIL ') + name + ('' if ok else f': {got!r}'))


def take(start):
    i = page.index(start)
    j = page.index('{', i)
    depth = 0
    for k in range(j, len(page)):
        depth += {'{': 1, '}': -1}.get(page[k], 0)
        if depth == 0:
            return page[i:k + 1]


if 'function tileAside(' not in page:
    print('FAIL the Claude tile never steps aside: it covers the Stop and Resume buttons under it')
    sys.exit(1)

check('the rule runs as the list scrolls', "scroller.addEventListener('scroll', tileAside" in page)
check('a list put back after a reload does not count as a scroll down',
      'tileY = scroller.scrollTop;' in take('function placeBack('))
css = re.search(r'#app\.away[^{]*\{[^}]*\}', page)
check('away moves it down, hides it and lets taps through',
      bool(css) and 'translateY(' in css.group(0) and 'opacity:0' in css.group(0) and 'pointer-events:none' in css.group(0),
      css and css.group(0))
check('no motion for people who ask for less', '#app.away' in re.search(r'prefers-reduced-motion:reduce\)\{#app[^}]*\}', page).group(0))

JS = r'''
const cls = new Set();
const tile = {classList: {contains: c => cls.has(c), toggle: (c, on) => on ? cls.add(c) : cls.delete(c)}};
const stopTile = {classList: {toggle() {}}};
const document = {getElementById: () => stopTile};
const scroller = {scrollTop: 0, scrollHeight: 2000, clientHeight: 800};   // end at 1200
let tileY = 0;
''' + take('function tileAside(') + r'''
const out = [];
const go = (y, label) => { scroller.scrollTop = y; tileAside(); out.push([label, cls.has('away')]); };
go(10, 'near the top');
go(30, 'still near the top');
go(60, 'scrolled down past the top');
go(300, 'further down');
go(295, 'a 5 px wobble up');
go(280, '15 px up from the lowest point');
go(285, '5 px down again');
go(310, 'down again');
go(1170, 'near the end');
go(1100, 'up from the end');
go(1130, 'down a bit');
go(20, 'back at the top');
console.log(JSON.stringify(out));
'''
r = subprocess.run(['node', '-e', JS], capture_output=True, text=True)
if r.returncode:
    print('FAIL the tile rule did not run: ' + (r.stderr.strip().splitlines() or ['?'])[-1])
    sys.exit(1)
want = {'near the top': False, 'still near the top': False, 'scrolled down past the top': True,
        'further down': True, 'a 5 px wobble up': True, '15 px up from the lowest point': False,
        '5 px down again': False, 'down again': True, 'near the end': False, 'up from the end': False,
        'down a bit': True, 'back at the top': False}
for label, away in json.loads(r.stdout):
    check(f"{label}: {'away' if want[label] else 'shown'}", away == want[label], 'away' if away else 'shown')
sys.exit(1 if bad else 0)
