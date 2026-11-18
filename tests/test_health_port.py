"""The usage strip asks whichever copy of Health is serving, not always copy a.

Health runs as two copies (8200 and 8205) and Deploy writes the serving one's port to a file
Caddy reads. The page asked 8200 only, so the usage strip vanished whenever copy b served.
Run: python3 tests/test_health_port.py
"""
import importlib.util
import os
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
os.environ.pop('HEALTH_LIMITS_URL', None)
tmp = tempfile.mkdtemp()
port_file = os.path.join(tmp, 'vps-health.port')
os.environ['HEALTH_PORT_FILE'] = port_file
spec = importlib.util.spec_from_file_location('server', os.path.join(HERE, '..', 'server.py'))
server = importlib.util.module_from_spec(spec)
spec.loader.exec_module(server)

bad = 0


def check(name, got, want):
    global bad
    ok = got == want
    bad += not ok
    print(('ok   ' if ok else 'FAIL ') + name + ('' if ok else f': got {got!r}, want {want!r}'))


url = getattr(server, 'health_url', None)
if url is None:
    print('FAIL the server has no health_url(): it always asks copy a on 8200')
    sys.exit(1)
with open(port_file, 'w') as f:
    f.write('8205\n')
check('copy b serving: limits go to 8205', url('/api/limits'), 'http://127.0.0.1:8205/api/limits')
check('copy b serving: the bar script comes from 8205', url('/usage.js'), 'http://127.0.0.1:8205/usage.js')
with open(port_file, 'w') as f:
    f.write('8200')
check('copy a serving: 8200', url('/api/limits'), 'http://127.0.0.1:8200/api/limits')
with open(port_file, 'w') as f:
    f.write('garbage')
check('an unreadable file falls back to 8200', url('/api/limits'), 'http://127.0.0.1:8200/api/limits')
os.remove(port_file)
check('no file falls back to 8200', url('/api/limits'), 'http://127.0.0.1:8200/api/limits')
sys.exit(1 if bad else 0)
