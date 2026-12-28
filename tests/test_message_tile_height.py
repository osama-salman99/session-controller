"""The passing message between the corner tiles is as tall as they are.

"Starting “Name”… it will appear in the Claude app shortly." took three lines and stood taller than
Stop all and the Claude button on either side of it.
Run: python3 tests/test_message_tile_height.py
"""
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = open(os.path.join(HERE, '..', 'server.py'), encoding='utf-8').read()
fails = []

ALONE = '#msg:has(+ #pushask:empty + #signin:empty + #alerts:empty)'
rules = re.findall(r'(?m)^\s*' + re.escape(ALONE) + r'\{([^}]*)\}', SRC)
tile = re.search(r'(?m)^#app,#stopall\{[^}]*?height:(\d+)px', SRC).group(1)
first = rules[0] if rules else ''
low = re.search(r'min-height:(\d+)px', first)
if not low or low.group(1) != tile:
    fails.append(f'the message alone beside the tiles is not held to their {tile}px')
pad = re.search(r'padding:(\d+)px', first)
# Three lines of the 13px text at 1.45 must fit in the tile's height.
if not pad or 3 * 13 * 1.45 + 2 * int(pad.group(1)) > int(tile):
    fails.append('three lines of text do not fit in the tile height')
if sum('min-height:0' in r for r in rules) != 2:
    fails.append('a wide screen and a phone held sideways do not both put the small message back')
if 'it will appear in the Claude app' in SRC:
    fails.append('the starting message is long again')

print('\n'.join('FAIL ' + f for f in fails) or 'ok')
sys.exit(1 if fails else 0)
