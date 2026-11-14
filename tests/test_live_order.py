"""Running sessions are ordered by when they were last started or resumed, newest first.

Being busy, idle, or asking for an answer does not move a card.
Run: python3 tests/test_live_order.py
"""
import importlib.util
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location('server', os.path.join(HERE, '..', 'server.py'))
server = importlib.util.module_from_spec(spec)
spec.loader.exec_module(server)


def live(name, status, started):
    return {'name': name, 'status': status, 'started': started, 'bridged': True,
            'bridge_id': '', 'rss_mb': 300, 'helper': False, 'commands': 0}


def main():
    running = {
        'idle-new': live('Idle, newest', 'idle', 400),
        'busy': live('Busy', 'busy', 300),
        'limit': live('Waiting out the limit', 'idle', 250),
        'waiting': live('Waiting', 'waiting', 200),
        'asks': live('Needs permission', 'requires_action', 150),
        'idle-old': live('Idle, oldest', 'idle', 100),
    }
    server.scan = lambda: ({}, running)
    server._TITLE_CACHE.clear()
    server._LIMIT_WAITS['limit'] = 9999999999
    got = [s['session_id'] for s in server.list_sessions()]
    want = ['idle-new', 'busy', 'limit', 'waiting', 'asks', 'idle-old']
    if got != want:
        print('FAIL: running sessions are not ordered newest-started first')
        print('  got ', got)
        print('  want', want)
        sys.exit(1)
    print('PASS')


main()
