"""A card being resumed goes straight to the top and looks "Starting" until it can be opened.

While the list holds still (1 s after any touch or reorder), a card pressed far down the Stopped
list used to stay there as a compact row for seconds, turn green with a Stop button while its
label still said Starting, then jump off the top of the screen. This runs the page's own ordering code in node.
Run: python3 tests/test_resume_card.py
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
    """The page's source from `start` to the end of its first balanced {...} block (or line)."""
    i = page.index(start)
    j = page.index('{', i) if page.find('{', i) < page.find('\n', i) or start.startswith('function') else None
    if j is None:
        return page[i:page.index('\n', i)]
    depth = 0
    for k in range(j, len(page)):
        depth += {'{': 1, '}': -1}.get(page[k], 0)
        if depth == 0:
            return page[i:k + 1]


parts = [take('function justUp('), take('const running ='), take('function groups('),
         take('function heldOrder('), 'const byGroup = ' + page.split('const byGroup = ', 1)[1].split(';', 1)[0]]
if 'const booting' in page:
    parts.insert(1, take('const booting ='))

now = 10_000_000
stopped = [{'session_id': f's{i}', 'live': False, 'starting': False} for i in range(25)]
drawn = [s['session_id'] for s in stopped]
# The poll after Resume on s20: the server lists it first, starting.
starting = [dict(stopped[20], starting=True)] + stopped[:20] + stopped[21:]
# A few seconds later: the process is up but its bridge is not yet.
up = [dict(stopped[20], live=True, bridged=False, started=now - 3000)] + stopped[:20] + stopped[21:]

js = '\n'.join(parts) + f"""
Date.now = () => {now};
const holding = () => true;            // the list is held: a finger was just on it
let drawnOrder = {json.dumps(drawn)};
let drawnGroup = new Map(drawnOrder.map(id => [id, 'stop']));
const out = {{}};
for (const [name, list] of [['starting', {json.dumps(starting)}], ['up', {json.dumps(up)}]]) {{
  const g = groups(list);
  const order = byGroup(heldOrder(list), g).map(s => s.session_id);
  out[name] = {{group: g.get('s20'), at: order.indexOf('s20'),
               booting: typeof booting === 'function' ? booting(list[0]) : null}};
}}
console.log(JSON.stringify(out));
"""
res = subprocess.run(['node', '-e', js], capture_output=True, text=True)
if res.returncode:
    print('FAIL: the page code did not run\n' + res.stderr)
    sys.exit(1)
out = json.loads(res.stdout)
problems = []
for stage, o in out.items():
    if o['group'] != 'run' or o['at'] != 0:
        problems.append(f'{stage}: the resumed card is in {o["group"]!r} at place {o["at"]}, want the top of the running cards')
    if o['booting'] is not True:
        problems.append(f'{stage}: the card does not keep one "Starting" look (booting={o["booting"]})')
render = take('function render(')
for what in ("row.className = 'row' + (boot ? ' starting'", "const dot = boot ? ' starting'", 'if (boot) {'):
    if what not in render:
        problems.append(f'render() does not draw the starting look from booting(): missing {what!r}')
if problems:
    print('FAIL: ' + '\n  '.join(problems))
    sys.exit(1)
print('PASS')
