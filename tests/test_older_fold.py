"""Stopped sessions last used over a week ago fold under "Older"; search still finds them.

A year of history in one column buried this week's sessions. Runs the page's own
grouping code in node, and checks render() skips folded rows only while nothing is typed.
Run: python3 tests/test_older_fold.py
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


def line(k):
    return k + page.split(k, 1)[1].split('\n', 1)[0]


def block(start):
    i = page.index(start)
    j = page.index('{', i)
    depth = 0
    for k in range(j, len(page)):
        depth += {'{': 1, '}': -1}.get(page[k], 0)
        if depth == 0:
            return page[i:k + 1]


if 'const isOld = ' not in page:
    print('FAIL: the page has no Older fold')
    sys.exit(1)
now = 1_800_000_000
day = 86400
rows = [{'session_id': 'run', 'live': True, 'bridged': True, 'started': (now - 99) * 1000},
        {'session_id': 'recent', 'live': False, 'mtime': now - 2 * day},
        {'session_id': 'week', 'live': False, 'mtime': now - 8 * day},
        {'session_id': 'failed', 'live': False, 'mtime': now - 30 * day, 'error': 'died'},
        {'session_id': 'nodate', 'live': False}]
js = '\n'.join([block('function justUp('), 'const running = s => s.live || s.starting;', line('const booting = '),
                line('const OLD_AFTER'), line('const isOld = '), block('function groups('),
                'const byGroup = ' + page.split('const byGroup = ', 1)[1].split(';', 1)[0] + ';']) + f"""
Date.now = () => {now} * 1000;
const holding = () => false; let drawnGroup = new Map();
const list = {json.dumps(rows)};
const g = groups(list);
console.log(JSON.stringify({{groups: Object.fromEntries(g), order: byGroup(list, g).map(s => s.session_id)}}));
"""
res = subprocess.run(['node', '-e', js], capture_output=True, text=True)
if res.returncode:
    print('FAIL page code did not run: ' + res.stderr[:400])
    sys.exit(1)
out = json.loads(res.stdout)
want = {'run': 'run', 'recent': 'stop', 'week': 'old', 'failed': 'stop', 'nodate': 'stop'}
bad = [f'{k} is {out["groups"].get(k)!r}, want {v!r}' for k, v in want.items() if out['groups'].get(k) != v]
if out['order'][-1] != 'week':
    bad.append(f'Older does not come last: {out["order"]}')
render = block('function render(')
if 'const folded = !showOld && !words.length' not in render or "if (part === 'old' && folded) continue;" not in render:
    bad.append('render() does not fold Older only while nothing is typed')
print('FAIL: ' + '; '.join(bad) if bad else 'PASS')
sys.exit(1 if bad else 0)
