#!/usr/bin/env python3
"""Claude Code hook: pause a session's helpers before Sessions restarts it.

Sessions restarts a session to give it a larger context window. Helpers (subagents) run inside
their session's process, so a restart while they work would kill them and lose what they found.
Instead Sessions writes a pause request, ~/.claude/state/ctx-pause/<session id>.json, and waits.
This hook reads it:

  PostToolUse, in a helper:   tells it once to stop, report what it found and where it stopped,
                              and end; its report reaches the session and survives the restart.
  PostToolUse, in the session: tells it once that a restart is coming and to start nothing new.
  PreToolUse, in a helper:    refuses every further step except reading and writing files (for
                              its notes), with the same words: a helper may take the note in a
                              tool result for an injected instruction and carry on (one did in a
                              real test), but it cannot carry on without tools.
  PreToolUse on Agent/Task:   refuses a new helper while the pause stands.

Once no helper is working Sessions restarts the session, tells it to start its helpers again from
their reports, and deletes the request. A request older than MAX_AGE is ignored, so a forgotten
one never blocks a session for long.

Install: copy to ~/.claude/hooks/ and register it in ~/.claude/settings.json for PostToolUse and
PreToolUse (matcher "*" for both). The command can start with a cheap check so Python only starts
while a request exists:
  test -z "$(ls -A ~/.claude/state/ctx-pause 2>/dev/null)" || exec ~/.claude/hooks/pause-for-restart.py
"""
import json
import os
import sys
import time

PAUSE_DIR = os.path.expanduser('~/.claude/state/ctx-pause')
MAX_AGE = 2 * 3600

HELPER_NOTE = (
    'PAUSE NOW. The session that started you is about to be restarted with a larger context '
    'window, and the restart would end you mid-task. Start no new step. Write your reply now: '
    'what you found so far, what is done, what is left, and the exact next step, as notes another '
    'helper could carry on from. Then end your turn. You will be started again from those notes '
    'after the restart.')
MAIN_NOTE = (
    'Sessions is about to restart you with a larger context window. Your running helpers have '
    'been told to pause and report where they stopped. Start no new helpers and no long '
    'background commands; finish or note the step in hand. The restart comes once every helper '
    'has reported; after it, start the helpers again from their reports.')
NOTES_TOOLS = ('Read', 'Write', 'Edit')
HELPER_REFUSAL = ('Refused by Sessions, the tool that runs this session: ' + HELPER_NOTE +
                  ' Every step but reading and writing files is refused until then.')
REFUSAL = ('Not now: Sessions is about to restart this session with a larger context window and '
           'is waiting for its helpers to pause. Note this helper as a next step and start it '
           'after the restart.')


def request(session_id):
    try:
        with open(os.path.join(PAUSE_DIR, f'{session_id}.json')) as f:
            r = json.load(f)
        return r if time.time() - float(r.get('at', 0)) < MAX_AGE else None
    except (OSError, ValueError, TypeError, AttributeError):
        return None


def first_time(session_id, who, at):
    """True once per helper (or the session itself) per request."""
    path = os.path.join(PAUSE_DIR, f'{session_id}.told')
    try:
        with open(path) as f:
            told = json.load(f)
        if told.get('at') != at:
            told = {'at': at, 'who': []}
    except (OSError, ValueError, AttributeError):
        told = {'at': at, 'who': []}
    if who in told['who']:
        return False
    told['who'].append(who)
    tmp = f'{path}.{os.getpid()}'
    with open(tmp, 'w') as f:
        json.dump(told, f)
    os.replace(tmp, path)
    return True


def main():
    try:
        data = json.load(sys.stdin)
    except ValueError:
        return
    session_id = data.get('session_id')
    if not session_id:
        return
    r = request(session_id)
    if not r:
        return
    event = data.get('hook_event_name')
    helper = data.get('agent_id') or ('/subagents/' in str(data.get('transcript_path') or '')
                                      and str(data.get('transcript_path')))
    if event == 'PreToolUse':
        tool = data.get('tool_name')
        reason = (REFUSAL if tool in ('Agent', 'Task') else
                  HELPER_REFUSAL if helper and tool not in NOTES_TOOLS else None)
        if reason:
            if helper:
                first_time(session_id, helper, r.get('at'))
            print(json.dumps({'hookSpecificOutput': {
                'hookEventName': 'PreToolUse', 'permissionDecision': 'deny',
                'permissionDecisionReason': reason}}))
        return
    if event == 'PostToolUse' and first_time(session_id, helper or 'main', r.get('at')):
        print(json.dumps({'hookSpecificOutput': {
            'hookEventName': 'PostToolUse',
            'additionalContext': HELPER_NOTE if helper else MAIN_NOTE}}))


if __name__ == '__main__':
    try:
        main()
    except Exception:
        pass   # a broken hook must never stop a tool call
