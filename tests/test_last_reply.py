"""Each card's time is the session's last real reply, not the file's mtime.

The hourly compaction (and the bridge's bookkeeping) write to transcripts
nobody has used for hours, so the file's time made an idle session look
recently used and reshuffled the stopped ones. The time comes from the last
assistant turn that cost tokens: a compaction, an empty placeholder turn and a
tool call carrying its own "timestamp" key must not move it.
Run: python3 tests/test_last_reply.py
"""
import calendar
import importlib.util
import json
import os
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location('server', os.path.join(HERE, '..', 'server.py'))
server = importlib.util.module_from_spec(spec)
spec.loader.exec_module(server)


def turn(ts, tokens, content=None):
    # Same key order as Claude Code: message first, the record's timestamp after it.
    return json.dumps({'type': 'assistant',
                       'message': {'model': 'claude-opus-5-5',
                                   'content': content or [{'type': 'text', 'text': 'hi'}],
                                   'usage': {'input_tokens': tokens, 'output_tokens': 0}},
                       'uuid': 'u', 'timestamp': ts}, separators=(',', ':'))


def user(ts, **extra):
    return json.dumps({'type': 'user', 'message': {'content': 'x'}, 'timestamp': ts, **extra},
                      separators=(',', ':'))


def epoch(ts):
    return calendar.timegm(time.strptime(ts[:19], '%Y-%m-%dT%H:%M:%S'))


def read(lines):
    out = subprocess.run(['awk', server.CTX_AWK], input='\n'.join(lines) + '\n',
                         capture_output=True, text=True, check=True).stdout
    server._CTX_CACHE.clear()
    server._LAST_CACHE.clear()
    server.store_context({'p': 'st'}, ['@@p'] + out.splitlines())
    return server._LAST_CACHE.get('p')


def main():
    t1, t2 = '2026-01-10T00:05:00.120Z', '2026-01-10T13:00:00.000Z'
    tool = [{'type': 'tool_use', 'name': 'X', 'input': {'timestamp': '2030-01-01T00:00:00Z'}}]
    cases = [
        ('the latest reply wins', [turn('2026-01-09T22:00:00Z', 5), turn(t1, 10)], t1),
        ('a later compaction does not move it',
         [turn(t1, 10), user(t2, isCompactSummary=True), user(t2)], t1),
        ('an empty placeholder turn does not move it', [turn(t1, 10), turn(t2, 0)], t1),
        ('a tool call with its own timestamp key', [turn(t1, 10, tool)], t1),
        ('no reply at all', [user(t2)], None),
    ]
    bad = 0
    for name, lines, want in cases:
        got = read(lines)
        exp = epoch(want) if want else None
        ok = got == exp
        bad += not ok
        print(('ok  ' if ok else 'FAIL'), name, '' if ok else f'(got {got}, want {exp})')
    sys.exit(1 if bad else 0)


main()
