"""Every named session is listed, not only the newest 30.

With history kept a year there were 40 named sessions and the list stopped at 30, so 10 could
not be resumed from the phone, not even by search.
Run: python3 tests/test_all_sessions_listed.py
"""
import importlib.util
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location('server', os.path.join(HERE, '..', 'server.py'))
server = importlib.util.module_from_spec(spec)
spec.loader.exec_module(server)

now = time.time()
server._TITLE_CACHE.clear()
stats = {}
for i in range(40):
    sid = f'{i:08x}-1111-2222-3333-444444444444'
    path = f'{server.PROJECT_DIR}/{sid}.jsonl'
    server._TITLE_CACHE[path] = (0, [(f'Session {i}', sid)])
    stats[path] = (now - i * 86400, 0)
server.scan = lambda: (stats, {})
server.live_sessions = lambda: {}
server.context_tokens = lambda rows: None      # no transcripts to read here
rows = server.list_sessions()
titles = {r['title'] for r in rows}
missing = [f'Session {i}' for i in range(40) if f'Session {i}' not in titles]
if missing:
    print(f'FAIL {len(rows)} of 40 named sessions listed; missing the oldest, e.g. {missing[:3]}')
    sys.exit(1)
print('PASS all 40 named sessions listed')
