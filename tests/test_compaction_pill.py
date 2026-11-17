"""A running session's card shows how many times it compacted by itself in the last hour.

Three in an hour scale its window up, so the pill shows a session
getting close. Covers the count (only the last hour, only what the scaling scan read, only running
sessions the user talks to) and the page's own pill code, run in node.
Run: python3 tests/test_compaction_pill.py
"""
import ast
import importlib.util
import json
import os
import re
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location('server', os.path.join(HERE, '..', 'server.py'))
server = importlib.util.module_from_spec(spec)
spec.loader.exec_module(server)

bad = 0


def check(name, ok, got=''):
    global bad
    bad += not ok
    print(('ok   ' if ok else 'FAIL ') + name + ('' if ok else f': {got!r}'))


if not hasattr(server, 'recent_compactions'):
    print('FAIL the server has no recent_compactions: running cards cannot show compactions')
    sys.exit(1)

now = 10_000_000.0
server._COMPACT_SEEN.clear()
server._COMPACT_SEEN['/p/a.jsonl'] = (100, {'t1': now - 4000, 't2': now - 3700, 't3': now - 60})
server._COMPACT_SEEN['/p/b.jsonl'] = (100, {})
check('counts only the last hour', server.recent_compactions('/p/a.jsonl', now) == 1,
      server.recent_compactions('/p/a.jsonl', now))
check('a read transcript with none is 0', server.recent_compactions('/p/b.jsonl', now) == 0)
check('an unread transcript is unknown', server.recent_compactions('/p/c.jsonl', now) is None)

src = open(os.path.join(HERE, '..', 'server.py')).read()
page = ast.literal_eval(re.search(r'^PAGE = (r""".*?""")', src, re.S | re.M).group(1))


def take(start):
    i = page.index(start)
    j = page.index('{', i)
    depth = 0
    for k in range(j, len(page)):
        depth += {'{': 1, '}': -1}.get(page[k], 0)
        if depth == 0:
            return page[i:k + 1]


squeeze = 'const SQUEEZE = ' + page.split('const SQUEEZE = ', 1)[1].split(';', 1)[0] + ';'
cases = {'two': {'live': True, 'compacts_hour': 2}, 'one': {'live': True, 'compacts_hour': 1},
         'none': {'live': True, 'compacts_hour': 0}, 'unknown': {'live': True},
         'stopped': {'live': False, 'compacts_hour': 2},
         'helper': {'live': True, 'helper': True, 'compacts_hour': 2}}
js = squeeze + take('function compactChip(') + \
     f'const c = {json.dumps(cases)}; const o = {{}}; for (const k in c) o[k] = compactChip(c[k]);' \
     'console.log(JSON.stringify(o));'
out = json.loads(subprocess.run(['node', '-e', js], capture_output=True, text=True, check=True).stdout)
check('2 in the last hour show "2×", and the word where there is room',
      '>2×<span class="word"> compacted</span>' in out['two'], out['two'])
check('its hint says when it scales up', '3 in an hour' in out['two'] and '2 times' in out['two'], out['two'])
check('1 reads "1 time"', '1 time ' in out['one'], out['one'])
check('no pill with none, unknown, stopped or a helper',
      not any(out[k] for k in ('none', 'unknown', 'stopped', 'helper')), out)

sys.exit(1 if bad else 0)
