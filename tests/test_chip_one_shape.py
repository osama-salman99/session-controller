"""On a session card nothing stands in a capsule but its button: the state is a coloured word, the facts are plain.

The state, the time, the model and the compaction count were four sizes (19.5 to 21.5px tall) side by
side. One shared rule sets the height, type and icon gap of them all, so they still read as one set. A
time, a model and a count are plain facts, a muted icon and its value: as outlined capsules like the
state's they all looked like states. The state itself lost its fill when Stop became a capsule: two of them
in one row looked like two buttons. So none of the four may have padding, a round edge, a fill or a border.
Run: python3 tests/test_chip_one_shape.py
"""
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = open(os.path.join(HERE, '..', 'server.py'), encoding='utf-8').read()
CHIPS = ('.state', '.when', '.model', '.squeeze')
SHAPE = ('height', 'font-size', 'line-height', 'gap')
CAPSULE = ('padding', 'border-radius', 'border', 'background')
fails = []

shared = None
for m in re.finditer(r'(?m)^([^{}\n]+)\{([^}]*)\}', SRC):
    sels = [x.strip() for x in m.group(1).split(',')]
    if all(c in sels for c in CHIPS):
        shared = m.group(2)
if shared is None:
    fails.append('no single rule sets the shape of all four chips')
else:
    for prop in SHAPE:
        if not re.search(r'(^|[;{\s])' + prop + r'\s*:', shared):
            fails.append(f'the shared chip rule does not set {prop}')
    for prop in CAPSULE:
        if re.search(r'(^|[;{\s])' + prop + r'\s*:', shared):
            fails.append(f'the shared rule sets {prop}, so plain facts look like states')

for c in CHIPS:
    for m in re.finditer(r'(?m)^' + re.escape(c) + r'\{([^}]*)\}', SRC):
        for prop in SHAPE:
            if re.search(r'(^|[;{\s])' + prop + r'\s*:', m.group(1)):
                fails.append(f'{c} sets its own {prop}, so it no longer matches the other chips')
        for prop in CAPSULE:
            if re.search(r'(^|[;{\s])' + prop + r'\s*:', m.group(1)):
                fails.append(f'{c} sets {prop}: a state or a fact has nothing around it')
state = ' '.join(re.findall(r'(?m)^\.state\{([^}]*)\}', SRC))
if not re.search(r'(^|[;{\s])color\s*:[^;]*var\(--s\)', state):
    fails.append('the state word is not in its state\'s colour')
# The card's dot stands for the state beside the name, so it may not say something else than the word.
for kind in ('wait', 'hold', 'shell', 'stopping', 'limit'):
    if not re.search(r'\.row:has\(\.state\.' + kind + r'\)>\.dot', SRC):
        fails.append(f'the dot does not take the colour of the state "{kind}"')

if fails:
    for f in fails:
        print('FAIL', f)
    sys.exit(1)
print('ok: the state is a coloured word with its dot; time, model and compactions are plain facts of the same height and type')
