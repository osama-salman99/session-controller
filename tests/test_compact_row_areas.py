"""Every part of a short row (a helper or a stopped session) has a place in its grid.

The bug: a helper row's model chip sat on a line of
its own under the Stop button. The chip's grid area ("model") exists in a running card's grid but
not in a short row's, and an area the grid does not have makes a new row and column for it. This
checks each grid area the card's parts use: it must be in the short row's grid, or the short row
must hide that part or give it an area it has.
Run: python3 tests/test_compact_row_areas.py
"""
import importlib.util
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location('server', os.path.join(HERE, '..', 'server.py'))
server = importlib.util.module_from_spec(spec)
spec.loader.exec_module(server)
css = re.sub(r'/\*.*?\*/', '', server.PAGE, flags=re.S)

m = re.search(r'\.row\.compact\{[^}]*grid-template-areas:([^;]*);', css)
if not m:
    print('FAIL no grid for the short row found')
    sys.exit(1)
areas = set(re.findall(r'[a-z]+', m.group(1)))
print('short row areas:', ' '.join(sorted(areas)))

bad = 0
# Parts placed by class, e.g. .badges{grid-area:model}; the short row's own rules are
# what may override them.
for cls, area in re.findall(r'(?:^|[}\s])\.([a-z][\w-]*)\{[^}]*?grid-area:([a-z]+)', css):
    if area in areas or cls == 'row':
        continue
    rules = re.findall(r'\.row\.compact[ >]+\.' + re.escape(cls) + r'\{([^}]*)\}', css)
    hidden = any('display:none' in r for r in rules)
    moved = any(a in areas for r in rules for a in re.findall(r'grid-area:([a-z]+)', r))
    ok = hidden or moved
    bad += not ok
    print(('ok   ' if ok else 'FAIL ') + f'.{cls} (area "{area}") has a place in a short row'
          + ('' if ok else ': it would fall onto a line of its own'))

print('all good' if not bad else f'{bad} failed')
sys.exit(1 if bad else 0)
