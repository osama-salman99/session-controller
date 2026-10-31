"""Each card learns its session's model and effort from the last real turn.

Read by the same tail-and-awk pass that measures the context, off the last
assistant turn that cost tokens. A tool call inside that turn can name another
model or effort (an agent started on Sonnet at low effort), an empty
placeholder turn can follow it, and a compaction can come after both; none of
them may change what the card says.
Run: python3 tests/test_model_effort.py
"""
import importlib.util
import json
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location('server', os.path.join(HERE, '..', 'server.py'))
server = importlib.util.module_from_spec(spec)
spec.loader.exec_module(server)


def turn(model, effort, tokens, content=None):
    rec = {'type': 'assistant',
           'message': {'model': model, 'content': content or [{'type': 'text', 'text': 'hi'}],
                       'usage': {'input_tokens': tokens, 'output_tokens': 0}}}
    if effort:
        rec['effort'] = effort
        rec['perTurnEffort'] = effort
    return json.dumps(rec, separators=(',', ':'))


def read(lines):
    out = subprocess.run(['awk', server.CTX_AWK], input='\n'.join(lines) + '\n',
                         capture_output=True, text=True, check=True).stdout
    server._CTX_CACHE.clear()
    server._MODEL_CACHE.clear()
    server.store_context({'p': 'st'}, ['@@p'] + out.splitlines())
    return server._MODEL_CACHE.get('p'), server._CTX_CACHE.get('p')


def main():
    agent = [{'type': 'tool_use', 'name': 'Agent',
              'input': {'model': 'sonnet', 'effort': 'low', 'prompt': 'x'}}]
    cases = [
        ('the latest turn wins',
         [turn('claude-opus-5', 'medium', 10), turn('claude-opus-5-5', 'high', 20)],
         ('claude-opus-5-5', 'high'), 20),
        ('a tool call naming another model and effort',
         [turn('claude-opus-5-5', 'xhigh', 30, agent)], ('claude-opus-5-5', 'xhigh'), 30),
        ('an empty placeholder turn after it',
         [turn('claude-opus-5-5', 'max', 40), turn('<synthetic>', None, 0)],
         ('claude-opus-5-5', 'max'), 40),
        ('a compaction after it',
         [turn('claude-fable-5-1', 'high', 50), '{"type":"user","isCompactSummary":true}'],
         ('claude-fable-5-1', 'high'), server.CTX_COMPACTED),
        ('a turn with no effort recorded',
         [turn('claude-haiku-4-5-20251001', None, 60)], ('claude-haiku-4-5-20251001', None), 60),
    ]
    bad = 0
    for name, lines, want, ctx in cases:
        got, cached = read(lines)
        ok = got == want and cached == ('st', ctx)
        bad += not ok
        print(('ok   ' if ok else 'FAIL ') + name + ': ' + repr(got) + ' ' + repr(cached))
    sys.exit(1 if bad else 0)


main()
