"""Every chip on a session card has one shape: the same height, padding, edge and type.

The state, the time or reason, the model and the compaction count were four sizes (19.5 to
21.5px tall), two paddings and three looks side by side. One shared rule now sets them all; the chips' own
rules may only change colour, never the shape.
Run: python3 tests/test_chip_one_shape.py
"""
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = open(os.path.join(HERE, '..', 'server.py'), encoding='utf-8').read()
CHIPS = ('.state', '.when', '.model', '.squeeze')
SHAPE = ('height', 'padding', 'border-radius', 'font-size', 'line-height', 'gap')
fails = []

shared = None
for m in re.finditer(r'(?m)^([^{}\n]+)\{([^}]*)\}', SRC):
    sels = [x.strip() for x in m.group(1).split(',')]
    if all(c in sels for c in CHIPS):
        shared = m.group(2)
if shared is None:
    fails.append('no single rule sets the shape of all four chips')
else:
    for prop in ('height', 'padding', 'border-radius', 'border'):
        if not re.search(r'(^|[;{\s])' + prop + r'\s*:', shared):
            fails.append(f'the shared chip rule does not set {prop}')

for c in CHIPS:
    for m in re.finditer(r'(?m)^' + re.escape(c) + r'\{([^}]*)\}', SRC):
        for prop in SHAPE:
            if re.search(r'(^|[;{\s])' + prop + r'\s*:', m.group(1)):
                fails.append(f'{c} sets its own {prop}, so it no longer matches the other chips')

if fails:
    for f in fails:
        print('FAIL', f)
    sys.exit(1)
print('ok: state, time, model and compaction chips share one shape')
