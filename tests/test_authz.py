"""Who may reach what: the owner always, a guest only with session:control, nobody an unlisted route.

Sessions holds no signing key: every login cookie is checked by asking the sign-in service's /api/me,
here a stand-in (tests/fake_auth.py). Covered: the owner and guests by its answer, a 401, answers kept
15 s, the last yes reused while the sign-in service is down (the owner's until the cookie runs out, a
guest's for 5 minutes), an answer about another user refused, an expired cookie refused with no
question asked, one question at a time per cookie. Run: python3 tests/test_authz.py
"""
import base64
import hashlib
import importlib.util
import json
import os
import re
import socket
import sys
import threading
import time
from urllib.parse import urlparse

os.environ['LOG_FILE'] = os.devnull
os.environ['BASE_DOMAIN'] = 'example.test'
os.environ.pop('SSO_SIGNING_KEY', None)          # it must work without the key in its environment
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import fake_auth  # noqa: E402
from fake_auth import ANSWERS, CALLS, DOWN, EXP, cookie, guest  # noqa: E402

spec = importlib.util.spec_from_file_location('server', os.path.join(HERE, '..', 'server.py'))
server = importlib.util.module_from_spec(spec)
spec.loader.exec_module(server)
server.log = lambda *_: None


def mint(user, exp=EXP):
    """A login cookie for `user` (any signature: only the sign-in service checks it)."""
    return cookie(user, exp)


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


def key(c):
    return hashlib.sha256(c.encode()).hexdigest()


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

    # -- reading a cookie -----------------------------------------------------------
    def cookies():
        check('no signing key anywhere in the service', not hasattr(server, 'SSO_SIGNING_KEY')
              and 'SSO_SIGNING_KEY' not in open(spec.origin).read(), 'SSO_SIGNING_KEY')
        parts = server.cookie_parts
        check('a cookie gives its name and expiry', parts(cookie('alice')) == ('alice', EXP),
              parts(cookie('alice')))
        check('a name with a colon keeps it', parts(cookie('a:b')) == ('a:b', EXP), parts(cookie('a:b')))
        check('an unpadded cookie is read too', parts(cookie('alice').rstrip('=')) == ('alice', EXP))
        check('an expired cookie is refused', parts(cookie('alice', 1_000_000)) is None)
        check('a cookie expiring this second is refused', parts(cookie('alice', int(time.time()))) is None)
        def enc(s):
            return base64.urlsafe_b64encode(s.encode()).decode()
        for junk in ['', None, 'not-base64!!', 'a\r\nX-Evil: 1', enc('no-colons'), enc('alice:soon:abc'),
                     enc(':4102444800:abc'), enc('alice:4102444800:'), enc('alice:-1:abc'),
                     'A' * 5000]:
            check(f'junk cookie {str(junk)[:30]!r} is refused', parts(junk) is None, parts(junk))
        hp = server.has_privilege
        check('privilege matching', all([
            hp(['*'], 'session:control'), hp(['session:control'], 'session:control'),
            not hp(['session:controls'], 'session:control'), hp(['session:view'], 'session:*'),
            not hp(['home-control:lights'], 'session:*'), not hp(['sessions:x'], 'session:*'),
            not hp([], 'session:control'), not hp(['home-control:lights'], 'session:control')]))
    attempt('cookies', cookies)

    # -- the server ----------------------------------------------------------------
    stopped = []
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

    auth_up = fake_auth.start(server)
    auth_down = fake_auth.closed_url()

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
    owner = cookie('owner')

    def the_owner():
        server.AUTH_ME_URL = auth_up
        CALLS.clear()
        s, h, b = request(port, 'GET', '/', owner, html=True)
        check('owner gets the page', s == 200 and b'<title>Sessions' in b, s)
        s, h, b = request(port, 'GET', '/api/sessions', owner)
        check('owner reads the sessions', s == 200 and b'"ok": true' in b, s)
        s, h, b = request(port, 'POST', '/api/stop', owner, body=b'{"session_id": "s1"}')
        check('owner stops a session', s == 200 and stopped == ['s1'], (s, stopped))
        check('the sign-in service is asked once for all three', CALLS == [f'osmosis_sso={owner}'], CALLS)

        # The owner is whoever the answer says is the owner, never a name compared here.
        ANSWERS['boss'] = fake_auth.owner()
        ANSWERS['osmosis'] = guest([])
        s, h, b = request(port, 'POST', '/api/stop', cookie('boss'), body=b'{"session_id": "s9"}')
        check('an owner answer holds every privilege', s == 200 and stopped[-1] == 's9', (s, stopped))
        s, h, b = request(port, 'GET', '/api/sessions', cookie('osmosis'))
        check('a guest answer holds only its own privileges', s == 403, s)
        # Anyone but the owner holds plain names only: a "*" or a wildcard row is dropped.
        for i, held in enumerate((['*'], ['session:*'], ['*', 'home-control:lights'])):
            ANSWERS[f'wild{i}'] = guest(held)
            s, h, b = request(port, 'POST', '/api/stop', cookie(f'wild{i}'), body=b'{"session_id": "w"}')
            check(f'a guest holding {held} cannot stop a session', s == 403 and 'w' not in stopped, (s, stopped))

        # The sign-in service restarting: the owner keeps working on the last yes, however old.
        server._signins[key(owner)]['at'] -= 16
        server._signins[key(owner)]['good_at'] -= 10 * 3600
        DOWN[0] = True
        s, h, b = request(port, 'GET', '/', owner, html=True)
        check('owner keeps the page while the sign-in service answers 503', s == 200, s)
        DOWN[0] = False
        server.AUTH_ME_URL = auth_down
        s, h, b = request(port, 'POST', '/api/stop', owner, body=b'{"session_id": "s2"}')
        check('owner keeps working while the sign-in service is unreachable', s == 200 and stopped[-1] == 's2',
              (s, stopped))
        server._signins[key(owner)]['exp'] = time.time() - 1      # as if the cookie had just run out
        s, h, b = request(port, 'GET', '/api/sessions', owner)
        check('but never past the cookie expiry', s == 401, s)
        server.AUTH_ME_URL = auth_up
        server._signins.pop(key(owner), None)
    attempt('owner', the_owner)

    def guests():
        server.AUTH_ME_URL = auth_up
        ANSWERS.update({'alice': guest(['home-control:lights']), 'bob': guest(['session:control']),
                        'carol': guest(['session:view']), 'gina': guest(['session:control']),
                        'henry': guest(['session:control']), 'frank': guest(['session:control']),
                        'mallory': guest(['session:control'], name='bob')})
        stopped.clear()
        s, h, b = request(port, 'GET', '/', mint('alice'), html=True)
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
        s, h, b = request(port, 'GET', '/api/sessions', mint('alice'))
        check('a guest API call gets JSON no access', s == 403 and json.loads(b) == {'error': 'no access'},
              (s, b[:80]))
        s, h, b = request(port, 'POST', '/api/stop', mint('alice'), body=b'{"session_id": "s2"}')
        check('a guest cannot stop a session', s == 403 and stopped == [], (s, stopped))
        s, h, b = request(port, 'POST', '/api/stop-all', mint('alice'), body=b'{}')
        check('a guest cannot stop all sessions', s == 403 and stopped == [], (s, stopped))

        s, h, b = request(port, 'GET', '/', mint('bob'), html=True)
        check('a guest holding session:control gets the page', s == 200 and b'<title>Sessions' in b, s)
        s, h, b = request(port, 'POST', '/api/stop', mint('bob'), body=b'{"session_id": "s3"}')
        check('a guest holding session:control can stop a session', s == 200 and stopped == ['s3'],
              (s, stopped))
        s, h, b = request(port, 'GET', '/', mint('carol'), html=True)
        check('another session privilege is a short 403, not the no-access page',
              s == 403 and b'Ask the owner' not in b and h.get('content-type') == 'application/json',
              (s, b[:60]))

        s, h, b = request(port, 'GET', '/', mint('dave'), html=True)    # the sign-in service answers 401
        check('a 401 from the sign-in service sends the page to the login',
              s == 302 and h.get('location', '').startswith('https://auth.example.test/?next='), (s, h))
        s, h, b = request(port, 'GET', '/api/sessions', mint('dave'))
        check('a 401 from the sign-in service: the API says not signed in', s == 401, s)

        s, h, b = request(port, 'POST', '/api/stop', mint('mallory'), body=b'{"session_id": "s7"}')
        check('an answer about another user is refused', s == 401 and 's7' not in stopped, (s, stopped))

        CALLS.clear()
        s, h, b = request(port, 'GET', '/', mint('bob', 1_000_000), html=True)
        s2, h, b = request(port, 'GET', '/api/sessions', mint('bob', int(time.time()) - 5))
        check('an expired cookie is refused without asking', (s, s2) == (302, 401) and CALLS == [],
              (s, s2, CALLS))

        server.AUTH_ME_URL = auth_down
        s, h, b = request(port, 'GET', '/api/sessions', mint('erin'))
        check('sign-in service down and nothing kept: not signed in', s == 401, s)
        server.AUTH_ME_URL = auth_up

        logged, real_log, real_ask = [], server.log, server._ask_signin
        server.log = logged.append
        server._lookup_trouble[0] = ''
        server._ask_signin = lambda c: (_ for _ in ()).throw(ValueError(f'Invalid header value {c!r}'))
        try:
            server.signed_in(mint('ivan'))
        finally:
            server.log, server._ask_signin = real_log, real_ask
            server._lookup_trouble[0] = ''
        check('a failed check never logs the cookie', logged and not any(mint('ivan') in m for m in logged),
              logged)

        CALLS.clear()
        request(port, 'GET', '/api/sessions', mint('gina'))
        request(port, 'GET', '/api/sessions', mint('gina'))
        check('an answer is kept for 15 s', len(CALLS) == 1, CALLS)
        server._signins[key(mint('gina'))]['at'] -= 16
        request(port, 'GET', '/api/sessions', mint('gina'))
        check('and asked again after 15 s', len(CALLS) == 2, CALLS)
        CALLS.clear()
        request(port, 'GET', '/api/sessions', mint('dan'))
        request(port, 'GET', '/api/sessions', mint('dan'))
        check('a 401 is kept for 15 s too', len(CALLS) == 1, CALLS)

        CALLS.clear()
        request(port, 'GET', '/api/sessions', mint('frank'),
                cookie_header=f'a=1; osmosis_sso={mint("frank")}; b=2')
        check('only the login cookie is passed on', CALLS == [f'osmosis_sso={mint("frank")}'], CALLS)

        k = key(mint('frank'))
        server._signins[k]['at'] -= 16
        server.AUTH_ME_URL = auth_down
        s, h, b = request(port, 'GET', '/api/sessions', mint('frank'))
        check('sign-in service down: a guest yes up to 5 min old is reused', s == 200, s)
        server.AUTH_ME_URL = auth_up
        DOWN[0] = True
        s, h, b = request(port, 'GET', '/api/sessions', mint('frank'))
        check('also when it answers 503', s == 200, s)
        server._signins[k]['good_at'] -= 301
        s, h, b = request(port, 'GET', '/api/sessions', mint('frank'))
        check('but not one older than 5 min', s == 401, s)
        DOWN[0] = False

        s, h, b = request(port, 'GET', '/api/sessions', mint('henry'))
        del ANSWERS['henry']                                     # now answered 401
        k = key(mint('henry'))
        server._signins[k]['at'] -= 16
        s2, h, b = request(port, 'GET', '/api/sessions', mint('henry'))
        server.AUTH_ME_URL = auth_down
        server._signins[k]['at'] -= 16
        s3, h, b = request(port, 'GET', '/api/sessions', mint('henry'))
        server.AUTH_ME_URL = auth_up
        check('a no from the sign-in service ends access, also through a later outage',
              (s, s2, s3) == (200, 401, 401), (s, s2, s3))

        # Bounded, least recently used dropped first.
        kept = mint('bob', EXP - 1)
        request(port, 'GET', '/api/sessions', kept)
        for i in range(server.SIGNIN_CACHE_MAX + 50):
            server._signins[f'k{i}'] = {'at': 0, 'who': None, 'exp': EXP, 'good': None, 'good_at': 0}
        CALLS.clear()
        request(port, 'GET', '/api/sessions', kept)              # a fresh hit: now the most recent
        s, h, b = request(port, 'GET', '/api/sessions', mint('bob', EXP - 2))
        check('the kept answers are bounded, the least recently used dropped',
              s == 200 and len(CALLS) == 1 and 'k0' not in server._signins and key(kept) in server._signins
              and len(server._signins) <= server.SIGNIN_CACHE_MAX, (s, len(CALLS), len(server._signins)))
        server._signins['old'] = {'at': 0, 'who': None, 'exp': 1_000_000, 'good': None, 'good_at': 0}
        request(port, 'GET', '/api/sessions', mint('bob', EXP - 3))
        check('an answer is never kept past the cookie expiry', 'old' not in server._signins)
        check('no cookie is kept, only its hash',
              not any(mint('bob') in k for k in server._signins) and key(kept) in server._signins)
    attempt('guests', guests)

    def one_question_at_a_time():
        asked, real_ask = [], server._ask_signin

        def slow(c):
            asked.append(c)
            time.sleep(0.3)
            return ('zoe', False, ['session:control'])
        server._ask_signin = slow
        try:
            got = []
            ts = [threading.Thread(target=lambda: got.append(server.signed_in(mint('zoe')))) for _ in range(6)]
            for t in ts:
                t.start()
            for t in ts:
                t.join()
        finally:
            server._ask_signin = real_ask
        check('one question per cookie at a time, the others use its answer',
              len(asked) == 1 and got == [('zoe', False, ['session:control'])] * 6, (len(asked), got))
    attempt('one at a time', one_question_at_a_time)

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
        for who, c in [('owner', owner), ('anonymous', None)]:
            s, h, b = request(port, 'GET', '/api/added-later', c)
            check(f'a path added later without a table entry is not reachable ({who})',
                  s == 404 and b != b'reached', (s, b[:20]))
            s, h, b = request(port, 'PATCH', '/api/stop', c)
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
    print('ALL PASS' if not fails else f'{len(fails)} FAILED')
    sys.exit(1 if fails else 0)


if __name__ == '__main__':
    main()
