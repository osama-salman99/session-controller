"""An idle card says Idle once: the pill says it, the time beside it says only how long.

A card used to read "Idle  idle 7h", which says idle twice.
Run: python3 tests/test_idle_once.py
"""
import importlib.util
import json
import os
import re
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location('server', os.path.join(HERE, '..', 'server.py'))
server = importlib.util.module_from_spec(spec)
spec.loader.exec_module(server)

page = server.PAGE
fn = re.search(r'function whenChip\(s\) \{.*?\n\}\n', page, re.S).group(0)
clock = re.search(r"const CLOCK = .*?;\n", page, re.S).group(0)
js = (clock + fn + """
const booting = () => false, stopping = new Set(), esc = x => x;
const ago = t => t;
const out = {};
for (const a of ['7h ago', 'just now', '12m ago']) {
  out[a] = whenChip({live: true, status: 'idle', mtime: a, session_id: 'x'}).replace(/<[^>]*>/g, '');
}
console.log(JSON.stringify(out));
""")
got = json.loads(subprocess.run(['node', '-e', js], capture_output=True, text=True, check=True).stdout)
bad = [a for a, text in got.items() if 'idle' in text.lower()]
print(('FAIL the time chip repeats "idle": ' + json.dumps(got)) if bad else 'ok   the time chip says only how long: ' + json.dumps(got))
sys.exit(1 if bad else 0)
