"""Stop all is a floating tile in the bottom-left corner, the Claude tile's twin, and both tiles stand above the page.

Stop all used to sit beside the Running heading, and both buttons looked level with the
background, so they were easy to miss. Checks the heading has no button any more, the tile mirrors the Claude tile,
shows only with two or more running and no search, steps aside with it, and that both tiles sit on a
surface lighter than the cards with a shadow in more than one layer.
Run: python3 tests/test_stop_all_tile.py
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


def rule(sel):
    m = re.search(r'(?:^|[}\n])' + re.escape(sel) + r'\{([^}]*)\}', page)
    return m.group(1) if m else ''


check('the Running heading has no Stop all button any more', "all.className = 'all'" not in page
      and '.group-head .all' not in page)
check('a Stop all tile is on the page', re.search(r'<button id="stopall"[^>]*>.*?Stop all.*?</button>', page, re.S)
      is not None)
shared = rule('#app,#stopall')
check('both tiles share one look (76px, fixed, bottom corner, above the badge chip in a browser tab)',
      'width:76px;height:76px' in shared and 'position:fixed' in shared and 'bottom:calc(32px' in shared, shared[:120])
mine, claude = rule('#stopall'), rule('#app')
check('Stop all sits in the bottom-left corner, its outer curve on the screen\'s',
      'left:calc(14px' in mine and 'border-radius:24px 24px 24px 48px' in mine, mine[:160])
check('the Claude tile stays bottom right', 'right:calc(14px' in claude and '24px 24px 48px 24px' in claude, claude[:160])
check('Stop all is above the version badge\'s tap area', re.search(r'z-index:(\d+)', mine) is not None
      and int(re.search(r'z-index:(\d+)', mine).group(1)) > 2147483000, mine[:160])
for sel in ('#app.away', '#stopall.away', '#stopall.off'):
    check(f'{sel} moves down, hides and lets taps through',
          re.search(re.escape(sel) + r'[^{]*\{[^}]*translateY\([^}]*opacity:0;pointer-events:none;visibility:hidden', page)
          is not None)
check('the iPhone home-screen app puts it on the screen edge like the Claude tile',
      'html.ios-home #app,html.ios-home #stopall{bottom:14px}' in page
      and 'html.ios-app #app,html.ios-app #stopall{bottom:14px}' in page)
# Android's installed app also matches display-mode: standalone, but its bottom edge is under the gesture bar:
# a 14px rule there cut both tiles off and put Stop all over the version badge.
check('no installed-app rule puts the tiles 14px from a hidden edge',
      not re.search(r'@media \(display-mode:standalone\)\{[^@]*#stopall\{bottom:14px\}', page))

# Raised: a surface lighter than the cards and a shadow of several layers, dark and light.
dark = page[page.index(':root{'):page.index('@media (prefers-color-scheme:light)')]
light = page[page.index('@media (prefers-color-scheme:light)'):][:2000]


def var(block, name):
    m = re.search(r'--' + name + r':([^;]+(?:;(?=\s*\n\s*0 )[^;]+)*);', block, re.S)
    return m.group(1) if m else ''


def rgb(v):
    m = re.match(r'rgba?\((\d+),(\d+),(\d+)', v.replace(' ', ''))
    return tuple(int(x) for x in m.groups()) if m else None


f = rgb(var(dark, 'float'))
g = rgb(var(dark, 'card'))
check('in the dark the tiles are lighter than the cards (higher reads lighter)',
      f is not None and g is not None and sum(f) > sum(g) + 30, (f, g))
for name, block in (('dark', dark), ('light', light)):
    sh = var(block, 'float-shadow')
    layers = [x for x in re.split(r',(?![^(]*\))', sh) if x.strip() and 'inset' not in x]
    check(f'{name}: the tiles cast a shadow in at least three layers', len(layers) >= 3, sh)
check('both tiles use the raised surface and shadow', 'background:var(--float)' in shared
      and 'box-shadow:var(--float-shadow)' in shared, shared[:200])
# The list runs to the bottom under the tiles with no fade there: a fade
# along the bottom looked like a washed-out smear.
mask = re.search(r'#page\{[^}]*?(?<!-webkit-)mask-image:([^;}]*)', page)
check('the list fades only at the top, not along the bottom',
      mask is not None and mask.group(1).strip() == 'linear-gradient(to bottom,transparent,#000 14px)',
      mask and mask.group(1))
check('no bar or line along the bottom: that space is the corner tiles\'',
      '--dock' not in page and not re.search(r'#page\{border-bottom', page))

# The script: shown with two or more running and no search; steps aside with the Claude tile.
JS = page[page.index('function tileAside('):]
JS = JS[:JS.index('\n}\n') + 3]
code = r'''
const sets = {app: new Set(), stop: new Set(), signin: new Set(), pushask: new Set()};
const mk = k => ({classList: {contains: c => sets[k].has(c), toggle: (c, on) => on ? sets[k].add(c) : sets[k].delete(c)}});
const tile = mk('app'), stopTile = mk('stop');
const document = {getElementById: mk};
const away = () => Object.values(sets).map(s => s.has('away'));
const scroller = {scrollTop: 0, scrollHeight: 2000, clientHeight: 800};
let tileY = 0;
''' + JS + r'''
scroller.scrollTop = 300; tileAside();
const down = away();
scroller.scrollTop = 20; tileAside();
console.log(JSON.stringify({down, top: away()}));
'''
r = subprocess.run(['node', '-e', code], capture_output=True, text=True)
out = json.loads(r.stdout) if r.returncode == 0 else {'err': r.stderr[-200:]}
check('scrolling down sends both tiles and the cards between them away', out.get('down') == [True] * 4, out)
check('back at the top they all come back', out.get('top') == [False] * 4, out)
check('the sign-in card stays while a code is being pasted', '#signin.away:not(:has(.steps))' in page
      and ':has(#signin .steps) #app{transform:none' in page)
shown = re.search(r"stopTile\.classList\.toggle\('off', !\(nStop > 1 && !words\.length\)\)", page)
check('it shows only with two or more to stop and no search', shown is not None)
# Only what a press would really stop counts.
line = re.search(r'\n  (const nStop = [^\n]*;)\n', page)
code = r'''
const stopping = new Set(['c']);
const booting = s => !!s.starting;
const count = sessions => { %s return nStop; };
const S = (id, o = {}) => ({session_id: id, live: true, helper: false, ...o});
console.log(JSON.stringify({
  two: count([S('a'), S('b')]),
  startingAndStopping: count([S('a'), S('b', {starting: true}), S('c'), S('h', {helper: true}), S('d', {live: false})]),
}));
''' % (line.group(1) if line else 'const nStop = -1;')
r = subprocess.run(['node', '-e', code], capture_output=True, text=True)
out = json.loads(r.stdout) if r.returncode == 0 else {'err': r.stderr[-200:]}
check('two running count as two to stop', out.get('two') == 2, out)
check('starting, stopping, helpers and stopped ones are nothing to stop', out.get('startingAndStopping') == 1, out)
check('a tap asks to stop them all', re.search(r'stopTile\.onclick = \(\) => stopAll\(\)', page) is not None)
sys.exit(1 if bad else 0)
