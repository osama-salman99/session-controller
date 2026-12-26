"""The sign-in alert is a notification of this app's own: sealed for the phone, sent once, never lost.

A stand-in phone (a real key pair) signs up, and a stand-in push service hands it what was sent, which it
opens the way a browser does. The encryption is also checked against RFC 8291's own example.
Needs the `cryptography` package, as the service itself does; without it only the alert rules are checked.
Run: python3 tests/test_push.py
"""
import importlib.util
import json
import os
import sys
import tempfile
import time

TMP = tempfile.mkdtemp()
os.environ.update(LOG_FILE=os.devnull, BASE_DOMAIN='example.org', PUSH_FILE=TMP + '/push.json',
                  SIGNIN_ALERT_FILE=TMP + '/signin-alert.json', HEALTH_NOTIFY_URL='http://127.0.0.1:9/notify')
HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location('server', os.path.join(HERE, '..', 'server.py'))
server = importlib.util.module_from_spec(spec)
spec.loader.exec_module(server)
fails = 0


def check(name, cond, got=''):
    global fails
    print(('ok   ' if cond else 'FAIL ') + name + ('' if cond else f'  (got {got!r})'))
    fails += not cond


# -- what is said, and when ---------------------------------------------------
now = time.time()
ends = int(now + 2 * 86400 + 60)
soon, ok, out = ({'state': s, 'ends': ends} for s in ('soon', 'ok', 'out'))
alert, sent = server._signin_alert(soon, True, {}, now)
check('two days before the end it warns', alert and 'in 2 days' in alert[1], alert)
check('once per sign-in', server._signin_alert(soon, True, sent, now)[0] is None)
check('a new sign-in gets its own warning',
      server._signin_alert({'state': 'soon', 'ends': ends + 9}, True, sent, now)[0] is not None)
check('nothing while all is well', server._signin_alert(ok, True, {}, now)[0] is None)
alert, down = server._signin_alert(out, True, sent, now)
check('once ended it says signed out', alert and alert[0] == 'Claude is signed out', alert)
check('and only once', server._signin_alert(out, True, down, now)[0] is None)
check('not when Claude could not be asked', server._signin_alert(out, False, sent, now)[0] is None)
check('signed in again, the next end counts anew', server._signin_alert(ok, True, down, now)[1]['down'] is False)

# Past the saved date with no answer from Claude: 'out' for the page, not sure enough for an alert.
server._signin_read_ends = lambda: (True, now - 60, 1)
server._signin_works = lambda marker: None
server.signin_status(fresh=True)
check('the reading says when it is not sure', server._signin_cache['sure'] is False)

# -- nobody took it: tried again; then Health; then this app --------------------
server._signin_read_ends = lambda: (True, float(ends))
server._signin_watch()
check('an alert nobody took is not marked as sent', not os.path.exists(server.SIGNIN_ALERT_FILE))
taken = []
real_notify, server._notify = server._notify, lambda *a: taken.append(a) or True
server._signin_watch()
server._signin_watch()
check('the next look sends it, once', len(taken) == 1, taken)
server._notify = real_notify

# -- which addresses count as a push service ------------------------------------
for good in ('https://web.push.apple.com/abc', 'https://fcm.googleapis.com/fcm/send/x'):
    check(good + ' is a push service', server.is_push_service(good))
for bad in ('http://web.push.apple.com/abc', 'https://127.0.0.1/x', 'https://evilpush.apple.com.example.org/',
            'https://push.apple.com.evil.org/', 'https://user@web.push.apple.com/', 'https://web.push.apple.com:8221/',
            'https://web.push.apple.com/a\r\nX: y', 'https://evil.org\\.push.apple.com/', 'https://[/', 'not a url', ''):
    check(repr(bad) + ' is not', not server.is_push_service(bad))

try:
    from cryptography.hazmat.primitives import hashes, serialization as ser
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF
except ImportError:
    print('skip the encryption: no cryptography package here')
    sys.exit(1 if fails else 0)

un = server._unb64u


def raw(key):
    return key.public_key().public_bytes(ser.Encoding.X962, ser.PublicFormat.UncompressedPoint)


# RFC 8291, section 5 and appendix A.
own = ec.derive_private_key(int.from_bytes(un('yfWPiYE-n46HLnH0KqZOF1fJJU3MYrct3AELtAQ-oRw'), 'big'), ec.SECP256R1())
sealed = server._push_seal(
    b'When I grow up, I want to be a watermelon',
    un('BCVxsr7N_eNgVRqvHtD0zTZsEc6-VV-JvLexhqUzORcxaOzi6-AYWXvTBHm4bjyPjs7Vd8pZGH6SRpkNtoIAiw4'),
    un('BTBZMqHH6r4Tts7J_aSIgg'), own, un('DGv6ra1nlYgDCS1FRnbzlw'))
check("the encryption matches the RFC's own example", server._b64u(sealed) == (
    'DGv6ra1nlYgDCS1FRnbzlwAAEABBBP4z9KsN6nGRTbVYI_c7VJSPQTBtkgcy27mlmlMoZIIgDll6e3vCYLocInmYWAmS6TlzAC8wEqKK6PBru3jl7A_y'
    'l95bQpu6cVPTpK4Mqgkf1CXztLVBSt2Ks3oZwbuwXPXLWyouBWLVWGNWQexSgSxsj_Qulcy4a-fN'), server._b64u(sealed))

# -- a phone signs up and gets notifications ------------------------------------
phone, auth = ec.generate_private_key(ec.SECP256R1()), os.urandom(16)
posts, answer = [], [201]
server._push_post = lambda *a: posts.append(a) or answer[0]


def opened(body):
    """What the phone reads."""
    salt, own_key, box = body[:16], body[21:86], body[86:]
    def derive(secret, salt, info, n):
        return HKDF(hashes.SHA256(), n, salt, info).derive(secret)
    shared = phone.exchange(ec.ECDH(), ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), own_key))
    secret = derive(shared, auth, b'WebPush: info\0' + raw(phone) + own_key, 32)
    plain = AESGCM(derive(secret, salt, b'Content-Encoding: aes128gcm\0', 16)).decrypt(
        derive(secret, salt, b'Content-Encoding: nonce\0', 12), box, None)
    return json.loads(plain.rstrip(b'\2'))


signup = ('https://web.push.apple.com/abc', server._b64u(raw(phone)), server._b64u(auth))
check('a phone signs up', server.push_subscribe(*signup)[0])
check('and hears at once that it is on', len(posts) == 1 and opened(posts[0][2])['body'] == 'Notifications are on.')
check('opening the app again does not repeat that', server.push_subscribe(*signup)[0] and len(posts) == 1)
for name, bad in (('another host', ('https://example.org/x',) + signup[1:]), ('a short key', signup[:1] + ('AAAA',) + signup[2:]),
                  ('no text at all', ('', '', '')), ('odd text', signup[:1] + ('é!', '??'))):
    check(f'{name} is refused', not server.push_subscribe(*bad)[0])
check('the key file is for this service only', os.stat(server.PUSH_FILE).st_mode & 0o777 == 0o600)

os.remove(server.SIGNIN_ALERT_FILE)
server._signin_watch()
m = opened(posts[-1][2])
check("the sign-in alert is this app's own", len(posts) == 2 and m['title'] == 'Claude sign-in runs out soon' and m['url'] == '/', m)

head, claims, sig = posts[-1][3]['Authorization'].split('t=')[1].split(',')[0].split('.')
c = json.loads(un(claims))
check('signed for that push service', c['aud'] == 'https://web.push.apple.com' and c['sub'] == 'https://session.example.org', c)
s = un(sig)
ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), un(server.push_key())).verify(
    encode_dss_signature(int.from_bytes(s[:32], 'big'), int.from_bytes(s[32:], 'big')),
    f'{head}.{claims}'.encode(), ec.ECDSA(hashes.SHA256()))
check('and the signature holds', True)

answer[0] = 500
check('a push service in trouble keeps the phone', not server.push_send('x', 'y') and len(server._push_load()['subs']) == 1)
answer[0] = 410
check('a phone that is gone is dropped', not server.push_send('x', 'y') and not server._push_load()['subs'])
sys.exit(1 if fails else 0)
