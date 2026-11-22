"""The page asks for the list a second time only when the first answer was old.

Every opening and every return asked for the list twice: once at once and again 1.2 s later, in
case the first answer was the server's older copy (it keeps the list a second old only while a
page is open). The second ask redrew the cards for nothing when the list was already fresh. The
server now says how old the list is, and the page asks again a second later only when it was
older than 1.5 s. This runs the page's own schedule() and refresh() in node against fake answers.
Run: python3 tests/test_ask_again.py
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


check('the server says how old the list is', "'list_age': round(" in src)

JS = take('function schedule(') + '\n' + take('async function refresh(') + r'''
const out = [];
let timers = [];
globalThis.setTimeout = (f, ms) => { timers.push(ms); return timers.length; };
globalThis.clearTimeout = () => {};
globalThis.window = {};
globalThis.navigator = {onLine: true};
globalThis.location = {reload() {}};
globalThis.document = {hidden: false, getElementById: () => ({classList: {toggle() {}}}), documentElement: {classList: {add() {}, remove() {}}}};
let timer = 0, lastSessions = [], pollFails = 0, placed = true, hiddenAt = 0, shownAt = 0;
let keptText = null, drawnKept = null;
const slimList = () => '', keepKept = () => {}, forgetKept = () => {}, nowFresh = () => {}, notFresh = () => {}, dataFresh = () => {};
const placeBack = () => {}, render = () => {}, renderAlerts = () => {}, memoryAlert = () => [], connAlert = () => [];
const renderSignin = () => {}, changing = () => false, nextPoll = () => 5000;
let age;
const early = async () => ({ok: true, status: 200, json: async () => ({sessions: [], alerts: [], ...(age === undefined ? {} : {list_age: age})})});
const settle = () => new Promise(r => setImmediate(r));
(async () => {
  for (const a of [0.4, 6, undefined]) {
    age = a; timers = []; shownAt = 0;
    schedule(); await settle(); await settle();
    out.push(timers.some(ms => ms === 1000 || ms === 1200));
    // later polls never ask twice
    timers = []; await refresh(); out.push(timers.some(ms => ms === 1000 || ms === 1200));
  }
  console.log(JSON.stringify(out));
})();
'''
r = subprocess.run(['node', '-e', JS], capture_output=True, text=True)
if r.returncode:
    print('FAIL the page code did not run: ' + next((l for l in r.stderr.splitlines() if 'Error' in l), '?'))
    sys.exit(1)
fresh, fresh_poll, old, old_poll, none, none_poll = json.loads(r.stdout)
check('a fresh first answer is not asked for again', not fresh)
check('an old first answer is asked for again a second later', old)
check('an answer that does not say its age is asked for again', none)
check('the polls after it never ask twice', not (fresh_poll or old_poll or none_poll))
sys.exit(1 if bad else 0)
