"""The keyboard's search key puts the keyboard away and keeps the search.

The list already narrows
as you type, so the key only has to get the keyboard out of the way. A word still being composed
(Japanese, Chinese input) is left alone, and Esc still clears the search first.
Runs the page's own handler in node with a stand-in page.
Run: python3 tests/test_search_key_hides_keyboard.py
"""
import json
import os
import re
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
src = open(os.path.join(HERE, '..', 'server.py')).read()
m = re.search(r"document\.getElementById\('q'\)\.onkeydown = e => \{.*?\n\};", src, re.S)
if not m:
    print('FAIL the search box key handler is missing')
    sys.exit(1)

js = '''
const results = {};
for (const [name, key, composing] of [['search key', 'Enter', false], ['composing', 'Enter', true],
                                      ['esc', 'Escape', false], ['letter', 'a', false]]) {
  const q = {value: 'home', focused: true, blur() { this.focused = false; }, focus() { this.focused = true; }};
  let rendered = 0, prevented = false;
  const document = {getElementById: id => q};
  const render = () => { rendered++; };
  const lastSessions = [];
  eval(HANDLER);
  q.onkeydown({key, isComposing: composing, target: q, preventDefault() { prevented = true; }, stopPropagation() {}});
  results[name] = {value: q.value, focused: q.focused, rendered, prevented};
}
console.log(JSON.stringify(results));
'''.replace('HANDLER', json.dumps(m.group(0)))
out = json.loads(subprocess.run(['node', '-e', js], capture_output=True, text=True, check=True).stdout)

bad = 0


def check(name, ok, got=''):
    global bad
    bad += not ok
    print(('ok   ' if ok else 'FAIL ') + name + ('' if ok else f': {got!r}'))


k = out['search key']
check('the search key puts the keyboard away', k['focused'] is False, k)
check('and keeps what was searched', k['value'] == 'home', k)
check('mid-composition the key is left to the keyboard', out['composing']['focused'] is True, out['composing'])
check('Esc still clears the search first', out['esc']['value'] == '' and out['esc']['focused'] is True, out['esc'])
check('typing a letter keeps the keyboard up', out['letter']['focused'] is True, out['letter'])
sys.exit(1 if bad else 0)
