"""A session stuck on the usage limit is still seen as stuck when a background task reports in after.

A session hit the weekly limit, then its research helper finished: the helper's report
landed as the last message, its turn hit the same limit and wrote nothing, and the reset passed
with the session left sitting there. A message the user typed, or a real reply, still ends it.
Run: python3 tests/test_limit_task_report.py
"""
import importlib.util
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location('server', os.path.join(HERE, '..', 'server.py'))
server = importlib.util.module_from_spec(spec)
spec.loader.exec_module(server)

RESET = 1767675600
bad = 0


def check(name, ok, got=''):
    global bad
    bad += not ok
    print(('ok   ' if ok else 'FAIL ') + name + ('' if ok else f': {got!r}'))


def rec(**d):
    return json.dumps(d, separators=(',', ':'))


tool = rec(type='user', uuid='u1', timestamp='2026-01-05T21:00:00.000Z',
           message={'role': 'user', 'content': [{'type': 'tool_result', 'tool_use_id': 't', 'content': 'ok'}]})
err = rec(type='assistant', uuid='e1', timestamp='2026-01-05T21:00:00.200Z', isApiErrorMessage=True,
          error='rate_limit', quotaLimits={'resetsAt': RESET},
          message={'role': 'assistant', 'content': [{'type': 'text', 'text': "You've hit your weekly limit"}]})
turn = rec(type='system', subtype='turn_duration', timestamp='2026-01-05T21:00:00.300Z')
report = rec(type='user', uuid='n1', timestamp='2026-01-05T21:03:00.000Z',
             message={'role': 'user', 'content': '<task-notification>\n<task-id>a1</task-id>\n<status>completed</status>'})
report_list = rec(type='user', uuid='n2', timestamp='2026-01-05T21:04:00.000Z',
                  message={'role': 'user', 'content': [{'type': 'text', 'text': '<task-notification>\n<task-id>a2</task-id>'}]})
typed = rec(type='user', uuid='m1', timestamp='2026-01-06T05:03:00.000Z',
            message={'role': 'user', 'content': 'carry on please'})
reply = rec(type='assistant', uuid='r1', timestamp='2026-01-06T05:03:05.000Z',
            message={'role': 'assistant', 'content': [{'type': 'text', 'text': 'On it.'}]})

check('a plain limit stop is seen', server.limit_stop([tool, err, turn]) == ('e1', float(RESET)))
got = server.limit_stop([tool, err, turn, report])
check('a task report after the limit leaves it stuck', got == ('e1', float(RESET)), got)
got = server.limit_stop([tool, err, report, report_list])
check('two task reports after the limit leave it stuck', got == ('e1', float(RESET)), got)
got = server.limit_stop([tool, err, report, typed])
check('a message typed after the limit ends it', got is None, got)
got = server.limit_stop([tool, err, report, reply])
check('a real reply after the limit ends it', got is None, got)
got = server.limit_stop([tool, report])
check('a task report with no limit stop is not a stop', got is None, got)
print('FAIL' if bad else 'PASS')
sys.exit(1 if bad else 0)
