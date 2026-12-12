"""A session whose helpers work is asked to pause them before a larger-window restart.

Instead of waiting for helpers to finish on their own, context_check() writes a pause request; the
hook hooks/pause-for-restart.py tells each helper once to report where it stopped and end, tells
the session once that a restart is coming, and refuses new helpers meanwhile. Once no helper works
the session is restarted and told to start its helpers again from their reports; the request is
withdrawn after the restart or when the larger window is no longer wanted.
Run: python3 tests/test_pause_helpers_for_restart.py
"""
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
HOOK = os.path.join(HERE, '..', 'hooks', 'pause-for-restart.py')
spec = importlib.util.spec_from_file_location('server', os.path.join(HERE, '..', 'server.py'))
server = importlib.util.module_from_spec(spec)
spec.loader.exec_module(server)

bad = 0


def check(name, ok, got=''):
    global bad
    bad += not ok
    print(('ok   ' if ok else 'FAIL ') + name + ('' if ok else f': {got!r}'))


if not hasattr(server, 'request_pause') or not os.path.exists(HOOK):
    print('FAIL helpers are never asked to pause: the restart just waits for them to finish')
    sys.exit(1)

home = tempfile.mkdtemp()
tmp = os.path.join(home, '.claude')
server.PROJECT_DIR = os.path.join(tmp, 'projects')
server.CTX_PAUSE_DIR = os.path.join(tmp, 'state', 'ctx-pause')
server.docker_exec = lambda *a, **k: subprocess.run(list(a), capture_output=True, text=True,
                                                    input=k.get('input'))
server._CTX_RUNNING = {}
sid = '66666666-6666-6666-6666-666666666666'
sub = os.path.join(server.PROJECT_DIR, sid, 'subagents')
os.makedirs(sub)
req = os.path.join(server.CTX_PAUSE_DIR, f'{sid}.json')


def helper(name, finished):
    with open(os.path.join(sub, f'agent-{name}.meta.json'), 'w') as f:
        f.write('{"agentType":"general-purpose"' + (',"finished":true' if finished else '') + '}')
    with open(os.path.join(sub, f'agent-{name}.jsonl'), 'w') as f:
        f.write('{}\n')


def check_pass(wanted=400_000):
    server._CTX_TRIED.clear()
    server._CTX_TRIES.clear()
    live = {sid: {'name': 'Worker', 'status': 'busy', 'commands': 0}}
    return server.context_check(time.time(), live, {'Worker': wanted} if wanted else {})


def hook(event, agent=None, tool='Bash'):
    data = {'session_id': sid, 'hook_event_name': event, 'tool_name': tool,
            'transcript_path': f'/x/{sid}' + (f'/subagents/agent-{agent}.jsonl' if agent else '.jsonl')}
    if agent:
        data['agent_id'] = agent
    r = subprocess.run([sys.executable, HOOK], input=json.dumps(data), capture_output=True,
                       text=True, env={**os.environ, 'HOME': home})
    return json.loads(r.stdout)['hookSpecificOutput'] if r.stdout.strip() else None


check('hook: no request, no word to anyone', hook('PostToolUse', 'a1') is None)
helper('busy', False)
check('a raise with a working helper does not restart', check_pass() == [])
check('it writes a pause request with the new window',
      os.path.exists(req) and json.load(open(req))['window'] == 400_000)
first = json.load(open(req))['at']
check_pass()
check('a later pass does not write it again', json.load(open(req))['at'] == first)

h = hook('PostToolUse', 'a1')
check('hook: the helper is told to pause and report', h and 'PAUSE NOW' in h['additionalContext'], h)
check('hook: only once per helper', hook('PostToolUse', 'a1') is None)
h = hook('PostToolUse', 'a2')
check('hook: a second helper is told too', h and 'PAUSE NOW' in h['additionalContext'], h)
h = hook('PostToolUse')
check('hook: the session is told a restart is coming',
      h and 'about to restart you' in h['additionalContext'], h)
check('hook: the session only once', hook('PostToolUse') is None)
h = hook('PreToolUse', tool='Agent')
check('hook: a new helper is refused meanwhile', h and h.get('permissionDecision') == 'deny', h)
check('hook: the session\'s other tools are not refused', hook('PreToolUse', tool='Bash') is None)
h = hook('PreToolUse', 'a1', tool='Bash')
check('hook: a helper that carries on anyway is refused its next step',
      h and h.get('permissionDecision') == 'deny' and 'PAUSE NOW' in h['permissionDecisionReason'], h)
check('hook: a helper may still write its notes', hook('PreToolUse', 'a1', tool='Write') is None)

helper('busy', True)
got = check_pass()
check('once the helper reported, the session is restarted', len(got) == 1, got)
check('and told to start its helpers again', got and server.CTX_RESUME_HELPERS in (got[0][3] or ''), got)
server.clear_pause(sid)    # what restart_session does once the restart is over
check('the request is gone after the restart', not os.path.exists(req))
check('hook: nothing is refused after it', hook('PreToolUse', tool='Agent') is None)
check('a restart with no pause before it says nothing about helpers',
      check_pass()[0][3] == server.CTX_RAISE_PROMPT)

helper('busy', False)
check_pass()
check('a new pause for a new raise', os.path.exists(req))
check_pass(wanted=None)
check('withdrawn when the larger window is no longer wanted', not os.path.exists(req))

server.request_pause(sid, 400_000, time.time() - 3 * 3600)
check('hook: a request hours old is ignored', hook('PreToolUse', tool='Agent') is None)
server.clear_pause(sid)

print('PASS' if not bad else f'{bad} FAILED')
sys.exit(1 if bad else 0)
