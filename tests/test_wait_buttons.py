"""A running card's waiting button and Stop all stay inside their shapes and in line.

A full card's button is 82px wide with 60px for its word, and "Stopping…" is 84px at its size,
so it ran 13px out of the button ("Starting…" 6px). Now the button holds a turning ring and the
state chip says Starting or Stopping. The two waits must not look alike: starting
fills Resume's play triangle in the brand colour (a turning ring said "loading"),
stopping fades an ember stop square. Stop all was a bare red word whose right edge sat 15px past
the Stop buttons; it is now a small Stop-style button on their column, at every screen width.
Run: python3 tests/test_wait_buttons.py
"""
import importlib.util
import json
import os
import re
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location('server', os.path.join(HERE, '..', 'server.py'))
server = importlib.util.module_from_spec(spec)
spec.loader.exec_module(server)
page = server.PAGE
bad = 0


def check(name, ok, got=''):
    global bad
    bad += not ok
    print(('ok   ' if ok else 'FAIL ') + name + ('' if ok else f': {got!r}'))


# 1. The button the row builder makes for each waiting state, run with a stand-in button.
m = re.search(r"\n(    const btn = document\.createElement\('button'\);.*?)\n    \} else if \(s\.compacting\)", page, re.S)
if not m:
    print('FAIL the row button code was not found')
    sys.exit(1)
pill = re.search(r'\nfunction statePill\(.*?\n}\n', page, re.S).group(0)
js = '''
function esc(t) { return String(t); }
const STATES = {idle: ['idle', 'Idle', '']};
const stopping = new Set(['live']);
const justMoved = () => false, act = () => {}, current = s => s;
let bootNow = false;
const booting = () => bootNow;
''' + pill + '''
const out = [];
for (const [what, s, boot, compact] of CASES) {
  bootNow = boot;
  const btn = {attrs: {}, textContent: '', innerHTML: '', className: '', disabled: false,
               setAttribute(k, v) { this.attrs[k] = v; }};
  const document = {createElement: () => btn};
  eval(SNIPPET + '\\n    }');
  out.push([what, btn.textContent, btn.innerHTML, btn.attrs['aria-label'] || '', statePill(s).replace(/<[^>]*>/g, '')]);
}
console.log(JSON.stringify(out));
'''
live = {'session_id': 'live', 'live': True, 'status': 'idle'}
cases = [['starting', {'session_id': 'new', 'live': False, 'starting': True}, True, False],
         ['stopping', live, False, False],
         ['short row starting', {'session_id': 'new', 'live': False, 'starting': True}, True, True]]
js = js.replace('CASES', json.dumps(cases)).replace('SNIPPET', json.dumps(m.group(1)))
r = subprocess.run(['node', '-e', js], capture_output=True, text=True)
if r.returncode:
    print('FAIL the row button code did not run:', r.stderr.strip()[:600])
    sys.exit(1)
for what, text, html, aria, state in json.loads(r.stdout):
    if what.startswith('short row'):
        # A short row's button sizes to its word, so the word stays.
        check(f'{what}: keeps its word', text == 'Starting…', text)
        continue
    word = what.capitalize()
    sign = {'starting': 'rise', 'stopping': 'halt'}[what]
    check(f'{what}: no word in the 92px button, its own sign', text == '' and f'class="{sign}"' in html, (text, html))
    check(f'{what}: screen readers still hear "{word}"', aria == word, aria)
    check(f'{what}: the state chip says "{word}"', state == word, state)

# 1b. The two signs differ in shape, colour and motion.
css0 = re.sub(r'/\*.*?\*/', '', page, flags=re.S)
rise = re.search(r'\.row>button \.rise\{([^}]*)\}', css0)
halt = re.search(r'\.row>button \.halt\{([^}]*)\}', css0)
check('starting fills a brand-coloured play triangle', rise and 'mask:' in rise.group(1) and '--rose' in rise.group(1)
      and 'animation:rise' in rise.group(1) and 'border-radius' not in rise.group(1), rise and rise.group(1))
check('stopping fades an ember square', halt and 'border-radius:50%' not in halt.group(1) and '--ember' in halt.group(1)
      and 'animation:pulse' in halt.group(1), halt and halt.group(1))
check('the two button tints differ', re.search(r'\.row>button\.boot:disabled\{[^}]*--rose', css0)
      and re.search(r'\.row>button\.stop:disabled\{[^}]*--ember', css0))

# 2. Stop all looks like a button and its right edge is on the card buttons' column:
# a card's padding plus its 1px border, at each width the page lays out.
css = re.sub(r'/\*.*?\*/', '', page, flags=re.S)
base = re.search(r'\n#list>\.group-head \.all\{([^}]*)\}', css)
check('Stop all has an outline', base and 'border:1px solid' in base.group(1), base and base.group(1))
check('Stop all is a 28px button', base and 'height:28px' in base.group(1), base and base.group(1))


def right_margin(rule):
    mm = re.search(r'margin(-right)?:([^;}]*)', rule)
    if not mm:
        return None
    parts = mm.group(2).split()
    return parts[0] if mm.group(1) else (parts[1] if len(parts) > 1 else parts[0])


pads = {'phone': re.search(r'\n\.row\{[^}]*?padding:\d+px (\d+)px', css).group(1)}
alls = {'phone': right_margin(base.group(1)) if base else None}
for width in ('560', '860'):
    # Only each media block's own rules, up to the next media block.
    block = [b.split('@media')[0] for b in css.split(f'@media (min-width:{width}px){{')]
    pads[width] = next((re.search(r'(?:^|\s)\.row\{padding:\d+px (\d+)px', b).group(1) for b in block[1:]
                        if re.search(r'(?:^|\s)\.row\{padding:\d+px (\d+)px', b)), None)
    alls[width] = next((right_margin(re.search(r'#list>\.group-head \.all\{([^}]*)\}', b).group(1))
                        for b in block[1:] if re.match(r'#list>\.group-head \.all\{', b)), None)
for k in pads:
    want = f'{int(pads[k]) + 1}px'
    check(f'Stop all lines up with the Stop buttons ({k})', alls[k] == want, (alls[k], want))

# 3. A stopped row's Resume is the same size and as far from the card's edge as a
# running card's Stop (they were 95 and 82px wide, 10 and 15px in).
btn_w = re.search(r'\n\.row\{[^}]*--btn-w:(\d+)px', css)
col = re.search(r'grid-template-columns:auto minmax\(0,1fr\) (calc[^;]*|\d+px);', css)
gap = re.search(r'\n\.row>button\{[^}]*margin:0 0 0 (\d+)px', css)
check('one button width for every card', btn_w, None)
check('a running card\'s Stop fills that width', col and gap and col.group(1) == f'calc(var(--btn-w) + {gap.group(1)}px)',
      (col and col.group(1), gap and gap.group(1)))
short = re.search(r'\n\.row\.compact>button\{([^}]*)\}', css)
check('a stopped row\'s Resume is at least that wide', short and 'min-width:var(--btn-w)' in short.group(1)
      and not re.search(r'(?:^|;)padding', short.group(1)), short and short.group(1))
sides = [r for r in re.findall(r'\.row\.compact\{([^}]*)\}', css) if re.search(r'(?:^|[;{\s])padding(-left|-right)?:', r)]
check('a stopped row keeps the card\'s side padding', not sides, sides)

ghost = re.findall(r'grid-area:btn;--w:(\d+)px', page)
check('the loading placeholder\'s buttons are that width too', ghost and btn_w and set(ghost) == {btn_w.group(1)},
      (ghost, btn_w and btn_w.group(1)))

print('all good' if not bad else f'{bad} failed')
sys.exit(1 if bad else 0)
