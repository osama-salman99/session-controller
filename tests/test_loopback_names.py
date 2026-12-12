"""Straight at the loopback port, only vps-health's name lookup gets in without a login, and only names and ids.

Other servers on the VPS fetch addresses an outsider can pick (a picture link in a mail, a shop link). Such a
fetch reaches the loopback port with no forwarded headers, so that alone must not open the session list, the
page or the plan usage. vps-health's lookup also sends its own X-Session-Names header, which a fetch of a
link cannot add. Run: python3 tests/test_loopback_names.py
"""
import importlib.util
import json
import os
import socket
import sys
import threading

os.environ['LOG_FILE'] = os.devnull
os.environ['ADMIN_USERNAME'] = 'owner'
os.environ['BASE_DOMAIN'] = 'example.test'
HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location('server', os.path.join(HERE, '..', 'server.py'))
server = importlib.util.module_from_spec(spec)
spec.loader.exec_module(server)

server.SSO_SIGNING_KEY = 'test-signing-key-0123456789'
server.OWNER_USERNAME = 'owner'
server.log = lambda *_: None
server.list_sessions_cached = lambda: [{
    'title': 'Health', 'session_id': 'sid-1', 'bridge_id': 'bridge-1', 'status': 'busy', 'live': True,
    'rss_mb': 400, 'model': 'claude-opus-5-5', 'ctx': 12345, 'waiting': 'a question'}]
server.available_mem_mb = lambda: 1000
server.container_headroom_mb = lambda droppable=False: 1000
server.alerts = lambda: [{'title': 'an alert'}]
server.signin_status = lambda fresh=False: {'state': 'ok'}
server.retention_text = lambda: 'kept 30 days'
server.plan_limits = lambda cookie: {'five_hour': 10}


def request(port, path, headers=None, method='GET'):
    h = {'Host': '127.0.0.1', 'Connection': 'close', 'Content-Length': '0'}
    h.update(headers or {})
    raw = f'{method} {path} HTTP/1.1\r\n'.encode() + ''.join(f'{k}: {v}\r\n' for k, v in h.items()).encode() + b'\r\n'
    s = socket.create_connection(('127.0.0.1', port), 5)
    s.sendall(raw)
    got = b''
    while True:
        chunk = s.recv(65536)
        if not chunk:
            break
        got += chunk
    s.close()
    head, _, body = got.partition(b'\r\n\r\n')
    return int(head.split()[1]), body


def main():
    fails = []

    def check(name, cond, got=''):
        print(('PASS ' if cond else 'FAIL ') + name + ('' if cond else f'  (got {got!r})'))
        if not cond:
            fails.append(name)

    httpd = server.Server(('127.0.0.1', 0), server.Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    port = httpd.server_address[1]
    try:
        for path in ['/api/sessions', '/', '/api/limits', '/usage.js']:
            s, b = request(port, path)
            check(f'a plain loopback read of {path} needs the login', s == 401, (s, b[:60]))
        s, b = request(port, '/', {'X-Session-Names': '1'})
        check('the header opens nothing but the session names', s == 401, (s, b[:60]))
        s, b = request(port, '/api/sessions', {'X-Session-Names': '1', 'X-Forwarded-For': '203.0.113.9',
                                               'X-Forwarded-Proto': 'https'})
        check('the header means nothing through the proxy', s == 401, (s, b[:60]))
        s, b = request(port, '/api/sessions', {'X-Session-Names': '1'})
        data = json.loads(b or b'{}') if s == 200 else {}
        check('vps-health\'s lookup gets the names', s == 200 and data.get('sessions') == [
            {'title': 'Health', 'session_id': 'sid-1', 'bridge_id': 'bridge-1'}], (s, b[:200]))
        check('and nothing else from the list', set(data) == {'ok', 'sessions'}, sorted(data))
        s, b = request(port, '/healthz')
        check('the health check stays public', s == 200, s)
    finally:
        httpd.shutdown()
    print('ALL PASS' if not fails else f'{len(fails)} FAILED')
    sys.exit(1 if fails else 0)


if __name__ == '__main__':
    main()
