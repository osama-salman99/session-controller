"""The New session box is a title, the name field and its two buttons; the keyboard key says Go.

It carried a sentence explaining what a session is ("Starts a fresh Claude session on the VPS,
bridged to the app."), which whoever uses the page already knows (no description sentences), and its
name field left the keyboard key unlabelled although Enter starts the session (the frontend guide:
a name that starts something gets Go).
Run: python3 tests/test_new_box_short.py
"""
import ast
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
src = open(os.path.join(HERE, '..', 'server.py')).read()
page = ast.literal_eval(re.search(r'^PAGE = (r""".*?""")', src, re.S | re.M).group(1))
bad = 0


def check(name, ok, got=''):
    global bad
    bad += not ok
    print(('ok   ' if ok else 'FAIL ') + name + ('' if ok else f': {got!r}'))


box = re.search(r'<dialog id="newdlg">.*?</dialog>', page, re.S).group(0)
said = [p for p in re.findall(r'<p(?![^>]*id="newerr")[^>]*>(.*?)</p>', box, re.S) if p.strip()]
check('no explaining sentence in the box', not said, said)
field = re.search(r'<input id="newtitle"[^>]*>', box, re.S).group(0)
check('the keyboard key says Go', 'enterkeyhint="go"' in field, field)
check('the problem line is still there', 'id="newerr"' in box)
sys.exit(1 if bad else 0)
