"""Every route the handlers serve is in the route table, so none can be added without saying who may use it.

Reads server.py's Handler class and collects every path its do_* methods compare against (`path ==
'/x'`, `path in ('/a', '/b')`, `path in SOME_TABLE`, `path.startswith('/x/')`). Each one must be listed
in ROUTES for that method; any other way of looking at the path fails the test until it is taught here.
It also pins the public routes, so making something public is a change somebody has to make on purpose.
Run: python3 tests/test_route_table.py
"""
import ast
import importlib.util
import os
import re
import sys

os.environ.setdefault('LOG_FILE', os.devnull)
HERE = os.path.dirname(os.path.abspath(__file__))
SOURCE = os.path.join(HERE, '..', 'server.py')
spec = importlib.util.spec_from_file_location('server', SOURCE)
server = importlib.util.module_from_spec(spec)
spec.loader.exec_module(server)

# What may be reached without signing in. Adding to this list makes a page public: do it on purpose.
EXPECTED_PUBLIC = {
    ('GET', '/healthz'), ('GET', '/api/version'), ('GET', '/version.json'), ('GET', '/favicon.svg'),
    ('GET', '/brand.css'), ('GET', '/manifest.json'), ('GET', '/sw.js'), ('GET', '/favicon.png'),
    ('GET', '/apple-touch-icon.png'), ('GET', '/icon-192.png'), ('GET', '/icon-512.png'),
    ('GET', '/icon-maskable-512.png'), ('GET', '/startup-dark.png'), ('GET', '/fonts/manrope-v23-latin.woff2'),
}


def constants(node, problems, where):
    """The string values a comparison's other side stands for."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return [node.value]
    if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
        return [v for elt in node.elts for v in constants(elt, problems, where)]
    if isinstance(node, ast.Name) and isinstance(getattr(server, node.id, None), (dict, set, frozenset,
                                                                                   tuple, list)):
        return [v for v in getattr(server, node.id) if isinstance(v, str)]
    problems.append(f'{where}: path compared with {ast.unparse(node)!r}, which this test cannot read')
    return []


def served_routes():
    """[(METHOD, kind, literal)] from Handler's do_* methods; kind is 'exact' or 'prefix'."""
    tree = ast.parse(open(SOURCE).read())
    handler = next(n for n in ast.walk(tree) if isinstance(n, ast.ClassDef) and n.name == 'Handler')
    routes, problems, methods = [], [], []
    for f in handler.body:
        if isinstance(f, ast.Assign) and any(isinstance(t, ast.Name) and t.id.startswith('do_')
                                             for t in f.targets):
            problems.append(f'line {f.lineno}: a do_* method made by assignment; write it out instead')
        if not (isinstance(f, ast.FunctionDef) and f.name.startswith('do_')):
            continue
        method = f.name[3:]
        methods.append(method)
        parents = {c: p for p in ast.walk(f) for c in ast.iter_child_nodes(p)}
        for n in ast.walk(f):
            where = f'{f.name} line {getattr(n, "lineno", "?")}'
            # self.path may only be read to split it: urlparse(self.path)
            if (isinstance(n, ast.Attribute) and n.attr == 'path' and isinstance(n.value, ast.Name)
                    and n.value.id == 'self'):
                up = parents.get(n)
                if not (isinstance(up, ast.Call) and ast.unparse(up.func) == 'urlparse'):
                    problems.append(f'{where}: self.path used as {ast.unparse(up)!r}')
            if not (isinstance(n, ast.Name) and n.id == 'path' and isinstance(n.ctx, ast.Load)):
                continue
            up = parents[n]
            if isinstance(up, ast.Compare) and len(up.ops) == 1:
                other = up.comparators[0] if up.left is n else up.left
                if isinstance(up.ops[0], (ast.Eq, ast.In)):
                    routes += [(method, 'exact', v) for v in constants(other, problems, where)]
                    continue
                if isinstance(up.ops[0], (ast.NotEq, ast.NotIn)):
                    problems.append(f'{where}: a negative path comparison {ast.unparse(up)!r}')
                    continue
            if (isinstance(up, ast.Attribute) and up.attr == 'startswith'
                    and isinstance(parents.get(up), ast.Call)):
                call = parents[up]
                routes += [(method, 'prefix', v) for a in call.args for v in constants(a, problems, where)]
                continue
            if isinstance(up, ast.Subscript) and up.slice is n:
                continue                                      # a lookup after `path in TABLE`
            problems.append(f'{where}: path used as {ast.unparse(up)!r}, which this test cannot read')
    return routes, problems, methods


def main():
    fails = []

    def check(name, cond, detail=''):
        print(('PASS ' if cond else 'FAIL ') + name + ('' if cond else f'\n     {detail}'))
        if not cond:
            fails.append(name)

    routes, problems, methods = served_routes()
    check('every way the handlers look at the path is understood', not problems, '\n     '.join(problems))
    check('the handlers serve some routes', len(routes) >= 10, routes)

    lookup = getattr(server, 'route_privilege', None)
    table = getattr(server, 'ROUTES', None)
    if lookup is None or table is None:
        check('server.py has a route table (ROUTES, route_privilege)', False,
              'missing, so these served routes say nothing about who may use them:\n     '
              + '\n     '.join(f'{m} {p}' for m, _, p in routes))
    else:
        missing = [f'{m} {p}' for m, kind, p in routes
                   if lookup(m, p if kind == 'exact' else p + 'x') is None]
        check('every served route is in the route table', not missing, 'not listed: ' + ', '.join(missing))
        prefixes = [p for m, kind, p in routes if kind == 'prefix']
        served = {(m, p) for m, kind, p in routes if kind == 'exact'}
        stale = [f'{m} {p}' for (m, p) in table
                 if (m, p) not in served and not any(p.startswith(x) for x in prefixes)]
        check('every table entry is served by a handler', not stale, 'nothing serves: ' + ', '.join(stale))
        bad = sorted({v for v in list(table.values()) + [v for _, v in getattr(server, 'ROUTE_PREFIXES', ())]
                      if v != server.PUBLIC and not re.fullmatch(r'session:[a-z0-9-]+', v)})
        check('every route needs session:<action> or is public', not bad, bad)
        public = {k for k, v in table.items() if v == server.PUBLIC}
        check('the public routes are exactly the ones meant to be public', public == EXPECTED_PUBLIC,
              f'added: {sorted(public - EXPECTED_PUBLIC)} removed: {sorted(EXPECTED_PUBLIC - public)}')
        check('public prefixes: none', not [p for p, v in getattr(server, 'ROUTE_PREFIXES', ())
                                            if v == server.PUBLIC])
        orphan = sorted({m for m, _ in table} - set(methods))
        check('every method in the table has a handler', not orphan, orphan)
        for m, p in [('GET', '/no-such-page'), ('PUT', '/api/stop'), ('DELETE', '/'), ('GET', '/api/stop'),
                     ('POST', '/'), ('GET', '/api/sessions/'), ('GET', '/API/sessions')]:
            check(f'an unlisted route is refused: {m} {p}', lookup(m, p) is None, lookup(m, p))

    print('ALL PASS' if not fails else f'{len(fails)} FAILED')
    sys.exit(1 if fails else 0)


if __name__ == '__main__':
    main()
