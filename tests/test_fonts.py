"""The page's font comes from this server, never from Google, and is kept by the browser for a year.

Both pages (the sessions page and the no-access page) must ask no one else for their font, preload
this server's copy and use font-display: optional, so the first frame is drawn in it and the text is
never redrawn in a second font. The font itself must be served signed out (the no-access page and a
phone adding the app fetch it), as a real woff2, with a one-year cache.
Run: python3 tests/test_fonts.py
"""
import importlib.util
import os
import socket
import sys
import threading

os.environ['LOG_FILE'] = os.devnull
HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location('server', os.path.join(HERE, '..', 'server.py'))
server = importlib.util.module_from_spec(spec)
spec.loader.exec_module(server)
server.log = lambda *_: None

FONT = '/fonts/manrope-v23-latin.woff2'
failures = []


def check(ok, what):
    print(('ok    ' if ok else 'FAIL  ') + what)
    if not ok:
        failures.append(what)


def get(port, path):
    """A signed-out GET through the proxy, as a phone sends it: (status, headers, body)."""
    raw = (f'GET {path} HTTP/1.1\r\nHost: session.example.test\r\nConnection: close\r\n'
           'X-Forwarded-For: 203.0.113.9\r\nX-Forwarded-Proto: https\r\n'
           'X-Forwarded-Host: session.example.test\r\n\r\n').encode()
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
    lines = head.decode('latin-1').split('\r\n')
    headers = {k.lower(): v.strip() for k, _, v in (l.partition(':') for l in lines[1:])}
    return int(lines[0].split()[1]), headers, body


for name in ('PAGE', 'NO_ACCESS_PAGE'):
    page = getattr(server, name)
    check('fonts.googleapis.com' not in page and 'fonts.gstatic.com' not in page,
          f'{name} asks no one else for its font')
    check(f'<link rel="preload" href="{FONT}" as="font" type="font/woff2" crossorigin>' in page,
          f'{name} preloads this server\'s font')
    check(f"url('{FONT}')" in page and 'font-display: optional' in page,
          f'{name} draws Manrope from that file with font-display: optional')

httpd = server.Server(('127.0.0.1', 0), server.Handler)
port = httpd.server_address[1]
threading.Thread(target=httpd.serve_forever, daemon=True).start()
status, headers, body = get(port, FONT)
check(status == 200, f'the font is served signed out (got {status})')
check(headers.get('content-type') == 'font/woff2' and body[:4] == b'wOF2', 'it is a woff2 file')
check(headers.get('cache-control') == 'public, max-age=31536000, immutable', 'it is kept for a year '
      f"(got {headers.get('cache-control')!r})")
status, headers, _ = get(port, '/favicon.svg')
check(headers.get('cache-control') == 'no-store', 'other replies still say no-store')
httpd.shutdown()

print(f'{len(failures)} failed' if failures else 'all passed')
sys.exit(1 if failures else 0)
