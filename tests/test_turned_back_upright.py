"""Turned back upright, the cards fill the screen's width again.

The bug: on the iPhone's home-screen app the cards were 250pt wide instead of 374 after the phone was
turned sideways and back, with their texts lying over each other. For a moment iOS still reported the
62pt it keeps clear at the sides while sideways, and the cards kept the width they got then. Works out
the column's width from the page's own rules, upright, with those 62pt still reported.
Run: python3 tests/test_turned_back_upright.py
"""
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
src = open(os.path.join(HERE, '..', 'server.py')).read()
page = src[src.index('PAGE = r"""'):]
css = re.sub(r'/\*.*?\*/', '', page[page.index('<style>\n'):], flags=re.S)
css = css[:css.index('</style>')]
SIDEWAYS = '@media (orientation:landscape)'
upright = css[:css.index(SIDEWAYS)]   # the sheet's last part only counts sideways
bad = 0


def check(name, ok, got=''):
    global bad
    bad += not ok
    print(('ok   ' if ok else 'FAIL ') + name + ('' if ok else f': {got!r}'))


def side(cls, which, inset, width=402):
    """The last rule for the column's left or right wins: they are all equally strong."""
    val = None
    for body in re.findall(r'html\.' + cls + r' \.wrap\{([^}]*)\}', upright):
        for v in re.findall(r'(?:^|[;\s])' + which + r':([^;]+)', body):
            val = v
    m = re.search(r'clamp\((\d+)px,([\d.]+)vw,(\d+)px\)', val)
    lo, vw, hi = map(float, m.groups())
    return min(max(lo, vw * width / 100), hi) + (inset if 'safe-area-inset-' + which in val else 0)


for cls in ('ios-home', 'ios-app'):
    for inset, when in ((0, 'settled'), (62, 'just turned back')):
        got = 402 - side(cls, 'left', inset) - side(cls, 'right', inset)
        check(f'{cls}, {when}: the column is 374 wide', round(got) == 374, got)
sideways = css[css.index(SIDEWAYS):]
check('sideways the column still keeps clear of the camera',
      'left:max(14px,env(safe-area-inset-left))' in sideways and 'right:max(14px,env(safe-area-inset-right))' in sideways)
sys.exit(1 if bad else 0)
