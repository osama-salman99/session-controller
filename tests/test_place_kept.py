"""A reload puts the list back where it was, not at the top.

iOS throws a home-screen app away after a while in the background, and opening it again reloads
the page: the list came back at the top (scrolled 300 px, back at 0).
The page keeps the row at the top of the screen and the scroll offset for the tab, the moment the
list moves and when the page goes away, and the first draw puts them back. This runs the page's
own keep and put-back code in node on a stand-in list and checks the round trip.
Run: python3 tests/test_place_kept.py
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


if 'function placeBack(' not in page or 'function keepPlace(' not in page:
    print('FAIL the page keeps no place: a reload puts the list back at the top')
    sys.exit(1)

check('the place is kept as the list scrolls', "scroller.addEventListener('scroll', keepPlaceSoon" in page)
check('and when the page goes away', "addEventListener('pagehide', keepPlace)" in page)
refresh = take('async function refresh(')
check('the first drawn list is put back in place', 'if (!placed) placeBack();' in refresh)

consts = re.search(r"const PLACE = [^\n]*\n", page).group(0)
JS = r'''
const store = new Map(); const sessionStorage = {getItem: k => store.has(k) ? store.get(k) : null, setItem: (k, v) => store.set(k, String(v))};
// A list of 20 rows, 60 px each, in a scroller whose top is at 100 px on the screen.
const rows = Array.from({length: 20}, (_, i) => ({dataset: {id: 'r' + i}, classList: {contains: () => false},
  getBoundingClientRect() { const top = 100 + i * 60 - scroller.scrollTop; return {top, bottom: top + 60}; }}));
const list = {children: rows};
const scroller = {scrollTop: 0, getBoundingClientRect: () => ({top: 100})};
const document = {getElementById: () => scroller};
''' + consts.replace("const scroller = document.getElementById('page');", '') + r'''
let placed = false, keptAt = 0, keepT = 0, openingOver = true;
''' + take('function topRow(') + take('function keepPlace(') + take('function placeBack(') + r'''
const out = {};
placed = true; scroller.scrollTop = 330; keepPlace();
out.kept = JSON.parse(store.get(PLACE));
// reload: a fresh list at the top, then the first draw
scroller.scrollTop = 0; placed = false; placeBack();
out.back = scroller.scrollTop;
// a place from over an hour ago is not used
const old = JSON.parse(store.get(PLACE)); old.at -= 2 * 3600e3; store.set(PLACE, JSON.stringify(old));
scroller.scrollTop = 0; placeBack(); out.old = scroller.scrollTop;
// before the first draw nothing is overwritten
store.set(PLACE, JSON.stringify({at: Date.now(), y: 500, row: null})); placed = false; scroller.scrollTop = 0; keepPlace();
out.untouched = JSON.parse(store.get(PLACE)).y;
console.log(JSON.stringify(out));
'''
r = subprocess.run(['node', '-e', JS], capture_output=True, text=True)
if r.returncode:
    print('FAIL the place code did not run: ' + (r.stderr.strip().splitlines() or ['?'])[-1])
    sys.exit(1)
out = json.loads(r.stdout)
check('the row at the top and its offset are kept', out['kept']['row'] == {'id': 'r5', 'off': -30} and out['kept']['y'] == 330, out['kept'])
check('a reload puts the list back where it was', out['back'] == 330, out['back'])
check('a place over an hour old is not used', out['old'] == 0, out['old'])
check('a page with nothing drawn yet keeps the place from before', out['untouched'] == 500, out['untouched'])
sys.exit(1 if bad else 0)
