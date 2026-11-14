"""Sessions asking you something sort first, idle ones last among the running.

A running session waiting on your answer or permission goes nowhere until you
reply, so it comes first; then the busy ones; then the ones only waiting for
your next message; then everything that is not running. A session waiting out
the usage limit reports idle but is not, so it stays with the busy ones.
Run: python3 tests/test_idle_order.py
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
    # Newest-started first among equals, so the idle one being newest would put
    # it on top if being idle did not count.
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
    want = ['waiting', 'asks', 'busy', 'limit', 'idle-new', 'idle-old']
    if got != want:
        print('FAIL: running sessions are not ordered asking, busy, idle')
        print('  got ', got)
        print('  want', want)
        sys.exit(1)
    print('PASS')


main()
