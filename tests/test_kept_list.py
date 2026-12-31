"""Opening the app draws the list it was last shown at once, and never lets that copy mislead.

Opening Sessions from the home screen waited a round trip with grey placeholders before any card
showed. The page now keeps the list on the phone and draws it at once; the server's
answer then updates it in place. What a session is doing right now is live, so until that answer
the kept cards count as not yet sure: a Stop pressed meanwhile waits for the answer and acts on
the session as the server has it, and always asks if no answer comes, since the copy may call a
busy session idle (an idle one stops without asking). This runs the page's own code in node.
Run: python3 tests/test_kept_list.py
"""
import ast
import json
import os
import re
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
src = open(os.path.join(HERE, '..', 'server.py')).read()
page = ast.literal_eval(re.search(r'^PAGE = (r""".*?""")', src, re.S | re.M).group(1))
bad = 0


def check(name, ok, got=''):
    global bad
    bad += not ok
    print(('ok   ' if ok else 'FAIL ') + name + ('' if ok else f': {got!r}'))


def take(start):
    i = page.index(start)
    j = page.index('{', i)
    depth = 0
    for k in range(j, len(page)):
        depth += {'{': 1, '}': -1}.get(page[k], 0)
        if depth == 0:
            return page[i:k + 1]


def stmt(start):
    i = page.index(start)
    return page[i:page.index(';\n', i) + 1]


if 'function slimList(' not in page:
    print('FAIL the page keeps no copy of the list: every opening waits on grey placeholders')
    sys.exit(1)

check('the copy is drawn before the first ask', page.index("osmosisSnap.get('sessions'") < page.rindex('\nschedule();'))
check('kept cards look not yet sure if the answer is late', 'html.unsure .row.on .state' in page)

JS = '\n'.join([stmt('const KEPT_FOR'), stmt('let keptText'), take('function slimList('), stmt('const listShape'), stmt('const liveStates'),
                take('function keepKept('), take('function forgetKept('), take('function notFresh('),
                take('function dataFresh('), take('function nowFresh('), take('async function refresh('), take('async function act(')]) + r'''
const out = {renders: [], asked: [], posted: [], kept: []};
const cls = new Set();
globalThis.document = {hidden: false, documentElement: {classList: {add: c => cls.add(c), remove: c => cls.delete(c)}}};
globalThis.location = {reload() { out.reloaded = true; }};
globalThis.navigator = {onLine: true};
let late = [];
globalThis.setTimeout = (f, ms) => { late.push([f, ms]); return late.length; };
globalThis.clearTimeout = () => {};
globalThis.window = {osmosisSnap: {keep: (k, v) => out.kept.push(k), forget: () => { out.forgot = true; }}};
let lastSessions = [], drawnOrder = ['x'], drawnGroup = new Map([['x', 1]]), placed = true, pollFails = 0, timer = 0;
const placeBack = () => {}, nextPoll = () => 5000, renderAlerts = () => {}, memoryAlert = () => [], connAlert = () => [];
const changing = () => false, renderSignin = () => {};
const render = l => out.renders.push(l.map(s => s.session_id + ':' + s.status).join() + (drawnOrder.length ? ' held' : ''));
let opening = null; const afterOpening = fn => opening ? opening.push(fn) : fn();
const current = s => lastSessions.find(x => x.session_id === s.session_id) || s;
const checkStill = () => {};
const pending = new Set(), promoted = new Set(), stopping = new Set();
const holdHeight = () => {}, toast = () => {}, esc = t => t;
const confirmDialog = async (t) => { out.asked.push(t); return false; };
const post = async (u, b) => { out.posted.push(u); return {ok: true}; };
let answer = null;
const early = async () => ({ok: true, status: 200, json: async () => answer});
const tick = () => new Promise(r => setImmediate(r));
const fireLate = ms => { const due = late.filter(t => t[1] === ms); late = late.filter(t => t[1] !== ms); due.forEach(t => t[0]()); };
(async () => {
  const idle = {session_id: 'a', live: true, status: 'idle', commands: 0, waiting: false, title: 'A', starting: false};
  const busy = {...idle, status: 'busy', commands: 1};
  // Only the moment's fields are left out of the copy.
  out.slim = JSON.parse(slimList([{...idle, starting: true, started: 1, compacting: true}]))[0];
  // 1. The copy is on screen (says idle); Stop is pressed; then the server says busy.
  keptText = drawnKept = JSON.stringify([idle]); lastSessions = [idle];
  notFresh();
  fireLate(150); out.greyLate = cls.has('unsure');
  const press = act('stop', idle);
  await tick(); out.askedBefore = out.asked.length;
  answer = {sessions: [busy], alerts: []};
  await refresh(); await press;
  out.askedAfter = out.asked.slice(); out.greyAfter = cls.has('unsure'); out.posted1 = out.posted.length;
  out.firstDraw = out.renders.slice();
  out.keptWrites = out.kept.slice();
  // 2. The copy is on screen (says idle); Stop is pressed; no answer comes.
  out.asked = []; late = [];
  keptText = drawnKept = JSON.stringify([idle]); lastSessions = [idle];
  notFresh();
  const press2 = act('stop', idle);
  await tick(); fireLate(3000); await press2;
  out.askedNoAnswer = out.asked.slice();
  nowFresh();
  // 3. A fresh list, the same session idle: Stop goes straight through, as before.
  out.asked = []; out.posted = [];
  await act('stop', idle);
  out.askedFresh = out.asked.length; out.postedFresh = out.posted.slice();
  // 4. The same answer as the copy draws nothing new.
  for (let i = 0; i < 5; i++) await tick();   // the poll Stop sends after itself
  out.renders = []; keptText = drawnKept = slimList([idle]); answer = {sessions: [idle], alerts: []};
  await refresh(); out.sameRenders = out.renders.length;
  // 6. Mid-opening: an answer that only changes figures goes in at once; one that moves a card waits.
  const b = {...idle, session_id: 'b', live: false, status: 'stopped'};
  opening = []; out.renders = [];
  keptText = drawnKept = slimList([idle, b]); lastSessions = [idle, b]; notFresh();
  answer = {sessions: [{...idle, rss_mb: 9}, b], alerts: []};
  await refresh(); out.inPlace = out.renders.slice();
  keptText = drawnKept = slimList([idle, b]); lastSessions = [idle, b]; notFresh(); out.renders = [];
  answer = {sessions: [b, idle], alerts: []};
  const moving = refresh(); await tick(); await tick();
  out.duringOpening = out.renders.slice(); out.greyDuring = cls.has('unsure') || late.some(x => x[1] === 150);
  opening.splice(0).forEach(f => f()); await moving;
  out.afterOpening = out.renders.slice(); opening = null;
  // 5. Signed out: the copy is forgotten.
  answer = null; globalThis.fetch = null;
  const early401 = async () => ({ok: false, status: 401});
  await (async () => { const early = early401; ''' + take('async function refresh(').replace('async function refresh()', 'const r2 = async function()') + r'''; await r2(); })();
  out.forgotOn401 = !!out.forgot;
  console.log(JSON.stringify(out));
})();
'''
r = subprocess.run(['node', '-e', JS], capture_output=True, text=True)
if r.returncode:
    print('FAIL the page code did not run: ' + next((l for l in r.stderr.splitlines() if 'Error' in l), '?'))
    sys.exit(1)
out = json.loads(r.stdout)
check('starting and compacting are not kept, the start time is', not ({'starting', 'compacting'} & set(out['slim'])) and out['slim'].get('started') == 1, out['slim'])
check('a late answer greys the kept states', out['greyLate'])
check('a Stop pressed on the copy waits for the answer', out['askedBefore'] == 0, out['askedBefore'])
check('then asks first, because the server says the session is busy', out['askedAfter'] == ['Stop this session?'] and out['posted1'] == 0, out)
check('the answer takes the grey away', not out['greyAfter'])
check('the answer is drawn at once, without holding the copy\'s order', out['firstDraw'] == ['a:busy'], out['firstDraw'])
check('the changed list is kept for next time', out['keptWrites'] == ['sessions'], out['keptWrites'])
check('with no answer, Stop on an idle-looking session still asks', out['askedNoAnswer'] == ['Stop this session?'], out['askedNoAnswer'])
check('on a fresh list an idle session stops without asking, as before', out['askedFresh'] == 0 and out['postedFresh'] == ['/api/stop'], out)
check('an answer the same as the copy draws nothing again', out['sameRenders'] == 0, out['sameRenders'])
check('signed out, the copy is forgotten', out['forgotOn401'])
check('mid-opening, an answer that only changes figures is drawn at once', out['inPlace'] == ['a:idle,b:stopped'], out['inPlace'])
check('one that moves cards waits for the opening to end', out['duringOpening'] == [] and out['afterOpening'] == ['b:stopped,a:idle'], out)
sys.exit(1 if bad else 0)
