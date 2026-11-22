"""A changed row is updated in place: its title, chips and gauge stay the same elements.

A running card's memory changes on every poll, and the page moved a freshly built copy of the
card's insides in each time, so every part of the card was a new element: a phone check coming
back after 10 minutes saw seven titles vanish and come back, and the context
gauge and figure could never count up, since they were never the ones on screen.
This runs the page's own row update (the part of render() that brings a kept row up to date)
in node, on a small stand-in for the page, and checks what stays and what changes.
Run: python3 tests/test_rows_morph.py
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


def take(start):
    i = page.index(start)
    j = page.index('{', i)
    depth = 0
    for k in range(j, len(page)):
        depth += {'{': 1, '}': -1}.get(page[k], 0)
        if depth == 0:
            return page[i:k + 1]


# The update step inside render()'s keep(): the block run when a kept row's drawing changed.
update = take('if (old.dataset.sig !== sig)')
helpers = take('function morph(') if 'function morph(' in page else ''

# Just enough of the page's elements for the update step: children, attributes, text.
DOM = r'''
class N { constructor(t) { this.nodeType = t; this.parentNode = null; }
  get nextSibling() { const p = this.parentNode; if (!p) return null; const k = p.childNodes.indexOf(this); return p.childNodes[k + 1] || null; } }
class T extends N { constructor(v) { super(3); this.nodeValue = v; } }
class E extends N {
  constructor(tag, attrs = {}, kids = []) { super(1); this.tagName = tag.toUpperCase(); this._a = new Map(Object.entries(attrs));
    this.childNodes = []; this.onclick = null; this.dataset = {}; kids.forEach(k => this.appendChild(k)); }
  get attributes() { return [...this._a].map(([name, value]) => ({name, value})); }
  hasAttribute(n) { return this._a.has(n); } getAttribute(n) { return this._a.has(n) ? this._a.get(n) : null; }
  setAttribute(n, v) { this._a.set(n, String(v)); } removeAttribute(n) { this._a.delete(n); }
  get className() { return this.getAttribute('class') || ''; } set className(v) { this.setAttribute('class', v); }
  get title() { return this.getAttribute('title') || ''; } set title(v) { this.setAttribute('title', v); }
  get firstChild() { return this.childNodes[0] || null; }
  _take(c) { if (c.parentNode) c.parentNode.removeChild(c); c.parentNode = this; }
  appendChild(c) { this._take(c); this.childNodes.push(c); return c; }
  insertBefore(c, ref) { if (!ref) return this.appendChild(c); this._take(c); this.childNodes.splice(this.childNodes.indexOf(ref), 0, c); return c; }
  removeChild(c) { this.childNodes.splice(this.childNodes.indexOf(c), 1); c.parentNode = null; return c; }
  replaceChildren(...cs) { this.childNodes.slice().forEach(c => this.removeChild(c)); cs.forEach(c => this.appendChild(c)); }
  get text() { return this.childNodes.map(c => c.nodeType === 3 ? c.nodeValue : c.text).join(''); }
}
const card = (mem, gauge, state, extra) => new E('div', {class: 'row on'}, [
  new E('span', {class: 'dot on'}),
  new E('div', {class: 'meta'}, [new E('div', {class: 'title'}, [new T('Cart fixes')]),
    new E('div', {class: 'facts'}, [new E('span', {class: 'state ' + state}, [new T(state)]), new E('span', {class: 'mem'}, [new T(mem + ' MB')])]
      .concat(extra ? [new E('span', {class: 'squeeze'}, [new T('2x')])] : [])),
    new E('div', {class: 'gauge'}, [new E('i', {style: 'width:' + gauge + '%'})])]),
  new E('button', {class: 'stop'}, [new T('Stop')])]);
const find = (el, cls) => { if (el.nodeType !== 1) return null; if (el.className.split(' ').includes(cls)) return el;
  for (const c of el.childNodes) { const f = find(c, cls); if (f) return f; } return null; };
'''

JS = DOM + helpers + r'''
const out = {};
const old = card(420, 30, 'busy', false); old.dataset.sig = 'a';
const title = find(old, 'title'), titleText = title.firstChild, gauge = find(old, 'gauge').firstChild, btn = find(old, 'stop');
const fresh = card(422, 34, 'idle', true); const sig = 'b';
const act = () => 'stop pressed'; find(fresh, 'stop').onclick = act;
''' + update + r'''
out.sameTitle = find(old, 'title') === title && find(old, 'title').firstChild === titleText;
out.sameGauge = find(old, 'gauge').firstChild === gauge;
out.gaugeWidth = gauge.getAttribute('style');
out.sameButton = find(old, 'stop') === btn;
out.buttonActs = btn.onclick === act;
out.text = old.text;
out.state = find(old, 'state') && find(old, 'state').className;
out.chip = !!find(old, 'squeeze');
// and back: a part that went is taken away
const fresh2 = card(430, 34, 'idle', false);
(() => { const fresh = fresh2, sig = 'c'; ''' + update + r''' })();
out.chipGone = !find(old, 'squeeze');
out.text2 = old.text;
out.sig = old.dataset.sig;
console.log(JSON.stringify(out));
'''

r = subprocess.run(['node', '-e', JS], capture_output=True, text=True)
if r.returncode:
    print('FAIL the row update did not run: ' + r.stderr.strip().splitlines()[-1] if r.stderr.strip() else 'FAIL node failed')
    sys.exit(1)
out = json.loads(r.stdout)
bad = 0


def check(name, ok, got=''):
    global bad
    bad += not ok
    print(('ok   ' if ok else 'FAIL ') + name + ('' if ok else f': {got!r}'))


check('a changed row keeps its title element and its text', out['sameTitle'], out)
check('it keeps its gauge, which takes the new width', out['sameGauge'] and out['gaugeWidth'] == 'width:34%', out)
check('it keeps its button, which acts as the new draw says', out['sameButton'] and out['buttonActs'], out)
check('the new figures and state show', out['text'] == 'Cart fixesidle422 MB2xStop' and out['state'] == 'state idle', out)
check('a part that is new is added', out['chip'], out)
check('a part that went is taken away', out['chipGone'] and out['text2'] == 'Cart fixesidle430 MBStop', out)
check('the row remembers what it drew', out['sig'] == 'c', out['sig'])

body = take('function render(')
check('the count-up runs on the card on screen, not on the copy built off screen',
      'counts.push([row' not in body and 'counts.push([shown' in body)

# The count-up now runs on the figure on screen, so it must never show a number outside its range,
# even when a frame's time is before the start (it was: "-170k of 200k" on a return).
CJS = r'''
const frames = [];
const requestAnimationFrame = f => frames.push(f);
const calm = () => false;
const text = {nodeType: 3, nodeValue: '', isConnected: true};
const row = {querySelector: q => q === '.ctxbig' ? {firstChild: text} : null};
const list = {offsetWidth: 0};
const performance = {now: () => 1000};
''' + take('function countUp(') + r'''
const seen = [];
countUp([[row, 120000, 180000, 200000]]);
for (const now of [990, 400, 1100, 1300, 1500, 2000]) { const f = frames.shift(); if (!f) break; f(now); seen.push(text.nodeValue); }
console.log(JSON.stringify(seen));
'''
r = subprocess.run(['node', '-e', CJS], capture_output=True, text=True)
seen = json.loads(r.stdout) if r.returncode == 0 else [r.stderr[-200:]]
check('the count-up never shows a figure outside where it starts and ends',
      bool(seen) and all(isinstance(v, str) and v.endswith('k') and 120 <= int(v[:-1]) <= 180 for v in seen) and seen[-1] == '180k', seen)
sys.exit(1 if bad else 0)
