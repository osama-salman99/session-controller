"""A poll redraws only the rows that changed; an unchanged row keeps its element.

Clearing the list and drawing it again on every poll swapped the Resume button under a finger
mid-tap, so the tap did nothing (finger down, poll, finger up = no resume).
This checks the page's render() never empties the list wholesale and keeps rows by their data.
Run: python3 tests/test_rows_kept.py
"""
import ast
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
src = open(os.path.join(HERE, '..', 'server.py')).read()
page = ast.literal_eval(re.search(r'^PAGE = (r""".*?""")', src, re.S | re.M).group(1))
i = page.index('function render(')
body = page[i:page.index('\n}\n', i)]
problems = []
if re.search(r"list\.innerHTML\s*=\s*''", body) or 'list.replaceChildren()' in body:
    problems.append('render() empties the whole list on every poll')
if 'old.dataset.sig !== sig' not in body:
    problems.append('render() does not compare a row with what it drew last time')
if "act('stop', current(s))" not in body or "act('resume', current(s))" not in body:
    problems.append("a kept row's button would act on the session as it was when the row was drawn")
if problems:
    print('FAIL: ' + '; '.join(problems))
    sys.exit(1)
print('PASS')
