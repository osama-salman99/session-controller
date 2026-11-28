"""Every route the server answers is in the README's endpoint table.

The table listed 6 of the routes and had fallen behind stop-all, dismiss, limits, the usage strip and
the two sign-in steps. Icons and fonts are covered by one line each, so only the named
routes are checked.
Run: python3 tests/test_readme_routes.py
"""
import ast
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
src = open(os.path.join(HERE, '..', 'server.py')).read()
readme = open(os.path.join(HERE, '..', 'README.md')).read()
table = re.search(r'## Endpoints\n(.*?)\n## ', readme, re.S).group(1)
routes = re.search(r'^ROUTES = \{(.*?)^\}', src, re.S | re.M).group(1)
named = sorted(set(re.findall(r"\('(?:GET|POST)', '(/[^']*)'\)", routes)))
missing = [p for p in named if p != '/' and p not in table]
print(('FAIL not in the README: ' + ', '.join(missing)) if missing else f'ok   all {len(named)} named routes are in the README')
sys.exit(1 if missing else 0)
