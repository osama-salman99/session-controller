"""The page's stylesheet and icons are kept by the phone; the usage bar runs from its copy.

The stylesheet holds up the first frame and was sent no-store, so every open fetched it again
(about 40-100 ms before anything could show). The page now names it, and its icons, with a tag of
the file's bytes, and a request with the current tag is kept for a year. A request without the tag
(the launcher and Health read /brand.css) or with an old one is answered as before.
The usage bar's script is Health's, passed through, so it has no tag: it runs from the cached copy
at once and is refreshed behind it.
Run: python3 tests/test_static_cache.py
"""
import os
import re
import sys
import threading

os.environ['LOG_FILE'] = os.devnull
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import test_authz as t   # its raw-socket client; importing it runs nothing
import fake_auth  # the sign-in service's stand-in, which answers 'owner' as the owner
server = t.server
server.log = lambda *_: None
server.usage_bar_js = lambda: b'customElements.define("usage-ring", class extends HTMLElement {});'
httpd = server.Server(('127.0.0.1', 0), server.Handler)
port = httpd.server_address[1]
threading.Thread(target=httpd.serve_forever, daemon=True).start()
fake_auth.start(server)
owner = fake_auth.cookie('owner')
fails = []
YEAR = 'private, max-age=31536000, immutable'


def check(name, cond, got=''):
    print(('PASS ' if cond else 'FAIL ') + name + ('' if cond else f'  (got {got!r})'))
    if not cond:
        fails.append(name)


st, h, body = t.request(port, 'GET', '/', cookie=owner, html=True)
page = body.decode()
for path in ('/brand.css', '/favicon.svg', '/favicon.png'):
    m = re.search(r'href="' + re.escape(path) + r'\?v=([0-9a-f]{10})"', page)
    check('the page names ' + path + ' with a tag', m is not None)
    if not m:
        continue
    st, h, b = t.request(port, 'GET', path + '?v=' + m.group(1))
    check(path + ' with its tag is kept a year', st == 200 and h.get('cache-control') == YEAR,
          (st, h.get('cache-control')))
    st, h, b2 = t.request(port, 'GET', path)
    check(path + ' without a tag is answered as before', st == 200 and h.get('cache-control') == 'no-store'
          and b2 == b, (st, h.get('cache-control')))
    st, h, _ = t.request(port, 'GET', path + '?v=0000000000')
    check(path + ' with an old tag is not kept', st == 200 and h.get('cache-control') == 'no-store',
          (st, h.get('cache-control')))
check('the tag follows the bytes', server._tag(server.BRAND_CSS) != server._tag(server.BRAND_CSS + ' '))
st, h, b = t.request(port, 'GET', '/usage.js', cookie=owner)
check('the usage bar runs from the cached copy and is refreshed behind it',
      st == 200 and h.get('cache-control') == 'private, max-age=0, stale-while-revalidate=2592000',
      (st, h.get('cache-control')))
noacc = server.NO_ACCESS_PAGE
check('the no-access page uses the same tagged stylesheet',
      'href="/brand.css?v=' + server.STATIC_TAGS['/brand.css'] + '"' in noacc)
# A picture picks its colour by itself, on the iPhone sometimes the light-page one on a dark page.
logo = re.search(r'<svg aria-hidden="true"[^>]*viewBox="0 0 64 64".*?</svg>', noacc, re.S)
check('the no-access page draws the logo itself, from the favicon',
      logo is not None and logo.group(0).replace(' aria-hidden="true"', '', 1) == server.FAVICON
      and '<img' not in noacc and '__LOGO__' not in noacc)
httpd.shutdown()
print('FAIL: ' + ', '.join(fails) if fails else 'PASS')
sys.exit(1 if fails else 0)
