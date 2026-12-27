"""A running card's model and compaction count keep one width each, so every bar starts together;
the time stands right beside the state.

The time used to be held to the compaction count's column, which left it hanging alone, far
from "Idle", most of all on a card that had never compacted.
Run: python3 tests/test_pill_columns.py
"""
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = open(os.path.join(HERE, '..', 'server.py'), encoding='utf-8').read()
fails = []


def rules_for(sel):
    out = []
    for m in re.finditer(r'(?m)^([^{}\n]+)\{([^}]*)\}', SRC):
        if sel in [x.strip() for x in m.group(1).split(',')]:
            out.append(m.group(2))
    return ' '.join(out)


for sel, var in (('.fuel>.model', '--c1'), ('.fuel>.squeeze', '--c2')):
    if not re.search(r'min-width:\s*var\(' + var + r'\)', rules_for(sel)):
        fails.append(f'{sel} is not held to the column width {var}')

for part in ('.state', '.when'):
    if 'min-width' in rules_for('.row:not(.compact) .facts>' + part):
        fails.append(f'{part} is held to a column, so the time hangs away from the state')

if not re.search(r'--c1:\s*\d+px', SRC) or not re.search(r'--c2:\s*\d+px', SRC):
    fails.append('the two column widths are not set')

gauge = rules_for('.fuel>.gauge')
if 'var(--c1)' not in gauge or 'var(--c2)' not in gauge:
    fails.append('the bar does not fill the column after the pills, so bars start at different places')

if fails:
    for f in fails:
        print('FAIL', f)
    sys.exit(1)
print('ok: the time stands beside the state, bars start together')
