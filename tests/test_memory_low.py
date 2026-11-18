"""While memory is full the page says so before a resume is refused.

The server's memory_low must agree with memory_gate's two limits, /api/sessions must carry
it, and the page must turn it into a pinned card naming the heaviest running session.
Run: python3 tests/test_memory_low.py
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
spec = importlib.util.spec_from_file_location('server', os.path.join(HERE, '..', 'server.py'))
server = importlib.util.module_from_spec(spec)
spec.loader.exec_module(server)
fail = []
low = getattr(server, 'memory_low', None)
if not low:
    print('FAIL: the server has no memory_low, so the page cannot warn before a resume is refused')
    sys.exit(1)
H, A = server.MIN_CONTAINER_HEADROOM_MB, server.MIN_AVAILABLE_MB
for args, want in [((H, A), False), ((H - 1, A), True), ((H, A - 1), True),
                   ((None, None), False), ((None, A - 1), True), ((H - 1, None), True)]:
    if low(*args) != want:
        fail.append(f'memory_low{args} gave {low(*args)}, want {want}')
if "'memory_low': memory_low(" not in src:
    fail.append('/api/sessions does not send memory_low')
page = ast.literal_eval(re.search(r'^PAGE = (r""".*?""")', src, re.S | re.M).group(1))
m = re.search(r'^function memoryAlert\(.*?^}$', page, re.S | re.M)
if not m or 'memoryAlert(j.memory_low' not in page:
    fail.append('the page does not show a memory card from memory_low')
else:
    sessions = [{'title': 'Apps', 'live': True, 'rss_mb': 1234}, {'title': 'Cart', 'live': True, 'rss_mb': 400},
                {'title': 'Old', 'live': False, 'rss_mb': 9000}]
    js = m.group(0) + f'\nconsole.log(JSON.stringify([memoryAlert(false, {json.dumps(sessions)}), memoryAlert(true, {json.dumps(sessions)})]));'
    res = subprocess.run(['node', '-e', js], capture_output=True, text=True)
    if res.returncode:
        fail.append('memoryAlert did not run: ' + res.stderr[:300])
    else:
        off, on = json.loads(res.stdout)
        if off:
            fail.append(f'a card shows while memory is fine: {off}')
        if len(on) != 1 or not on[0].get('fixed') or 'Apps, 1.2 GB' not in on[0]['message']:
            fail.append(f'the card does not name the heaviest running session: {on}')
print('FAIL: ' + '; '.join(fail) if fail else 'PASS')
sys.exit(1 if fail else 0)
