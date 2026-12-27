"""A session that just compacted shows about what it carries, not a blank bar.

A compaction writes no usage, so the card said only "compacted" until the next
reply. Its record does hold the size of what was kept (postTokens); with the
fixed part every request carries that is close to the next real size. The marker
other code decides on (CTX_COMPACTED) must stay as it was.
Run: python3 tests/test_size_after_compaction.py
"""
import importlib.util
import json
import os
import shutil
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location('server', os.path.join(HERE, '..', 'server.py'))
server = importlib.util.module_from_spec(spec)
spec.loader.exec_module(server)
bad = 0


def check(name, got, want):
    global bad
    ok = got == want
    bad += not ok
    print('ok   ' + name if ok else f'FAIL {name}: got {got!r}, want {want!r}')


def rec(**k):
    return json.dumps(k, separators=(',', ':'))


def turn(tokens, text='hi'):
    return rec(type='assistant', message={'model': 'claude-opus-5-5', 'content': [{'type': 'text', 'text': text}],
               'usage': {'input_tokens': tokens, 'output_tokens': 0}}, timestamp='2026-01-10T00:05:00.120Z')


def boundary(**meta):
    return rec(type='system', subtype='compact_boundary', compactMetadata={'trigger': 'auto', 'preTokens': 170000, **meta})


SUMMARY = rec(type='user', isCompactSummary=True)


def read(*lines):
    out = subprocess.run(['awk', server.CTX_AWK], input='\n'.join(lines) + '\n',
                         capture_output=True, text=True, check=True).stdout
    server.store_context({'p': 'st'}, ['@@p'] + out.splitlines())
    return server._CTX_CACHE['p'][1], getattr(server, '_AFTER_CACHE', {}).get('p')


FIXED = getattr(server, 'CTX_FIXED_PART', 0)
C = server.CTX_COMPACTED
check('just compacted: the marker stays, with about what it carries',
      read(turn(170000), boundary(postTokens=25000), SUMMARY), (C, 25000 + FIXED))
check('the fixed part is counted', FIXED > 0, True)
check('the next reply gives the real size and the estimate goes',
      read(turn(170000), boundary(postTokens=25000), SUMMARY, turn(81000)), (81000, None))
check('a record without a size: only the marker', read(turn(170000), boundary(), SUMMARY), (C, None))
check('the latest compaction counts, not one before it',
      read(boundary(postTokens=40000), SUMMARY, boundary(postTokens=10000), SUMMARY), (C, 10000 + FIXED))
check('an older size is not used for a later record without one',
      read(boundary(postTokens=40000), SUMMARY, boundary(), SUMMARY), (C, None))
check('a chat that quotes a record is not one',
      read(turn(5, boundary(postTokens=99000)), boundary(postTokens=10000), SUMMARY,
           rec(type='user', message={'content': boundary(postTokens=99000)})), (C, 10000 + FIXED))

# The page: run its own two functions.
src = open(os.path.join(HERE, '..', 'server.py'), encoding='utf-8').read()
a, b = src.index('function ctxTone('), src.index('// Rebuilt from the server')
js = "const SQUEEZE='<svg></svg>';\n" + src[a:b].replace('\\u00a0', ' ') + """
console.log(JSON.stringify([ctxHero(-1,200000,80000), ctxGauge(-1,200000,true,80000), ctxHero(-1,200000,null),
  ctxGauge(-1,200000,true,null), ctxGauge(81000,200000,true,null), ctxGauge(-1,200000,false,80000)]));"""
if shutil.which('node'):
    h, g, h0, g0, g1, gs = json.loads(subprocess.run(['node', '-e', js], capture_output=True, text=True, check=True).stdout)
    check('the card says about how much, of how much', '~80k' in h and 'of 200k' in h, True)
    check('its bar is filled to there, marked as an estimate', 'width:40.0%' in g and 'about' in g and 'none' not in g, True)
    check('a stopped short row gets the same bar', 'width:40.0%' in gs and 'none' not in gs, True)
    check('with no size it still says compacted, with an empty bar', 'compacted</div>' in h0 and 'width:0.0%' in g0, True)
    check('a real size is not marked as an estimate', 'about' in g1, False)

print('PASS' if not bad else f'{bad} FAILED')
sys.exit(1 if bad else 0)
