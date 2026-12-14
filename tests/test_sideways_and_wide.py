"""The page fits a phone held sideways and leaves a tablet's cards uncovered.

Sideways the name, the rings and the search filled a phone's screen and one card showed; on a tablet
the Claude app and Stop all lay over the cards' Resume buttons. Checks that each has its own block in
the stylesheet, that the sideways one comes last of the two, and that neither can match an upright phone.
Run: python3 tests/test_sideways_and_wide.py
"""
import ast
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
src = open(os.path.join(HERE, '..', 'server.py')).read()
page = ast.literal_eval(re.search(r'^PAGE = (r""".*?""")', src, re.S | re.M).group(1))
bad = 0


def check(name, ok):
    global bad
    bad += not ok
    print(('ok   ' if ok else 'FAIL ') + name)


def block(query):
    at = page.find(query + '{')
    return (at, page[at:page.find('\n}\n', at)]) if at >= 0 else (-1, '')


side_at, side = block('@media (orientation:landscape) and (min-width:560px) and (max-width:1000px) and (max-height:480px)')
wide_at, wide = block('@media (min-width:1001px),(min-width:700px) and (min-height:481px)')
check('a phone held sideways has its own layout', side_at > 0)
check('its name, search and rings stand beside the cards', 'display:grid' in side and '#page{grid-area:1/2/-1/3' in side)
check('its buttons stand at the right edge', 'html:root #app,html:root #stopall{width:60px;height:60px;left:auto;right:' in side)
check('Stop all is at the top, away from the thumb', 'html:root #stopall{top:12px;bottom:auto' in side)
check('the dialog with a field opens at the top, over the keyboard', '#newdlg{margin-top:10px;margin-bottom:auto}' in side)
check('a wide screen has its own block', wide_at > 0)
check('there the Claude app and Stop all stand in the header, not over the cards',
      'html:root #app,html:root #stopall{bottom:auto' in wide)
check('the sideways layout comes after it', side_at > wide_at)
check('both come after every other width rule', page.rfind('@media (max-width:940px)') < wide_at
      and page.rfind('@media (min-width:1120px)') < wide_at)

print('PASS' if not bad else f'{bad} FAILED')
sys.exit(1 if bad else 0)
