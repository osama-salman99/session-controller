"""Who may reach what: the owner always, a guest only with session:control, nobody an unlisted route.

The owner's cookie (v1) must work with osmosis-auth unreachable and must never cause a lookup. A
guest's cookie (v2) is looked up at a stand-in for osmosis-auth's /api/me. The cookie test vectors
are the fleet contract's. Run: python3 tests/test_authz.py
"""
import base64
import hashlib
import hmac
import importlib.util
import json
import os
import re
import socket
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

os.environ['LOG_FILE'] = os.devnull
os.environ['ADMIN_USERNAME'] = 'owner'
os.environ['BASE_DOMAIN'] = 'example.test'
HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location('server', os.path.join(HERE, '..', 'server.py'))
server = importlib.util.module_from_spec(spec)
spec.loader.exec_module(server)

KEY = 'test-signing-key-0123456789'
server.SSO_SIGNING_KEY = KEY
server.OWNER_USERNAME = 'owner'
server.log = lambda *_: None

# The contract's vectors: key KEY, owner owner, exp 4102444800.
K2_HEX = '3fa94106fbb9c67e7a02634c8c6cffc406a5341e2fb710f24facf8e2c8d4a53c'
OWNER_V1 = ('b3duZXI6NDEwMjQ0NDgwMDo0N2RlODcxNDA1MmFlN2VmMzgxMWQ1M2YwMWQ1ZmRmMWMyNGE1ZDc0MThjZjBmYmEz'
            'YWFjMTMyNjg5NjFjNzNh')
ALICE_V2 = ('YWxpY2U6NDEwMjQ0NDgwMDoyOGY1NWQxMWYwODFlNmIzMGMzM2M1YzUwNDZlMjQ3NmRhNmE2MGQ3MGMyMTY5'
            'NjEwNzljYzgwOTU2MTc2NjU1')
ALICE_V1 = ('YWxpY2U6NDEwMjQ0NDgwMDo1Zjk1MTU2YTY1YzEzNGZhNTUyMjdiZDk3NzUwMmIxZmM4MjljNTkyNDQ4Yjhi'
            'NzJkMWM1MGZhMTQ3ODMyMjFm')
OWNER_V2 = ('b3duZXI6NDEwMjQ0NDgwMDowNzY0NzgwODRmMjdiM2IzZjE1MmM2YmVmZDM3ZTUwNWE0NWYzMmE5NDdhMGQ2NDFj'
            'YjY3Y2ZkMjFhYzhiZDI3')
EXP = 4102444800


def mint(user, exp=EXP, v2=True):
    """A cookie signed here, independently of the server's own code."""
    key = KEY.encode()
    if v2:
        key = hmac.new(key, b'osmosis-sso-users-v2', hashlib.sha256).digest()
    sig = hmac.new(key, f'{user}:{exp}'.encode(), hashlib.sha256).hexdigest()
    return base64.urlsafe_b64encode(f'{user}:{exp}:{sig}'.encode()).decode()


# ------------------------------------------------------- stand-in osmosis-auth --

ANSWERS = {}       # user -> (status, privileges)
CALLS = []         # the Cookie header of every lookup


class FakeAuth(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        cookie = self.headers.get('Cookie', '')
        CALLS.append(cookie)
        user = None
        if self.path == '/api/me' and cookie.startswith('osmosis_sso='):
            try:
                user = base64.urlsafe_b64decode(cookie.split('=', 1)[1]).decode().rsplit(':', 2)[0]
            except Exception:
                pass
        status, privs = ANSWERS.get(user, (401, []))
        body = json.dumps({'user': user if status == 200 else None, 'owner': False,
                           'role': 'guest' if status == 200 else None,
                           'privileges': privs if status == 200 else []}).encode()
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def outside_hover_guard(css):
    """The text with every `@media (hover:hover) and (pointer:fine) { ... }` block cut out."""
    out, i = [], 0
    marker = re.compile(r'@media\s*\(hover:\s*hover\)\s*and\s*\(pointer:\s*fine\)\s*\{')
    while (m := marker.search(css, i)):
        out.append(css[i:m.start()])
        depth, j = 1, m.end()
        while depth and j < len(css):
            depth += {'{': 1, '}': -1}.get(css[j], 0)
            j += 1
        i = j
    out.append(css[i:])
    return ''.join(out)


def closed_port():
    with socket.socket() as s:
        s.bind(('127.0.0.1', 0))
        return s.getsockname()[1]


# --------------------------------------------------------------------- client --

PROXY = {'X-Forwarded-For': '203.0.113.9', 'X-Forwarded-Proto': 'https',
         'X-Forwarded-Host': 'session.example.test'}


def request(port, method, path, cookie=None, proxied=True, html=False, body=b'', headers=None,
            cookie_header=None):
    """One request on its own connection: (status, headers dict, body bytes)."""
    h = {'Host': 'session.example.test', 'Connection': 'close'}
    if proxied:
        h.update(PROXY)
    h['Accept'] = 'text/html,application/xhtml+xml,*/*;q=0.8' if html else 'application/json'
    if cookie_header is not None:
        h['Cookie'] = cookie_header
    elif cookie:
        h['Cookie'] = f'osmosis_sso={cookie}'
    if method == 'POST':
        h['Sec-Fetch-Site'] = 'same-origin'
    h.update(headers or {})
    h['Content-Length'] = str(len(body))
    raw = f'{method} {path} HTTP/1.1\r\n'.encode()
    raw += ''.join(f'{k}: {v}\r\n' for k, v in h.items()).encode() + b'\r\n' + body
    s = socket.create_connection(('127.0.0.1', port), 5)
    s.sendall(raw)
    got = b''
    while True:
        chunk = s.recv(65536)
        if not chunk:
            break
        got += chunk
    s.close()
    head, _, rest = got.partition(b'\r\n\r\n')
    lines = head.decode('latin-1').split('\r\n')
    status = int(lines[0].split()[1])
    hdrs = {k.lower(): v.strip() for k, _, v in (ln.partition(':') for ln in lines[1:])}
    return status, hdrs, rest


def main():
    fails = []

    def check(name, cond, got=''):
        print(('PASS ' if cond else 'FAIL ') + name + ('' if cond else f'  (got {got!r})'))
        if not cond:
            fails.append(name)

    def attempt(name, fn):
        try:
            fn()
        except Exception as e:
            check(name, False, f'{type(e).__name__}: {e}')

    # -- cookies -----------------------------------------------------------------
    def vectors():
        check('v2 key derived as the contract says', server._v2_key().hex() == K2_HEX,
              server._v2_key().hex())
        check('test minting agrees with the vectors',
              mint('owner', v2=False) == OWNER_V1 and mint('alice') == ALICE_V2)
        ident = server.cookie_identity
        check('owner v1 vector is the owner', ident(OWNER_V1) == ('owner', True), ident(OWNER_V1))
        check('alice v2 vector is a guest', ident(ALICE_V2) == ('alice', False), ident(ALICE_V2))
        check('a v1 signature on a guest name is refused', ident(ALICE_V1) is None, ident(ALICE_V1))
        check('a v2 signature on the owner name is refused', ident(OWNER_V2) is None, ident(OWNER_V2))
        check('an expired owner cookie is refused', ident(mint('owner', 1_000_000, v2=False)) is None)
        check('an expired guest cookie is refused', ident(mint('alice', 1_000_000)) is None)
        bad = base64.urlsafe_b64decode(ALICE_V2).decode()
        bad = base64.urlsafe_b64encode((bad[:-1] + ('0' if bad[-1] != '0' else '1')).encode()).decode()
        check('a changed signature is refused', ident(bad) is None)
        weird = base64.urlsafe_b64encode('alice:4102444800:éé'.encode()).decode()
        check('a non-ASCII signature is refused, not a crash', ident(weird) is None)
        check('upper-case hex is refused (lowercase only)',
              ident(base64.urlsafe_b64encode(base64.urlsafe_b64decode(ALICE_V2).decode()
                                             .upper().replace('ALICE', 'alice').encode()).decode())
              is None)
        for junk in ['', None, 'not-base64!!', base64.urlsafe_b64encode(b'no-colons').decode(),
                     base64.urlsafe_b64encode(b'alice:soon:abc').decode()]:
            check(f'junk cookie {junk!r} is refused', ident(junk) is None)
        server.OWNER_USERNAME = 'boss'
        try:
            check('the owner is whoever ADMIN_USERNAME names',
                  ident(OWNER_V1) is None and ident(mint('boss', v2=False)) == ('boss', True)
                  and ident(OWNER_V2) == ('owner', False))
        finally:
            server.OWNER_USERNAME = 'owner'
        hp = server.has_privilege
        check('privilege matching', all([
            hp(['*'], 'session:control'), hp(['session:control'], 'session:control'),
            not hp(['session:controls'], 'session:control'), hp(['session:view'], 'session:*'),
            not hp(['home-control:lights'], 'session:*'), not hp(['sessions:x'], 'session:*'),
            not hp([], 'session:control'), not hp(['home-control:lights'], 'session:control')]))
    attempt('cookie vectors', vectors)

    # -- the server ----------------------------------------------------------------
    stopped, seen_paths = [], []
    server.list_sessions_cached = lambda: []
    server.available_mem_mb = lambda: 1000
    server.container_headroom_mb = lambda droppable=False: 1000
    server.alerts = lambda: []
    server.signin_status = lambda fresh=False: None
    server.retention_text = lambda: ''
    server.plan_limits = lambda cookie: None
    server.dismiss = lambda key: (False, 'test')
    server.stop = lambda sid: (stopped.append(sid), (True, 'stopped'))[1]
    server.stop_all = lambda: (stopped.append('*'), (True, 'stopped'))[1]

    auth = ThreadingHTTPServer(('127.0.0.1', 0), FakeAuth)
    threading.Thread(target=auth.serve_forever, daemon=True).start()
    auth_up = 'http://127.0.0.1:%d/api/me' % auth.server_address[1]
    auth_down = 'http://127.0.0.1:%d/api/me' % closed_port()

    # A route and a method added later, without a table entry.
    class Later(server.Handler):
        def do_GET(self):
            if urlparse(self.path).path == '/api/added-later':
                return self._send(200, 'reached', 'text/plain')
            return super().do_GET()

        def do_PATCH(self):
            return self._send(200, 'reached', 'text/plain')

    httpd = server.Server(('127.0.0.1', 0), Later)
    port = httpd.server_address[1]
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    owner = mint('owner', v2=False)

    def owner_without_auth():
        server.AUTH_ME_URL = auth_down
        s, h, b = request(port, 'GET', '/', owner, html=True)
        check('owner gets the page with osmosis-auth down', s == 200 and b'<title>Sessions' in b, s)
        s, h, b = request(port, 'GET', '/api/sessions', owner)
        check('owner reads the sessions with osmosis-auth down', s == 200 and b'"ok": true' in b, s)
        s, h, b = request(port, 'POST', '/api/stop', owner, body=b'{"session_id": "s1"}')
        check('owner stops a session with osmosis-auth down', s == 200 and stopped == ['s1'], (s, stopped))
        server.AUTH_ME_URL = auth_up
        CALLS.clear()
        for p in ('/', '/api/sessions', '/api/limits', '/usage.js'):
            request(port, 'GET', p, owner)
        request(port, 'POST', '/api/dismiss', owner, body=b'{}')
        check('the owner never causes a lookup', CALLS == [], CALLS)
    attempt('owner', owner_without_auth)

    def guests():
        server.AUTH_ME_URL = auth_up
        ANSWERS.update({'alice': (200, ['home-control:lights']), 'bob': (200, ['session:control']),
                        'carol': (200, ['session:view']), 'gina': (200, ['session:control']),
                        'henry': (200, ['session:control']), 'frank': (200, ['session:control'])})
        stopped.clear()
        s, h, b = request(port, 'GET', '/', ALICE_V2, html=True)
        page = b.decode('utf-8', 'replace')
        check('a guest without the privilege gets the no-access page',
              s == 403 and h.get('content-type', '').startswith('text/html')
              and 'Ask the owner for access.' in page and '<title>Sessions' in page, (s, page[:80]))
        check('the no-access page signs out back to here',
              'href="https://auth.example.test/logout?next=https%3A%2F%2Fsession.example.test%2F"'
              in page, re.findall(r'href="[^"]*logout[^"]*"', page))
        check('the no-access page names who is signed in', '<span>alice</span>' in page)
        check('the no-access page has no middle dot', '·' not in page and '&middot;' not in page)
        check('the no-access page keeps every font at 16px or more',
              all(float(x) >= 16 for x in re.findall(r'font-size:([0-9.]+)px', page)))
        check('the no-access page keeps hover inside the hover guard',
              ':hover' in page and ':hover' not in outside_hover_guard(page) and ':active' in page
              and "addEventListener('touchstart'" in page)
        check('a guest is never sent to the login page', 'location' not in h, h.get('location'))
        s, h, b = request(port, 'GET', '/api/sessions', ALICE_V2)
        check('a guest API call gets JSON no access', s == 403 and json.loads(b) == {'error': 'no access'},
              (s, b[:80]))
        s, h, b = request(port, 'POST', '/api/stop', ALICE_V2, body=b'{"session_id": "s2"}')
        check('a guest cannot stop a session', s == 403 and stopped == [], (s, stopped))
        s, h, b = request(port, 'POST', '/api/stop-all', ALICE_V2, body=b'{}')
        check('a guest cannot stop all sessions', s == 403 and stopped == [], (s, stopped))
        s, h, b = request(port, 'GET', '/', ALICE_V1, html=True)
        check('a v1-signed guest name is not let in', s == 302, s)
        s, h, b = request(port, 'GET', '/', OWNER_V2, html=True)
        check('a v2-signed owner name is not let in', s == 302, s)

        s, h, b = request(port, 'GET', '/', mint('bob'), html=True)
        check('a guest holding session:control gets the page', s == 200 and b'<title>Sessions' in b, s)
        s, h, b = request(port, 'POST', '/api/stop', mint('bob'), body=b'{"session_id": "s3"}')
        check('a guest holding session:control can stop a session', s == 200 and stopped == ['s3'],
              (s, stopped))
        s, h, b = request(port, 'GET', '/', mint('carol'), html=True)
        check('another session privilege is a short 403, not the no-access page',
              s == 403 and b'Ask the owner' not in b and h.get('content-type') == 'application/json',
              (s, b[:60]))
        s, h, b = request(port, 'GET', '/', mint('dave'), html=True)    # osmosis-auth answers 401
        check('a login osmosis-auth no longer knows gets the no-access page, no loop',
              s == 403 and b'Ask the owner for access.' in b, s)

        server.AUTH_ME_URL = auth_down
        s, h, b = request(port, 'GET', '/api/sessions', mint('erin'))
        check('osmosis-auth down and nothing kept: no', s == 403, s)
        server.AUTH_ME_URL = auth_up

        logged, real_log, real_fetch = [], server.log, server._fetch_privileges
        server.log = logged.append
        server._lookup_trouble[0] = ''
        server._fetch_privileges = lambda c, u: (_ for _ in ()).throw(ValueError(f'Invalid header value {c!r}'))
        try:
            server.privileges_for(mint('ivan'), 'ivan', EXP)
        finally:
            server.log, server._fetch_privileges = real_log, real_fetch
            server._lookup_trouble[0] = ''
        check('a failed lookup never logs the cookie', logged and not any(mint('ivan') in m for m in logged),
              logged)

        CALLS.clear()
        request(port, 'GET', '/api/sessions', mint('gina'))
        request(port, 'GET', '/api/sessions', mint('gina'))
        check('an answer is kept for 15 s', len(CALLS) == 1, CALLS)
        key = hashlib.sha256(mint('gina').encode()).hexdigest()
        server._privileges[key]['at'] -= 16
        request(port, 'GET', '/api/sessions', mint('gina'))
        check('and asked again after 15 s', len(CALLS) == 2, CALLS)

        CALLS.clear()
        request(port, 'GET', '/api/sessions', mint('frank'),
                cookie_header=f'a=1; osmosis_sso={mint("frank")}; b=2')
        check('only the login cookie is passed on', CALLS == [f'osmosis_sso={mint("frank")}'], CALLS)

        key = hashlib.sha256(mint('frank').encode()).hexdigest()
        server._privileges[key]['at'] -= 16
        server.AUTH_ME_URL = auth_down
        s, h, b = request(port, 'GET', '/api/sessions', mint('frank'))
        check('osmosis-auth down: a yes up to 5 min old is reused', s == 200, s)
        server._privileges[key]['good_at'] -= 301
        server._privileges[key]['at'] -= 16
        s, h, b = request(port, 'GET', '/api/sessions', mint('frank'))
        check('but not one older than 5 min', s == 403, s)
        server.AUTH_ME_URL = auth_up

        s, h, b = request(port, 'GET', '/api/sessions', mint('henry'))
        ANSWERS['henry'] = (401, [])
        key = hashlib.sha256(mint('henry').encode()).hexdigest()
        server._privileges[key]['at'] -= 16
        s2, h, b = request(port, 'GET', '/api/sessions', mint('henry'))
        server.AUTH_ME_URL = auth_down
        server._privileges[key]['at'] -= 16
        s3, h, b = request(port, 'GET', '/api/sessions', mint('henry'))
        server.AUTH_ME_URL = auth_up
        check('a no from osmosis-auth ends access, also through a later outage',
              (s, s2, s3) == (200, 403, 403), (s, s2, s3))

        for i in range(server.PRIVILEGES_CACHE_MAX + 50):
            server._privileges[f'k{i}'] = {'at': 0, 'privs': [], 'exp': EXP, 'good': None, 'good_at': 0}
        fresh = mint('bob', EXP - 1)                 # not kept yet, so it is looked up and stored
        s, h, b = request(port, 'GET', '/api/sessions', fresh)
        check('the kept answers are bounded', s == 200 and 'k0' not in server._privileges
              and len(server._privileges) <= server.PRIVILEGES_CACHE_MAX, (s, len(server._privileges)))
        server._privileges['old'] = {'at': 0, 'privs': ['session:control'], 'exp': 1_000_000,
                                     'good': ['session:control'], 'good_at': 0}
        request(port, 'GET', '/api/sessions', mint('bob', EXP - 2))
        check('an answer is never kept past the cookie expiry', 'old' not in server._privileges)
    attempt('guests', guests)

    def anonymous_and_public():
        s, h, b = request(port, 'GET', '/', html=True)
        check('anonymous: the page redirects to the login',
              s == 302 and h.get('location', '').startswith('https://auth.example.test/?next=https%3A%2F%2F'
                                                             'session.example.test%2F'), (s, h.get('location')))
        check('the login redirect is never kept by the phone', h.get('cache-control') == 'no-store', h.get('cache-control'))
        s, h, b = request(port, 'GET', '/api/sessions')
        check('anonymous: the API says not signed in', s == 401, s)
        s, h, b = request(port, 'POST', '/api/stop', body=b'{"session_id": "s4"}')
        check('anonymous: no stopping', s == 401 and 's4' not in stopped, s)
        for p in ['/healthz', '/api/version', '/version.json', '/favicon.svg', '/brand.css',
                  '/manifest.json', '/favicon.png', '/apple-touch-icon.png', '/icon-192.png',
                  '/icon-512.png', '/icon-maskable-512.png', '/startup-dark.png']:
            s, h, b = request(port, 'GET', p)
            check(f'public stays public: {p}', s == 200, s)
        s, h, b = request(port, 'GET', '/api/sessions', proxied=False, headers={'X-Session-Names': '1'})
        check('vps-health\'s name lookup needs no login', s == 200, s)
        s, h, b = request(port, 'GET', '/api/sessions', proxied=False)
        check('any other loopback read needs the login', s == 401, s)
        s, h, b = request(port, 'POST', '/api/stop', proxied=False, body=b'{"session_id": "s5"}')
        check('a loopback change still needs the login', s == 401 and 's5' not in stopped, s)
    attempt('anonymous', anonymous_and_public)

    def unlisted():
        for who, cookie in [('owner', owner), ('anonymous', None)]:
            s, h, b = request(port, 'GET', '/api/added-later', cookie)
            check(f'a path added later without a table entry is not reachable ({who})',
                  s == 404 and b != b'reached', (s, b[:20]))
            s, h, b = request(port, 'PATCH', '/api/stop', cookie)
            check(f'a method added later without a table entry is not reachable ({who})',
                  s == 404 and b != b'reached', (s, b[:20]))
        s, h, b = request(port, 'GET', '/no-such-page', owner)
        check('an unknown path is 404', s == 404, s)
        s, h, b = request(port, 'GET', '/api/stop', owner)
        check('a POST route asked with GET is 404', s == 404, s)
        s, h, b = request(port, 'PUT', '/api/stop', owner, body=b'{}')
        check('PUT is 404', s == 404, s)
    attempt('unlisted', unlisted)

    httpd.shutdown()
    auth.shutdown()
    print('ALL PASS' if not fails else f'{len(fails)} FAILED')
    sys.exit(1 if fails else 0)


if __name__ == '__main__':
    main()
