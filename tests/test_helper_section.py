"""Headless helpers get their own section, between the running sessions and the stopped ones.

A helper a few seconds old also belongs there: it once showed as "Starting" among the running
sessions for its first minute, because it never connects to the Claude app.

They used to sit among the running session cards with a small 'helper' tag, as full-size cards
next to the sessions the user talks to. This runs the page's own grouping code in node.
Run: python3 tests/test_helper_section.py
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


parts = [take('function justUp('), 'const running = s => s.live || s.starting;',
         'const booting = ' + page.split('const booting = ', 1)[1].split(';', 1)[0] + ';',
         # Stopped rows over a week old fold under "Older".
         *(k + page.split(k, 1)[1].split('\n', 1)[0] for k in ('const OLD_AFTER', 'const isOld = ') if k in page),
         take('function groups('),
         'const byGroup = ' + page.split('const byGroup = ', 1)[1].split(';', 1)[0] + ';']
now = 10_000_000
rows = [{'session_id': 'h1', 'live': True, 'helper': True, 'bridged': True, 'started': now - 99000},
        {'session_id': 'a', 'live': True, 'bridged': True, 'started': now - 99000},
        {'session_id': 'old', 'live': False},
        {'session_id': 'h2', 'live': True, 'helper': True, 'bridged': True, 'started': now - 99000},
        {'session_id': 'b', 'live': True, 'bridged': True, 'started': now - 99000},
        # A helper seconds old: it never connects to the Claude app, so it is no "starting" session.
        {'session_id': 'h3', 'live': True, 'helper': True, 'bridged': False, 'started': now - 5000}]
js = '\n'.join(parts) + f"""
Date.now = () => {now};
const holding = () => false;
let drawnGroup = new Map();
const list = {json.dumps(rows)};
const g = groups(list);
console.log(JSON.stringify({{groups: list.map(s => g.get(s.session_id)),
                            order: byGroup(list, g).map(s => s.session_id)}}));
"""
r = subprocess.run(['node', '-e', js], capture_output=True, text=True)
bad = 0
try:
    out = json.loads(r.stdout)
except ValueError:
    print('FAIL page code did not run:', r.stderr[-400:])
    sys.exit(1)


def check(name, ok, got):
    global bad
    bad += not ok
    print(('ok   ' if ok else 'FAIL ') + name + ('' if ok else f': {got!r}'))


check('running helpers are in a part of their own', out['groups'] == ['help', 'run', 'stop', 'help', 'run', 'help'],
      out['groups'])
check('sessions first, then helpers, then stopped', out['order'] == ['a', 'b', 'h1', 'h2', 'h3', 'old'], out['order'])
check('the page has a Helpers heading', "help: ['Helpers'" in page, None)
sys.exit(1 if bad else 0)
