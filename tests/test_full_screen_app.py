"""As the iPhone home-screen app the page reaches the bottom of the screen, however short iOS lays it out.

The bug: the list, the light and the version chip all stopped 88pt above the bottom
of the screen, over a flat dark strip. iOS had laid the page out 786pt tall on an 874pt screen, and the
page took its height from that. Runs the page's head script with a made-up phone and checks the page
takes the screen's own height while it fills the screen, and only then; and that the layout uses it.
Run: python3 tests/test_full_screen_app.py
"""
import json
import os
import re
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
src = open(os.path.join(HERE, '..', 'server.py')).read()
page = src[src.index('PAGE = r"""'):]
m = re.search(r"<script>\n/\* In its first frame as a home-screen app.*?\*/\n(\(function \(\) \{.*?\n\}\)\(\);)\n</script>", page, re.S)
assert m, 'head script not found'
head = m.group(1)

bad = 0


def check(name, ok, got=''):
    global bad
    bad += not ok
    print(('ok   ' if ok else 'FAIL ') + name + ('' if ok else f': {got!r}'))


def run(standalone, inner_w, sw=402, sh=874, upright=True):
    js = """
const props = {}, classes = new Set();
const root = { style: { setProperty: (k, v) => props[k] = v, removeProperty: k => delete props[k] },
  classList: { toggle: (c, on) => on ? classes.add(c) : classes.delete(c) }, appendChild() {} };
global.document = { documentElement: root, createElement: () => ({ style: {}, remove() {},
  getBoundingClientRect: () => ({ height: 0 }) }) };
Object.defineProperty(globalThis, 'navigator', { value: { standalone: %s }, configurable: true });
global.screen = { width: %d, height: %d };
global.innerWidth = %d;
global.matchMedia = q => ({ matches: %s, addEventListener() {} });
global.localStorage = { getItem: () => null, setItem() {} };
global.performance = { now: () => 1e9 };
global.requestAnimationFrame = () => {};
global.addEventListener = () => {};
%s
console.log(JSON.stringify({ h: props['--app-h'] || null, app: classes.has('ios-app') }));
""" % (json.dumps(standalone), sw, sh, inner_w, json.dumps(upright), head)
    out = subprocess.run(['node', '-e', js], capture_output=True, text=True)
    if out.returncode:
        return {'err': out.stderr[-300:]}
    return json.loads(out.stdout.strip().splitlines()[-1])


r = run(True, 402)
check('home-screen app on the phone takes the screen height', r.get('h') == '874px', r)
r = run(False, 402)
check('in the browser the page keeps its own height', r.get('h') is None and not r.get('app'), r)
r = run(True, 700, sw=1024, sh=1366)
check('a smaller iPad window keeps its own height', r.get('h') is None, r)
r = run(True, 874, upright=False)
check('turned sideways it keeps its own height', r.get('h') is None, r)

css = page[:page.index('<main id="page">')]
for rule in ['html.ios-app body{height:calc(var(--app-h, 100vh) / var(--z, 1))}',
             'html.ios-app .wrap{position:absolute;top:0;height:calc(var(--app-h, 100vh) / var(--z, 1))',
             'html.ios-app #osmosis-ver{position:absolute;bottom:calc(24px + 100% - var(--app-h, 100vh) / var(--z, 1))}']:
    check('layout uses the screen height: ' + rule.split('{')[0], rule in css, '')
# The tag's look comes from the shared script alone; the page only moves it in the iPhone app.
own = [l for l in css.splitlines() if '#osmosis-ver' in l and '{' in l and not l.startswith('html.ios-')]
check('the page has no look of its own for the version tag', not own, own)

print('FAILED' if bad else 'all passed')
sys.exit(1 if bad else 0)
