"""On a tablet nothing on the page runs into anything else.

A tablet screenshot (two columns of cards, in a browser tab) showed the memory figure on an idle
card's facts line touching its Stop button, and the version badge in the corner partly under the
Stop all tile. Checks that the memory figure hides when the facts line is too narrow to hold it
beside the state and the time, that in a browser tab the floating tiles stand clear of the badge's
chip (it reaches 25px up from the bottom), and that the list's bottom space still clears the tiles.
Run: python3 tests/test_tablet_room.py
"""
import ast
import os
import re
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


# The facts line holds the state (86px), the time (58px) and the memory (up to ~50px), 8px apart.
check("a running card's facts line is a size container",
      'container-type:inline-size' in rule('.row:not(.compact) .facts'), rule('.row:not(.compact) .facts'))
# Since the wide card (tests/test_wide_card_one_run.py) the memory is off unless the line is wide.
check('the memory figure is hidden on a running card unless its line is wide',
      re.search(r'\.row:not\(\.compact\) \.facts>\.mem,[^{]*\{display:none\}', page) is not None)
m = re.search(r'@container \(min-width:(\d+)px\)\{\n(?:  [^\n]*\n)*?  \.row:not\(\.compact\) \.facts>\.mem\{display:block', page)
check('it shows where the line can hold it', m is not None)
check('the cut-off leaves room for all three (at least 86+58+50+16 px)', m and int(m.group(1)) >= 210,
      m and m.group(1))
check('and where it still does not fit it goes whole',
      'overflow:hidden' in rule('.row:not(.compact) .facts') and 'flex-wrap:wrap' in rule('.row:not(.compact) .facts'))

tiles = rule('#app,#stopall')
b = re.search(r'bottom:calc\((\d+)px \+ env\(safe-area-inset-bottom\)\)', tiles)
check('in a browser tab the tiles stand above the badge chip (25px tall from the edge)',
      b and int(b.group(1)) >= 30, b and b.group(1))
check("on the iPhone's home screen the tiles still sit 14px from the corner",
      'html.ios-home #app,html.ios-home #stopall{bottom:14px}' in page and 'html.ios-app #app,html.ios-app #stopall{bottom:14px}' in page)
pad = re.search(r'max\(calc\((\d+)px \+ 76px \+ 16px \+ env\(safe-area-inset-bottom\)\)', rule('#page'))
check("the list's bottom space clears the raised tiles", pad and b and int(pad.group(1)) >= int(b.group(1)),
      pad and pad.group(1))

print('PASS' if not bad else f'{bad} FAILED')
sys.exit(1 if bad else 0)
