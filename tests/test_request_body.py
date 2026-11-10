"""A reply sent without reading the request body must not leave that body on the connection.

Caddy keeps one connection to this server open and reuses it for the next visitor's request.
Bytes left unread are parsed as the start of that next request, so an anonymous caller could plant
a request that runs with the next visitor's login cookie. Run: python3 tests/test_request_body.py
"""
import base64
import hashlib
import hmac
import importlib.util
import os
import re
import socket
import sys
import threading
import time

os.environ.setdefault('LOG_FILE', os.devnull)   # never the live service's log
HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location('server', os.path.join(HERE, '..', 'server.py'))
server = importlib.util.module_from_spec(spec)
spec.loader.exec_module(server)


def exchange(port, raw):
    """Send raw bytes on one connection and return every status line received."""
    s = socket.create_connection(('127.0.0.1', port), 5)
    s.sendall(raw)
    s.settimeout(1.5)
    got = b''
    try:
        while True:
            chunk = s.recv(65536)
            if not chunk:
                break
            got += chunk
    except socket.timeout:
        pass
    s.close()
    # A reply's status line follows the previous body directly, with no line break in between.
    return re.findall(r'HTTP/1\.[01] \d{3}', got.decode('latin-1'))


def main():
    httpd = server.Server(('127.0.0.1', 0), server.Handler)
    port = httpd.server_address[1]
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    failures = []

    # A refused request (no login, through the proxy) whose body is a second request, followed by
    # the next visitor's own request on the same connection.
    planted = b'POST /api/stop-all HTTP/1.1\r\nHost: x\r\nContent-Length: 0\r\n\r\n'
    first = (b'POST /api/stop HTTP/1.1\r\nHost: x\r\nX-Forwarded-Proto: https\r\n'
             b'Content-Length: %d\r\n\r\n' % len(planted)) + planted
    nxt = b'GET /no-such-page HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n'
    statuses = exchange(port, first + nxt)
    # Expected: 401 for the refused POST, then 404 for the visitor's GET. A third reply means the
    # planted body ran as a request of its own.
    if len(statuses) != 2:
        failures.append(f'refused POST: body ran as a request of its own: {statuses}')

    # A GET carrying a body on a public route must not leak it either.
    planted = b'GET /api/sessions HTTP/1.1\r\nHost: x\r\nX-Ignore: '
    first = (b'GET /no-such-page HTTP/1.1\r\nHost: x\r\nContent-Length: %d\r\n\r\n' % len(planted)) + planted
    statuses = exchange(port, first + nxt)
    if len(statuses) != 2 or not statuses[1].startswith('HTTP/1.1 404'):
        failures.append(f'GET with a body: the next request was swallowed: {statuses}')

    # The route table's refusals read the body too: a signed-in guest without access (403, the
    # lookup unreachable so the answer is no), a login redirect (302), and a route nobody listed.
    server.SSO_SIGNING_KEY = 'test-signing-key'
    server.OWNER_USERNAME = 'owner'
    with socket.socket() as closed:
        closed.bind(('127.0.0.1', 0))
        server.AUTH_ME_URL = 'http://127.0.0.1:%d/api/me' % closed.getsockname()[1]
    payload = f'guest:{int(time.time()) + 3600}'
    k2 = hmac.new(b'test-signing-key', b'osmosis-sso-users-v2', hashlib.sha256).digest()
    guest = base64.urlsafe_b64encode(
        f'{payload}:{hmac.new(k2, payload.encode(), hashlib.sha256).hexdigest()}'.encode())
    planted = b'POST /api/stop-all HTTP/1.1\r\nHost: x\r\nContent-Length: 0\r\n\r\n'
    for label, head, want in [
            ('no-access 403', b'POST /api/stop HTTP/1.1\r\nHost: x\r\nX-Forwarded-Proto: https\r\n'
                              b'Cookie: ' + server.COOKIE_NAME.encode() + b'=' + guest + b'\r\n', '403'),
            ('login redirect', b'GET / HTTP/1.1\r\nHost: x\r\nX-Forwarded-Proto: https\r\n', '302'),
            ('unlisted route', b'PUT /api/stop HTTP/1.1\r\nHost: x\r\n', '404')]:
        first = head + b'Content-Length: %d\r\n\r\n' % len(planted) + planted
        statuses = exchange(port, first + nxt)
        if len(statuses) != 2 or not statuses[0].endswith(want):
            failures.append(f'{label}: wanted {want} and one more reply, got {statuses}')

    # A body too large to read must end the connection instead of being left behind.
    first = b'GET /no-such-page HTTP/1.1\r\nHost: x\r\nContent-Length: 70000\r\n\r\n' + b'G' * 70000
    statuses = exchange(port, first + nxt)
    if len(statuses) != 1:
        failures.append(f'oversized body: connection was reused: {statuses}')

    # A normal request's body still reaches its route, and the connection keeps working after it.
    seen = []
    server.dismiss = lambda key: (seen.append(key), (False, 'test'))[1]
    payload = f'owner:{int(time.time()) + 3600}'
    login = base64.urlsafe_b64encode(f'{payload}:{server._sign(payload)}'.encode())
    body = b'{"key": "abc"}'
    first = (b'POST /api/dismiss HTTP/1.1\r\nHost: x\r\nCookie: %s=%s\r\n'
             b'Content-Length: %d\r\n\r\n' % (server.COOKIE_NAME.encode(), login, len(body))) + body
    statuses = exchange(port, first + nxt)
    if seen != ['abc'] or statuses != ['HTTP/1.1 409', 'HTTP/1.1 404']:
        failures.append(f'normal POST: body not delivered: {seen} {statuses}')

    httpd.shutdown()
    for f in failures:
        print('FAIL', f)
    print('PASS' if not failures else f'{len(failures)} failure(s)')
    sys.exit(1 if failures else 0)


if __name__ == '__main__':
    main()
