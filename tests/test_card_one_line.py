"""Every running session card keeps the short height: its line of facts never wraps.

The model chip and the compaction count used to sit on the line of what a session is doing,
so an idle session with a time, or one on hold with a reason, wrapped onto a second line and
its card stood 26px taller than the rest. They now sit beside the context bar; nothing is dropped.
On a wide card they are written on the line of facts too (tests/test_wide_card_one_run.py): there the
line shows one row only, so the card still keeps its height.
Run: python3 tests/test_card_one_line.py
"""
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = open(os.path.join(HERE, '..', 'server.py'), encoding='utf-8').read()
fails = []


def rule(sel):
    m = re.search(r'(?m)^' + re.escape(sel) + r'\{([^}]*)\}', SRC)
    return m.group(1) if m else ''


facts = rule('.facts')
if not facts:
    fails.append('no .facts rule found')
elif re.search(r'flex-wrap:\s*wrap', facts):
    fails.append('the line of facts may still wrap onto a second line')
running = rule('.row:not(.compact) .facts')
if re.search(r'flex-wrap:\s*wrap', running) and not ('height:20px' in running and 'overflow:hidden' in running):
    fails.append("a running card's line of facts wraps without being held to one row")

m = re.search(r"'<div class=\"facts\">' \+ ([^\n]*?)'</div>'", SRC)
if not m:
    fails.append('running card markup for the facts line not found')
else:
    line = m.group(1)
    shown = rule('.row:not(.compact) .facts>.mem,.facts>.model,.facts>.squeeze')
    for chip in ('modelChip', 'compactChip'):
        if chip in line and 'display:none' not in shown:
            fails.append(f'{chip} is on the line of facts of a narrow card, which then needs two lines')

fuel = re.search(r"'<div class=\"fuel\">' \+ ([^\n]*?)'</div>'", SRC)
if not fuel:
    fails.append('no line beside the bar holding the model and compactions (information lost)')
else:
    for part in ('modelChip', 'compactChip', 'ctxGauge'):
        if part not in fuel.group(1):
            fails.append(f'{part} missing from the line beside the bar')

if fails:
    for f in fails:
        print('FAIL', f)
    sys.exit(1)
print('ok: one line of facts, model and compactions beside the bar')
