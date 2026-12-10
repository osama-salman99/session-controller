"""A resumed card reads Starting from the press until it is ready, without flashing Stop.

Seen on a screen recording: resuming a session went
Starting ("29m ago") -> live with a Stop button and no pill -> Starting again ("idle 29m") -> Idle.
The resume's process shows up a few seconds before its registry file, and in that gap the row was
live with no start time, so neither the server's launch record nor the page's first-minute check
called it starting. Replays the four steps through the server and the page's own functions.
Run: python3 tests/test_starting_card.py
"""
import importlib.util
import json
import os
import re
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location('server', os.path.join(HERE, '..', 'server.py'))
server = importlib.util.module_from_spec(spec)
spec.loader.exec_module(server)

bad = 0


def check(name, ok, got=''):
    global bad
    bad += not ok
    print(('ok   ' if ok else 'FAIL ') + name + ('' if ok else f': {got!r}'))


sid = 'f0f0f0f0-1111-2222-3333-444444444444'
path = f'{server.PROJECT_DIR}/{sid}.jsonl'
server._TITLE_CACHE.clear()
server._TITLE_CACHE[path] = (0, [('Garden', sid)])
now = time.time()
argv_only = {'pid': 9, 'name': '', 'status': '', 'bridged': False, 'started': 0, 'rss_mb': 200,
             'helper': False, 'compacting': False, 'commands': 0}
reg = dict(argv_only, name='Garden', status='idle', started=int(now * 1000) - 2000, bridge_id='')
bridged = dict(reg, bridged=True, bridge_id='session_abc')
steps = []
for phase, live, launching in (('launching', {}, True), ('process up', {sid: argv_only}, False),
                               ('registered', {sid: reg}, False), ('bridged', {sid: bridged}, False)):
    server._LAUNCHES.clear()
    if launching:
        server._LAUNCHES[sid] = {'started': now, 'error': None}
    else:
        getattr(server, '_JUST_UP', {})[sid] = now   # what the launch watcher records on seeing it
    server.scan = lambda live=live: ({path: (now - 1740, 0)}, live)
    server.live_sessions = lambda live=live: live
    row = next(r for r in server.list_sessions() if r['session_id'] == sid)
    row.update(mtime=now - 1740)
    steps.append((phase, row))

d = dict(steps)
check('the server calls a resume whose process is up but unregistered starting', d['process up']['starting'],
      d['process up'])
other = 'e0e0e0e0-1111-2222-3333-444444444444'
server.live_sessions = lambda: {other: argv_only}
server.scan = lambda: ({}, {other: argv_only})
row = next((r for r in server.list_sessions() if r['session_id'] == other), {})
check('a process nobody just resumed is not starting', row and not row['starting'], row)

page = server.PAGE
src = {}
for name in ('esc', 'ago', 'justUp', 'statePill', 'whenChip'):
    m = re.search(r'\nfunction ' + name + r'\(.*?\n}\n', page, re.S)
    src[name] = m.group(0) if m else ''
for name in ('booting', 'CLOCK', 'STATES'):
    m = re.search(r'\nconst ' + name + r' = .*?;\n', page, re.S)
    src[name] = m.group(0) if m else ''
# esc() needs a DOM; a stand-in that escapes the same way.
src['esc'] = "function esc(t) { return String(t).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;'); }"
js = '\n'.join(src[k] for k in ('esc', 'ago', 'CLOCK', 'STATES', 'justUp', 'booting', 'statePill', 'whenChip')) + '''
const stopping = new Set();   // rows the user pressed Stop on; none here
const out = [];
for (const [phase, s] of STEPS) {
  const text = h => h.replace(/<[^>]*>/g, '');
  out.push([phase, text(statePill(s)) || '-', text(whenChip(s)) || '-', booting(s)]);
}
console.log(JSON.stringify(out));
'''.replace('STEPS', json.dumps(steps))
r = subprocess.run(['node', '-e', js], capture_output=True, text=True)
if r.returncode:
    print('FAIL the page functions did not run:', r.stderr.strip()[:600])
    sys.exit(1)
seen = json.loads(r.stdout)
for phase, pill, when, boot in seen[:3]:
    check(f'{phase}: the card reads Starting', pill == 'Starting' and boot, (pill, boot))
    check(f'{phase}: no time chip while it starts', when == '-', when)
phase, pill, when, boot = seen[3]
check('bridged: the card reads Idle with its time', pill == 'Idle' and not boot and when == '29m',
      seen[3])

print('all good' if not bad else f'{bad} failed')
sys.exit(1 if bad else 0)
