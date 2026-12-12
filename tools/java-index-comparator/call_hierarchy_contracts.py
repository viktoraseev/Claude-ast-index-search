"""Direct Java method-owner callers against position-bound live MCP evidence.

The name-only CLI unions same-name declarations, so the oracle must query
every source declaration with that name, not choose its first overload.
Source anchors schedule queries and normalize owner identities; native rows
never supply expected edges. Deep traversal has separate pending contracts.
"""
from pathlib import Path
from itertools import islice
from urllib.parse import unquote, urlparse
import json
import re
import subprocess
import time

from common import McpRemoteError, McpRequestTimeout, ToolError, canonical_json, file_sha256, is_archive_member_path, stable_id
from java_structure import structure_server

FEATURE = 'call-tree:mcp-direct-callers'
FEATURES = {FEATURE}
REASON = ('live MCP direct Java caller owners; union of same-name JDK source method/constructor/accessor '
          'anchors; exact selected-member references normalize overridden-method families and generated accessors; '
          'supplement field-initializer and recursive owners omitted by hierarchy views; '
          'not virtual-family, deep traversal or attached-root equivalence')
CALLABLE_KINDS = {'method', 'constructor', 'accessor'}
MAX_CALLERS = 100000
TYPE_REFERENCE_SOURCE = ('construction syntax matched against exact MCP type references for classes '
                         'and records with explicit canonical constructors')
SOURCE_CONSTRUCTION = 'javac-selected explicit constructor inside an MCP-confirmed declaring type'
DELEGATION_SOURCE = 'explicit this(...) syntax bound to a distinct source overload by positional MCP definition'
SUPER_SOURCE = 'super constructor syntax bound by positional MCP definition of the extends type'
ENUM_SOURCE = 'enum constant creation syntax confirmed by exact MCP constant definitions'


class UnsupportedHierarchy(ToolError):
    pass


class ReferenceCollectionCap(UnsupportedHierarchy):
    pass


class ReferenceSelectionMismatch(UnsupportedHierarchy):
    pass


SCHEMA = '''
CREATE TABLE IF NOT EXISTS call_hierarchy_anchors(
 name TEXT NOT NULL,path TEXT NOT NULL,line INTEGER NOT NULL,
 column INTEGER NOT NULL,kind TEXT NOT NULL,
 PRIMARY KEY(name,path,line,column,kind)
);
CREATE INDEX IF NOT EXISTS call_hierarchy_anchor_name ON call_hierarchy_anchors(name);
CREATE INDEX IF NOT EXISTS call_hierarchy_anchor_path ON call_hierarchy_anchors(path);
CREATE TABLE IF NOT EXISTS call_hierarchy_usage_anchors(
 name TEXT NOT NULL,path TEXT NOT NULL,line INTEGER NOT NULL,column INTEGER NOT NULL,
 PRIMARY KEY(name,path,line,column)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS call_hierarchy_usage_path ON call_hierarchy_usage_anchors(path);
CREATE TABLE IF NOT EXISTS call_hierarchy_shared_accessor_probes(check_id TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS call_hierarchy_planned_sources(
 path TEXT PRIMARY KEY, sha256 TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS call_hierarchy_source_scopes(
 check_id TEXT NOT NULL,path TEXT NOT NULL,line INTEGER NOT NULL,column INTEGER NOT NULL,
 status TEXT NOT NULL,reason TEXT NOT NULL,
 PRIMARY KEY(check_id,path,line,column)
);
CREATE TABLE IF NOT EXISTS call_hierarchy_constructor_proofs(
 check_id TEXT NOT NULL,path TEXT NOT NULL,line INTEGER NOT NULL,name TEXT NOT NULL,
 proof_json TEXT NOT NULL, PRIMARY KEY(check_id,path,line,name)
);
CREATE TABLE IF NOT EXISTS call_hierarchy_method_proofs(
 check_id TEXT NOT NULL,path TEXT NOT NULL,line INTEGER NOT NULL,name TEXT NOT NULL,
 proof_json TEXT NOT NULL, PRIMARY KEY(check_id,path,line,name)
);
CREATE TABLE IF NOT EXISTS call_hierarchy_jdk_conflicts(
 check_id TEXT NOT NULL,path TEXT NOT NULL,caller_line INTEGER NOT NULL,caller_name TEXT NOT NULL,
 source_sha256 TEXT NOT NULL, bindings_json TEXT NOT NULL,
 PRIMARY KEY(check_id,path,caller_line,caller_name)
);
'''


def plan_methods(state, root, source_files, structure, *, schedule_checks=True):
    """File-sized parsing and disk-backed identity inventory, idempotent on resume."""
    for source in source_files:
        path = source['path']
        fingerprint = source.get('sha256')
        if fingerprint is not None and state.execute(
            'SELECT 1 FROM call_hierarchy_planned_sources WHERE path=? AND sha256=?',
            (path, fingerprint),
        ).fetchone():
            continue
        entries = structure(path)
        with state:
            state.execute('DELETE FROM call_hierarchy_anchors WHERE path=?', (path,))
            state.execute('DELETE FROM call_hierarchy_usage_anchors WHERE path=?', (path,))
            state.executemany('INSERT OR IGNORE INTO call_hierarchy_anchors VALUES (?,?,?,?,?)',
                ((entry['name'], path, entry['line'], entry['column'], entry['kind'])
                 for entry in entries if entry['kind'] in CALLABLE_KINDS))
            state.executemany('INSERT OR IGNORE INTO call_hierarchy_usage_anchors VALUES (?,?,?,?)',
                ((name, path, entry['line'], entry['column'])
                 for entry in entries if entry['kind'] == 'usage'
                 for name in (entry['name'], entry.get('constructor_type')) if name))
            if fingerprint is not None:
                state.execute('INSERT OR REPLACE INTO call_hierarchy_planned_sources VALUES (?,?)',
                              (path, fingerprint))
            else:
                state.execute('DELETE FROM call_hierarchy_planned_sources WHERE path=?', (path,))
    with state:
        state.execute('INSERT OR REPLACE INTO coverage VALUES (?,?,?)', (FEATURE, 'implemented', REASON))
        if not schedule_checks:
            return
        for row in state.execute('SELECT DISTINCT name FROM call_hierarchy_anchors ORDER BY name'):
            name = row[0]
            state.execute('INSERT OR IGNORE INTO checks(id,feature,subject) VALUES (?,?,?)',
                (stable_id({'feature': FEATURE, 'subject': name}), FEATURE, name))


def relative(file, root):
    if not isinstance(file, str):
        raise UnsupportedHierarchy('call hierarchy location lacks a path')
    if is_archive_member_path(file):
        raise UnsupportedHierarchy('call hierarchy location belongs to a library archive')
    path = Path(file)
    path = path if path.is_absolute() else root / path
    path = path.resolve()
    if not path.is_relative_to(root):
        raise UnsupportedHierarchy('call hierarchy project scope escaped target root')
    return path.relative_to(root).as_posix()


def owner(fixture, node):
    path = relative(node.get('file'), fixture.root)
    if not path.endswith('.java'):
        return None
    if not isinstance(node.get('line'), int) or isinstance(node['line'], bool) or node['line'] < 1:
        raise UnsupportedHierarchy('invalid MCP caller declaration line')
    entries = fixture.structure(path)
    candidates = [entry for entry in entries if entry['kind'] in CALLABLE_KINDS
                  and entry['line'] == node['line']]
    identities = {(path, entry['line'], entry['name']) for entry in candidates}
    if len(identities) != 1:
        # The public name/line CLI deliberately unions same-name overloads;
        # distinct methods sharing a line still need an exact column anchor.
        identities = {(path, entry['line'], entry['name']) for entry in candidates
                      if entry['column'] == node.get('column')}
    if len(identities) != 1:
        raise UnsupportedHierarchy('MCP caller owner has missing or ambiguous source declaration anchor')
    return next(iter(identities))


def native_callers(fixture, check):
    """Bound stdout on disk and in memory; never print project data to session."""
    directory = fixture.database.parent / 'call-hierarchy'
    directory.mkdir(exist_ok=True)
    output = directory / (check['id'] + '.stdout.log')
    command, environment = fixture.native_command('call-tree', check['subject'],
        '--depth', '1', '--limit', str(MAX_CALLERS + 1), '--in-file', '.java')
    started = time.perf_counter()
    try:
        with output.open('wb') as stdout, output.with_suffix('.stderr.log').open('wb') as stderr:
            completed = subprocess.run(command, cwd=fixture.root, env=environment,
                                       stdout=stdout, stderr=stderr, timeout=120)
    finally:
        fixture.metrics.record('cli.call-tree.depth1', time.perf_counter() - started)
    if completed.returncode:
        raise ToolError('native call hierarchy failed; inspect private command logs')
    actual = set()
    with output.open(encoding='utf-8') as stream:
        header = stream.readline(1024 * 1024)
        seed = stream.readline(1024 * 1024)
        if header != f"Call tree for '{check['subject']}':\n" or seed != f"  {check['subject']}\n":
            raise UnsupportedHierarchy('unrecognized native call hierarchy header')
        for count in range(MAX_CALLERS + 1):
            line = stream.readline(1024 * 1024)
            if not line:
                break
            if count == MAX_CALLERS or not line.endswith('\n'):
                raise UnsupportedHierarchy('native call hierarchy exceeded bounded direct-caller contract')
            match = re.fullmatch(r'    ← (.+) \((.+):(\d+)\)\n', line)
            if match is None:
                raise UnsupportedHierarchy('unrecognized native direct-caller row')
            path = relative(match[2], fixture.root)
            if path.endswith('.java'):
                actual.add((path, int(match[3]), match[1]))
    return actual


def accessor_response(fixture, check, anchor, page, probes=None):
    """An implicit getter has no method declaration token in source.

    Resolve a real source usage through MCP, and accept only its exact
    component anchor. A missing anchor remains unsupported, never empty truth.
    """
    fixture._accessor_reference_anchors = {}
    target = anchor['path'], anchor['line'], anchor['column']
    positions = fixture.state.execute('''SELECT path,line,column FROM call_hierarchy_usage_anchors
        WHERE name=? ORDER BY path,line,column''', (anchor['name'],))
    for count, (path, line, column) in enumerate(positions):
        if count >= MAX_CALLERS:
            raise UnsupportedHierarchy('implicit accessor alias search exceeded bounded contract')
        position = path, line, column
        if probes is not None and position in probes:
            identity, recorded_page = probes[position]
            if identity != target:
                continue
            stored = fixture.state.execute('SELECT response_json FROM pages WHERE check_id=? AND page=?',
                                           (check['id'], recorded_page)).fetchone()
            fixture._accessor_reference_anchors = {(anchor['name'], *target): position}
            return json.loads(stored[0]), page
        request = dict(project_path=str(fixture.root), file=path, line=line, column=column,
                       direction='callers', depth=1, scope='project_files', includeGenerated=True)
        try:
            response = fixture.client.call('ide_call_hierarchy', request)
        except McpRemoteError as error:
            # InvocationOracle durably captures the remote failure. An error
            # is not a negative result; only a successful exact anchor binds.
            if probes is not None and error.kind == 'tool' and isinstance(error.response, dict) \
                    and error.response.get('content') == [
                        {'type': 'text', 'text': 'No method/function found at position'}]:
                probes[position] = None, None
            continue
        fixture.oracle_store.page(check['id'], page, 'ide_call_hierarchy', request, response)
        page += 1
        selected = response.get('element', {}) if isinstance(response, dict) else {}
        selected_file = selected.get('file')
        if not isinstance(selected_file, str):
            raise UnsupportedHierarchy('MCP accessor alias response lacks a declaration path')
        selected_path = Path(selected_file)
        selected_path = (selected_path if selected_path.is_absolute() else fixture.root / selected_path).resolve()
        cacheable = probes is not None and not any(response.get(flag) for flag in
            ('stale', 'truncated', 'hasMore', 'nextCursor', 'incomplete'))
        if not selected_path.is_relative_to(fixture.root):
            if cacheable:
                probes[position] = None, page - 1
            continue
        identity = selected_path.relative_to(fixture.root).as_posix(), selected.get('line'), selected.get('column')
        if cacheable:
            probes[position] = identity, page - 1
        if identity == target:
            fixture._accessor_reference_anchors = {
                (anchor['name'], anchor['path'], anchor['line'], anchor['column']): (path, line, column)}
            return response, page
    raise UnsupportedHierarchy('implicit accessor has no successful exact MCP usage anchor')


def selected_references(fixture, check, request, anchor, resolved_kinds, *, partition_paths=None):
    """Exhaust the exact references for one positional declaration."""
    page = fixture.state.execute('SELECT coalesce(max(page)+1,0) FROM pages WHERE check_id=?',
                                 (check['id'],)).fetchone()[0]

    def reference_pages(initial):
        nonlocal page
        arguments, cursors, collected = initial, set(), []
        while True:
            try:
                response = fixture.client.call('ide_find_references', arguments)
            except McpRemoteError as error:
                raise UnsupportedHierarchy('MCP selected-callable reference request failed') from error
            fixture.oracle_store.page(check['id'], page, 'ide_find_references', arguments, response)
            page += 1
            if not isinstance(response, dict) or any(response.get(flag) for flag in ('stale', 'incomplete')):
                raise UnsupportedHierarchy('incomplete MCP component references')
            if arguments is initial:
                resolved = response.get('resolvedSymbol', {})
                if not isinstance(resolved, dict) or resolved.get('kind') not in resolved_kinds \
                        or resolved.get('name') != anchor['name'] \
                        or relative(resolved.get('file'), fixture.root) != anchor['path'] \
                        or resolved.get('line') != anchor['line']:
                    raise ReferenceSelectionMismatch('selected references resolved a different declaration')
            usages = response.get('usages', response.get('references'))
            if not isinstance(usages, list) or any(not isinstance(usage, dict) for usage in usages):
                raise UnsupportedHierarchy('unknown MCP component reference shape')
            if response.get('truncated'):
                raise ReferenceCollectionCap('MCP selected-callable references reached collection cap')
            collected.extend(usages)
            if len(collected) > MAX_CALLERS:
                raise UnsupportedHierarchy('component references exceed bounded contract')
            cursor = response.get('nextCursor')
            if response.get('hasMore') and not cursor:
                raise UnsupportedHierarchy('component references require a missing cursor')
            if not cursor:
                if response.get('totalIsExact') is not True:
                    raise UnsupportedHierarchy('component reference total is not exact')
                if response.get('totalCount', len(collected)) != len(collected):
                    raise UnsupportedHierarchy('component reference pages do not match the exact total')
                return collected
            if not isinstance(cursor, str) or cursor in cursors or len(cursors) >= MAX_CALLERS:
                raise UnsupportedHierarchy('component reference pagination is invalid or unbounded')
            cursors.add(cursor)
            arguments = dict(project_path=str(fixture.root), pageSize=500, cursor=cursor)

    def partition(names):
        try:
            usages = reference_pages({**request, 'paths': ['**/' + name for name in names]})
        except (ReferenceCollectionCap, McpRequestTimeout):
            if len(names) == 1:
                raise
            middle = len(names) // 2
            yield from partition(names[:middle])
            yield from partition(names[middle:])
            return
        allowed = set(names)
        for usage in usages:
            path = relative(usage.get('file'), fixture.root)
            if Path(path).name not in allowed:
                raise UnsupportedHierarchy('MCP reference partition escaped its requested Java filenames')
            if fixture.state.execute('SELECT 1 FROM file_inventory WHERE path=?', (path,)).fetchone() is None:
                raise UnsupportedHierarchy('MCP reference partition returned an uninventoried Java source')
            yield usage

    try:
        yield from reference_pages(request)
    except (ReferenceCollectionCap, McpRequestTimeout):
        # A truncated cursor describes only the collected prefix. Use
        # the independent inventory to cover files absent from that prefix.
        paths = partition_paths if partition_paths is not None else fixture.state.execute(
            "SELECT path FROM file_inventory WHERE extension='.java' ORDER BY path")
        found = False
        while group := list(islice(paths, 128)):
            names = sorted({Path(row[0]).name for row in group})
            if any(any(character in name for character in '*?[]{}\\') for name in names):
                raise UnsupportedHierarchy('MCP reference partition cannot represent a Java filename')
            found = True
            yield from partition(names)
        if not found:
            raise


def invocation_owner(path, line, entries):
    if not isinstance(line, int) or isinstance(line, bool) or line < 1:
        raise UnsupportedHierarchy('invalid component usage line')
    for kinds in (CALLABLE_KINDS, {'property', 'constant'}, {'class', 'enum'}):
        candidates = [entry for entry in entries if entry['kind'] in kinds
                      and entry['line'] <= line <= entry['end_line']]
        if candidates:
            break
    if not candidates:
        raise UnsupportedHierarchy('accessor reference has no callable source owner')
    span = min(entry['end_line'] - entry['line'] for entry in candidates)
    identities = {(path, entry['line'], entry['name']) for entry in candidates
                  if entry['end_line'] - entry['line'] == span}
    if len(identities) != 1:
        raise UnsupportedHierarchy('accessor reference has ambiguous callable source owner')
    return identities.pop()


def callable_reference_owners(fixture, check, anchor, contradictions=None, *, method_column=None):
    """Normalize selected-callable references using independent JDK invocation syntax."""
    constructor = anchor['kind'] == 'constructor'
    method = anchor['kind'] == 'method'
    usage_anchor = getattr(fixture, '_accessor_reference_anchors', {}).get(
        (anchor['name'], anchor['path'], anchor['line'], anchor['column']))
    reference_path, reference_line, reference_column = usage_anchor or (anchor['path'], anchor['line'], anchor['column'])
    if method_column is not None:
        reference_column = method_column
    syntax_kinds = {'constructor_call', 'constructor_reference'} if constructor else {'call', 'method_reference'}
    resolved_kinds = ({'constructor'} if constructor else {'method', 'abstract method'} if method else
                      {'method', 'record component'} if usage_anchor else {'record component'})
    request = dict(project_path=str(fixture.root), file=reference_path, line=reference_line,
                   column=reference_column, scope='project_files', includeGenerated=not (constructor or method), pageSize=500)
    declaration = next((entry for entry in fixture.structure(anchor['path'])
                        if entry['kind'] == 'constructor' and entry['name'] == anchor['name']
                        and (entry['line'], entry['column']) == (anchor['line'], anchor['column'])), None) \
        if contradictions is not None else None
    owners = set()
    for usage in selected_references(fixture, check, request, anchor, resolved_kinds):
        reference_type = usage.get('type')
        path = relative(usage.get('file'), fixture.root)
        if not path.endswith('.java'):
            continue
        entries = fixture.structure(path)
        if reference_type == 'IMPORT':
            if any(entry['kind'] == 'import' and entry['name'] == anchor['name']
                   and (entry['line'], entry['column']) == (usage.get('line'), usage.get('column'))
                   for entry in entries):
                continue
            raise UnsupportedHierarchy('MCP import reference lacks an exact Java import anchor')
        if reference_type in {'REFERENCE', 'VARIABLE'}:
            if reference_type == 'REFERENCE' and any(
                entry['kind'] in {'documentation_reference', 'junit_method_source'}
                and entry['name'] == anchor['name']
                and (entry['line'], entry['column']) == (usage.get('line'), usage.get('column'))
                for entry in entries
            ):
                continue
            reference_aliases = {entry.get('usage_kind') for entry in entries if entry['kind'] == 'usage'
                                 and entry.get('usage_kind') == ('constructor_reference' if constructor else 'method_reference')
                                 and entry['name'] == anchor['name']
                                 and entry.get('reference_line') == usage.get('line')
                                 and entry.get('reference_column') == usage.get('column')}
            positional_syntax = {entry.get('usage_kind') for entry in entries if entry['kind'] == 'usage'
                                 and entry['line'] == usage.get('line') and entry['column'] == usage.get('column')}
            # Component searches may include a constructor argument or pattern
            # binding whose local name differs from the component's name.
            if positional_syntax == {'value'} and not reference_aliases \
                    and (reference_type == 'REFERENCE' or anchor['kind'] == 'accessor'):
                continue
            if reference_type == 'VARIABLE':
                raise UnsupportedHierarchy('component variable reference lacks exact value syntax')
            syntax = {entry.get('usage_kind') for entry in entries if entry['kind'] == 'usage'
                      and (constructor or entry['name'] == anchor['name']) and entry['line'] == usage.get('line')
                      and entry['column'] == usage.get('column')}
            if reference_aliases:
                syntax = reference_aliases
            if not syntax or not syntax <= syntax_kinds:
                raise UnsupportedHierarchy('component reference lacks exact independent syntax classification')
        elif reference_type not in {'METHOD_CALL', 'METHOD_REFERENCE'}:
            # Component field reads do not call the generated getter.
            if usage.get('type') in {'READ', 'WRITE', 'READ_WRITE'}:
                continue
            raise UnsupportedHierarchy('unknown component reference semantics')
        caller = invocation_owner(path, usage.get('line'), entries)
        if declaration is not None:
            caret = usage.get('line'), usage.get('column')
            creations = [entry for entry in entries if entry.get('usage_kind') == 'constructor_call'
                         and entry['name'] == anchor['name'] and (entry['line'], entry['column']) == caret]
            if creations and all(not accepts_source_arity(declaration, entry) for entry in creations):
                contradictions.setdefault(caller, set()).add(caret)
                continue
        owners.add(caller)
        if len(owners) > MAX_CALLERS:
            raise UnsupportedHierarchy('selected-callable owner union exceeds bounded contract')
    return owners


def hierarchy_omits_source_owners(fixture, anchor, field_owners=None):
    """Schedule exact references for field initializers and self-recursion.

    Hierarchy views can omit these owners. Independent syntax, rather than
    native edges or a failed comparison, determines the supplemental query.
    """
    name = anchor['name']
    has_field_owner = field_owners.get(name) if field_owners is not None else None
    if has_field_owner is True:
        return True
    if has_field_owner is False:
        positions = fixture.state.execute('''SELECT DISTINCT path,line FROM call_hierarchy_usage_anchors
            WHERE name=? AND path=? ORDER BY line''', (name, anchor['path']))
    else:
        positions = fixture.state.execute('''SELECT DISTINCT path,line FROM call_hierarchy_usage_anchors
            WHERE name=? ORDER BY path,line''', (name,))
    previous_path = None
    spans = []
    for count, (path, line) in enumerate(positions):
        if count >= MAX_CALLERS:
            raise UnsupportedHierarchy('hierarchy owner inventory exceeded bounded contract')
        if path != previous_path:
            spans = [(entry['line'], entry['end_line'], entry['kind'] in {'property', 'constant'})
                     for entry in fixture.structure(path)
                     if (has_field_owner is None and entry['kind'] in {'property', 'constant'})
                     or (path == anchor['path'] and entry['kind'] == 'method'
                         and entry['line'] == anchor['line'] and entry['name'] == anchor['name'])]
            previous_path = path
        for start, end, field in spans:
            if start <= line <= end:
                if field and field_owners is not None:
                    field_owners[name] = True
                return True
    if field_owners is not None:
        field_owners[name] = False
    return False


def hierarchy_owner_has_call(fixture, identity, name):
    path, line, declared = identity
    entries = fixture.structure(path)
    end = max(entry['end_line'] for entry in entries
              if entry['kind'] in CALLABLE_KINDS
              and entry['line'] == line and entry['name'] == declared)
    return any(entry.get('usage_kind') in {'call', 'method_reference'}
               and entry['name'] == name and line <= entry['line'] <= end
               for entry in entries)


def anchor_owners(fixture, check, anchor, *, exact_member=False, pending_methods=None,
                  accessor_probes=None, field_owners=None):
    """Bind one callable declaration; never union another same-name member."""
    expected = set()
    queries = fixture.state.execute(
        'SELECT coalesce(max(page)+1,0) FROM pages WHERE check_id=?',
        (check['id'],)).fetchone()[0]
    request = dict(project_path=str(fixture.root), file=anchor['path'], line=anchor['line'],
                   column=anchor['column'], direction='callers', depth=1,
                   scope='project_files', includeGenerated=anchor['kind'] == 'accessor')
    if anchor['kind'] == 'accessor':
        try:
            response, queries = accessor_response(fixture, check, anchor, queries, accessor_probes)
        except UnsupportedHierarchy:
            expected.update(callable_reference_owners(fixture, check, anchor))
            if len(expected) > MAX_CALLERS:
                raise UnsupportedHierarchy('MCP caller union exceeds bounded contract')
            return expected, False
    else:
        response = fixture.client.call('ide_call_hierarchy', request)
        fixture.oracle_store.page(check['id'], queries, 'ide_call_hierarchy', request, response)
        queries += 1
    if not isinstance(response, dict) or not isinstance(response.get('calls'), list) \
            or not isinstance(response.get('element'), dict):
        raise UnsupportedHierarchy('unrecognized MCP call hierarchy response')
    if any(response.get(flag) for flag in ('stale', 'truncated', 'hasMore', 'nextCursor', 'incomplete')):
        raise UnsupportedHierarchy('MCP call hierarchy response is incomplete')
    selected = response['element']
    same_line = fixture.state.execute('SELECT column FROM call_hierarchy_anchors '
                                     'WHERE path=? AND line=? AND name=? LIMIT 2',
                                     (anchor['path'], anchor['line'], anchor['name'])).fetchall()
    if relative(selected.get('file'), fixture.root) != anchor['path'] or selected.get('line') != anchor['line']:
        # A caret on a method name in an enum constant body can select
        # the enum constructor. Confirm the original declaration before
        # using references from an alternate caret.
        if anchor['kind'] == 'method' and len(same_line) == 1:
            with (fixture.root / anchor['path']).open(encoding='utf-8') as source:
                declaration = next(islice(source, anchor['line'] - 1, None), '')
            column = len(declaration) - len(declaration.lstrip()) + 1
            if 0 < column < anchor['column']:
                retry = {**request, 'column': column}
                response = fixture.client.call('ide_call_hierarchy', retry)
                fixture.oracle_store.page(check['id'], queries, 'ide_call_hierarchy', retry, response)
                if isinstance(response, dict) and isinstance(response.get('calls'), list) \
                        and len(response['calls']) <= MAX_CALLERS \
                        and not any(response.get(flag) for flag in ('stale', 'truncated', 'hasMore', 'nextCursor', 'incomplete')):
                    selected = response.get('element')
                    if isinstance(selected, dict) and relative(selected.get('file'), fixture.root) == anchor['path'] \
                            and (selected.get('line'), selected.get('column')) == (anchor['line'], anchor['column']):
                        try:
                            references = callable_reference_owners(fixture, check, anchor, method_column=column)
                        except ReferenceSelectionMismatch:
                            # The hierarchy and references tools can interpret the
                            # same caret differently. Validate the declaration caret too.
                            try:
                                references = callable_reference_owners(fixture, check, anchor)
                            except ReferenceSelectionMismatch:
                                if pending_methods is None:
                                    raise
                                pending_methods.append((anchor, False))
                                return set(), False
                        return references, False
        raise UnsupportedHierarchy('MCP selected a different call hierarchy declaration')
    if len(same_line) > 1 and selected.get('column') != anchor['column']:
        raise UnsupportedHierarchy('same-line callable selection requires exact MCP column')
    if len(response['calls']) > MAX_CALLERS:
        raise UnsupportedHierarchy('MCP direct callers exceed bounded contract')
    narrow_override = anchor['kind'] == 'method' and any(
        entry['kind'] == 'method' and entry['name'] == anchor['name']
        and entry['line'] == anchor['line'] and entry['column'] == anchor['column']
        and entry.get('overrides') is True for entry in fixture.structure(anchor['path']))
    needs_reference_proof = False
    for node in response['calls']:
        if not isinstance(node, dict) or node.get('children'):
            raise UnsupportedHierarchy('MCP direct caller node has unknown/deeper shape')
        identity = owner(fixture, node)
        if identity is not None and not (narrow_override or exact_member):
            if anchor['kind'] == 'method' and not hierarchy_owner_has_call(fixture, identity, anchor['name']):
                needs_reference_proof = True
            else:
                expected.add(identity)
        if len(expected) > MAX_CALLERS:
            raise UnsupportedHierarchy('MCP caller union exceeds bounded contract')
    if anchor['kind'] in {'constructor', 'accessor'} or narrow_override or exact_member or needs_reference_proof \
            or hierarchy_omits_source_owners(fixture, anchor, field_owners):
        contradictions = {} if anchor['kind'] == 'constructor' else None
        references = callable_reference_owners(fixture, check, anchor, contradictions)
        if contradictions:
            expected.difference_update(contradicted_constructor_callers(fixture, anchor, contradictions))
        expected.update(references)
        if len(expected) > MAX_CALLERS:
            raise UnsupportedHierarchy('MCP caller union exceeds bounded contract')
        queries = fixture.state.execute('SELECT count(*) FROM pages WHERE check_id=?',
                                        (check['id'],)).fetchone()[0]
    elif pending_methods is not None and anchor['kind'] == 'method':
        pending_methods.append((anchor, True))
    return expected, narrow_override


def uncovered_method_sites(fixture, name, known, candidates=None):
    """Yield independently parsed method sites outside the caller evidence."""
    if candidates is None:
        paths = fixture.state.execute('''SELECT DISTINCT path FROM call_hierarchy_usage_anchors
            WHERE name=? ORDER BY path''', (name,))
    else:
        paths = ((path,) for path in sorted({owner[0] for owner in candidates}))
    for count, (path,) in enumerate(paths):
        if count >= MAX_CALLERS:
            raise UnsupportedHierarchy('method caller source inventory exceeded bounded contract')
        entries = fixture.structure(path)
        for site in entries:
            if site.get('usage_kind') not in {'call', 'method_reference'} or site['name'] != name:
                continue
            try:
                caller = invocation_owner(path, site['line'], entries)
            except UnsupportedHierarchy:
                caller = None
            if caller not in known and (candidates is None or caller in candidates):
                yield path, site, caller


def method_position_owners(fixture, check, known, candidates=None):
    """Bind individual call sites omitted from both incoming searches."""
    name = check['subject']
    declarations = {(path, line, column): kind for path, line, column, kind in fixture.state.execute(
        "SELECT path,line,column,kind FROM call_hierarchy_anchors "
        "WHERE name=? AND kind IN ('method','accessor')", (name,))}
    if not declarations:
        return set()
    page = fixture.state.execute('SELECT coalesce(max(page)+1,0) FROM pages WHERE check_id=?',
                                 (check['id'],)).fetchone()[0]
    unbound = {}
    for count, (path, site, caller) in enumerate(uncovered_method_sites(fixture, name, known, candidates)):
        if count >= MAX_CALLERS:
            raise UnsupportedHierarchy('method definition probes exceed bounded contract')
        if caller is None:
            continue
        request = dict(project_path=str(fixture.root), file=path, line=site['line'],
                       column=site['column'], language='Java')
        try:
            response = fixture.client.call('ide_find_definition', request)
        except McpRemoteError:
            continue
        fixture.oracle_store.page(check['id'], page, 'ide_find_definition', request, response)
        page += 1
        if not isinstance(response, dict) or any(response.get(flag) for flag in ('stale', 'truncated', 'incomplete')):
            continue
        file = response.get('file')
        if not isinstance(file, str) or is_archive_member_path(file):
            continue
        location = (fixture.root / file).resolve()
        if not location.is_relative_to(fixture.root):
            continue
        target = location.relative_to(fixture.root).as_posix(), response.get('line'), response.get('column')
        symbol = response.get('symbolName')
        if (target[0], target[1], symbol) == caller:
            # Definition lookup can return the enclosing declaration even
            # when a same-named call uses a different receiver.
            unbound.setdefault(path, {})[site['line'], site['column']] = caller
        elif symbol == name and all(type(value) is int for value in target[1:]) and target in declarations:
            # An implicit record accessor takes no arguments. IntelliJ can
            # return its component for a generated builder setter of the same name.
            if declarations[target] == 'accessor' and site.get('arguments', 0) != 0:
                continue
            known.add(caller)
            if len(known) > MAX_CALLERS:
                raise UnsupportedHierarchy('MCP caller union exceeds bounded contract')
        elif target[0].endswith('.java') and (entries := fixture.structure(target[0])) and not any(
            entry['kind'] in CALLABLE_KINDS and entry.get('name') == symbol
            and (entry.get('line'), entry.get('column')) == target[1:]
            for entry in entries
        ):
            # A position in the project can point at a usage or another
            # non-callable location. It does not disprove the native edge.
            unbound.setdefault(path, {})[site['line'], site['column']] = caller
    attribute = getattr(fixture, 'javac_source_methods', None)
    if attribute and unbound:
        dependency_roots = fixture.java_dependency_source_roots()
        for path, positions in unbound.items():
            remaining = {position: caller for position, caller in positions.items() if caller not in known}
            if not remaining:
                continue
            for binding in attribute(path, remaining):
                position = binding['line'], binding['column']
                if position not in remaining or binding['name'] != name:
                    continue
                if 'platform_module' in binding or 'classpath_archive' in binding:
                    positions.pop(position, None)
                    continue
                uri = urlparse(binding['file'])
                if uri.scheme != 'file' or uri.netloc:
                    continue
                target = Path(unquote(uri.path)).resolve()
                if not target.is_relative_to(fixture.root):
                    if any(target.is_relative_to(root) for root in dependency_roots):
                        # The compiler selected an attached declaration outside
                        # the project scope of these Index MCP caller checks.
                        positions.pop(position, None)
                    continue
                relative = target.relative_to(fixture.root).as_posix()
                first, last = tuple(binding['first']), tuple(binding['last'])
                matches = [(line, column) for file, line, column in declarations
                           if relative == file and first <= (line, column) <= last]
                if len(matches) == 1:
                    caller = remaining[position]
                    if caller not in known:
                        with fixture.state:
                            fixture.state.execute(
                                'INSERT OR IGNORE INTO call_hierarchy_method_proofs VALUES (?,?,?,?,?)',
                                (check['id'], *caller, canonical_json({
                                    'site': [path, *position],
                                    'declaration': [relative, *matches[0]],
                                    'javac_binding': binding,
                                })),
                            )
                    known.add(caller)
                    if len(known) > MAX_CALLERS:
                        raise UnsupportedHierarchy('MCP caller union exceeds bounded contract')
    return {caller for positions in unbound.values() for caller in positions.values()} - known


def constructor_usage(entry, name):
    """Include lexical super aliases without claiming resolved constructor edges."""
    return (entry['kind'] == 'usage'
            and name in (entry['name'], entry.get('constructor_type'))
            and entry.get('usage_kind') in {'constructor_call', 'constructor_reference'})


def contradicted_constructor_callers(fixture, anchor, contradictions):
    """Discard an incoming owner only when every candidate call site contradicts arity."""
    name = anchor['name']
    for caller, rejected in contradictions.items():
        path, owner_line, owner_name = caller
        entries = fixture.structure(path)
        declarations = [entry for entry in entries if entry['kind'] in CALLABLE_KINDS | {'property', 'constant', 'class', 'enum'}
                        and entry['line'] == owner_line and entry['name'] == owner_name]
        if len(declarations) != 1:
            continue
        span = declarations[0]['end_line']
        sites = {(entry['line'], entry['column']) for entry in entries
                 if (constructor_usage(entry, name)
                     or (entry.get('usage_kind') == 'constructor_call' and entry['name'] == 'this'))
                 and owner_line <= entry['line'] <= span}
        if sites and sites <= rejected:
            yield caller


def constructor_has_cross_file_sites(fixture, anchor):
    """Local PSI references alone cannot establish project-wide source scope."""
    paths = fixture.state.execute('''SELECT DISTINCT path FROM call_hierarchy_usage_anchors
        WHERE name=? AND path!=? ORDER BY path''', (anchor['name'], anchor['path']))
    for count, (path,) in enumerate(paths):
        if count >= MAX_CALLERS:
            raise UnsupportedHierarchy('constructor source scope inventory exceeded bounded contract')
        if any(constructor_usage(entry, anchor['name'])
               for entry in fixture.structure(path)):
            return True
    return False


def constructor_source_scope(fixture, check, anchor):
    """A positional PSI anchor does not establish that its class is searchable.

    Some IDE source roots permit parsing a constructor and finding local
    references while full-name lookup cannot resolve its class. Keep that
    uncertainty separate from captured caller truth; partial equality must
    never authorize a native pass.
    """
    entries = fixture.structure(anchor['path'])
    declarations = [entry for entry in entries if entry['kind'] == 'constructor'
                    and entry['name'] == anchor['name'] and entry['line'] == anchor['line']
                    and entry['column'] == anchor['column']]
    qualified = declarations[0].get('qualified_name') if len(declarations) == 1 else None
    enclosing = qualified.rsplit('.', 1)[0] if qualified and '.' in qualified else None
    owners = [entry for entry in entries if entry['kind'] in {'class', 'enum'}
              and enclosing is not None and entry.get('qualified_name') == enclosing
              and entry['line'] <= anchor['line'] <= entry['end_line']]
    return type_source_scope(fixture, check, anchor['path'], anchor, owners, 'constructor')


def constructor_has_lexical_type(fixture, anchor):
    # The independent JDK parser omits qualified names for types declared
    # under a block, method or anonymous class. Their constructors cannot
    # be called by name from another source file.
    entries = fixture.structure(anchor['path'])
    declaration = any(entry['kind'] == 'constructor' and entry['name'] == anchor['name']
                      and entry['line'] == anchor['line'] and entry['column'] == anchor['column']
                      and not entry.get('qualified_name') for entry in entries)
    return declaration and any(entry['kind'] in {'class', 'enum'} and entry['name'] == anchor['name']
               and not entry.get('qualified_name') and entry['line'] <= anchor['line'] <= entry['end_line']
               and (entry['line'] < anchor['line'] or entry['column'] < anchor['column'])
               for entry in entries)


def type_source_scope(fixture, check, source_path, location, owners, role):
    """Record exact full-name scope separately from hierarchy/reference truth."""
    confirmed = False
    reason = f'independent {role} has no unique fully qualified declaring type'
    if len(owners) == 1:
        owner = owners[0]
        request = dict(project_path=str(fixture.root), language='Java', symbol=owner['qualified_name'])
        try:
            response = fixture.client.call('ide_find_definition', request)
        except McpRemoteError:
            # InvocationOracle persists the diagnostic in oracle_failures.
            # A remote failure is neither absence truth nor a native mismatch.
            reason = f'full-name MCP {role} source scope lookup failed; private oracle diagnostic'
        else:
            page = fixture.state.execute('SELECT coalesce(max(page)+1,0) FROM pages WHERE check_id=?',
                                         (check['id'],)).fetchone()[0]
            fixture.oracle_store.page(check['id'], page, 'ide_find_definition', request, response)
            reason = 'full-name MCP lookup did not bind the independent declaring type'
            if isinstance(response, dict) and isinstance(response.get('file'), str) \
                    and not any(response.get(flag) for flag in ('stale', 'truncated', 'incomplete')):
                path = Path(response['file'])
                path = (path if path.is_absolute() else fixture.root / path).resolve()
                confirmed = (path == (fixture.root / source_path).resolve()
                             and response.get('line') == owner['line']
                             and response.get('symbolName') == owner['name'])
                if confirmed:
                    reason = 'MCP full-name declaring-type identity; not complete caller-file scope proof'
    with fixture.state:
        fixture.state.execute('INSERT OR REPLACE INTO call_hierarchy_source_scopes VALUES (?,?,?,?,?,?)',
                              (check['id'], source_path, location['line'], location['column'],
                               'confirmed' if confirmed else 'unresolved', reason))
    return confirmed


def constructor_caller_source_scopes(fixture, check, anchor, owners, inspected):
    """Some cross-file callers do not establish scope for every caller file.

    Independently inventoried constructor syntax in an unreported file needs
    a searchable enclosing type. Type-only mentions do not schedule probes.
    These diagnostics never supply or remove expected/native caller edges.
    """
    reported_paths = {owner[0] for owner in owners}
    paths = fixture.state.execute('''SELECT DISTINCT path FROM call_hierarchy_usage_anchors
        WHERE name=? AND path!=? ORDER BY path''', (anchor['name'], anchor['path']))
    confirmed, probes = True, 0
    for count, (path,) in enumerate(paths):
        if count >= MAX_CALLERS:
            raise UnsupportedHierarchy('constructor caller source scope inventory exceeded bounded contract')
        if path in reported_paths:
            continue
        if path in inspected:
            file_confirmed, site_count = inspected[path]
            probes += site_count
            if probes > MAX_CALLERS:
                raise UnsupportedHierarchy('constructor caller source scope probes exceeded bounded contract')
            confirmed = file_confirmed and confirmed
            continue
        entries = fixture.structure(path)
        seen = set()
        file_confirmed = True
        for entry in entries:
            if not constructor_usage(entry, anchor['name']):
                continue
            candidates = [owner for owner in entries if owner['kind'] in {'class', 'enum', 'interface'}
                          and owner.get('qualified_name')
                          and owner['line'] <= entry['line'] <= owner['end_line']]
            if candidates:
                span = min(owner['end_line'] - owner['line'] for owner in candidates)
                candidates = [owner for owner in candidates if owner['end_line'] - owner['line'] == span]
            location = candidates[0] if len(candidates) == 1 else entry
            key = (location['line'], location['column'])
            if key in seen:
                continue
            seen.add(key)
            probes += 1
            if probes > MAX_CALLERS:
                raise UnsupportedHierarchy('constructor caller source scope probes exceeded bounded contract')
            if not type_source_scope(fixture, check, path, location, candidates, 'caller'):
                file_confirmed = False
        inspected[path] = file_confirmed, len(seen)
        confirmed = file_confirmed and confirmed
    return confirmed


def caller_query_count(state, check_id):
    return state.execute(
        "SELECT count(*) FROM pages WHERE check_id=? AND tool IN ('ide_call_hierarchy','ide_find_references')",
        (check_id,)).fetchone()[0]


def record_jdk_conflicts(fixture, check, missing):
    """Save independent caller evidence while retaining both comparison sets."""
    remaining = 16
    for path, line, caller in sorted(missing):
        entries = fixture.structure(path)
        sites = []
        owner = (path, line, caller)
        for entry in entries:
            if entry.get('usage_kind') not in {'call', 'method_reference'} or entry['name'] != check['subject']:
                continue
            try:
                if invocation_owner(path, entry['line'], entries) == owner:
                    sites.append(entry)
            except UnsupportedHierarchy:
                # An ambiguous site could belong to this caller.
                sites = []
                break
        if not sites or any(site['usage_kind'] != 'call' for site in sites):
            continue
        if len(sites) > remaining:
            break
        source = fixture.root / path
        fingerprint = file_sha256(source)
        server = structure_server(fixture.database.parent)
        bindings = []
        for site in sites:
            remaining -= 1
            proof = server.jdk_invocation(source, site['line'], site['column'])
            if proof is None or proof.get('method') != check['subject']:
                break
            bindings.append({'line': site['line'], 'column': site['column'], **proof})
        if len(bindings) == len(sites) and file_sha256(source) == fingerprint:
            fixture.state.execute(
                "INSERT OR REPLACE INTO call_hierarchy_jdk_conflicts VALUES (?,?,?,?,?,?)",
                (check['id'], *owner, fingerprint, canonical_json(bindings)))


def constructor_delegation_owners(fixture, check, known):
    """Recover explicit this(...) callers omitted from incoming MCP searches."""
    name = check['subject']
    paths = fixture.state.execute('''SELECT DISTINCT path FROM call_hierarchy_anchors
        WHERE name=? AND kind='constructor' ORDER BY path''', (name,))
    page = fixture.state.execute('SELECT coalesce(max(page)+1,0) FROM pages WHERE check_id=?',
                                 (check['id'],)).fetchone()[0]
    probes = 0
    before = len(known)
    for (path,) in paths:
        entries = fixture.structure(path)
        constructors = [entry for entry in entries if entry['kind'] == 'constructor']
        targets = {(entry['line'], entry['column']): entry for entry in constructors if entry['name'] == name}
        for call in entries:
            if call.get('usage_kind') != 'constructor_call' or call['name'] != 'this':
                continue
            caret = call['line'], call['column']
            caller = max((entry for entry in constructors
                          if (entry['line'], entry['column']) < caret and entry['end_line'] >= call['line']),
                         key=lambda entry: (entry['line'], entry['column']), default=None)
            if caller is None or caller['name'] != name:
                continue
            owner = path, caller['line'], name
            if owner in known:
                continue
            probes += 1
            if probes > MAX_CALLERS:
                raise UnsupportedHierarchy('constructor delegation probes exceed bounded contract')
            request = dict(project_path=str(fixture.root), file=path, line=call['line'],
                           column=call['column'], language='Java')
            try:
                response = fixture.client.call('ide_find_definition', request)
            except McpRemoteError as error:
                raise UnsupportedHierarchy('MCP constructor delegation definition lookup failed') from error
            fixture.oracle_store.page(check['id'], page, 'ide_find_definition', request, response)
            page += 1
            if not isinstance(response, dict) or any(response.get(flag) for flag in ('stale', 'truncated', 'incomplete')):
                raise UnsupportedHierarchy('incomplete MCP constructor delegation definition')
            target = response.get('line'), response.get('column')
            bound = (relative(response.get('file'), fixture.root) == path and response.get('symbolName') == name
                     and all(type(value) is int for value in target))
            record_target = record_delegation_target(entries, constructors, caller, call, target) if bound else None
            if record_target == 'implicit':
                continue
            selected = targets.get(target) if bound else None
            caller_type = caller.get('constructor_owner_start')
            resolved = (selected is not None and selected is not caller
                        and type(caller_type) is int and selected.get('constructor_owner_start') == caller_type
                        and accepts_source_arity(selected, call))
            if selected is caller and caller.get('constructor_owner_kind') in {'CLASS', 'ENUM'} \
                    and type(caller_type) is int and type(call.get('arguments')) is int:
                # Some definitions point to the enclosing constructor. A class
                # or enum with explicit constructors has no implicit overload,
                # and Java forbids this(...) from selecting the caller itself.
                alternatives = [entry for entry in constructors if entry is not caller
                                and entry.get('constructor_owner_start') == caller_type
                                and accepts_source_arity(entry, call)]
                if len(alternatives) > 1 and (resolve := getattr(fixture, 'javac_this_constructor', None)):
                    binding = resolve(path, *caret)
                    if binding:
                        first, last = tuple(binding['first']), tuple(binding['last'])
                        alternatives = [entry for entry in alternatives
                                        if first <= (entry['line'], entry['column']) <= last]
                if len(alternatives) == 1:
                    selected = alternatives[0]
                    resolved = True
            if record_target != 'explicit' and not resolved:
                raise UnsupportedHierarchy('MCP constructor delegation did not bind a distinct source overload')
            candidates = [selected] if resolved and selected is not caller else [
                entry for entry in constructors if entry is not caller
                and entry.get('constructor_owner_start') == caller_type
                and accepts_source_arity(entry, call)]
            if len(candidates) == 1 and type(call.get('arguments')) is int:
                record_constructor_proof(
                    fixture, check, owner, target=[path, *target], syntax='this_delegation',
                    position=[path, *caret], arguments=call['arguments'], constructors=candidates)
            known.add(owner)
            if len(known) > MAX_CALLERS:
                raise UnsupportedHierarchy('MCP caller union exceeds bounded contract')
    return len(known) - before


def record_delegation_target(entries, constructors, caller, call, target):
    """Classify a record-name or self-anchor response when arity proves the target."""
    enclosing_response = (caller['line'], caller['column']) == target
    caller_start = caller.get('constructor_owner_start')
    record = next((entry for entry in entries if entry.get('type_kind') == 'RECORD'
                   and ((entry['line'], entry['column']) == target
                        or enclosing_response and entry.get('record_owner_start') == caller_start)), None)
    if record is None or type(record.get('record_owner_start')) is not int \
            or type(call.get('arguments')) is not int \
            or caller.get('canonical') is True:
        return None
    record_start = record['record_owner_start']
    if caller_start != record_start:
        return None
    explicit = [entry for entry in constructors if entry.get('constructor_owner_start') == record_start]
    candidates = [entry for entry in explicit if entry is not caller and accepts_source_arity(entry, call)]
    implicit_canonical = (call['arguments'] == record.get('record_arity')
                          and not any(entry.get('canonical') for entry in explicit))
    if implicit_canonical:
        return 'implicit' if not candidates else None
    if len(candidates) == 1:
        return 'explicit'
    return None


def constructor_declaring_types(fixture, name, kind):
    """Requested type kind with at least one explicit constructor in the name query."""
    paths = fixture.state.execute('''SELECT DISTINCT path FROM call_hierarchy_anchors
        WHERE name=? AND kind='constructor' ORDER BY path''', (name,))
    types = {}
    for (path,) in paths:
        entries = fixture.structure(path)
        named = [entry for entry in entries if entry.get('name') == name
                 and entry['kind'] in {'class', 'enum', 'interface'}]
        by_start = {entry['type_start']: entry for entry in named if type(entry.get('type_start')) is int}
        for entry in entries:
            if entry['kind'] != 'constructor' or entry['name'] != name:
                continue
            owner = by_start.get(entry.get('constructor_owner_start'))
            if owner is None:
                continue
            if owner.get('type_kind') == kind and owner.get('qualified_name'):
                if sum(item['line'] == owner['line'] for item in named) == 1:
                    key = path, owner['line'], owner['column']
                    _, declarations = types.setdefault(key, (owner, []))
                    declarations.append(entry)
                    if len(types) > MAX_CALLERS:
                        raise UnsupportedHierarchy('constructor type reference declarations exceed bounded contract')
    return types


def accepts_source_arity(constructor, usage):
    arity, arguments = constructor.get('arity'), usage.get('arguments')
    if type(arity) is not int or type(arguments) is not int:
        return True
    return arguments == arity or constructor.get('variadic') is True and arguments >= arity - 1


def record_constructor_proof(fixture, check, owner, *, target, syntax, position, arguments, constructors):
    matches = [entry for entry in constructors if type(entry.get('arity')) is int
               and accepts_source_arity(entry, {'arguments': arguments})]
    if matches:
        fixture.state.execute(
            'INSERT OR IGNORE INTO call_hierarchy_constructor_proofs VALUES (?,?,?,?,?)',
            (check['id'], *owner, canonical_json({
                'type': target,
                'reference': position,
                'syntax': syntax,
                'arguments': arguments,
                'constructors': [[item['line'], item['column'], item['arity']] for item in matches],
            })))


def constructor_type_reference_owners(fixture, check, known, types=None):
    """Recover creations and constructor references from exact MCP type references."""
    name = check['subject']
    if types is None:
        types = constructor_declaring_types(fixture, name, 'CLASS')
    # Explicit canonical constructors account for record construction.
    # Other records may still select an implicit canonical overload.
    records = {key: value for key, value in constructor_declaring_types(fixture, name, 'RECORD').items()
               if any(entry.get('canonical') is True for entry in value[1])}
    types = {**types, **records}
    if not types:
        return 0

    def syntax(entries):
        return (entry for entry in entries if entry['kind'] == 'usage' and entry['name'] == name
                and entry.get('usage_kind') in {'constructor_call', 'constructor_reference'}
                and not entry.get('implicit'))

    sites = fixture.state.execute('''SELECT DISTINCT path FROM call_hierarchy_usage_anchors
        WHERE name=? ORDER BY path''', (name,))
    needed = False
    for (path,) in sites:
        entries = fixture.structure(path)
        for entry in syntax(entries):
            try:
                needed = invocation_owner(path, entry['line'], entries) not in known
            except UnsupportedHierarchy:
                needed = True
            if needed:
                break
        if needed:
            break
    if not needed:
        return 0

    before = len(known)
    for (path, line, column), (declaring_type, constructors) in types.items():
        request = dict(project_path=str(fixture.root), file=path, line=line, column=column,
                       scope='project_files', includeGenerated=False, pageSize=500)
        anchor = {'path': path, 'line': line, 'name': name}
        # Only files with independently inventoried occurrences of this name
        # can contribute a creation or constructor reference to this projection.
        candidate_paths = fixture.state.execute(
            'SELECT DISTINCT path FROM call_hierarchy_usage_anchors WHERE name=? ORDER BY path',
            (name,))
        for ref in selected_references(fixture, check, request, anchor,
                                       {declaring_type['type_kind'].lower()},
                                       partition_paths=candidate_paths):
            source = relative(ref.get('file'), fixture.root)
            if not source.endswith('.java'):
                continue
            entries = fixture.structure(source)
            position = ref.get('line'), ref.get('column')
            for entry in syntax(entries):
                exact = (entry['line'], entry['column']) == position
                alias = (entry.get('reference_line'), entry.get('reference_column')) == position
                if (exact or alias and entry['usage_kind'] == 'constructor_reference') \
                        and any(accepts_source_arity(constructor, entry) for constructor in constructors):
                    owner = invocation_owner(source, entry['line'], entries)
                    constructor_reference = entry['usage_kind'] == 'constructor_reference'
                    if owner not in known and (constructor_reference or type(entry.get('arguments')) is int):
                        # A reference selects one of the explicitly indexed
                        # constructors of this type. This contract compares the
                        # union of their callers, so overload arity is immaterial.
                        record_constructor_proof(
                            fixture, check, owner, target=[path, line, column, declaring_type['type_kind']],
                            syntax=entry['usage_kind'], position=[source, *position],
                            arguments=entry.get('arguments'), constructors=constructors)
                    known.add(owner)
                    if len(known) > MAX_CALLERS:
                        raise UnsupportedHierarchy('MCP caller union exceeds bounded contract')
    return len(known) - before


def compiler_constructor_owners(fixture, check, known, types):
    """Recover omitted creations using independently selected source constructors."""
    attribute = getattr(fixture, 'javac_source_constructors', None)
    if not types or not attribute:
        return 0
    scoped = {(path, line, column) for path, line, column in fixture.state.execute(
        "SELECT path,line,column FROM call_hierarchy_source_scopes WHERE check_id=? AND status='confirmed'",
        (check['id'],))}
    targets = {}
    for location, (declaring_type, constructors) in types.items():
        for constructor in constructors:
            path = location[0]
            if (path, constructor['line'], constructor['column']) in scoped and type(constructor.get('arity')) is int:
                targets.setdefault(path, []).append((location, declaring_type, constructor))
    if not targets:
        return 0
    before = len(known)
    name = check['subject']
    scanned = 0
    candidate_paths = fixture.state.execute(
        'SELECT DISTINCT path FROM call_hierarchy_usage_anchors WHERE name=? ORDER BY path', (name,))
    for (path,) in candidate_paths:
        entries = fixture.structure(path)
        sites = {}
        for entry in entries:
            if (entry.get('usage_kind') != 'constructor_call' or entry['name'] != name
                    or entry.get('implicit') or type(entry.get('arguments')) is not int):
                continue
            if not any(accepts_source_arity(constructor, entry)
                       for group in targets.values() for _, _, constructor in group):
                continue
            try:
                owner = invocation_owner(path, entry['line'], entries)
            except UnsupportedHierarchy:
                continue
            if owner not in known:
                sites[entry['line'], entry['column']] = (owner, entry['arguments'])
        scanned += len(sites)
        if scanned > MAX_CALLERS:
            raise UnsupportedHierarchy('compiler constructor sites exceed bounded contract')
        if not sites:
            continue
        for binding in attribute(path, sites):
            position = binding['line'], binding['column']
            if position not in sites or binding['name'] != name or 'file' not in binding:
                continue
            uri = urlparse(binding['file'])
            if uri.scheme != 'file' or uri.netloc:
                continue
            declaration = Path(unquote(uri.path)).resolve()
            if not declaration.is_relative_to(fixture.root):
                continue
            target = declaration.relative_to(fixture.root).as_posix()
            first, last = tuple(binding['first']), tuple(binding['last'])
            owner, arity = sites[position]
            matches = [(location, declaring_type, constructor)
                       for location, declaring_type, constructor in targets.get(target, ())
                       if first <= (constructor['line'], constructor['column']) <= last
                       and accepts_source_arity(constructor, {'arguments': arity})]
            if len(matches) != 1 or owner in known:
                continue
            location, declaring_type, constructor = matches[0]
            record_constructor_proof(
                fixture, check, owner, target=[*location, declaring_type['type_kind']],
                syntax='compiler_constructor', position=[path, *position],
                arguments=arity, constructors=[constructor])
            known.add(owner)
            if len(known) > MAX_CALLERS:
                raise UnsupportedHierarchy('MCP caller union exceeds bounded contract')
    return len(known) - before


def super_type_outside_lexical_scope(path, call, types, document):
    """Exclude types that an unqualified extends cannot bring into scope."""
    if call.get('parent_simple') is not True:
        return False
    package, imports = document.get('package'), document.get('imports')
    if not isinstance(package, str) or not isinstance(imports, list) or any(
        not isinstance(item, str) or item.endswith('.*') for item in imports
    ):
        return False
    static_imports = document.get('static_imports', imports)
    for (target_path, _, _), (owner, _) in types.items():
        qualified = owner.get('qualified_name')
        if not isinstance(qualified, str) or target_path == path or qualified in imports:
            return False
        if owner.get('top_level') is True:
            if qualified.rpartition('.')[0] in (package, 'java.lang'):
                return False
        elif owner.get('top_level') is not False or call.get('parent_enclosing_inheritance') is not False:
            # Nested callers can see member types of their enclosing classes.
            return False
        elif any(item.rpartition('.')[2] == call['constructor_type'] for item in static_imports):
            # A single static import can name a type inherited by the qualifying class.
            return False
    return True


def constructor_super_owners(fixture, check, known, types):
    """Bind explicit and implicit super calls through the Java extends type."""
    if not types:
        return 0, False
    name = check['subject']
    paths = fixture.state.execute('''SELECT DISTINCT path FROM call_hierarchy_usage_anchors
        WHERE name=? ORDER BY path''', (name,))
    page = fixture.state.execute('SELECT coalesce(max(page)+1,0) FROM pages WHERE check_id=?',
                                 (check['id'],)).fetchone()[0]
    before = len(known)
    probes = 0
    unresolved = False
    constructors = [constructor for _, declarations in types.values() for constructor in declarations]
    for (path,) in paths:
        entries = fixture.structure(path)
        parents = {}
        document = None
        for call in entries:
            if call.get('name') != 'super' or not constructor_usage(call, name):
                continue
            arguments = 0 if call.get('implicit') else call.get('arguments')
            if not any(accepts_source_arity(constructor, {'arguments': arguments})
                       for constructor in constructors):
                continue
            parent = call.get('parent_line'), call.get('parent_column')
            if not all(type(value) is int and value > 0 for value in parent):
                unresolved = True
                continue
            if call.get('implicit'):
                declarations = [entry for entry in entries if entry['kind'] in {'constructor', 'class'}
                                and (entry['line'], entry['column']) == (call['line'], call['column'])]
                if len(declarations) != 1:
                    raise UnsupportedHierarchy('implicit superclass invocation has no exact source owner')
                owner = path, call['line'], declarations[0]['name']
            else:
                owner = invocation_owner(path, call['line'], entries)
            if owner in known:
                continue
            if parent not in parents:
                probes += 1
                if probes > MAX_CALLERS:
                    raise UnsupportedHierarchy('superclass definition probes exceed bounded contract')
                request = dict(project_path=str(fixture.root), file=path, line=parent[0],
                               column=parent[1], language='Java')
                try:
                    definition = fixture.client.call('ide_find_definition', request)
                except McpRemoteError:
                    parents[parent] = None
                    exact = False
                else:
                    fixture.oracle_store.page(check['id'], page, 'ide_find_definition', request, definition)
                    page += 1
                    source = (fixture.root / definition['file']).resolve() if isinstance(definition, dict) \
                        and isinstance(definition.get('file'), str) else None
                    exact = (isinstance(definition, dict)
                        and not any(definition.get(flag) for flag in ('stale', 'truncated', 'incomplete'))
                        and definition.get('symbolName') == name and source is not None
                        and type(definition.get('line')) is int and type(definition.get('column')) is int)
                    parents[parent] = ((source.relative_to(fixture.root).as_posix(),
                                        definition['line'], definition['column'])
                                       if exact and source.is_relative_to(fixture.root) else None)
                if not exact:
                    if document is None:
                        document = structure_server(fixture.database.parent).read(fixture.root / path, document=True)
                    unresolved |= not super_type_outside_lexical_scope(path, call, types, document)
            target = parents[parent]
            if target in types:
                if not any(accepts_source_arity(constructor, {'arguments': arguments})
                           for constructor in types[target][1]):
                    continue
                if type(arguments) is int:
                    record_constructor_proof(
                        fixture, check, owner, target=[*target, 'CLASS'], syntax='super_constructor',
                        position=[path, *parent], arguments=arguments, constructors=types[target][1])
                known.add(owner)
                if len(known) > MAX_CALLERS:
                    raise UnsupportedHierarchy('MCP caller union exceeds bounded contract')
    return len(known) - before, unresolved


def enum_constructor_owners(fixture, check, known):
    """Confirm enum constants whose creation calls MCP omits from incoming searches."""
    name = check['subject']
    enums = constructor_declaring_types(fixture, name, 'ENUM')
    page = fixture.state.execute('SELECT coalesce(max(page)+1,0) FROM pages WHERE check_id=?',
                                 (check['id'],)).fetchone()[0]
    before = len(known)
    probes = 0
    unresolved = False
    for (path, type_line, type_column), (enum, constructors) in enums.items():
        entries = fixture.structure(path)
        implicit_sites = {(entry['line'], entry['column']): entry for entry in entries
                          if entry.get('usage_kind') == 'constructor_call' and entry['name'] == name
                          and entry.get('implicit')}
        for constant in entries:
            if constant['kind'] != 'constant' or not constant.get('qualified_name') \
                    or constant['qualified_name'].rpartition('.')[0] != enum['qualified_name']:
                continue
            position = constant['line'], constant['column']
            owner = path, constant['line'], constant['name']
            if position not in implicit_sites or owner in known:
                continue
            probes += 1
            if probes > MAX_CALLERS:
                raise UnsupportedHierarchy('enum constant definition probes exceed bounded contract')
            request = dict(project_path=str(fixture.root), file=path, line=position[0],
                           column=position[1], language='Java')
            try:
                definition = fixture.client.call('ide_find_definition', request)
            except McpRemoteError:
                unresolved = True
                continue
            fixture.oracle_store.page(check['id'], page, 'ide_find_definition', request, definition)
            page += 1
            if isinstance(definition, dict) and not any(definition.get(flag) for flag in ('stale', 'truncated', 'incomplete')) \
                    and definition.get('symbolName') == constant['name'] \
                    and (definition.get('line'), definition.get('column')) == position \
                    and isinstance(definition.get('file'), str) \
                    and (fixture.root / definition['file']).resolve() == fixture.root / path:
                arguments = implicit_sites[position].get('arguments')
                if type(arguments) is int:
                    record_constructor_proof(
                        fixture, check, owner, target=[path, type_line, type_column, 'ENUM'],
                        syntax='enum_constant', position=[path, *position], arguments=arguments,
                        constructors=constructors)
                known.add(owner)
                if len(known) > MAX_CALLERS:
                    raise UnsupportedHierarchy('MCP caller union exceeds bounded contract')
            else:
                unresolved = True
    return len(known) - before, unresolved


METHOD_REFERENCE_SOURCE = ('; MCP selected-callable reference locations with independent JDK invocation '
                           'classification and callable ownership; supplements hierarchy, '
                           'not call-hierarchy-only equivalence')


def exercise(fixture, check):
    expected, queries, declarations = set(), 0, 0
    narrowed_overrides = 0
    unresolved_source_scope = False
    pending_methods = []
    accessor_probes = None if getattr(fixture, '_legacy_accessor_pages', False) else {}
    field_owners = {}
    inspected_caller_files = {}
    with fixture.state:
        if accessor_probes is not None:
            fixture.state.execute('INSERT OR IGNORE INTO call_hierarchy_shared_accessor_probes VALUES (?)', (check['id'],))
        fixture.state.execute('DELETE FROM call_hierarchy_source_scopes WHERE check_id=?', (check['id'],))
        fixture.state.execute('DELETE FROM call_hierarchy_constructor_proofs WHERE check_id=?', (check['id'],))
        fixture.state.execute('DELETE FROM call_hierarchy_method_proofs WHERE check_id=?', (check['id'],))
        fixture.state.execute('DELETE FROM call_hierarchy_jdk_conflicts WHERE check_id=?', (check['id'],))
    for anchor in fixture.state.execute(
        'SELECT * FROM call_hierarchy_anchors WHERE name=? ORDER BY path,line,column,kind',
        (check['subject'],)):
        owners, narrow_override = anchor_owners(fixture, check, anchor, pending_methods=pending_methods,
                                                accessor_probes=accessor_probes, field_owners=field_owners)
        local_only = all(owner[0] == anchor['path'] for owner in owners)
        if anchor['kind'] == 'constructor' and not constructor_has_lexical_type(fixture, anchor) \
                and (not owners or local_only and constructor_has_cross_file_sites(fixture, anchor)):
            if not constructor_source_scope(fixture, check, anchor):
                unresolved_source_scope = True
        elif anchor['kind'] == 'constructor' and not local_only:
            if not constructor_caller_source_scopes(fixture, check, anchor, owners, inspected_caller_files):
                unresolved_source_scope = True
        expected.update(owners)
        if len(expected) > MAX_CALLERS:
            raise UnsupportedHierarchy('MCP caller union exceeds bounded contract')
        declarations += 1
        if declarations > MAX_CALLERS:
            raise UnsupportedHierarchy('MCP caller declarations exceed bounded contract')
        narrowed_overrides += int(narrow_override)
    unbound_methods = set()
    positions_probed = bool(pending_methods) and next(
        uncovered_method_sites(fixture, check['subject'], expected), None) is not None
    if positions_probed:
        for anchor, request_references in pending_methods:
            if request_references:
                expected.update(callable_reference_owners(fixture, check, anchor))
            if len(expected) > MAX_CALLERS:
                raise UnsupportedHierarchy('MCP caller union exceeds bounded contract')
        unbound_methods = method_position_owners(fixture, check, expected)
    delegation_probes = constructor_delegation_owners(fixture, check, expected)
    # Counts describe selected-callable hierarchy and reference queries.
    # Type-reference and positional evidence remain in the oracle archive.
    queries = caller_query_count(fixture.state, check['id'])
    constructor_types = constructor_declaring_types(fixture, check['subject'], 'CLASS')
    type_reference_owners = constructor_type_reference_owners(fixture, check, expected, constructor_types)
    compiler_owners = compiler_constructor_owners(fixture, check, expected, constructor_types)
    super_owners, unresolved_super = constructor_super_owners(fixture, check, expected, constructor_types)
    enum_owners, unresolved_enum = enum_constructor_owners(fixture, check, expected)
    if not declarations:
        raise UnsupportedHierarchy('call hierarchy check has no independently scheduled declarations')
    if not getattr(fixture, '_call_hierarchy_graph_ready', False):
        fixture.cli('graph', 'build')
        fixture._call_hierarchy_graph_ready = True
    actual = native_callers(fixture, check)
    if not positions_probed and (extra := actual - expected):
        unbound_methods = method_position_owners(fixture, check, expected, extra)
    if expected - actual:
        record_jdk_conflicts(fixture, check, expected - actual)
    if actual == expected and not unresolved_source_scope:
        # Empty/local-only constructor truth previously checked only its
        # declaring type. Its searchable identity does not establish scope for
        # the independently inventoried external callers. Resolve that gap
        # before accepting equality, including equality caused by lost native
        # edges. Existing mismatches and their captured truth stay unchanged.
        anchors = fixture.state.execute('''SELECT a.* FROM call_hierarchy_anchors a
            JOIN call_hierarchy_source_scopes s
              ON s.path=a.path AND s.line=a.line AND s.column=a.column
            WHERE a.name=? AND a.kind='constructor' AND s.check_id=?
              AND s.status='confirmed' ORDER BY a.path,a.line,a.column''',
            (check['subject'], check['id']))
        for count, anchor in enumerate(anchors):
            if count >= MAX_CALLERS:
                raise UnsupportedHierarchy('constructor source scope inventory exceeded bounded contract')
            if not constructor_caller_source_scopes(fixture, check, anchor, set(), inspected_caller_files):
                unresolved_source_scope = True
    if unresolved_source_scope and actual == expected:
        raise UnsupportedHierarchy('constructor oracle source scope is unresolved; equality cannot establish MCP equivalence')
    if (unresolved_super or unresolved_enum) and actual == expected:
        raise UnsupportedHierarchy('incomplete MCP constructor positional evidence')
    if actual > expected and actual - expected <= unbound_methods:
        raise UnsupportedHierarchy('MCP method positions resolved only to enclosing callers or non-callable locations')
    if actual == expected and any(owner[2] == check['subject'] for owner in unbound_methods):
        raise UnsupportedHierarchy('MCP method definition evidence cannot establish recursive caller coverage')
    # Retain every existing mismatch and expected owner. Scope diagnostics do
    # not filter callers, waive failures, or manufacture replacement oracle truth.
    reference_count = fixture.state.execute("SELECT count(*) FROM pages WHERE check_id=? AND tool='ide_find_references'",
                                            (check['id'],)).fetchone()[0]
    source = REASON + (METHOD_REFERENCE_SOURCE if reference_count else '')
    if narrowed_overrides:
        source += '; overridden-method family hierarchy normalized to exact MCP selected-member references; not virtual-dispatch family equivalence'
    if delegation_probes:
        source += '; ' + DELEGATION_SOURCE
    if type_reference_owners:
        source += '; ' + TYPE_REFERENCE_SOURCE
    if super_owners:
        source += '; ' + SUPER_SOURCE
    if enum_owners:
        source += '; ' + ENUM_SOURCE
    if compiler_owners:
        source += '; ' + SOURCE_CONSTRUCTION
    return {'source': source, 'queries': queries, 'declarations': declarations, 'items': sorted(expected)}, \
           {'items': sorted(actual)}, expected, actual
