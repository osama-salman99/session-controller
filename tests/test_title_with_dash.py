"""A session title that starts with a dash stays a title.

Before the fix the title went to claude as its own word after --remote-control,
whose name is optional, so a title such as "--print" was read as another launch
option instead of the bridge's name.
Run: python3 tests/test_title_with_dash.py
"""
import importlib.util
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location('server', os.path.join(HERE, '..', 'server.py'))
server = importlib.util.module_from_spec(spec)
spec.loader.exec_module(server)


class Done:
    returncode = 0
    stdout = ''
    stderr = ''


def launched_args(title):
    seen = []
    server.launch_model = lambda sid, t='': (None, None)
    server.docker_exec = lambda *a, **k: None
    server.wanted_windows = lambda: {}
    server.note_running_window = lambda t, w: None
    server.claude_binary = lambda: '/bin/claude'
    server.log = lambda m: None
    server.subprocess.run = lambda args, **k: (seen.append(list(args)), Done())[1]
    server.launch(None, title)
    return seen[-1]


def main():
    bad = 0
    for title in ('--print', '-p', 'Garden'):
        args = launched_args(title)
        ok = title not in args and f'--remote-control={title}' in args and f'--name={title}' in args
        bad += not ok
        print(('PASS' if ok else 'FAIL'), repr(title), '' if ok else f'-> {args[-4:]}')
    sys.exit(1 if bad else 0)


main()
