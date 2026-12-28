"""The page runs only its own scripts: each one written in it is named in its Content-Security-Policy.

A script whose fingerprint is missing would simply not run (a dead page), and one that is let in by a wider
rule would let text that got into the page run, on the page that can start sessions on the server.
Run: python3 tests/test_page_policy.py
"""
import base64
import hashlib
import os
import re
import sys
import threading

os.environ['LOG_FILE'] = os.devnull
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import test_authz as t   # its raw-socket client; importing it runs nothing
import fake_auth
server = t.server
server.log = lambda *_: None
httpd = server.Server(('127.0.0.1', 0), server.Handler)
port = httpd.server_address[1]
threading.Thread(target=httpd.serve_forever, daemon=True).start()
fake_auth.start(server)
fails = []


def check(name, cond, got=''):
    print(('PASS ' if cond else 'FAIL ') + name + ('' if cond else f'  (got {got!r})'))
    if not cond:
        fails.append(name)


def look(what, status, cookie):
    st, h, body = t.request(port, 'GET', '/', cookie=cookie, html=True)
    page = body.decode()
    csp = h.get('content-security-policy') or ''
    check(f'{what}: sent', st == status, st)
    script = (re.search(r'script-src ([^;]*)', csp) or [0, ''])[1]
    check(f'{what}: says which scripts may run', bool(script), csp)
    check(f'{what}: nothing written into the page later may run', "'unsafe-" not in script and '*' not in script, script)
    root = f'https://{server.BASE_DOMAIN}'
    check(f'{what}: may send its opening time to one of the site\'s apps', f"; connect-src 'self' {root} https://*.{server.BASE_DOMAIN};" in csp, csp)
    # The parser ends a script at the first </script>, wherever it stands; so does this.
    tags = re.findall(r'<script\b([^>]*)>(.*?)</script>', page, re.S)
    inline = [s for attrs, s in tags if not attrs.strip()]
    check(f'{what}: has scripts of its own', len(inline) >= 3, len(inline))
    for s in inline:
        want = "'sha256-" + base64.b64encode(hashlib.sha256(s.encode()).digest()).decode() + "'"
        check(f'{what}: "{s.strip()[:40]}..." may run', want in script)
    for attrs, _ in tags:
        if attrs.strip():
            check(f'{what}: {attrs.strip()[:40]} is a file of this host', bool(re.search(r'src="/[^/]', attrs)), attrs)
    handlers = re.findall(r'<[a-zA-Z][^<>]*\son(?:click|error|load|input|change|submit|keydown)=["\'][^<>]*>', page)
    check(f'{what}: no script in an attribute, which would never run', not handlers, handlers[:2])


look('the page', 200, fake_auth.cookie('owner'))
fake_auth.ANSWERS['alice'] = fake_auth.guest([])
look('no access', 403, fake_auth.cookie('alice'))
print(f'{len(fails)} failed' if fails else 'all good')
sys.exit(1 if fails else 0)
