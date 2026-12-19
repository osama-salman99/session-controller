"""A resumed or restarted session keeps the model and effort picked for it by hand.

Every launch passed
the fleet pin (--model claude-opus-5-5), so a restart put a session the user had switched to Fable
back on Opus. Now a launch first saves the picks in the session's debug log (a switch from the app
or a typed /model) before deleting it, and a resume prefers the newest pick, then the last real
turn's model, then the pin. A pick or turn in the pin's family (Opus) still moves to the pin, so a
fleet switch reaches it. New sessions get the pin as before. Drives launch() itself, with docker
faked: every container path is mapped into a temporary folder and run for real.
Run: python3 tests/test_resume_keeps_model.py
"""
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import types

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location('server', os.path.join(HERE, '..', 'server.py'))
server = importlib.util.module_from_spec(spec)
spec.loader.exec_module(server)

REAL_RUN = subprocess.run
PIN = {'model': 'claude-opus-5-5', 'effortLevel': 'high'}
SID = '11111111-2222-3333-4444-555555555555'
TMP = tempfile.mkdtemp(prefix='resume-model-')
HOME = TMP + '/home'
LOGS = HOME + '/.claude/session-controller'
PROJ = server.PROJECT_DIR.replace('/home/coder', HOME)
PICKS = getattr(server, 'MODEL_PICKS_PATH', '/home/coder/.claude/state/model-picks.json').replace('/home/coder', HOME)
launched = []


def fake_docker_exec(*args, timeout=20, input=None):
    if args[:1] == ('cat',) and args[1].endswith('settings.json'):
        return types.SimpleNamespace(returncode=0, stdout=json.dumps(PIN), stderr='')
    # Everything else (the transcript read, the debug-log scan, the picks file,
    # the rm of the old logs) runs for real against this test's own folder.
    real = [a.replace('/home/coder', HOME) for a in args]
    return REAL_RUN(real, input=input, capture_output=True, text=True, timeout=timeout)


def fake_run(args, **kw):
    if args and args[0] == 'docker':
        launched.append(list(args))
        return types.SimpleNamespace(returncode=0, stdout='', stderr='')
    return REAL_RUN(args, **kw)


server.docker_exec = fake_docker_exec
server.claude_binary = lambda: '/usr/bin/claude'
server.plan_effort = lambda: None
server.wanted_windows = lambda: {}
server.note_running_window = lambda title, window: None
server.log = lambda msg: None
server.subprocess = types.SimpleNamespace(run=fake_run, TimeoutExpired=subprocess.TimeoutExpired)


def turn(model, effort, tokens=1000):
    rec = {'type': 'assistant', 'timestamp': '2026-11-30T10:00:00.000Z',
           'message': {'model': model, 'content': [{'type': 'text', 'text': 'hi'}],
                       'usage': {'input_tokens': tokens, 'output_tokens': 5 if tokens else 0}}}
    if effort:
        rec['effort'] = effort
    return json.dumps(rec, separators=(',', ':'))


def steer(level, before='high'):
    """The session raising or lowering its own effort for the rest of the turn."""
    rec = json.loads(turn('claude-opus-5-5', before))
    rec['message']['content'] = [{'type': 'tool_use', 'id': 'toolu_1', 'name': 'Skill',
                                  'input': {'skill': f'effort-{level}'}}]
    return json.dumps(rec, separators=(',', ':'))


def dbg(*events):
    """A debug log: 'launch:<model>' is the launch's own set_model line,
    'model:<id>' a pick from the app, 'effort:<level>' an effort pick."""
    out = []
    for i, e in enumerate(events):
        t = f'2026-11-30T08:{i:02d}:00.000Z'
        kind, _, val = e.partition(':')
        if kind == 'launch':
            out.append(f'{t} [DEBUG] [engine] send set_model model={val}')
        elif kind == 'model':
            out.append(f'{t} [DEBUG] [bridge:repl] Inbound control_request subtype=set_model')
            out.append(f'{t} [DEBUG] [engine] send set_model model={val}')
        elif kind == 'effort':
            out.append(f'{t} [DEBUG] [bridge:repl] Inbound control_request subtype=apply_flag_settings')
            out.append(f'{t} [DEBUG] [bridge] apply_flag_settings applied effort={val} ultracode=false')
        else:
            out.append(f'{t} [DEBUG] {e}')
    return '\n'.join(out) + '\n'


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'w') as f:
        f.write(text)


def launch(session_id, lines=None, logs=None, fresh=True, title='Test'):
    if fresh:
        shutil.rmtree(HOME, ignore_errors=True)
    os.makedirs(PROJ, exist_ok=True)
    os.makedirs(LOGS, exist_ok=True)
    path = os.path.join(PROJ, f'{SID}.jsonl')
    if os.path.exists(path):
        os.remove(path)
    if lines is not None:
        write(path, '\n'.join(lines) + '\n')
    for name, text in (logs or {}).items():
        write(os.path.join(LOGS, name), text)
    launched.clear()
    err = server.launch(session_id, title)
    if err or not launched:
        return ('launch error', err)
    a = launched[-1]
    get = lambda flag: a[a.index(flag) + 1] if flag in a else None
    return get('--model'), get('--effort')


OPUS = [turn('claude-opus-5-5', 'high')]
cases = [
    # From the last real turn, when no pick was ever seen.
    ('a session whose last turn ran on Fable keeps Fable and its effort',
     lambda: launch(SID, [turn('claude-opus-5-5', 'high'), turn('claude-fable-5-2', 'max')]),
     ('claude-fable-5-2', 'max')),
    ('a Fable turn followed by an empty placeholder still counts',
     lambda: launch(SID, [turn('claude-fable-5-2', 'xhigh'), turn('<synthetic>', None, 0)]),
     ('claude-fable-5-2', 'xhigh')),
    ('a Haiku session with no effort recorded gets the pin effort',
     lambda: launch(SID, [turn('claude-haiku-4-5-20251001', None)]),
     ('claude-haiku-4-5-20251001', 'high')),
    ('an older Opus moves to the pin',
     lambda: launch(SID, [turn('claude-opus-5', 'medium')]), ('claude-opus-5-5', 'high')),
    ('an Opus session at max effort keeps max',
     lambda: launch(SID, [turn('claude-opus-5-5', 'max')]), ('claude-opus-5-5', 'max')),
    ('an effort the session raised itself ends with a restart',
     lambda: launch(SID, [steer('xhigh'), turn('claude-opus-5-5', 'xhigh')]), ('claude-opus-5-5', 'high')),
    ('also when the raise is far behind the end of a long turn',
     lambda: launch(SID, [steer('xhigh')] + [turn('claude-opus-5-5', 'xhigh')] * 6000),
     ('claude-opus-5-5', 'high')),
    ('a Fable session that lowered its own effort gets the pin effort back',
     lambda: launch(SID, [steer('medium'), turn('claude-fable-5-2', 'medium')]), ('claude-fable-5-2', 'high')),
    ('max picked before the session stepped down for one turn stays',
     lambda: launch(SID, [steer('medium', 'max'), turn('claude-opus-5-5', 'max')]), ('claude-opus-5-5', 'max')),
    ('an effort picked by hand beats one the session set itself',
     lambda: launch(SID, [steer('xhigh'), turn('claude-opus-5-5', 'xhigh')],
                    {f'{SID}.debug': dbg('launch:claude-opus-5-5', 'effort:xhigh')}),
     ('claude-opus-5-5', 'xhigh')),
    ('no transcript means the pin', lambda: launch(SID), ('claude-opus-5-5', 'high')),
    ('a new session gets the pin', lambda: launch(''), ('claude-opus-5-5', 'high')),
    # From the picks in the debug log, which the last turn cannot show.
    ('Fable picked in the app after a restart to Opus, no Fable turn yet, keeps Fable',
     lambda: launch(SID, OPUS, {f'{SID}.debug': dbg('launch:claude-opus-5-5', 'model:claude-fable-5-2')}),
     ('claude-fable-5-2', 'high')),
    ('the pick outlives its deleted debug log and an Opus turn after it',
     lambda: launch(SID, OPUS, fresh=False), ('claude-fable-5-2', 'high')),
    ('the debug log was deleted by that launch',
     lambda: ('gone' if not os.path.exists(f'{LOGS}/{SID}.debug') else 'still there', None),
     ('gone', None)),
    ('an effort picked in the app stays',
     lambda: launch(SID, OPUS, {f'{SID}.debug': dbg('launch:claude-opus-5-5', 'effort:xhigh')}),
     ('claude-opus-5-5', 'xhigh')),
    ('switched to Fable and back to Opus gets the pin',
     lambda: launch(SID, [turn('claude-fable-5-2', 'max')],
                    {f'{SID}.debug': dbg('launch:claude-opus-5-5', 'model:claude-fable-5-2',
                                         'model:claude-opus-5-5')}),
     ('claude-opus-5-5', 'max')),
    ("the launch's own --model line is not a pick",
     lambda: launch(SID, OPUS, {f'{SID}.debug': dbg('launch:claude-fable-5-2')}),
     ('claude-opus-5-5', 'high')),
    ('a pick made while the session was new (new-<title> log naming it) counts',
     lambda: launch(SID, OPUS, {'new-Test.debug': dbg('launch:claude-opus-5-5', 'model:claude-fable-5-2'),
                                'new-Test.log': f'session {SID} registered\n'}),
     ('claude-fable-5-2', 'high')),
    ('a new-<title> log of some other session is ignored',
     lambda: launch(SID, OPUS, {'new-Test.debug': dbg('launch:claude-opus-5-5', 'model:claude-fable-5-2'),
                                'new-Test.log': 'session 99999999-2222-3333-4444-555555555555\n'}),
     ('claude-opus-5-5', 'high')),
    ('a fork under a new id keeps the pick by its name',
     lambda: (launch(SID, OPUS, {f'{SID}.debug': dbg('launch:claude-opus-5-5', 'model:claude-fable-5-2')},
                     title='Forked'),
              launch('22222222-2222-3333-4444-555555555555', OPUS, fresh=False, title='Forked'))[1],
     ('claude-fable-5-2', 'high')),
]
bad = 0
for name, run, want in cases:
    try:
        got = run()
    except Exception as e:
        got = ('error', repr(e))
    ok = got == want
    bad += not ok
    print(('ok   ' if ok else 'FAIL ') + name + ('' if ok else f': got {got!r}, wanted {want!r}'))
shutil.rmtree(TMP, ignore_errors=True)
sys.exit(1 if bad else 0)
