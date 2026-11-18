"""A search that names no session offers to start one under that name.

The page's name rule must agree with the server's TITLE_RE, or the offer would appear for a
name the server refuses (or hide for one it takes). Run: python3 tests/test_search_start.py
"""
import ast
import importlib.util
import json
import os
import re
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
src = open(os.path.join(HERE, '..', 'server.py')).read()
page = ast.literal_eval(re.search(r'^PAGE = (r""".*?""")', src, re.S | re.M).group(1))
m = re.search(r'^const TITLE_OK = (.*);$', page, re.M)
if not m or 'const offer = ' not in page:
    print('FAIL: the page has no offer to start a session from the search')
    sys.exit(1)
spec = importlib.util.spec_from_file_location('server', os.path.join(HERE, '..', 'server.py'))
server = importlib.util.module_from_spec(spec)
spec.loader.exec_module(server)
names = ['Cart fixes', 'Home Control old', 'C++ notes', 'a/b test', 'Q&A (draft)', 'x-y_z.1', 'Résumé',
         'Ünïcode 2', '', ' ', 'bad<name>', 'semi;colon', 'quote"d', 'x' * 60, 'x' * 61, 'emoji 🙂']
js = f'const re = {m.group(1)}; console.log(JSON.stringify({json.dumps(names)}.map(n => re.test(n))));'
res = subprocess.run(['node', '-e', js], capture_output=True, text=True)
if res.returncode:
    print('FAIL page rule did not run: ' + res.stderr[:300])
    sys.exit(1)
page_ok = json.loads(res.stdout)
bad = [f'{n!r}: page {p}, server {bool(server.TITLE_RE.match(n))}'
       for n, p in zip(names, page_ok) if p != bool(server.TITLE_RE.match(n))]
print('FAIL: ' + '; '.join(bad) if bad else 'PASS')
sys.exit(1 if bad else 0)
