"""A stopped session being compacted in the background stays its own stopped row, saying so.

The bug this guards against: the
hourly sweep was compacting Deploy (stopped, over 300k) with a headless `claude --resume <id> -p
/compact`. That process registers under Deploy's own id as an sdk-cli helper, so the page showed
Deploy under Helpers as Busy with a Stop button, and Stop would have aborted the compaction. Now
the row stays in Stopped with a disabled "Compacting..." button, and Resume says why it waits.
Run: python3 tests/test_compacting_row.py
"""
import importlib.util
import os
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


if not hasattr(server, 'compact_run'):
    print('FAIL the server cannot tell a headless compaction from a helper: '
          'a stopped session being compacted shows under Helpers')
    sys.exit(1)

sid = '00000000-0000-4000-8000-000000000001'
check('the sweep\'s command is a compaction',
      server.compact_run(f'claude --resume {sid} -p /compact'))
check('the scale-down command is a compaction',
      server.compact_run(f'/usr/local/bin/claude --resume {sid} -p /compact'))
check('a distiller helper is not', not server.compact_run('claude -p --model haiku summarise'))
check('a resumed session is not', not server.compact_run(f'claude --resume {sid} --name Deploy --remote-control'))

# The list, with the compaction running under Deploy's id and a real helper beside it.
live = {sid: {'pid': 11, 'name': 'Deploy', 'status': 'busy', 'bridged': False, 'bridge_id': '',
              'started': 1, 'rss_mb': 300, 'helper': True, 'compacting': True, 'commands': 0},
        'h' * 8 + '-0000-0000-0000-000000000000':
             {'pid': 12, 'name': '', 'status': 'busy', 'bridged': False, 'bridge_id': '',
              'started': 1, 'rss_mb': 280, 'helper': True, 'compacting': False, 'commands': 0}}
path = f'{server.PROJECT_DIR}/{sid}.jsonl'
server.scan = lambda: ({path: (1000.0, 0)}, live)
server.live_sessions = lambda: live
server._TITLE_CACHE.clear()
server._TITLE_CACHE[path] = (0, [('Deploy', sid)])
try:
    rows = server.list_sessions()
except Exception as e:  # noqa: BLE001
    print('FAIL list_sessions did not run:', repr(e))
    sys.exit(1)
d = next((r for r in rows if r['session_id'] == sid), None)
check('Deploy is listed once', sum(r['session_id'] == sid for r in rows) == 1, rows)
check('Deploy is a stopped row, not a running one', d and not d['live'], d)
check('Deploy is not a helper', d and not d['helper'], d)
check('Deploy says it is compacting', d and d.get('compacting') is True, d)
h = next((r for r in rows if r['session_id'].startswith('hhhh')), None)
check('a real helper stays a live helper', h and h['live'] and h['helper'] and not h.get('compacting'), h)

server.memory_gate = lambda: None
ok, msg = server.resume(sid, 'Deploy')
check('Resume waits and says why', not ok and 'compacted' in msg, msg)

page = server.PAGE
check('the page shows a disabled Compacting button',
      "} else if (s.compacting) {" in page and "btn.textContent = 'Compacting…';" in page)

print('all good' if not bad else f'{bad} failed')
sys.exit(1 if bad else 0)
