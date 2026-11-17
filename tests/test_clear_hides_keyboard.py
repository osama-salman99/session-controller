"""The search box's x clears the search and, on a touch screen, puts the keyboard away.

The x used to leave the keyboard up on a phone.
With a mouse the cursor stays in the field. Runs the page's own handler in node with a stand-in page.
Run: python3 tests/test_clear_hides_keyboard.py
"""
import json
import os
import re
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
src = open(os.path.join(HERE, '..', 'server.py')).read()
m = re.search(r"document\.getElementById\('clear'\)\.onclick = \(\) => \{.*?\n\};", src, re.S)
if not m:
    print('FAIL the clear button handler is missing')
    sys.exit(1)

js = '''
const results = {};
for (const touch of [true, false]) {
  const q = {value: 'abc', focused: true, blur() { this.focused = false; }, focus() { this.focused = true; }};
  const clear = {};
  let rendered = 0;
  const document = {getElementById: id => id === 'q' ? q : clear};
  const matchMedia = m => ({matches: touch && m.replace(/\\s/g, '') === '(pointer:coarse)'});
  const render = () => { rendered++; };
  const lastSessions = [];
  eval(HANDLER);
  clear.onclick();
  results[touch ? 'touch' : 'mouse'] = {value: q.value, focused: q.focused, rendered};
}
console.log(JSON.stringify(results));
'''.replace('HANDLER', json.dumps(m.group(0)))
out = json.loads(subprocess.run(['node', '-e', js], capture_output=True, text=True, check=True).stdout)

bad = 0


def check(name, ok, got=''):
    global bad
    bad += not ok
    print(('ok   ' if ok else 'FAIL ') + name + ('' if ok else f': {got!r}'))


check('on a touch screen the x clears the search', out['touch']['value'] == '' and out['touch']['rendered'] == 1, out)
check('and puts the keyboard away', out['touch']['focused'] is False, out)
check('with a mouse it clears the search', out['mouse']['value'] == '' and out['mouse']['rendered'] == 1, out)
check('and keeps the cursor in the field', out['mouse']['focused'] is True, out)
sys.exit(1 if bad else 0)
