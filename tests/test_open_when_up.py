"""Tapping a starting card opens that session in the Claude app as soon as it can be opened.

Only one session at a time, and a small icon shows which card was tapped.
Runs the page's own functions in node: a tap on a starting card, the polls while it
comes up, and the open once its bridge is there (on a phone, the card lit up for a tap instead); a second card's tap moves the wish, a second tap
on the same card drops it, and a failed start drops it.
Run: python3 tests/test_open_when_up.py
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
    j = page.index('{', i)
    depth = 0
    for k in range(j, len(page)):
        depth += {'{': 1, '}': -1}.get(page[k], 0)
        if depth == 0:
            return page[i:k + 1]


if 'function openIfUp(' not in page:
    print('FAIL: a tap on a starting card does nothing until it is up')
    sys.exit(1)

parts = [take('function justUp('), 'const booting = ' + page.split('const booting = ', 1)[1].split('\n', 1)[0],
         'let openWhenUp = null;', 'let readyToOpen = null;',
         ('const TO_ARROW = ' + page.split('const TO_ARROW = ', 1)[1].split('\n', 1)[0]
          if 'const TO_ARROW = ' in page else 'const TO_ARROW = "";'),
         take('function goCard(') if 'function goCard(' in page else 'const goCard = () => false;',
         take('function wantOpenTap('), take('function openIfUp('),
         take('function statePill(')]
now = 10_000_000

js = '\n'.join(parts) + f"""
Date.now = () => {now};
const justMoved = () => false;
const A = 'a1', B = 'b2';
const boot = i => ({{session_id: i, title: i, live: false, starting: true}});
const upNoBridge = i => ({{session_id: i, title: i, live: true, bridged: false, started: {now} - 3000}});
const ready = i => ({{session_id: i, title: i, live: true, bridged: true, started: {now} - 9000,
                     bridge_id: 'session_' + i.toUpperCase() + 'x'}});
const failed = i => ({{session_id: i, title: i, live: false, starting: false, error: 'died'}});
const stopping = new Set();
let lastSessions = [];
const render = s => openIfUp(s);
const opened = [];
const window = {{open: (u, t) => {{ opened.push(u); return {{}}; }}}};
const location = {{assign: u => opened.push('page:' + u)}};
let coarse = false;
const matchMedia = q => ({{matches: coarse && /coarse/.test(q)}});
const requestAnimationFrame = f => {{}};
const marked = id => statePill(boot(id), !!openWhenUp && openWhenUp.id === id).includes('class="to"');
const tap = id => wantOpenTap({{currentTarget: {{closest: () => ({{dataset: {{id}}}})}}}});
const out = {{}};
const step = list => {{ lastSessions = list; render(list); }};

// 1. Tap A while it starts: marked, nothing opens until its bridge is up, then it opens once.
step([boot(A), boot(B)]);
tap(A);
out.markA = marked(A);
out.noMarkB = !marked(B);
step([upNoBridge(A), boot(B)]);
out.waitedForBridge = opened.length === 0;
step([ready(A), boot(B)]);
step([ready(A), boot(B)]);
out.openedA = JSON.stringify(opened);

// 2. One at a time: tapping B after A moves the mark; only B opens.
opened.length = 0;
step([boot(A), boot(B)]);
tap(A); tap(B);
out.moved = !marked(A) && marked(B);
step([ready(A), ready(B)]);
out.openedB = JSON.stringify(opened);

// 3. Tapping the same card again drops it.
opened.length = 0;
step([boot(A)]);
tap(A); tap(A);
step([ready(A)]);
out.cancelled = opened.length === 0;

// 4. A start that fails drops it: a later resume does not open by surprise.
step([boot(A)]);
tap(A);
step([failed(A)]);
step([ready(A)]);
out.failedDrops = opened.length === 0;

// 5. Where the browser refuses a new tab without a tap, the page goes there itself.
opened.length = 0;
window.open = u => null;
step([boot(A)]);
tap(A);
step([ready(A)]);
out.fallback = JSON.stringify(opened);

// 6. On a phone a page opening claude.ai by itself lands in iOS's in-app browser, not the
//    Claude app: nothing opens; the card lights up for a tap,
//    with the arrow in its pill, and goes dark after two minutes.
opened.length = 0;
window.open = (u, t) => {{ opened.push(u); return {{}}; }};
coarse = true;
step([boot(A), boot(B)]);
tap(A);
step([ready(A), boot(B)]);
out.phoneNoOpen = opened.length === 0;
out.phoneLit = goCard(ready(A), false) && !goCard(boot(B), true);
const later = Date.now;
Date.now = () => {now} + 121000;
step([ready(A), boot(B)]);
out.phoneDark = !goCard(ready(A), false);
Date.now = later;
console.log(JSON.stringify(out));
"""
r = subprocess.run(['node', '-e', js], capture_output=True, text=True)
if r.returncode:
    print('FAIL: the page code did not run:', r.stderr[-800:])
    sys.exit(1)
got = json.loads(r.stdout)
want = {'markA': True, 'noMarkB': True, 'waitedForBridge': True,
        'openedA': json.dumps(['https://claude.ai/code/session_A1x']).replace(' ', ''),
        'moved': True, 'openedB': json.dumps(['https://claude.ai/code/session_B2x']).replace(' ', ''),
        'cancelled': True, 'failedDrops': True, 'phoneNoOpen': True, 'phoneLit': True, 'phoneDark': True,
        'fallback': json.dumps(['page:https://claude.ai/code/session_A1x']).replace(' ', '')}
bad = [f'{k}: got {got.get(k)!r}, want {v!r}' for k, v in want.items() if got.get(k) != v]
print('FAIL: ' + '; '.join(bad) if bad else 'PASS')
sys.exit(1 if bad else 0)
