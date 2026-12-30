"""Nothing on the page blinks as it moves.

For as long as a transform, a fade or a filter runs, the browser lifts the part out of the page onto a drawing of its
own, with whatever lies over it on another, and puts it all back at the end. On a tablet each new drawing is missing for
a frame or more: cards blinked whenever the limits card was opened. So a part either keeps a drawing of its own for good
(will-change), or moves by a number registered at the top of the styles, which only paints.
Run: python3 tests/test_nothing_flashes.py
"""
import importlib.util
import os
import re
import sys

os.environ['LOG_FILE'] = os.devnull
HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location('server', os.path.join(HERE, '..', 'server.py'))
server = importlib.util.module_from_spec(spec)
spec.loader.exec_module(server)

# What floats over the page: each keeps a drawing of its own from the moment it is there.
OWN = ['#app', '#stopall', '#signin', '#pushask', 'dialog']
# The dialog's rise is its own drawing's; the others never end, and stand in a box that clips them or only fade.
KEYFRAMES = {'dlg-in', 'dlg-out', 'dlg-fade', 'dlg-fade-out', 'drift', 'pulse', 'ghost'}
LIFTED = r'(?<![-\w])(all|transform|opacity|filter|scale|translate|rotate)(?![-\w])'
NUMBERS = ['--dip', '--show', '--turn', '--slide-x', '--slide-y', '--lit']
failures = []


def check(ok, what):
    print(('ok    ' if ok else 'FAIL  ') + what)
    if not ok:
        failures.append(what)


def styles(page):
    return re.sub(r'/\*.*?\*/', '', '\n'.join(re.findall(r'<style>(.*?)</style>', page, re.S)), flags=re.S)


for name, page in (('the page', server.PAGE), ('the no-access page', server.NO_ACCESS_PAGE)):
    css = styles(page)
    wrong = []
    for sel, body in re.findall(r'([^{};]+)\{([^{}]*)\}', css):
        move = re.search(r'(?:^|[\s;])transition\s*:([^;}]*)', body)
        if move and re.search(LIFTED, move.group(1)):
            wrong += [one.strip() for one in re.split(r',\s*(?![^(]*\))', sel) if not any(o in one for o in OWN)]
    check(not wrong, f'{name}: only what has its own drawing moves by transform or opacity {wrong[:6] or ""}')
    wrong = [n for n, body in re.findall(r'@keyframes\s+([-\w]+)\s*\{((?:[^{}]*\{[^{}]*\})*)', css)
             if n not in KEYFRAMES and re.search(r'[\s{;](transform|opacity|filter|scale|translate|rotate)\s*:', body)]
    check(not wrong, f'{name}: an animation moves by a number {wrong or ""}')
    used = [n for n in NUMBERS if re.search(r'transition[^;}]*' + n + r'\s', css)]
    for n in used:
        check(bool(re.search(r"@property " + n + r"\{syntax:'<\w+>';inherits:(true|false);initial-value:[^}]+\}", css)),
              f'{name}: {n} is registered, else it would jump')

css = styles(server.PAGE)
kept = re.search(r'([^{}]*)\{will-change:transform,opacity\}', css)
for o in OWN:
    check(bool(kept) and o in kept.group(1).split('{')[-1].strip().split(','), f'{o} keeps its own drawing')
moves = re.findall(r'\.animate\(\s*(?:[\w()]+\s*\?\s*)?\[\{[^}]*\b(transform|opacity|scale|translate)\b', server.PAGE)
check(not moves, f'no script moves a card by transform or opacity: paintMove does {moves or ""}')

if failures:
    sys.exit(f'{len(failures)} failed')
print('all passed')
