"""A running card's pills stand in two columns that line up on both lines and on every card.

The state, time, model and compaction pills were each sized to their own words, so the two
lines staggered. The state and the model now share one width, the time and the
compactions another, and the bar fills what is left from the same start on every card.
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


pairs = [('.row:not(.compact) .facts>.state', '.fuel>.model', '--c1'),
         ('.row:not(.compact) .facts>.when:not(.why)', '.fuel>.squeeze', '--c2')]
for top, bottom, var in pairs:
    for sel in (top, bottom):
        if not re.search(r'min-width:\s*var\(' + var + r'\)', rules_for(sel)):
            fails.append(f'{sel} is not held to the column width {var}')

if not re.search(r'--c1:\s*\d+px', SRC) or not re.search(r'--c2:\s*\d+px', SRC):
    fails.append('the two column widths are not set')

gauge = rules_for('.fuel>.gauge')
if 'var(--c1)' not in gauge or 'var(--c2)' not in gauge:
    fails.append('the bar does not fill the column after the pills, so bars start at different places')

if fails:
    for f in fails:
        print('FAIL', f)
    sys.exit(1)
print('ok: pills in two columns, bars start together')
