"""The list and the plan usage are asked for at the top of the page, once.

Both calls used to start only once the whole page, its stylesheet and its scripts were in, 120-500 ms
after the page arrived, so the opening waited for them on top of that. Now an inline script at the
top of <head> starts both, and the start-up code takes those answers instead of asking again.
Run: python3 tests/test_early_calls.py
"""
import os
import re
import sys

os.environ['LOG_FILE'] = os.devnull
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import server  # noqa: E402

fails = []


def check(name, cond, got=''):
    print(('PASS ' if cond else 'FAIL ') + name + ('' if cond else f'  (got {got!r})'))
    if not cond:
        fails.append(name)


page = server.PAGE
boot = page.find('window.__boot')
check('the page starts its first calls in an inline script', boot > 0, boot)
for what in ('/api/sessions', '/api/limits'):
    at = page.find("fetch('" + what + "'", boot)
    check(what + ' is asked for at the top of the page', boot > 0 and 0 < at < page.find('osmosis-start.js'), at)
check('both go out before the opening script, the stylesheet and the font',
      0 < boot < page.find('osmosis-start.js') < page.find('/brand.css') and boot < page.find('/fonts/'),
      (boot, page.find('osmosis-start.js'), page.find('/brand.css')))
# The page's own polls go through the early answers once, then ask the server again.
script = page[page.rfind('<script>'):]
check('the first list poll takes the early answer', "early('sessions', '/api/sessions')" in script)
check('the first usage read takes the early answer', "early('limits', '/api/limits')" in script)
check('no other call to the list is made while starting',
      len(re.findall(r"fetch\('/api/sessions'", script)) <= 1, re.findall(r"fetch\('/api/sessions'[^)]*\)", script))
check('an early answer is taken once and a failed one falls back to a fresh call',
      re.search(r"function early\(name, url\) \{[^}]*b\[name\] = null[^}]*catch\(\(\) => fetch\(url", script) is not None)
check('the early calls use the same options as the polls (no-store)',
      page[boot:boot + 400].count("{cache: 'no-store'}") == 2, page[boot:boot + 400])
print('FAIL: ' + ', '.join(fails) if fails else 'PASS')
sys.exit(1 if fails else 0)
