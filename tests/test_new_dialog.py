"""A name that cannot start keeps the New dialog open and says why; a refused one comes back.

Start with an empty name closed the dialog and then toasted "A new session needs a name"; a name
already taken or with a character the server refuses closed it too, and the typed name was gone.
Runs the page's own askNew() and its Start and Enter handlers in node with stub elements.
Run: python3 tests/test_new_dialog.py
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
i = page.index('const TITLE_OK')
j = page.index('async function stopAll(')
code = page[i:j]
js = r"""
const out = {toasts: [], posts: []};
function el(id) {
  const e = {id, value: '', hidden: false, textContent: '', attrs: {}, open: false, returnValue: '', listeners: {},
    setAttribute(k, v) { this.attrs[k] = v; }, removeAttribute(k) { delete this.attrs[k]; },
    focus() {}, addEventListener(t, f) { (this.listeners[t] = this.listeners[t] || []).push(f); },
    classList: {add() {}, remove() {}, contains() { return false; }}};
  return e;
}
const els = {newdlg: el('newdlg'), newtitle: el('newtitle'), newok: el('newok'), new: el('new'), q: el('q')};
els.newerr = el('newerr'); els.newerr.hidden = true;
globalThis.window = {}; globalThis.Event = class { constructor(t) { this.type = t; } };
globalThis.document = {getElementById: id => els[id] || (els[id] = el(id))};
let busy = false; const checkStill = () => {};
let lastSessions = [{title: 'Cart polish'}];
const toast = (t, bad) => out.toasts.push([t, !!bad]);
const render = () => {}, refresh = () => {};
let reply = {ok: true, message: 'Starting'};
const post = async (path, body) => { out.posts.push(body.title); return reply; };
function openModal(d) { d.open = true; d.listeners = {}; }
function closeModal(d, v) { if (!d.open) return; d.open = false; d.returnValue = v; (d.listeners.close || []).forEach(f => f()); }
""" + code + r"""
const press = how => {
  const e = {key: 'Enter', isComposing: false, defaultPrevented: false, preventDefault() { this.defaultPrevented = true; }};
  if (how === 'enter') els.newtitle.onkeydown(e); else (els.newok.onclick || (() => closeModal(els.newdlg, 'ok')))(e);
  // A click on the form's Start button that was not stopped submits the form, which closes it.
  if (how === 'click' && !e.defaultPrevented) closeModal(els.newdlg, 'ok');
};
const tick = () => new Promise(r => setTimeout(r, 0));
const tryName = async (name, how) => {
  const before = out.toasts.length, posted = out.posts.length;
  const done = askNew(); els.newtitle.value = name; press(how); await tick(); await tick();
  const r = {open: els.newdlg.open, err: els.newerr.hidden ? '' : els.newerr.textContent, value: els.newtitle.value,
    posted: out.posts.length > posted, toasts: out.toasts.slice(before).map(t => t[0])};
  if (els.newdlg.open) closeModal(els.newdlg, 'cancel');
  await done; return r;
};
(async () => {
  out.empty = await tryName('', 'click');
  out.taken = await tryName('Cart polish', 'enter');
  out.invalid = await tryName('Bad: name!', 'click');
  reply = {ok: false, message: 'Memory is full.'};
  out.refused = await tryName('Fresh idea', 'click');
  askNew(); out.reopened = els.newtitle.value; closeModal(els.newdlg, 'cancel');
  reply = {ok: true, message: 'Starting'};
  out.good = await tryName('Fresh idea', 'enter');
  askNew(); out.afterGood = els.newtitle.value; closeModal(els.newdlg, 'cancel');
  console.log(JSON.stringify(out));
})();
"""
res = subprocess.run(['node', '-e', js], capture_output=True, text=True)
if res.returncode:
    print('FAIL page code did not run: ' + res.stderr[:600])
    sys.exit(1)
out = json.loads(res.stdout)
bad = []
for name in ('empty', 'taken', 'invalid'):
    o = out[name]
    if not o['open']:
        bad.append(f'{name}: Start closed the dialog (the typed name is gone; toasts {o["toasts"]})')
    if not o['err']:
        bad.append(f'{name}: no reason shown in the dialog')
    if o['posted']:
        bad.append(f'{name}: sent to the server anyway')
if not out['refused']['posted'] or out['refused']['open']:
    bad.append(f'a good name was not started ({out["refused"]})')
if out['reopened'] != 'Fresh idea':
    bad.append(f'a name the server refused is gone when New is pressed again (field holds {out["reopened"]!r})')
if not out['good']['posted'] or out['afterGood']:
    bad.append(f'after a start that worked the next New is not empty ({out["afterGood"]!r})')
if bad:
    print('FAIL\n  ' + '\n  '.join(bad))
    sys.exit(1)
print('ok: a name that cannot start keeps the dialog open and says why; a refused name comes back')
