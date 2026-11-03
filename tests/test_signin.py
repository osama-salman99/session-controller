"""Signing Claude in from the page: the link comes out, the pasted code goes in.

A stand-in plays `claude auth login`: it prints the link and the prompt the real
command prints (the prompt has no newline), then accepts one code. The real
command was checked by hand to print exactly this. Run: python3 tests/test_signin.py
"""
import importlib.util
import os
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location('server', os.path.join(HERE, '..', 'server.py'))
server = importlib.util.module_from_spec(spec)
spec.loader.exec_module(server)

FAKE = r'''
import sys
sys.stdout.write("Opening browser to sign in…\nIf the browser didn't open, visit: "
                 "https://claude.com/cai/oauth/authorize?code=true&client_id=x&state=abc\n"
                 "Paste code here if prompted > ")
sys.stdout.flush()
code = sys.stdin.readline().strip()
if code == "goodcode123#abc":
    print("Login successful.")
    sys.exit(0)
print("Login failed: That code wasn't accepted. Sign in again to get a new code.")
sys.exit(1)
'''


def main():
    fails = 0

    def check(name, cond, got=''):
        nonlocal fails
        print(('PASS ' if cond else 'FAIL ') + name + ('' if cond else f'  (got {got!r})'))
        fails += not cond

    fake = tempfile.NamedTemporaryFile('w', suffix='.py', delete=False)
    fake.write(FAKE)
    fake.close()
    server._signin_argv = lambda: [sys.executable, fake.name]
    ends = {'v': (True, time.time() + 20 * 86400)}
    server._signin_read_ends = lambda: ends['v']
    server.log = lambda *_: None

    # How the sign-in stands, from the credentials file's end date.
    for label, read, want in [
            ('ok with 20 days left', (True, time.time() + 20 * 86400), 'ok'),
            ('soon with 2 days left', (True, time.time() + 2 * 86400), 'soon'),
            ('out once ended', (True, time.time() - 60), 'out'),
            ('out with no token', (False, 0.0), 'out')]:
        ends['v'] = read
        got = server.signin_status(fresh=True)
        check('status ' + label, got and got['state'] == want, got)
    ends['v'] = None
    check('status keeps the last answer when the file cannot be read',
          server.signin_status()['state'] == 'out', server.signin_status())

    ends['v'] = (True, time.time() + 2 * 86400)
    ok, url = server.signin_start()
    check('start offers the sign-in link', ok and url.startswith('https://claude.com/cai/oauth/authorize?'), url)
    ok2, url2 = server.signin_start()
    check('pressing again reuses the waiting sign-in', ok2 and url2 == url, url2)
    ok, msg = server.signin_finish('not a code')
    check('a pasted sentence is refused before reaching Claude', not ok and 'code' in msg, msg)
    ok, msg = server.signin_finish('wrongcode99#abc')
    check('a wrong code reports Claude\'s reason', not ok and msg.startswith("That code wasn't accepted"), msg)
    ok, msg = server.signin_finish('goodcode123#abc')
    check('after a refusal the old sign-in is gone', not ok and 'expired' in msg, msg)

    server.signin_start()
    ends['v'] = (True, time.time() + 30 * 86400)   # what a good sign-in writes
    ok, msg = server.signin_finish('goodcode123#abc')
    check('the right code signs in', ok and msg == 'Signed in.', msg)
    check('and the page hears the new end at once', server.signin_status()['state'] == 'ok', server.signin_status())

    os.unlink(fake.name)
    print('ALL PASS' if not fails else f'{fails} FAILED')
    sys.exit(1 if fails else 0)


if __name__ == '__main__':
    main()
