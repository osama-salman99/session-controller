"""Only the Sessions page itself may start or stop sessions, also from a browser that sends no
Sec-Fetch-Site: then a foreign Origin is refused. Tools that send neither header still pass.
Run: python3 tests/test_cross_site.py
"""
import base64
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
server.SSO_SIGNING_KEY = 'test-signing-key'
server.OWNER_USERNAME = 'owner'
payload = f'owner:{int(time.time()) + 3600}'
COOKIE = base64.urlsafe_b64encode(f'{payload}:{server._sign(payload)}'.encode()).decode()


def post(port, headers):
    """POST to a route whose action is stubbed out; 409 means the request got past every check."""
    extra = ''.join(f'{k}: {v}\r\n' for k, v in headers.items())
    raw = (f'POST /api/dismiss HTTP/1.1\r\nHost: session.example.test\r\n'
           f'Cookie: {server.COOKIE_NAME}={COOKIE}\r\n{extra}'
           f'Content-Length: 2\r\nConnection: close\r\n\r\n{{}}').encode()
    s = socket.create_connection(('127.0.0.1', port), 5)
    s.sendall(raw)
    got = b''
    while True:
        chunk = s.recv(65536)
        if not chunk:
            break
        got += chunk
    s.close()
    return int(re.match(rb'HTTP/1\.[01] (\d{3})', got).group(1))


def main():
    httpd = server.Server(('127.0.0.1', 0), server.Handler)
    port = httpd.server_address[1]
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    server.dismiss = lambda key: (False, 'test')
    cases = [
        ({'Sec-Fetch-Site': 'cross-site'}, 403),
        ({'Sec-Fetch-Site': 'same-site'}, 403),
        ({'Origin': 'https://evil.example'}, 403),
        ({'Origin': 'null'}, 403),
        ({'Origin': 'https://session.example.test.evil.example'}, 403),
        ({'Origin': 'https://cart.example.test'}, 403),
        ({'Sec-Fetch-Site': 'same-origin', 'Origin': 'https://session.example.test'}, 409),
        ({'Origin': 'https://session.example.test'}, 409),
        ({}, 409),
    ]
    failures = [f'{h}: got {got}, wanted {want}' for h, want in cases
                if (got := post(port, h)) != want]
    httpd.shutdown()
    for f in failures:
        print('FAIL', f)
    print('PASS' if not failures else f'{len(failures)} failed')
    sys.exit(1 if failures else 0)


if __name__ == '__main__':
    main()
