"""The page answers a repeat open with a 304, only after the login check.

no-store kept the page out of the browser's back/forward cache (Back from a session reloaded the
list at the top) and sent all ~38 KB on every open. Now it carries an ETag and private, no-cache.
Run: python3 tests/test_page_etag.py
"""
import importlib.util
import os
import sys
import threading

os.environ['LOG_FILE'] = os.devnull
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import test_authz as t   # its raw-socket client; importing it runs nothing
import fake_auth  # the sign-in service's stand-in, which answers 'owner' as the owner
server = t.server
server.log = lambda *_: None
httpd = server.Server(('127.0.0.1', 0), server.Handler)
port = httpd.server_address[1]
threading.Thread(target=httpd.serve_forever, daemon=True).start()
fake_auth.start(server)
owner = fake_auth.cookie('owner')
fails = []


def check(name, cond, got=''):
    print(('PASS ' if cond else 'FAIL ') + name + ('' if cond else f'  (got {got!r})'))
    if not cond:
        fails.append(name)


st, h, body = t.request(port, 'GET', '/', cookie=owner, html=True)
etag = h.get('etag')
check('the page carries an ETag', st == 200 and bool(etag), (st, etag))
check('the page may be revalidated, never kept by a shared cache',
      h.get('cache-control') == 'private, no-cache', h.get('cache-control'))
if etag:
    st, h2, b2 = t.request(port, 'GET', '/', cookie=owner, html=True, headers={'If-None-Match': etag})
    check('an unchanged page is a 304 with no body', st == 304 and b2 == b'' and h2.get('etag') == etag, (st, len(b2)))
    bare = etag.removeprefix('W/').strip('"')
    check('the tag is weak, so Cloudflare keeps it when it compresses the page', etag.startswith('W/"'), etag)
    st, _, _ = t.request(port, 'GET', '/', cookie=owner, html=True, headers={'If-None-Match': '"' + bare + '"'})
    check('the strong form of the tag also matches', st == 304, st)
    weak = 'W/"' + bare + '-zstd"'
    st, _, _ = t.request(port, 'GET', '/', cookie=owner, html=True, headers={'If-None-Match': weak})
    check("Caddy's weak, encoded form of the tag also matches", st == 304, st)
    st, _, b3 = t.request(port, 'GET', '/', cookie=owner, html=True, headers={'If-None-Match': '"older"'})
    check('a page from another release is sent whole', st == 200 and len(b3) > 10000, st)
    lm = h.get('last-modified')
    check('the page carries Last-Modified, which Cloudflare passes on HTML', bool(lm), lm)
    st, _, b4 = t.request(port, 'GET', '/', cookie=owner, html=True, headers={'If-Modified-Since': lm or ''})
    check('a copy from this start is a 304 by date', st == 304 and b4 == b'', st)
    old = 'Wed, 01 Jan 2025 00:00:00 GMT'
    st, _, _ = t.request(port, 'GET', '/', cookie=owner, html=True, headers={'If-Modified-Since': old})
    check('a copy from before this start (or a newer release rolled back) is sent whole', st == 200, st)
    st, _, _ = t.request(port, 'GET', '/', cookie=owner, html=True,
                         headers={'If-Modified-Since': lm or '', 'If-None-Match': '"older"'})
    check('If-None-Match wins over the date', st == 200, st)
    st, _, _ = t.request(port, 'GET', '/', cookie=owner, html=True, headers={'If-Modified-Since': 'nonsense'})
    check('a broken date is sent whole', st == 200, st)
    st, _, _ = t.request(port, 'GET', '/', html=True, headers={'If-Modified-Since': lm or ''})
    check('without a login there is no 304 by date either', st != 304 and st != 200, st)
    st, _, _ = t.request(port, 'GET', '/', html=True, headers={'If-None-Match': etag})
    check('without a login there is no 304', st != 304 and st != 200, st)
httpd.shutdown()
print('FAIL: ' + ', '.join(fails) if fails else 'PASS')
sys.exit(1 if fails else 0)
