"""A resume that names no title keeps the session's saved name.

Before the fix a blank title fell back to the id's first 8 characters, which
was then passed as --name and renamed the session for good.
Run: python3 tests/test_resume_name.py
"""
import importlib.util
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location('server', os.path.join(HERE, '..', 'server.py'))
server = importlib.util.module_from_spec(spec)
spec.loader.exec_module(server)

SID = '00000000-0000-4000-8000-000000000002'


def run(title, cache):
    launched = []
    server._TITLE_CACHE.clear()
    server._TITLE_CACHE.update(cache)
    server.live_sessions = lambda: {}
    server.starting = lambda sid: False
    server.memory_gate = lambda: None
    server.forget_stopped = lambda sid, t: None
    server.scan = lambda: ({}, {})
    server.log = lambda m: None
    server.launch = lambda sid, t, fork=False, prompt=None: launched.append(t)
    server._watch_launch = lambda sid, t='': None
    server.resume(SID, title)
    return launched[0]


def main():
    older = {'old.jsonl': ('100.0 5', [('Old name', SID)])}
    newer = {'new.jsonl': ('200.0 9', [('Garden', SID), ('Other', 'x'), ('Garden', SID)])}
    cases = [
        ('no title: the saved name', '', {**older, **newer}, 'Garden'),
        ('a given title wins', 'Picked', newer, 'Picked'),
        ('never named: the short id', '', {}, SID[:8]),
        ('renamed twice: the last name', '', {'a': ('1 1', [('First', SID), ('Second', SID)])}, 'Second'),
    ]
    bad = 0
    for name, title, cache, want in cases:
        got = run(title, cache)
        ok = got == want
        bad += not ok
        print(('PASS' if ok else 'FAIL'), name, '->', repr(got), '' if ok else f'(want {want!r})')
    sys.exit(1 if bad else 0)


main()
