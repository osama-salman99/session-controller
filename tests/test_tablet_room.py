"""On a tablet nothing on the page runs into anything else.

A tablet screenshot (two columns of cards, in a browser tab) showed the memory figure on an idle
card's facts line touching its Stop button, and the version badge in the corner partly under the
Stop all tile; another showed the Claude tile over the last card's Resume with the list at rest.
Checks that the memory figure hides when the facts line is too narrow to hold it beside the state
and the time, that in a browser tab the floating tiles stand clear of the badge's chip (it reaches
25px up from the bottom), and that the list ends above a band the tiles stand in, wherever the
column of cards reaches the corners, so no tile sits on a card's buttons.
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
m = re.search(r'@container \(max-width:(\d+)px\)\{\.row:not\(\.compact\) \.facts>\.mem\{display:none\}\}', page)
check('the memory figure hides where the line cannot hold all three', m is not None)
check('the cut-off leaves room for all three (at least 86+58+50+16 px)', m and int(m.group(1)) >= 210,
      m and m.group(1))

tiles = rule('#app,#stopall')
b = re.search(r'bottom:calc\((\d+)px \+ env\(safe-area-inset-bottom\)\)', tiles)
check('in a browser tab the tiles stand above the badge chip (25px tall from the edge)',
      b and int(b.group(1)) >= 30, b and b.group(1))
check("on the iPhone's home screen the tiles still sit 14px from the corner",
      'html.ios-home #app,html.ios-home #stopall{bottom:14px}' in page and 'html.ios-app #app,html.ios-app #stopall{bottom:14px}' in page)

# The band: the list's box ends above the tiles, so nothing scrolls under them.
dock = re.search(r'\nhtml\{--dock:calc\((\d+)px \+ 76px \+ (\d+)px \+ env\(safe-area-inset-bottom\)\)\}', page)
check('in a browser tab the band holds the raised tiles and a gap above them',
      dock and b and int(dock.group(1)) >= int(b.group(1)) and int(dock.group(2)) >= 8, dock and dock.groups())
home = re.search(r'\nhtml\.ios-home\{--dock:calc\((\d+)px \+ 76px \+ (\d+)px\)\}', page)
check("on the iPhone's home screen the band holds the tiles 14px up", home and int(home.group(1)) >= 14
      and int(home.group(2)) >= 8, home and home.groups())
check('the list ends at the top of the band', re.search(r'margin:0 calc\(50% - 50vw / var\(--z, 1\)\) var\(--dock\)', rule('#page'))
      is not None, rule('#page')[:160])
# From 1120px the cards fill the whole width (.wrap max-width:none), so they
# reach the corners at every width: the band may never be switched off.
check('the cards fill the width on wide screens', re.search(r'@media \(min-width:\d+px\)\{\s*\.wrap\{max-width:none\}', page)
      is not None)
check('the band stays at every width, so no tile covers a card on a computer',
      re.search(r'--dock:0', page) is None, re.findall(r'[^\n]*--dock:0[^\n]*', page))
check('no tile steps aside any more: nothing is under them', 'function tileAside(' not in page and '#app.away' not in page)
fl = re.search(r'@media \(max-width:940px\)\{\n#floats\{bottom:calc\((\d+)px', page)
check('an alert beside the Claude tile stands level with it in a browser tab', fl and b and fl.group(1) == b.group(1),
      fl and fl.group(1))

print('PASS' if not bad else f'{bad} FAILED')
sys.exit(1 if bad else 0)
