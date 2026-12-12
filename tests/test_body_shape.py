"""A request body that is valid JSON but not the expected shape gets a normal answer.

Before the fix a list, a number or a non-text value made the handler fail half-way, so the
connection was dropped with no reply at all. Run: python3 tests/test_body_shape.py
"""
import importlib.util
import os
import sys
import threading
import time

os.environ.setdefault('LOG_FILE', os.devnull)   # never the live service's log
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from test_request_body import exchange, server  # noqa: E402  (same loaded server module)
import fake_auth  # noqa: E402


def main():
    httpd = server.Server(('127.0.0.1', 0), server.Handler)
    port = httpd.server_address[1]
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    server.Server.handle_error = lambda *a: None   # a failing handler stays quiet in the output
    fake_auth.start(server)
    seen = []
    server.dismiss = lambda key: (seen.append(key), (False, 'test'))[1]
    login = fake_auth.cookie('owner', int(time.time()) + 3600).encode()
    nxt = b'GET /no-such-page HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n'
    bad = 0
    for body, want_key in [(b'[]', ''), (b'5', ''), (b'"x"', ''), (b'{"key": 5}', ''),
                           (b'{"key": "abc"}', 'abc')]:
        seen.clear()
        first = (b'POST /api/dismiss HTTP/1.1\r\nHost: x\r\nCookie: %s=%s\r\n'
                 b'Content-Length: %d\r\n\r\n' % (server.COOKIE_NAME.encode(), login, len(body))) + body
        statuses = exchange(port, first + nxt)
        ok = statuses == ['HTTP/1.1 409', 'HTTP/1.1 404'] and seen == [want_key]
        bad += not ok
        print('PASS' if ok else 'FAIL', body.decode(), '' if ok else f'-> {statuses} {seen}')
    httpd.shutdown()
    sys.exit(1 if bad else 0)


main()
