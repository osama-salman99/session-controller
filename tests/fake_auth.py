"""A stand-in for the sign-in service's GET /api/me, for tests that need someone signed in.

Sessions never checks a login cookie itself: it asks the sign-in service who the cookie belongs to.
This answers that question from ANSWERS, keyed by the name inside the cookie. Cookies are built here
with any signature at all, because only the sign-in service could tell a real one.

    import fake_auth
    fake_auth.start(server)                  # points server.AUTH_ME_URL here
    owner = fake_auth.cookie('owner')        # 'owner' is answered as the owner by default
    fake_auth.ANSWERS['alice'] = fake_auth.guest(['session:control'])
"""
import base64
import json
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

EXP = 4102444800        # 2100-01-01


def cookie(user, exp=EXP, sig='0' * 64):
    """A login cookie as the sign-in service shapes it: base64url of "<user>:<exp>:<sig>"."""
    return base64.urlsafe_b64encode(f'{user}:{exp}:{sig}'.encode()).decode()


def owner(name=None):
    return {'status': 200, 'user': name, 'owner': True, 'role': 'osmosis', 'privileges': []}


def guest(privileges, name=None):
    return {'status': 200, 'user': name, 'owner': False, 'role': 'guest', 'privileges': list(privileges)}


ANSWERS = {'owner': owner()}     # user named in the cookie -> answer; anyone else gets 401
CALLS = []                       # the Cookie header of every question asked
DOWN = [False]                   # True: answer 503, as when the sign-in service is restarting


class FakeAuth(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        sent = self.headers.get('Cookie', '')
        CALLS.append(sent)
        user = None
        if self.path == '/api/me' and sent.startswith('osmosis_sso='):
            try:
                user = base64.urlsafe_b64decode(sent.split('=', 1)[1]).decode().rsplit(':', 2)[0]
            except Exception:
                pass
        a = ANSWERS.get(user)
        if DOWN[0]:
            status, body = 503, {'error': 'unavailable'}
        elif a is None:
            status, body = 401, {'error': 'not signed in'}
        else:
            status = a['status']
            body = {k: v for k, v in a.items() if k != 'status'}
            if body.get('user') is None:
                body['user'] = user
        raw = json.dumps(body).encode()
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Content-Length', str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


_running = []


def start(server=None):
    """Start the stand-in once; returns its /api/me address and points `server` at it."""
    if not _running:
        httpd = ThreadingHTTPServer(('127.0.0.1', 0), FakeAuth)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        _running.append(httpd)
    url = 'http://127.0.0.1:%d/api/me' % _running[0].server_address[1]
    if server is not None:
        server.AUTH_ME_URL = url
    return url


def closed_url():
    """An /api/me address nothing listens on."""
    with socket.socket() as s:
        s.bind(('127.0.0.1', 0))
        return 'http://127.0.0.1:%d/api/me' % s.getsockname()[1]
