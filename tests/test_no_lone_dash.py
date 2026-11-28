"""A card with no context reading yet shows nothing where the figure goes, not a lone dash.

Every helper and every session a few seconds old has no reading, and its card showed a "—" on its
own beside the name: a floating mark that says nothing (no floating meta: show a
problem only while it applies). The slot stays, empty, so the cards still line up. This runs the
page's own figure code in node.
Run: python3 tests/test_no_lone_dash.py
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


JS = r'''
const SQUEEZE = '<svg></svg>';
const ctxTone = (n, max) => n >= max ? 'over' : n >= max * 0.7 ? 'fill' : 'ok';
''' + take('function ctxHero(') + r'''
const text = h => h.replace(/<[^>]*>/g, '');
console.log(JSON.stringify({none: ctxHero(0, 200000), unknown: ctxHero(undefined, 200000),
  some: text(ctxHero(84000, 200000)), compacted: text(ctxHero(-1, 200000))}));
'''
r = subprocess.run(['node', '-e', JS], capture_output=True, text=True)
if r.returncode:
    print('FAIL the figure code did not run: ' + (r.stderr.strip().splitlines() or ['?'])[-1])
    sys.exit(1)
out = json.loads(r.stdout)
strip = lambda h: re.sub(r'<[^>]*>', '', h).strip()
check('no reading: nothing shown', strip(out['none']) == '', strip(out['none']))
check('no reading: the slot stays so cards line up', 'class="ctxbig' in out['none'], out['none'])
check('an unknown reading the same', strip(out['unknown']) == '', strip(out['unknown']))
check('a reading still shows its figure', out['some'] == '84kof 200k', out['some'])
check('a compacted session still says so', out['compacted'] == 'compacted', out['compacted'])
sys.exit(1 if bad else 0)
