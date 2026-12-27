"""On a wide card every fact stands in one run under the name and the bar has its own line.

On a desktop (three cards across) the card kept the phone's two columns, with the memory set
somewhere beside the first line and the bar squeezed in after the compactions on the second: the
bar was 87px on one card and 150px on the next, and nothing sat where the eye expected it. A wide
card now shows the state, the time, the model, the compactions and the memory as one run from the
left, and the bar alone below it across the card. A fact with no room left goes whole, never cut.
Checks the markup's order, the styles that switch the two layouts together, and that a session
that was just compacted keeps an empty bar instead of a stray word on a blank line.
Run: python3 tests/test_wide_card_one_run.py
"""
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = open(os.path.join(HERE, '..', 'server.py'), encoding='utf-8').read()
bad = 0


def check(name, ok, got=''):
    global bad
    bad += not ok
    print(('ok   ' if ok else 'FAIL ') + name + ('' if ok else f': {got!r}'))


def rule(sel):
    m = re.search(r'(?m)^' + re.escape(sel) + r'\{([^}]*)\}', SRC)
    return m.group(1) if m else ''


m = re.search(r"'<div class=\"facts\">' \+ ([^\n]*?) \+ '</div>'", SRC)
line = m.group(1) if m else ''
check('the line of facts runs state and time, model, compactions, memory',
      re.fullmatch(r'facts \+ modelChip\(s\) \+ compactChip\(s\) \+ mem', line) is not None, line)

# The line can only hold what fits: the rest goes whole instead of sticking out or being cut.
facts = rule('.row:not(.compact) .facts')
check('the line wraps and shows only its first row',
      'flex-wrap:wrap' in facts and re.search(r'height:20px', facts) and 'overflow:hidden' in facts, facts)
check('nothing on the line is squeezed', 'flex:none' in rule('.row:not(.compact) .facts>*'))

# Narrow cards (a phone, two columns on a tablet) keep the model and compactions beside the bar.
hidden = rule('.row:not(.compact) .facts>.mem,.facts>.model,.facts>.squeeze')
check('on a narrow card the line of facts holds only the state and the time', 'display:none' in hidden, hidden)

w = re.search(r'@container \(min-width:(\d+)px\)\{\n((?:  [^\n]*\n)+)\}', SRC)
wide = w.group(2) if w else ''
check('a wide card is one whose line of facts is at least 250px', w and int(w.group(1)) >= 250, w and w.group(1))
check('there the model and the compactions stand on the line of facts',
      re.search(r'\.facts>\.model,\.row:not\(\.compact\) \.facts>\.squeeze\{display:inline-flex\}', wide) is not None)
check('and the memory after them',
      re.search(r'\.row:not\(\.compact\) \.facts>\.mem\{display:block', wide) is not None)
check('and they leave the line of the bar', '.fuel>.model,.fuel>.squeeze{display:none}' in wide)
check('so the bar runs the whole line, the same on every card',
      re.search(r'\.fuel>\.gauge\{flex:1 1 auto;margin:0\}', wide) is not None)
check('the state and the time are no longer held to the narrow card\'s columns',
      re.search(r'\.facts>\.state,\.row:not\(\.compact\) \.facts>\.when\{min-width:0\}', wide) is not None)

# A just-compacted session has no reading yet: it keeps its track, empty.
g = re.search(r'function ctxGauge\(n, max, running, after\) \{(.*?)\n\}', SRC, re.S)
body = g.group(1) if g else ''
check('a running card that was just compacted keeps an empty bar',
      'running && n === -1' in body and "(track ? '' : ' none')" in body, body[:200])
check('the running card asks for it', 'ctxGauge(s.ctx, ctxMax(s), true, s.ctx_after)' in SRC)

print('PASS' if not bad else f'{bad} FAILED')
sys.exit(1 if bad else 0)
