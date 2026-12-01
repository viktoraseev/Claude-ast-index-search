"""Compare the CLI's explicit PEERDIR projection of local ya.make files."""

from pathlib import Path
from collections import defaultdict
import hashlib
import json
import re
import shutil
import subprocess

from common import ToolError, stable_id

FEATURE = 'module:arc-explicit-graph'
ROUTE_FEATURE = 'module-route:arc-explicit-graph'
UNUSED_FEATURE = 'unused-deps:arc-strict-edges'
SUBJECT = 'explicit-peerdir'
REASON = ('independent ya.make inventory and literal PEERDIR declarations; '
          'JSON and text CLI module listing and forward/reverse edges')
ROUTE_REASON = ('independent simple paths over literal PEERDIR edges, shortest routes, '
                'all unreachable pairs, kind filters and CLI limits')
TARGET_ROUTE_REASON = 'executed route matrix for every module in the exact literal Arc graph'
UNUSED_REASON = 'independent literal PEERDIR identities and strict-mode usage accounting'
DESCRIPTORS = "path='ya.make' OR path LIKE '%/ya.make'"
TOKEN = re.compile(r"""#[^\n]*|"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|[()]|[^()\s#'"]+""")


def descriptor_rows(state):
    return state.execute(f'SELECT * FROM file_inventory WHERE {DESCRIPTORS} ORDER BY path')


def applicable(state):
    return state.execute(f'SELECT 1 FROM file_inventory WHERE ({DESCRIPTORS}) LIMIT 1').fetchone() is not None


def route_origins(state, root):
    prefix = repository_prefix(root)
    return sorted({(prefix / Path(row['path']).parent).as_posix()
                   for row in descriptor_rows(state)} - {'.'})


def plan(state, root):
    if applicable(state):
        names = route_origins(state, root)
        with state:
            state.execute('INSERT OR REPLACE INTO coverage VALUES (?,?,?)',
                          (FEATURE, 'implemented', REASON))
            state.execute('INSERT OR IGNORE INTO checks(id,feature,subject) VALUES (?,?,?)',
                          (stable_id({'feature': FEATURE, 'subject': SUBJECT}), FEATURE, SUBJECT))
            if names:
                from module_contracts import arc_primary_scope
                if arc_primary_scope(state):
                    state.execute('INSERT OR REPLACE INTO coverage VALUES (?,?,?)',
                                  ('module-route', 'implemented', TARGET_ROUTE_REASON))
                for feature, reason in ((ROUTE_FEATURE, ROUTE_REASON), (UNUSED_FEATURE, UNUSED_REASON)):
                    state.execute('INSERT OR REPLACE INTO coverage VALUES (?,?,?)',
                                  (feature, 'implemented', reason))
                    state.executemany('INSERT OR IGNORE INTO checks(id,feature,subject) VALUES (?,?,?)',
                                      ((stable_id({'feature': feature, 'subject': name}),
                                        feature, name) for name in names))


def pending_target_route(state):
    planned = state.execute("SELECT reason FROM coverage WHERE feature='module-route'").fetchone()
    if planned is not None and planned[0] == TARGET_ROUTE_REASON:
        return state.execute("SELECT * FROM checks WHERE feature=? AND status='pending' ORDER BY subject LIMIT 1",
                             (ROUTE_FEATURE,)).fetchone()


def verify_target_routes(fixture, modules):
    from audit import Unsupported

    proved = set()
    for origin in sorted(modules):
        case_id = stable_id({'feature': ROUTE_FEATURE, 'subject': origin})
        row = fixture.state.execute('SELECT * FROM checks WHERE id=?', (case_id,)).fetchone()
        if row is None:
            with fixture.state:
                fixture.state.execute('INSERT INTO checks(id,feature,subject) VALUES (?,?,?)',
                                      (case_id, ROUTE_FEATURE, origin))
            row = fixture.state.execute('SELECT * FROM checks WHERE id=?', (case_id,)).fetchone()
        if row['status'] != 'complete':
            # A standalone replay starts without the child verdicts.
            fixture.evaluate(row)
            row = fixture.state.execute('SELECT * FROM checks WHERE id=?', (case_id,)).fetchone()
        if row['feature'] != ROUTE_FEATURE or row['subject'] != origin or row['verdict'] != 'pass' or row['error']:
            raise Unsupported('Arc route matrix has unresolved module checks')
        expected = json.loads(row['expected_json'] or '{}')
        actual = json.loads(row['actual_json'] or '{}')
        diff = json.loads(row['diff_json'] or '{}')
        if expected.get('source') != ROUTE_REASON or actual.get('pairs') != len(modules) + 2 \
                or diff != {'missing': [], 'unexpected': []}:
            raise Unsupported('Arc route result does not prove all module pairs')
        proved.add((origin, actual['pairs']))
    expected = {(origin, len(modules) + 2) for origin in modules}
    return {'source': TARGET_ROUTE_REASON, 'modules': len(modules)}, {'modules': len(proved)}, expected, proved


def literal_peers(source):
    depth = 0
    collecting = pending = False
    for match in TOKEN.finditer(source):
        token = match[0]
        if token.startswith('#'):
            continue
        if token == '(':
            collecting = pending and depth == 0
            depth += 1
        elif token == ')':
            depth -= 1
            collecting = False
        elif collecting and depth == 1:
            yield token.rstrip(',').strip("'\"")
        pending = depth == 0 and token == 'PEERDIR'


def repository_prefix(root):
    arc = shutil.which('arc')
    if arc:
        result = subprocess.run([arc, 'root'], cwd=root, capture_output=True, text=True, timeout=10)
        if result.returncode == 0:
            repository = Path(result.stdout.strip())
            if not repository.is_absolute() or not root.is_relative_to(repository.resolve()):
                raise ToolError('Arc did not identify a parent of the exact target')
            return root.relative_to(repository.resolve())
    return Path('.')


def load_graph(fixture):
    from audit import Unsupported, complete_items
    from module_contracts import MAX_BYTES, MAX_MODULES

    root = fixture.root
    prefix = repository_prefix(root)
    modules, declared = {}, {}
    for row in descriptor_rows(fixture.state):
        if row['kind'] != 'file' or row['size'] > MAX_BYTES or len(modules) >= MAX_MODULES:
            raise Unsupported('ya.make inventory exceeds the explicit graph scope')
        relative = Path(row['path'])
        module = (prefix / relative.parent).as_posix()
        if module == '.':
            continue
        path = root / relative
        if path.is_symlink():
            raise ToolError('ya.make changed after inventory')
        with path.open('rb') as source:
            data = source.read(MAX_BYTES + 1)
        if len(data) > MAX_BYTES or hashlib.sha256(data).hexdigest() != row['sha256']:
            raise ToolError('ya.make changed while reading PEERDIR')
        modules[module] = relative.parent.as_posix()
        try:
            declared[module] = set(literal_peers(data.decode('utf-8')))
        except UnicodeDecodeError as error:
            raise Unsupported('ya.make descriptor is not UTF-8') from error

    listing = fixture.cli('module', '', '--limit', str(MAX_MODULES + 1))
    items = complete_items(listing, 'items')
    actual_modules = {item['name']: (item['path'] or '.') for item in items}
    if actual_modules != modules or len(items) != len(modules):
        raise Unsupported('literal ya.make module inventory differs from CLI selection')

    edges = {(origin, target) for origin, targets in declared.items() for target in targets
             if target in modules}
    return modules, edges


def verify(fixture):
    from audit import Unsupported, complete_items
    from module_contracts import edge_rows, module_rows

    modules, edges = load_graph(fixture)
    expected = {('deps', a, b, 'peerdir') for a, b in edges}
    expected.update(('dependents', b, a, 'peerdir') for a, b in edges)
    actual = set()
    expected_text = {(command, source, name, modules[name], kind)
                     for command, source, name, kind in expected}
    actual_text, expected_envelopes, actual_envelopes = set(), set(), set()
    absent = '__audit_absent_arc_module__'
    while absent in modules:
        absent += '_'
    for name in [absent, *sorted(modules)]:
        for command in ('deps', 'dependents'):
            output = fixture.cli(command, name)
            items = complete_items(output, 'items')
            if output.get('empty_reason') in {'no_index', 'not_indexed'}:
                raise Unsupported('CLI dependency graph does not cover the selected ya.make module')
            count = sum(key[:2] == (command, name) for key in expected)
            reason = None if count else ('missing_module' if name == absent else
                                        'no_dependencies' if command == 'deps' else 'no_dependents')
            expected_envelopes.add((command, name, 'envelope', 2, name, count, reason))
            actual_envelopes.add((command, name, 'envelope', output.get('schema_version'),
                                  output.get('module'), output.get('count'), output.get('empty_reason')))
            keys = {(command, name, item['name'], item['kind']) for item in items}
            if len(keys) != len(items) or any(item['path'] and item['name'] in modules
                                             and item['path'] != modules[item['name']] for item in items):
                raise Unsupported('invalid CLI dependency identities for literal ya.make graph')
            actual.update(keys)
            text_rows = edge_rows(fixture.text_cli(command, name), command)
            text_keys = {(command, name, target, path or '.', kind) for target, path, kind in text_rows}
            if len(text_keys) != len(text_rows):
                raise Unsupported('duplicate rendered dependency identities for literal ya.make graph')
            actual_text.update(text_keys)
    selectors = {'', '%', '_', 'missing%module'}
    selectors.update(modules)
    selectors.update(name.upper() for name in modules)
    selector_failures = []
    expected_pages, actual_pages, actual_text_pages = set(), set(), set()
    ordered = sorted(modules.items())
    for query in sorted(selectors):
        pattern = re.compile(re.escape(query).replace('%', '.*').replace('_', '.'),
                             re.IGNORECASE | re.ASCII | re.DOTALL)
        matches = [(name, path) for name, path in ordered if pattern.search(name)]
        for limit in (0, 1, len(modules) + 1):
            output = fixture.cli('module', query, '--limit', str(limit))
            items = [(item['name'], item['path'] or '.') for item in output['items']]
            pagination = dict(total=len(matches), returned=len(matches[:limit]),
                              truncated=len(matches) > limit, limit=limit)
            key = ('module', query, str(limit), 'ordered-page')
            expected_pages.add(key)
            if (items == matches[:limit] and output.get('pagination') == pagination
                    and output.get('pattern') == query
                    and output.get('empty_reason') == (None if matches else 'no_matches')):
                actual_pages.add(key)
            else:
                selector_failures.append(('json', query, limit))
            text = fixture.text_cli('module', query, '--limit', str(limit))
            if [(name, path or '.') for name, path in module_rows(text)] == matches[:limit]:
                actual_text_pages.add(('text', *key))
            else:
                selector_failures.append(('text', query, limit))
    return ({'source': REASON, 'edges': sorted(expected), 'text_edges': len(expected_text),
             'selector_pages': len(expected_pages)},
            {'edges': sorted(actual), 'text_edges': len(actual_text), 'selector_failures': selector_failures},
            expected | expected_text | expected_envelopes | expected_pages | {('text', *key) for key in expected_pages},
            actual | actual_text | actual_envelopes | actual_pages | actual_text_pages)


def project_primary(result, feature):
    """Reuse the executed literal graph matrix for one public command."""
    _, _, expected, actual = result

    def select(keys):
        return {key for key in keys if (key[1] if key[0] == 'text' else key[0]) == feature}

    expected, actual = select(expected), select(actual)
    if not expected:
        raise ToolError('Arc command has no executed matrix rows')
    return {'source': REASON, 'command': feature, 'rows': len(expected)}, {'rows': len(actual)}, expected, actual


def verify_unused(fixture, modules, edges, origin):
    from audit import Unsupported, complete_items

    expected = {(target, modules[target], 'peerdir') for start, target in edges if start == origin}
    output = fixture.cli('unused-deps', origin, '--strict', timeout=1800)
    items = complete_items(output)
    actual = {(item['name'], item['path'], item['kind']) for item in items}
    if output.get('empty_reason') in {'no_index', 'not_indexed', 'missing_module'}:
        raise Unsupported('strict unused-deps does not cover the selected ya.make module')
    summary = dict(unused=0, exported=0, used=0, total=len(items),
                   direct=0, transitive=0, xml=0, resources=0)
    consistent = True
    for item in items:
        usage = item['usage']
        direct = usage.get('direct')
        if type(direct) is not int or direct < 0:
            consistent = False
            continue
        category = 'direct' if direct else 'unused'
        summary[category] += 1
        consistent &= item['category'] == category and all(
            usage.get(key) == 0 for key in ('transitive', 'xml', 'resources'))
    summary['used'] = summary['direct']
    expected.add(('strict-accounting', True))
    actual.add(('strict-accounting', consistent and len(items) == len(actual)
                and output.get('module') == origin and output.get('count') == len(items)
                and output.get('empty_reason') == (None if items else 'no_dependencies')
                and output.get('summary') == summary))
    bounds = java_import_bounds(fixture, modules, {target for start, target in edges if start == origin}, origin)
    usages = {item['name']: item['usage'].get('direct') for item in items}
    for target, bound in bounds.items():
        expected.add(('java-import-lower-bound', target, bound))
        observed = usages.get(target)
        actual.add(('java-import-lower-bound', target, min(observed, bound) if type(observed) is int else None))
    return {'source': UNUSED_REASON}, {'module': origin, 'items': len(items)}, expected, actual


def java_import_bounds(fixture, modules, targets, origin):
    """Prove positive usage for unique public types reached by single-type imports."""
    from java_structure import structure_server

    if not targets:
        return {}
    if fixture._arc_java_sources is None:
        files = defaultdict(list)
        declarations = {}
        owners = {Path(path): name for name, path in modules.items()}
        for count, (file,) in enumerate(fixture.state.execute(
                "SELECT path FROM file_inventory WHERE extension='.java' AND kind='file' ORDER BY path")):
            if count >= 100000:
                raise ToolError('Java file ownership exceeds the Arc import evidence cap')
            path = Path(file)
            owner = next((owners[parent] for parent in path.parents if parent in owners), None)
            if owner is not None:
                files[owner].append(file)
            for entry in fixture.structure(file):
                qualified = entry.get('qualified_name')
                if not entry.get('top_level') or not qualified:
                    continue
                if len(declarations) >= 100000 and qualified not in declarations:
                    raise ToolError('Java type ownership exceeds the Arc import evidence cap')
                declarations[qualified] = None if qualified in declarations else (
                    owner, entry['name'], entry.get('public_api') is True)
        fixture._arc_java_sources = files, declarations
    files, declarations = fixture._arc_java_sources
    names = defaultdict(set)
    server = structure_server(fixture.database.parent)
    for file in files.get(origin, ()):
        document = server.read(fixture.root / file, document=True)
        for imported in set(document['imports']) - set(document['static_imports']):
            if declaration := declarations.get(imported):
                target, name, public = declaration
                if public and target in targets:
                    names[target].add(name)
    return {target: len(imports) for target, imports in names.items()}


def verify_routes(fixture, modules, edges, origin):
    from audit import Unsupported
    from module_contracts import MAX_PATHS

    if origin not in modules:
        raise Unsupported('planned Arc route origin is outside the literal PEERDIR inventory')
    neighbors = {name: [] for name in modules}
    for start, end in sorted(edges):
        neighbors[start].append(end)
    pending = [(origin, ())]
    by_target = {}
    route_count = 0
    while pending:
        current, path = pending.pop()
        for target in neighbors[current]:
            if target == origin or target in path:
                continue
            route = (*path, target)
            by_target.setdefault(target, []).append(route)
            pending.append((target, route))
            route_count += 1
            if route_count > MAX_PATHS:
                raise Unsupported('all literal PEERDIR routes from one module exceed the evidence cap')
    unreachable = sorted(set(modules) - by_target.keys() - {origin})
    if unreachable:
        by_target[unreachable[0]] = []
    by_target[origin] = [(origin,)] if (origin, origin) in edges else []
    route_count += len(by_target[origin])
    absent = '__audit_absent_arc_module__'
    while absent in modules:
        absent += '_'
    by_target[absent] = []

    expected, actual = set(), set()
    for target, routes in sorted(by_target.items()):
        routes.sort(key=lambda route: (len(route), route))
        empty_reason = None if routes else ('missing_module_to' if target == absent else
                                           'self' if target == origin else 'unreachable')
        shortest = [route for route in routes if len(route) == len(routes[0])]
        filtered_reason = 'self' if target == origin else 'kind_filter' if routes else empty_reason
        full_cap = len(routes) + 1
        cases = [
            ('all', ('--all', '--max-paths', str(full_cap)), routes, len(routes), False, empty_reason),
            ('shortest', (), shortest, int(bool(shortest)), False, empty_reason),
            ('api', ('--via-kind', 'api'), [], 0, False, filtered_reason),
            ('implementation', ('--via-kind', 'implementation'), [], 0, False, filtered_reason),
        ]
        if len(routes) > 1:
            cases.append(('limited', ('--all', '--max-paths', '1'), routes, 1, True, None))
        if routes:
            cases.append(('zero-paths', ('--all', '--max-paths', '0'), [], 0, True, 'truncated_max_paths'))
        for depth in (0, 1, 2):
            limited = [route for route in routes if len(route) <= depth]
            depth_reason = None if limited else (empty_reason or 'unreachable')
            cases.append((f'depth-{depth}', ('--all', '--max-depth', str(depth),
                                            '--max-paths', str(full_cap)),
                          limited, len(limited), False, depth_reason))
        for mode, flags, candidates, count, bounded, reason in cases:
            default_depth = () if '--max-depth' in flags else ('--max-depth', str(len(modules)))
            result = fixture.cli('module-route', '--from', origin, '--to', target, *default_depth, *flags)
            actual_paths = result.get('paths')
            if not isinstance(actual_paths, list):
                raise Unsupported('invalid literal PEERDIR route response')
            key = target, mode
            expected.add((*key, 'envelope', origin, target, count, bounded,
                          'max_paths' if bounded else None, reason))
            actual.add((*key, 'envelope', result.get('from'), result.get('to'),
                        result.get('count'), result.get('truncated'),
                        result.get('truncation_reason'), result.get('empty_reason')))
            expected.add((*key, 'length', count))
            actual.add((*key, 'length', len(actual_paths)))
            ordered = mode == 'all' or mode.startswith('depth-')
            for index, route in enumerate(actual_paths):
                current = origin
                seen = []
                for hop in route['hops']:
                    if hop['from'] != current or hop['kind'] != 'peerdir':
                        raise Unsupported('invalid edge in CLI literal PEERDIR path')
                    current = hop['to']
                    seen.append(current)
                if current != target or route['length'] != len(seen):
                    raise Unsupported('invalid CLI literal PEERDIR path length or destination')
                path = tuple(seen)
                actual.add((*key, 'path', index, path if ordered else path in candidates))
            for index, route in enumerate(candidates[:count]):
                expected.add((*key, 'path', index, route if ordered else True))
    absent_pairs = [(absent, origin, 'missing_module_from')]
    absent_pairs.extend((origin, target, 'unreachable') for target in unreachable[1:])
    for start, target, reason in absent_pairs:
        result = fixture.cli('module-route', '--from', start, '--to', target,
                             '--max-depth', str(len(modules)))
        expected.add(('empty-route', start, target, 0, False, None, reason, True))
        actual.add(('empty-route', result.get('from'), result.get('to'), result.get('count'),
                    result.get('truncated'), result.get('truncation_reason'), result.get('empty_reason'),
                    result.get('paths') == []))
    return ({'source': ROUTE_REASON, 'simple_paths': route_count},
            {'pairs': len(by_target) + len(absent_pairs)}, expected, actual)
