"""A change to Health's usage rings shows on Sessions at its next open.

The rings are one file on Health (usage.js) that Sessions passes through. Sessions sent it
untagged with stale-while-revalidate and kept it 5 minutes itself, so after Health's clock-hand
ring went live the phone opened Sessions on the old ring. Now Sessions reads Health's file every
10 seconds, names it in the page with a tag of its bytes, and counts the page as changed when the
tag does; an app brought back to the front with an old ring opens again.
Run: python3 tests/test_ring_follows_health.py
"""
import os
import re
import sys
import threading
import time

os.environ['LOG_FILE'] = os.devnull
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import test_authz as t   # its raw-socket client; importing it runs nothing
import fake_auth  # the sign-in service's stand-in, which answers 'owner' as the owner
server = t.server
server.log = lambda *_: None
server.plan_limits = lambda cookie: {'fetched': 1}
httpd = server.Server(('127.0.0.1', 0), server.Handler)
port = httpd.server_address[1]
threading.Thread(target=httpd.serve_forever, daemon=True).start()
fake_auth.start(server)
owner = fake_auth.cookie('owner')
fails = []
YEAR = 'private, max-age=31536000, immutable'
OLD = b'customElements.define("usage-ring", class extends HTMLElement {}); // old ring'
NEW = b'customElements.define("usage-ring", class extends HTMLElement {}); // clock hand'


def check(name, cond, got=''):
    print(('PASS ' if cond else 'FAIL ') + name + ('' if cond else f'  (got {got!r})'))
    if not cond:
        fails.append(name)


def health_has(js, at):
    """Health serving `js` since `at`, as the 10-second read would have found it."""
    server.urllib.request.urlopen = lambda url, timeout=0: _Resp(js)
    server.time.time, real = (lambda: at), server.time.time
    try:
        server.read_usage_js()
    finally:
        server.time.time = real


class _Resp:
    def __init__(self, b): self.b = b
    def read(self, n=-1): return self.b
    def __enter__(self): return self
    def __exit__(self, *a): return False


def script_tag(page):
    m = re.search(r'<script src="/usage\.js\?v=([0-9a-f]{10})" defer>', page)
    return m and m.group(1)


health_has(OLD, server.PAGE_STARTED)
st, h, body = t.request(port, 'GET', '/', cookie=owner, html=True)
tag1, etag1, lm1 = script_tag(body.decode()), h.get('etag'), h.get('last-modified')
check('the page names the rings script with a tag of its bytes', tag1 == server._tag(OLD), tag1)
st, h, b = t.request(port, 'GET', '/usage.js?v=' + str(tag1), cookie=owner)
check('the tagged script is kept a year', st == 200 and h.get('cache-control') == YEAR and b == OLD,
      (st, h.get('cache-control')))
st, _, _ = t.request(port, 'GET', '/', cookie=owner, html=True, headers={'If-None-Match': etag1})
check('unchanged, a repeat open is still a 304', st == 304, st)

# Health ships a new ring.
health_has(NEW, server.PAGE_STARTED + 120)
st, h, body = t.request(port, 'GET', '/', cookie=owner, html=True, headers={'If-None-Match': etag1})
check('after Health changes the ring, the phone\'s copy of the page is not reused', st == 200, st)
tag2 = script_tag(body.decode())
check('the page now names the new ring', tag2 == server._tag(NEW) and tag2 != tag1, tag2)
st, _, _ = t.request(port, 'GET', '/', cookie=owner, html=True, headers={'If-Modified-Since': lm1 or ''})
check('also when the phone asks by date (Cloudflare drops the ETag)', st == 200, st)
st, h, b = t.request(port, 'GET', '/usage.js?v=' + str(tag1), cookie=owner)
check('the old tag is not kept', h.get('cache-control') != YEAR and b == NEW, h.get('cache-control'))

# Health unreachable: the last good copy stays, the page keeps its tag.
def down(url, timeout=0):
    raise OSError('down')
server.urllib.request.urlopen = down
server.read_usage_js()
check('Health down keeps the last good ring', script_tag(server.page_now()[0]) == tag2)

st, h, b = t.request(port, 'GET', '/api/limits', cookie=owner)
import json
check('every reading says which ring is current', json.loads(b).get('ring') == tag2, b[:120])
page = server.PAGE
check('an app back at the front with an old ring opens again',
      'j.ring !== ringTag) { location.reload()' in page and 'if (back && ringTag' in page)
check('the 10-second read runs', 'target=_usage_js_loop' in open(os.path.join(HERE, '..', 'server.py')).read())
httpd.shutdown()
print('FAIL: ' + ', '.join(fails) if fails else 'PASS')
sys.exit(1 if fails else 0)
