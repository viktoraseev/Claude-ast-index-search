#!/usr/bin/env python3
"""Replay a stored problem batch through the live production CLI fixture."""
import argparse
from collections import Counter
from contextlib import ExitStack, closing
import fcntl
import hashlib
import json
from pathlib import Path
import sqlite3
import sys

from audit import Fixture, InvocationOracle, SCHEMA, check_scope_filter
from build_index import (build_ast_index, capture_binary, copy_native_index, freeze_binary,
                         java_dependency_snapshots, native_file_size_limit, prepare_java_dependency_graph)
from common import (
    McpRemoteError, McpRequestTimeout, StreamableHttpMcpClient, ToolError, adapter_digest, canonical_json,
    connect, discover_mcp_url, file_sha256, oracle_response_id, reject_invalid_adapter_snapshot, source_snapshot,
    stable_id, verify_adapter_snapshot,
)
from oracle_store import OracleStore
from java_structure import java_classpath_snapshot, jdk_fingerprint, lombok_snapshot, structure_json
import mobile_contracts
import text_snapshot
import call_hierarchy_contracts
import graph_mcp_contracts
import call_tree_mcp_contracts
import parent_acceptance
import scope_acceptance
import resource_acceptance
import unused_acceptance
import call_tree_acceptance


def replay_diagnostic(source, tool, arguments, destination=None):
    """Re-raise an exact captured failure without treating it as oracle truth.

    Scope probes can fail between successful pages. They do not consume a
    page, and their private diagnostics must survive a second offline replay.
    Different failures for one request lack an ordering relation to the case;
    require a live refresh instead of choosing one arbitrarily.
    """
    if not source.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='oracle_failures'").fetchone():
        return
    rows = source.execute('SELECT kind,response_json FROM oracle_failures WHERE tool=? AND request_json=? LIMIT 2',
                          (tool, canonical_json(arguments)))
    row = rows.fetchone()
    if row is None:
        return
    if rows.fetchone() is not None:
        raise ToolError('recorded oracle diagnostics are ambiguous; live oracle required')
    error = (McpRequestTimeout('recorded MCP operation timed out') if row['kind'] == McpRequestTimeout.kind
             else McpRemoteError('recorded MCP operation failed; inspect private oracle diagnostic',
                                 row['kind'], json.loads(row['response_json'])))
    if destination is not None:
        with destination:
            OracleStore(destination).capture_failure(tool, arguments, error)
    raise error


class StoredOracle:
    def __init__(self, source, check_id: str, *, diagnostics=None, subject=None):
        self.source, self.check_id, self.page = source, check_id, 0
        self.diagnostics = diagnostics
        self.has_tool = any(row[1] == "tool" for row in source.execute("PRAGMA table_info(pages)"))
        feature = source.execute("SELECT feature FROM checks WHERE id=?", (check_id,)).fetchone()[0]
        self.legacy_tool = {"class": "ide_find_class", "class-qualified": "ide_find_class",
                            "symbol": "ide_find_symbol", "file": "ide_find_file"}.get(feature)
        self.legacy_full_name_symbol = False
        if not self.has_tool and feature == 'symbol' and subject is not None:
            first = source.execute(
                "SELECT request_json FROM pages WHERE check_id=? AND page=0", (check_id,)).fetchone()
            self.legacy_full_name_symbol = first is not None and json.loads(first[0]).get('query') == subject

    def call(self, tool: str, arguments: dict):
        row = self.source.execute("SELECT * FROM pages WHERE check_id=? AND page=?", (self.check_id, self.page)).fetchone()
        if row is None or tool != (row["tool"] if self.has_tool else self.legacy_tool) \
                or json.loads(row["request_json"]) != arguments:
            replay_diagnostic(self.source, tool, arguments, self.diagnostics)
        if row is None:
            raise ToolError("recorded oracle page is missing")
        if tool != (row["tool"] if self.has_tool else self.legacy_tool):
            raise ToolError("replay tool differs from the recorded oracle operation")
        if json.loads(row["request_json"]) != arguments:
            raise ToolError("replay request differs from the recorded oracle scope/query")
        self.page += 1
        return json.loads(row["response_json"])

    def assert_consumed(self):
        if self.source.execute("SELECT 1 FROM pages WHERE check_id=? AND page>=? LIMIT 1",
                               (self.check_id, self.page)).fetchone():
            raise ToolError("recorded oracle operations were not all replayed")



class ArchiveOracle:
    """Reuse supplemental oracle operations only at their exact captured request."""
    def __init__(self, source, check_id, live=None, *, diagnostics=None):
        self.source, self.check_id, self.live = source, check_id, live
        self.diagnostics = diagnostics
        self.request_table = None
        self.has_cache = source.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='oracle_cache'"
        ).fetchone() is not None
        self.lookup_sql = ("SELECT response_json FROM pages WHERE check_id=? "
                           "AND tool=? AND request_json=? ORDER BY page LIMIT 1")
        if source.execute("SELECT 1 FROM pages WHERE check_id=? AND page>=512 LIMIT 1",
                          (check_id,)).fetchone():
            # Keep the archived database read-only. Index request keys and page
            # numbers on the replay connection, with response bodies left in place.
            table = 'replay_requests_' + hashlib.sha256(check_id.encode()).hexdigest()
            self.request_table = table
            source.execute(f"""CREATE TEMP TABLE IF NOT EXISTS {table} AS
                SELECT tool,request_json,min(page) AS page FROM pages WHERE check_id=?
                GROUP BY tool,request_json""", (check_id,))
            source.execute(f"CREATE UNIQUE INDEX IF NOT EXISTS temp.{table}_key ON {table}(tool,request_json)")
            self.lookup_sql = (f"SELECT response_json FROM pages WHERE check_id=? AND page="
                               f"(SELECT page FROM temp.{table} WHERE tool=? AND request_json=?)")

    def __enter__(self):
        return self

    def __exit__(self, *_):
        if self.request_table is not None:
            self.source.execute(f'DROP TABLE IF EXISTS temp.{self.request_table}')

    def call(self, tool, arguments):
        request = canonical_json(arguments)
        row = self.source.execute(self.lookup_sql, (self.check_id, tool, request)).fetchone()
        if row is not None:
            return json.loads(row[0])
        if self.has_cache and tool in InvocationOracle.READ_ONLY and 'cursor' not in arguments:
            key = stable_id({'tool': tool, 'arguments': arguments})
            cached = self.source.execute('''SELECT r.id,r.response_json FROM oracle_cache c
                JOIN oracle_responses r ON r.id=c.response_id
                WHERE c.request_key=? AND r.tool=? AND r.request_json=?''', (key, tool, request)).fetchone()
            if cached is not None:
                ident, payload = cached
                reply = json.loads(payload)
                if ident != oracle_response_id(tool, request, payload) or not isinstance(reply, dict) \
                        or any(reply.get(flag) for flag in ('stale', 'truncated', 'incomplete', 'hasMore', 'nextCursor')):
                    raise ToolError('invalid cached supplemental oracle response')
                return reply
        if self.live is None:
            replay_diagnostic(self.source, tool, arguments, self.diagnostics)
            raise ToolError("supplemental oracle operation is missing; live oracle required")
        return self.live.call(tool, arguments)


def problem_batch(source, limit: int, case_ids: tuple[str, ...] = ()):
    """Stream the bounded failure batch and every recorded contract error."""
    scope, parameters = check_scope_filter(source)
    if case_ids:
        selected = []
        for case_id in case_ids:
            row = source.execute(
                f"SELECT * FROM checks WHERE id=? AND verdict IN ('fail','unsupported','error') AND {scope}",
                (case_id, *parameters),
            ).fetchone()
            if row is None:
                raise ToolError(f"case is absent or not a recorded problem: {case_id}")
            selected.append(row)
        yield from selected
        return
    yield from source.execute(
        f"SELECT * FROM checks WHERE verdict='fail' AND {scope} ORDER BY rowid LIMIT ?", (*parameters, limit))
    yield from source.execute(
        f"SELECT * FROM checks WHERE verdict IN ('unsupported','error') AND {scope} ORDER BY rowid", parameters)


def constructor_reference_correction(source, state, check, current):
    """Prove one narrowly defined old projection defect from original raw pages.

    This never uses native rows to discover expected owners. Only original
    position-bound constructor references plus independently cached JDK source
    ownership can justify additive qualified-reference normalization. Other
    expectation changes, missing caller scope and incomplete pages fail closed.
    """
    if source is None or check['feature'] != call_hierarchy_contracts.FEATURE \
            or current['verdict'] != 'pass':
        return None
    try:
        old, new = json.loads(check['expected_json']), json.loads(current['expected_json'])
        if old.keys() != new.keys() or any(old[k] != new[k] for k in old if k != 'items'):
            return None
        before, after = set(map(tuple, old['items'])), set(map(tuple, new['items']))
        added = after - before
        if not added or before - after or len(after) > call_hierarchy_contracts.MAX_CALLERS \
                or json.loads(current['actual_json']) != {'items': new['items']}:
            return None
        if state.execute("SELECT 1 FROM call_hierarchy_source_scopes WHERE check_id=? "
                         "AND status!='confirmed' LIMIT 1", (check['id'],)).fetchone():
            return None
        root = Path(dict(source.execute('SELECT key,value FROM metadata'))['project_root']).resolve()
        anchors = state.execute('SELECT * FROM call_hierarchy_anchors WHERE name=? LIMIT ?',
                                (check['subject'], call_hierarchy_contracts.MAX_CALLERS + 1)).fetchall()
        if not anchors or len(anchors) > call_hierarchy_contracts.MAX_CALLERS \
                or any(a['kind'] != 'constructor' for a in anchors):
            return None
        identities = {(a['path'], a['line'], a['column']) for a in anchors}
        digest, bindings, active, pages, usages = hashlib.sha256(), {}, None, 0, 0
        for row in source.execute('SELECT tool,request_json,response_json FROM pages '
                                  'WHERE check_id=? ORDER BY page', (check['id'],)):
            pages += 1
            if pages > call_hierarchy_contracts.MAX_CALLERS:
                return None
            digest.update(canonical_json(tuple(row)).encode())
            digest.update(b'\n')
            if row['tool'] != 'ide_find_references':
                continue
            request, response = json.loads(row['request_json']), json.loads(row['response_json'])
            if request.get('project_path') != str(root) or not isinstance(response, dict) \
                    or any(response.get(k) for k in ('stale', 'truncated', 'incomplete')):
                return None
            if 'cursor' in request:
                if active is None or request['cursor'] != active['cursor']:
                    return None
            else:
                if active is not None:
                    return None
                selected = (call_hierarchy_contracts.relative(request.get('file'), root),
                            request.get('line'), request.get('column'))
                symbol = response.get('resolvedSymbol', {})
                if selected not in identities or not isinstance(symbol, dict) \
                        or symbol.get('kind') != 'constructor' or symbol.get('name') != check['subject'] \
                        or call_hierarchy_contracts.relative(symbol.get('file'), root) != selected[0] \
                        or symbol.get('line') != selected[1]:
                    return None
                active = {'selected': selected, 'cursor': None, 'seen': set()}
            references = response.get('usages', response.get('references'))
            if not isinstance(references, list):
                return None
            usages += len(references)
            if usages > call_hierarchy_contracts.MAX_CALLERS:
                return None
            for usage in references:
                if not isinstance(usage, dict):
                    return None
                if usage.get('type') != 'REFERENCE':
                    continue
                path = call_hierarchy_contracts.relative(usage.get('file'), root)
                line, column = usage.get('line'), usage.get('column')
                if not path.endswith('.java') or type(line) is not int or type(column) is not int:
                    continue
                cached = state.execute('SELECT * FROM source_structures WHERE path=?', (path,)).fetchone()
                if cached is None:
                    continue
                file = root / path
                if file.is_symlink() or not file.is_file():
                    return None
                stat = file.stat()
                if stat.st_mtime_ns != cached['modified'] or stat.st_size != cached['size']:
                    return None
                structure = structure_json(cached['entries_json'])
                entries = json.loads(structure)
                aliases = [e for e in entries if e['kind'] == 'usage'
                           and e.get('usage_kind') == 'constructor_reference'
                           and e['name'] == check['subject']
                           and e.get('reference_line') == line and e.get('reference_column') == column
                           and (e['line'], e['column']) != (line, column)]
                if len(aliases) != 1:
                    continue
                owners = [e for e in entries if e['kind'] in call_hierarchy_contracts.CALLABLE_KINDS
                          and e['line'] <= line <= e['end_line']]
                if not owners:
                    owners = [e for e in entries if e['kind'] in {'property', 'constant'}
                              and e['line'] <= line <= e['end_line']]
                if not owners:
                    owners = [e for e in entries if e['kind'] in {'class', 'enum'}
                              and e['line'] <= line <= e['end_line']]
                if not owners:
                    continue
                span = min(e['end_line'] - e['line'] for e in owners)
                candidates = {(path, e['line'], e['name']) for e in owners
                              if e['end_line'] - e['line'] == span}
                if len(candidates) != 1:
                    continue
                item = next(iter(candidates))
                if item in added:
                    bindings[item] = {'item': list(item), 'selected': list(active['selected']),
                                      'reference': usage, 'jdk_reference': aliases[0],
                                      'jdk_structure_sha256': hashlib.sha256(structure).hexdigest()}
            cursor = response.get('nextCursor')
            if cursor:
                if not isinstance(cursor, str) or cursor in active['seen']:
                    return None
                active['seen'].add(cursor)
                active['cursor'] = cursor
            else:
                if response.get('hasMore') or response.get('totalIsExact') is not True:
                    return None
                active = None
        if active is not None or set(bindings) != added:
            return None
        return {'source': 'original-mcp-constructor-reference+jdk-owner',
                'original_pages_sha256': digest.hexdigest(), 'original_pages': pages,
                'added_items': sorted(map(list, added)),
                'bindings': [bindings[item] for item in sorted(bindings)]}
    except (KeyError, TypeError, ValueError, OSError, ToolError, sqlite3.Error):
        return None


def constructor_source_correction(state, check, current):
    """Keep the archived caller set and justify each new constructor caller."""
    if check['feature'] != call_hierarchy_contracts.FEATURE or current['verdict'] != 'pass':
        return None
    try:
        old, new = json.loads(check['expected_json']), json.loads(current['expected_json'])
        if old.keys() != new.keys() or any(old[key] != new[key] for key in old.keys() - {'source', 'items'}):
            return None
        prefix = old['source'] + '; '
        if not new['source'].startswith(prefix):
            return None
        proof_kinds = {
            call_hierarchy_contracts.TYPE_REFERENCE_SOURCE: {'constructor_call', 'constructor_reference'},
            call_hierarchy_contracts.SOURCE_CONSTRUCTION: {'compiler_constructor'},
            call_hierarchy_contracts.DELEGATION_SOURCE: {'this_delegation'},
            call_hierarchy_contracts.SUPER_SOURCE: {'super_constructor'},
            call_hierarchy_contracts.ENUM_SOURCE: {'enum_constant'},
        }
        sources = new['source'].removeprefix(prefix).split('; ')
        if any(item not in proof_kinds for item in sources):
            return None
        syntax = set().union(*(proof_kinds[item] for item in sources))
        before, after = set(map(tuple, old['items'])), set(map(tuple, new['items']))
        added = after - before
        difference = json.loads(check['diff_json'])
        if not added or before - after or len(after) > call_hierarchy_contracts.MAX_CALLERS \
                or difference.get('missing') or not added <= set(map(tuple, difference['unexpected'])) \
                or json.loads(current['actual_json']) != {'items': new['items']}:
            return None
        bindings = []
        for owner in sorted(added):
            row = state.execute('''SELECT proof_json FROM call_hierarchy_constructor_proofs
                WHERE check_id=? AND path=? AND line=? AND name=?''', (check['id'], *owner)).fetchone()
            if row is None:
                return None
            proof = json.loads(row[0])
            if proof['syntax'] not in syntax:
                return None
            bindings.append({'item': list(owner), **proof})
        proof_source = ('mcp-declaring-type+javac-construction'
                        if call_hierarchy_contracts.SOURCE_CONSTRUCTION in sources
                        else 'exact-mcp-position+jdk-construction')
        return {'source': proof_source, 'bindings': bindings}
    except (KeyError, IndexError, TypeError, ValueError, sqlite3.Error):
        return None


def additional_caller_queries_proof(source, state, check, current):
    """Verify a count change by retaining every complete archived query and reply."""
    if source is None or check['feature'] != call_hierarchy_contracts.FEATURE or current['verdict'] != 'pass':
        return None
    old, new = json.loads(check['expected_json']), json.loads(current['expected_json'])
    if not isinstance(old, dict) or not isinstance(new, dict):
        return None
    old_count, new_count = old.get('queries'), new.get('queries')
    if type(old_count) is not int or type(new_count) is not int \
            or not 0 < old_count < new_count <= call_hierarchy_contracts.MAX_CALLERS \
            or dict(old, queries=new_count) != new \
            or json.loads(current['actual_json']) != {'items': new.get('items')}:
        return None

    def fingerprints(connection):
        rows = connection.execute("""SELECT tool,request_json,response_json FROM pages
            WHERE check_id=? AND tool IN ('ide_call_hierarchy','ide_find_references') LIMIT ?""",
                                  (check['id'], new_count + 1))
        return Counter(hashlib.sha256(canonical_json(tuple(row)).encode()).digest() for row in rows)

    try:
        original, replayed = fingerprints(source), fingerprints(state)
    except sqlite3.Error:
        return None
    if sum(original.values()) != old_count or sum(replayed.values()) != new_count or original - replayed:
        return None
    return {'source': 'complete-archived-caller-queries', 'retained_queries': old_count,
            'additional_queries': new_count - old_count}


def noncallable_hierarchy_owner_proof(source, state, check, current):
    """Prove a removed hierarchy owner contains no invocation of the selected method."""
    if source is None or check['feature'] != call_hierarchy_contracts.FEATURE or current['verdict'] != 'pass':
        return None
    try:
        old, new = json.loads(check['expected_json']), json.loads(current['expected_json'])
        if set(old) != {'items', 'declarations', 'queries', 'source'} or set(old) != set(new):
            return None
        if old['declarations'] != new['declarations'] or new['source'] not in {
            old['source'], old['source'] + call_hierarchy_contracts.METHOD_REFERENCE_SOURCE
        }:
            return None
        if json.loads(current['actual_json']) != {'items': new['items']}:
            return None
        before, after = set(map(tuple, old['items'])), set(map(tuple, new['items']))
        if not after < before or len(before) > call_hierarchy_contracts.MAX_CALLERS:
            return None
        removed = before - after
        old_count, new_count = old['queries'], new['queries']
        if type(old_count) is not int or type(new_count) is not int \
                or not 0 < old_count < new_count <= call_hierarchy_contracts.MAX_CALLERS:
            return None
        project = state.execute("SELECT value FROM metadata WHERE key='project_root'").fetchone()
        root = Path(project[0]).resolve()

        def pages(connection):
            return connection.execute(
                """SELECT tool,CASE WHEN length(CAST(request_json AS BLOB))<=? THEN request_json END,
                   CASE WHEN length(CAST(response_json AS BLOB))<=? THEN response_json END
                   FROM pages WHERE check_id=?
                   AND tool IN ('ide_call_hierarchy','ide_find_references') LIMIT ?""",
                (parent_acceptance.MAX_PROOF_BYTES, parent_acceptance.MAX_PROOF_BYTES,
                 check['id'], new_count + 1))

        def fingerprint(row):
            if row[1] is None or row[2] is None:
                raise ValueError('oversized caller proof page')
            return hashlib.sha256(canonical_json(tuple(row)).encode()).digest()

        original = Counter(map(fingerprint, pages(source)))
        replayed = Counter(map(fingerprint, pages(state)))
        if sum(original.values()) != old_count or sum(replayed.values()) != new_count or original - replayed:
            return None
        new_pages = replayed - original
        referenced = set()
        for row in pages(state):
            key = fingerprint(row)
            if not new_pages[key]:
                continue
            new_pages[key] -= 1
            tool, request, response = row
            if tool != 'ide_find_references':
                return None
            query, result = json.loads(request), json.loads(response)
            selected = result['resolvedSymbol']
            if selected['kind'] not in {'method', 'abstract method'} or selected['name'] != check['subject'] \
                    or selected['line'] != query['line'] or query.get('scope') != 'project_files' \
                    or call_hierarchy_contracts.relative(selected['file'], root) != call_hierarchy_contracts.relative(query['file'], root) \
                    or result.get('totalIsExact') is not True or not isinstance(result.get('usages'), list) \
                    or query.get('cursor') or result.get('nextCursor') \
                    or any(result.get(flag) for flag in ('stale', 'truncated', 'incomplete', 'hasMore')):
                return None
            referenced.add((call_hierarchy_contracts.relative(query['file'], root), query['line'], query['column']))
        anchored = set()
        for tool, request, response in pages(source):
            if tool != 'ide_call_hierarchy':
                continue
            query, result = json.loads(request), json.loads(response)
            if any(result.get(flag) for flag in ('stale', 'truncated', 'incomplete', 'hasMore', 'nextCursor')):
                return None
            selected = result['element']
            query_path = call_hierarchy_contracts.relative(query['file'], root)
            if selected['name'].split('(', 1)[0].rsplit('.', 1)[-1] != check['subject'] \
                    or selected['line'] != query['line'] \
                    or call_hierarchy_contracts.relative(selected['file'], root) != query_path \
                    or (query_path, query['line'], query['column']) not in referenced:
                continue
            for node in result['calls']:
                path = call_hierarchy_contracts.relative(node['file'], root)
                anchored.update(owner for owner in removed if owner[:2] == (path, node['line']))
        if anchored != removed:
            return None
        bindings = []
        for path, line, name in sorted(removed):
            file = root / call_hierarchy_contracts.relative(path, root)
            if not path.endswith('.java') or file.is_symlink() or not file.is_file():
                return None
            stat = file.stat()
            row = state.execute('SELECT entries_json FROM source_structures WHERE path=? AND modified=? AND size=?',
                                (path, stat.st_mtime_ns, stat.st_size)).fetchone()
            if row is None:
                return None
            data = structure_json(row[0], limit=parent_acceptance.MAX_PROOF_BYTES)
            entries = json.loads(data)
            matches = [entry for entry in entries if entry.get('line') == line and entry.get('name') == name
                       and entry.get('kind') == 'method']
            if len(matches) != 1 or any(
                entry.get('usage_kind') in {'call', 'method_reference'} and entry.get('name') == check['subject']
                and line <= entry['line'] <= matches[0]['end_line'] for entry in entries
            ):
                return None
            bindings.append({'item': [path, line, name], 'jdk_structure_sha256': hashlib.sha256(data).hexdigest()})
        return {'source': 'archived-hierarchy+exact-mcp-references+jdk-noncallable-owner', 'bindings': bindings}
    except (AttributeError, KeyError, IndexError, TypeError, ValueError,
            OSError, sqlite3.Error, call_hierarchy_contracts.UnsupportedHierarchy):
        return None


def method_binding_correction(source, state, check, current):
    """Allow only additive compiler witnesses backed by unchanged MCP pages."""
    if source is None or check['feature'] != call_hierarchy_contracts.FEATURE or current['verdict'] != 'pass':
        return None
    try:
        old, new = json.loads(check['expected_json']), json.loads(current['expected_json'])
        if dict(new, items=old['items']) != old or json.loads(current['actual_json']) != {'items': new['items']}:
            return None
        before, after = set(map(tuple, old['items'])), set(map(tuple, new['items']))
        added = after - before
        unexpected = set(map(tuple, json.loads(check['diff_json'])['unexpected']))
        if not added or before - after or not added <= unexpected:
            return None
        if not state.execute("SELECT 1 FROM metadata WHERE key='jdk_fingerprint'").fetchone():
            return None
        def replies(connection):
            return Counter(row[0] for row in connection.execute(
                'SELECT response_id FROM oracle_pages WHERE check_id=? LIMIT ?',
                (check['id'], call_hierarchy_contracts.MAX_CALLERS + 1),
            ))
        original, replayed = replies(source), replies(state)
        if original != replayed or not 0 < sum(original.values()) <= call_hierarchy_contracts.MAX_CALLERS:
            return None
        proofs = []
        for owner in sorted(added):
            row = state.execute(
                'SELECT proof_json FROM call_hierarchy_method_proofs WHERE check_id=? AND path=? AND line=? AND name=?',
                (check['id'], *owner),
            ).fetchone()
            if row is None:
                return None
            proofs.append({'owner': owner, **json.loads(row[0])})
        return {'source': 'unchanged-mcp-pages+javac-method-bindings', 'bindings': proofs}
    except (AttributeError, KeyError, TypeError, ValueError, sqlite3.Error):
        return None


def preserve_expected_truth(state, check, source=None):
    """Keep archived failure truth separate from a newer adapter's expectation.

    Reconstructing a different expectation is useful diagnostic evidence, but
    cannot verify a repair of the recorded case, even when native output agrees.
    Legacy rows without an expectation and previously unsupported operations
    have no completed truth to preserve.
    """
    if check['verdict'] != 'fail' or check['expected_json'] is None:
        return
    current = state.execute('SELECT * FROM checks WHERE id=?', (check['id'],)).fetchone()
    if current is None:
        return
    changed = (current['expected_json'] is not None
               and json.loads(current['expected_json']) != json.loads(check['expected_json']))
    correction = None
    if changed:
        correction = (constructor_reference_correction(source, state, check, current)
                      or constructor_source_correction(state, check, current)
                      or method_binding_correction(source, state, check, current)
                      or noncallable_hierarchy_owner_proof(source, state, check, current)
                      or additional_caller_queries_proof(source, state, check, current))
    with state:
        if correction is not None:
            state.execute('INSERT OR REPLACE INTO replay_expectation_corrections VALUES (?,?,?,?)',
                          (check['id'], check['expected_json'], current['expected_json'],
                           canonical_json(correction)))
            state.execute('DELETE FROM replay_expectation_conflicts WHERE check_id=?', (check['id'],))
            return
        state.execute('DELETE FROM replay_expectation_corrections WHERE check_id=?', (check['id'],))
        if changed:
            state.execute('INSERT OR REPLACE INTO replay_expectation_conflicts VALUES (?,?,?,?,?)',
                          (check['id'], current['expected_json'], current['verdict'],
                           current['diff_json'], current['error']))
            state.execute("""UPDATE checks SET
                verdict=CASE WHEN verdict='pass' THEN 'fail' ELSE verdict END,
                diff_json=?,error=? WHERE id=?""",
                (canonical_json({'oracle_expectation_changed': True}),
                 'replayed expectation differs from recorded failed-case truth; '
                 'inspect private replay_expectation_conflicts', check['id']))
        state.execute('UPDATE checks SET expected_json=? WHERE id=?',
                      (check['expected_json'], check['id']))


def seed_native_indexes(evidence, directory, root, snapshot, binary_hash, dependencies, *, compiler=None):
    with closing(connect(evidence, read_only=True)) as state:
        metadata = dict(state.execute('SELECT key,value FROM metadata'))
        project_identity = tuple(metadata.get(key) for key in
                                 ('project_root', 'snapshot_sha256', 'binary_sha256'))
        if project_identity != (str(root), snapshot, binary_hash):
            raise ToolError('native index evidence does not match project, sources or binary')
        if metadata.get('native_max_file_size') != native_file_size_limit():
            raise ToolError('native index evidence uses a different AST_INDEX_MAX_FILE_SIZE')
        if not state.execute('SELECT 1 FROM replay_finished LIMIT 1').fetchone():
            raise ToolError('native index evidence requires a completed replay case')
        model_keys = ('java_classpath', 'java_model_source_roots', 'mcp_idea_model_sha256', 'jdk_fingerprint')
        if compiler or metadata.get('java_classpath') and metadata.get('java_model_source_roots'):
            if not compiler or any(compiler.get(key) != metadata.get(key) for key in model_keys):
                return  # Build a fresh index and graph for the requested compiler inputs.
    indexes = [(Path('index.sqlite'), snapshot)]
    if dependencies and metadata.get('java_dependency_sources') == canonical_json(dependencies):
        indexes.append((Path('dependency-graph/index.sqlite'), stable_id([snapshot, dependencies])))
    for relative, expected in indexes:
        native = evidence.parent / relative
        with closing(connect(native, read_only=True)) as state:
            stamp = state.execute("SELECT value FROM metadata WHERE key='audit_source_snapshot'").fetchone()
            if stamp is None or stamp[0] != expected:
                raise ToolError('native index evidence has a mismatched source snapshot')
        target = directory / relative
        if not target.exists():
            copy_native_index(native, target)


def replay(evidence: Path, root: Path, binary: Path, output: Path, limit: int = 100, *,
           mcp_url: str | None = None, oracle_evidence: Path | None = None,
           java_dependency_roots: tuple[Path, ...] = (), case_ids: tuple[str, ...] = (),
           native_index_evidence: Path | None = None, java_lombok_jar: Path | None = None,
           java_classpath_jars=(), java_classpath_extra_jars=()) -> dict:
    case_ids = tuple(sorted(set(case_ids)))
    root, binary, output = root.resolve(), binary.resolve(), output.resolve()
    if output == root or root in output.parents:
        raise ToolError("replay artifacts must be outside the target project")
    dependency_snapshots = java_dependency_snapshots(root, java_dependency_roots)
    lombok = lombok_snapshot(java_lombok_jar)
    original_classpath_entries = tuple(java_classpath_jars)
    classpath_entries = (*original_classpath_entries, *java_classpath_extra_jars)
    classpath = java_classpath_snapshot(classpath_entries)
    source = connect(evidence, read_only=True)
    archive = None
    batch_source = None
    lock = None
    try:
        metadata = dict(source.execute("SELECT key,value FROM metadata"))
        if 'java_lombok_processor' in metadata and metadata['java_lombok_processor'] != canonical_json(lombok):
            raise ToolError('Replay requires the explicitly supplied Lombok processor used by the evidence')
        original_classpath = classpath[:len(original_classpath_entries)]
        if 'java_classpath' in metadata and metadata['java_classpath'] != canonical_json(original_classpath):
            raise ToolError('Replay requires the Java classpath used by the evidence')
        reject_invalid_adapter_snapshot(metadata)
        snapshot, source_files = source_snapshot(root)
        inventory_hash = mobile_contracts.inventory_snapshot(root)
        if str(root) != metadata.get("project_root") or snapshot != metadata.get("snapshot_sha256"):
            raise ToolError("replay target differs from the captured source snapshot")
        if metadata.get('inventory_sha256', inventory_hash) != inventory_hash:
            raise ToolError('replay file-type inventory differs from captured evidence')
        if oracle_evidence is not None:
            archive = connect(oracle_evidence, read_only=True)
            archived_metadata = dict(archive.execute("SELECT key,value FROM metadata"))
            reject_invalid_adapter_snapshot(archived_metadata)
            if archived_metadata.get('project_root') != str(root) or archived_metadata.get('snapshot_sha256') != snapshot:
                raise ToolError('supplemental oracle target differs from the captured source snapshot')
            if archived_metadata.get('inventory_sha256', inventory_hash) != inventory_hash:
                raise ToolError('supplemental oracle file-type inventory differs from target')
            if 'mcp_server' in metadata and 'mcp_server' in archived_metadata \
                    and archived_metadata['mcp_server'] != metadata['mcp_server']:
                raise ToolError('supplemental oracle MCP server differs from captured evidence')
        model_client = None
        if mcp_url and (model := metadata.get('mcp_idea_model')):
            from idea_model import IdeaModelClient, model_fingerprint
            model_client = IdeaModelClient(mcp_url, 120, model=Path(model), root=root, metrics=None,
                                          text_mirror=metadata.get('mcp_text_mirror'))
            # Compare the model as originally captured before changing the text route.
            captured_fingerprint = (model_fingerprint(Path(model))
                                    if model_client.text_mirror and not metadata.get('mcp_text_mirror')
                                    else model_client.fingerprint)
            if captured_fingerprint != metadata.get('mcp_idea_model_sha256'):
                raise ToolError('IntelliJ model differs from captured evidence')
            model_client.verify_text_mirror(source_files)
        if archive is not None:
            allowed_models = {metadata.get('mcp_idea_model_sha256')}
            if (model_client is not None and model_client.text_mirror is not None
                    and archived_metadata.get('mcp_text_mirror') == str(model_client.text_mirror)
                    and archived_metadata.get('mcp_idea_model') == str(model_client.model)):
                allowed_models.add(model_client.fingerprint)
            if archived_metadata.get('mcp_idea_model_sha256') not in allowed_models:
                raise ToolError('supplemental oracle IntelliJ model differs from captured evidence')
        binary, binary_hash = capture_binary(binary, output / 'binaries')
        contract = adapter_digest()
        jdk = jdk_fingerprint()
        file_size_limit = native_file_size_limit()
        epoch = stable_id({"evidence": str(evidence.resolve()), "snapshot": snapshot, "inventory": inventory_hash, "binary": binary_hash, "limit": limit,
                           "fixture": contract, "mcp_url": mcp_url, "jdk": jdk,
                           **({'idea_model': model_client.fingerprint} if model_client else {}),
                           "native_max_file_size": file_size_limit,
                           "java_dependency_sources": dependency_snapshots,
                           **({"java_lombok_processor": lombok} if lombok else {}),
                           **({"java_classpath": classpath} if classpath else {}),
                           "oracle_evidence": str(oracle_evidence.resolve()) if oracle_evidence else None,
                           **({"case_ids": case_ids} if case_ids else {})})[:20]
        directory = output / epoch
        directory.mkdir(parents=True, exist_ok=True)
        lock = (directory / 'replay.lock').open('a')
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise ToolError('another replay is already running for this input snapshot') from error
        binary = freeze_binary(binary, directory, binary_hash)
        if native_index_evidence is not None:
            compiler = ({**metadata, 'java_classpath': canonical_json(classpath), 'jdk_fingerprint': jdk}
                        if classpath and metadata.get('java_model_source_roots') else None)
            seed_native_indexes(native_index_evidence.resolve(), directory, root, snapshot,
                                binary_hash, dependency_snapshots, compiler=compiler)
        database = directory / "index.sqlite"
        build_ast_index(str(binary), root, database, snapshot)
        dependency_graph = prepare_java_dependency_graph(binary, root, database, snapshot, dependency_snapshots)
        state = connect(directory / "verification.sqlite")
        try:
            state.executescript(SCHEMA)
            reject_invalid_adapter_snapshot(dict(state.execute("SELECT key,value FROM metadata")))
            state.executescript('''CREATE TABLE IF NOT EXISTS replay_finished(
                check_id TEXT PRIMARY KEY REFERENCES checks(id), refreshed INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS replay_expectation_conflicts(
                check_id TEXT PRIMARY KEY REFERENCES checks(id), expected_json TEXT NOT NULL,
                verdict TEXT, diff_json TEXT, error TEXT
            );
            CREATE TABLE IF NOT EXISTS replay_expectation_corrections(
                check_id TEXT PRIMARY KEY REFERENCES checks(id), original_expected_json TEXT NOT NULL,
                expected_json TEXT NOT NULL, proof_json TEXT NOT NULL
            );''')
            with state:
                state.executemany("INSERT OR REPLACE INTO metadata VALUES (?,?)", {
                    "project_root": str(root), "snapshot_sha256": snapshot,
                    "binary_sha256": binary_hash, "original_evidence": str(evidence.resolve()),
                    "fixture_sha256": contract, "jdk_fingerprint": jdk,
                    "inventory_sha256": inventory_hash,
                    "audit_scope": metadata.get('audit_scope', 'all'),
                    "java_dependency_sources": canonical_json(dependency_snapshots),
                    **({"native_max_file_size": file_size_limit} if file_size_limit is not None else {}),
                    **({"java_lombok_processor": canonical_json(lombok)} if lombok else {}),
                    **({"java_classpath": canonical_json(classpath)} if classpath else {}),
                }.items())
                state.executemany("INSERT OR REPLACE INTO metadata VALUES (?,?)", (
                    (key, metadata[key]) for key in ('mcp_idea_model', 'mcp_idea_model_sha256',
                                                     'mcp_server', 'java_model_source_roots', 'mcp_text_mirror')
                    if key in metadata
                ))
                state.executemany("INSERT OR REPLACE INTO coverage VALUES (?,?,?)",
                                  source.execute("SELECT feature,status,reason FROM coverage"))
            live = None
            if mcp_url:
                client = model_client or StreamableHttpMcpClient(mcp_url)
                if model_client and model_client.text_mirror:
                    with state:
                        state.executemany("INSERT OR REPLACE INTO metadata VALUES (?,?)", (
                            ('mcp_idea_model_sha256', model_client.fingerprint),
                            ('mcp_text_mirror', str(model_client.text_mirror)),
                        ))
                server = client.initialize()
                if 'mcp_server' in metadata and canonical_json(server) != metadata['mcp_server']:
                    raise ToolError('live oracle MCP server differs from captured evidence')
                live = InvocationOracle(client, state)
                with state:
                    state.execute("DELETE FROM invocation_cache")
            if oracle_evidence is not None:
                with state:
                    state.execute("INSERT OR REPLACE INTO metadata VALUES ('supplemental_oracle_evidence',?)", (str(oracle_evidence.resolve()),))
            snapshot_copied = False
            fixture = None
            hierarchy_ready = False
            has_shared_accessor_probes = source.execute("SELECT 1 FROM sqlite_master WHERE name='call_hierarchy_shared_accessor_probes'").fetchone()
            has_text_snapshot = source.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='text_snapshot_dependencies'").fetchone()
            # The streamed cursor must use a separate connection so refreshing a
            # case can create and drop temporary request indexes on source.
            batch_source = connect(evidence, read_only=True)
            for processed, check in enumerate(problem_batch(batch_source, limit, case_ids), 1):
                if processed % 128 == 0:
                    verify_adapter_snapshot(state, contract, adapter_digest())
                if state.execute("SELECT 1 FROM replay_finished WHERE check_id=?", (check["id"],)).fetchone():
                    continue
                with state:
                    state.execute("INSERT OR IGNORE INTO checks(id,feature,subject) VALUES (?,?,?)", (check["id"], check["feature"], check["subject"]))
                oracle = StoredOracle(source, check["id"], diagnostics=state, subject=check['subject'])
                batch_text = bool(has_text_snapshot and source.execute('SELECT 1 FROM text_snapshot_dependencies WHERE check_id=?', (check['id'],)).fetchone())
                if batch_text and not snapshot_copied:
                    text_snapshot.copy_snapshot(source, state, root)
                    snapshot_copied = True
                if fixture is None:
                    fixture = Fixture(root, binary, database, state, oracle, schedule_followups=False,
                                      batch_text=batch_text, dependency_graph=dependency_graph, lombok=lombok,
                                      java_classpath=classpath, source_files=source_files)
                else:
                    # One immutable source/index session, not one full-project
                    # fingerprint validation per case. Keep each recorded
                    # request stream separate; final source guards remain below.
                    fixture.client = oracle
                    fixture.batch_text = batch_text
                    if fixture._text_snapshot is not None:
                        fixture._text_snapshot.client = oracle
                if check['feature'] in call_hierarchy_contracts.FEATURES | graph_mcp_contracts.FEATURES | call_tree_mcp_contracts.FEATURES and not hierarchy_ready:
                    if source.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='file_inventory'").fetchone():
                        with state:
                            state.executemany('INSERT OR IGNORE INTO file_inventory VALUES (?,?,?,?,?,?)',
                                source.execute("SELECT * FROM file_inventory WHERE extension='.java'"))
                    call_hierarchy_contracts.plan_methods(state, root, source_files, fixture.structure,
                                                          schedule_checks=False)
                    if native_index_evidence is not None:
                        fixture.restore_call_graph()
                    hierarchy_ready = True
                if check['feature'] in call_tree_mcp_contracts.FEATURES:
                    call_tree_mcp_contracts.copy_dependencies(source, state, check['subject'])
                if check['feature'] in graph_mcp_contracts.FEATURES:
                    dependency = source.execute('SELECT id,status,verdict,expected_json FROM checks WHERE feature=? AND subject=?',
                                                (call_hierarchy_contracts.FEATURE, check['subject'])).fetchone()
                    if dependency is None and source.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='graph_mcp_sources'").fetchone():
                        dependency = source.execute('SELECT id,status,verdict,expected_json FROM graph_mcp_sources WHERE subject=?',
                                                    (check['subject'],)).fetchone()
                    if dependency is not None:
                        with state:
                            state.execute('INSERT OR REPLACE INTO graph_mcp_sources VALUES (?,?,?,?,?)',
                                          (check['subject'], *tuple(dependency)))
                if check['feature'] == parent_acceptance.FEATURE:
                    parent_acceptance.replay_children(fixture, source)
                if check['feature'] == scope_acceptance.FEATURE:
                    scope_acceptance.replay_children(fixture, source)
                if check['feature'] == resource_acceptance.FEATURE:
                    resource_acceptance.replay_children(fixture, source)
                if check['feature'] == unused_acceptance.FEATURE:
                    unused_acceptance.replay_children(fixture, source)
                if check['feature'] == call_tree_acceptance.FEATURE:
                    call_tree_acceptance.replay_children(fixture, source)
                if check['feature'] == 'graph':
                    from graph_acceptance import replay_children
                    replay_children(fixture, source)
                if check['feature'] == 'explore:semantic-resolution':
                    from explore_acceptance import replay_children
                    replay_children(fixture, source)
                fixture._legacy_accessor_pages = check['feature'] == call_hierarchy_contracts.FEATURE and not (
                    has_shared_accessor_probes and source.execute(
                        'SELECT 1 FROM call_hierarchy_shared_accessor_probes WHERE check_id=?', (check['id'],)).fetchone())
                fixture.evaluate(check)
                try:
                    oracle.assert_consumed()
                except ToolError as error:
                    with state:
                        state.execute("UPDATE checks SET verdict='error',error=? WHERE id=?", (str(error), check["id"]))
                outcome, error = state.execute("SELECT verdict,error FROM checks WHERE id=?",
                                               (check['id'],)).fetchone()
                refreshed = (live is not None or archive is not None) and outcome in {'unsupported', 'error'}
                if refreshed:
                    # New normalization may need narrower queries or references
                    # beyond a formerly unsupported response. Recollect the same
                    # feature/subject live; retain the original evidence unchanged.
                    with ExitStack() as oracle_context:
                        refreshed_oracle = live
                        if archive is not None:
                            refreshed_oracle = oracle_context.enter_context(
                                ArchiveOracle(archive, check['id'], live, diagnostics=state))
                        refreshed_fixture = Fixture(root, binary, database, state, refreshed_oracle,
                                                    schedule_followups=False, dependency_graph=dependency_graph,
                                                    lombok=lombok, java_classpath=classpath, source_files=source_files)
                        # Reuse the graph pinned to this replay's source and binary.
                        if check['feature'] in call_hierarchy_contracts.FEATURES | graph_mcp_contracts.FEATURES \
                                and getattr(fixture, '_call_hierarchy_graph_ready', False):
                            refreshed_fixture._call_hierarchy_graph_ready = True
                        if archive is not None and error in {
                            'recorded oracle page is missing',
                            'replay tool differs from the recorded oracle operation',
                            'replay request differs from the recorded oracle scope/query',
                            'recorded oracle operations were not all replayed',
                        } and oracle.has_tool:
                            # A changed request sequence can extend the original
                            # evidence without replacing its exact replies.
                            with ArchiveOracle(source, check['id'], refreshed_oracle, diagnostics=state) as combined:
                                refreshed_fixture.client = combined
                                refreshed_fixture.evaluate(check)
                            outcome = state.execute('SELECT verdict FROM checks WHERE id=?',
                                                    (check['id'],)).fetchone()[0]
                        if outcome in {'unsupported', 'error'}:
                            refreshed_fixture.client = refreshed_oracle
                            if refreshed_fixture._text_snapshot is not None:
                                refreshed_fixture._text_snapshot.client = refreshed_oracle
                            refreshed_fixture.evaluate(check)
                preserve_expected_truth(state, check, source)
                # Evaluation can checkpoint an intermediate verdict before
                # archived-page validation and the live oracle retry.
                with state:
                    state.execute("INSERT INTO replay_finished VALUES (?,?)", (check["id"], refreshed))
            verify_adapter_snapshot(state, contract, adapter_digest())
            if java_dependency_snapshots(root, java_dependency_roots) != dependency_snapshots:
                raise ToolError('Java dependency sources changed during replay. Verification is invalid')
            if lombok and lombok_snapshot(lombok[0]) != lombok:
                raise ToolError('Lombok processor changed during replay. Verification is invalid')
            if java_classpath_snapshot(classpath_entries) != classpath:
                raise ToolError('Java classpath changed during replay. Verification is invalid')
            if source_snapshot(root)[0] != snapshot or mobile_contracts.inventory_snapshot(root) != inventory_hash or file_sha256(binary) != binary_hash:
                raise ToolError("sources or binary changed during replay; verification is invalid")
            if mcp_url and metadata.get('mcp_idea_model'):
                if client.model_fingerprint() != client.fingerprint:
                    raise ToolError('IntelliJ model changed during replay. Verification is invalid')
                client.verify_text_mirror(source_files)
            elif classpath and (model := metadata.get('mcp_idea_model')):
                from idea_model import model_fingerprint
                mirror = metadata.get('mcp_text_mirror')
                if model_fingerprint(Path(model), Path(mirror) if mirror else None) != metadata.get('mcp_idea_model_sha256'):
                    raise ToolError('Java graph model differs from captured evidence')
            counts = {row[0]: row[1] for row in state.execute("SELECT verdict,count(*) FROM checks GROUP BY verdict")}
            remaining = state.execute("SELECT count(*) FROM checks WHERE status!='complete'").fetchone()[0]
            conflicts = state.execute('SELECT count(*) FROM replay_expectation_conflicts').fetchone()[0]
            corrections = state.execute('SELECT count(*) FROM replay_expectation_corrections').fetchone()[0]
            refreshed_checks = state.execute('SELECT coalesce(sum(refreshed),0) FROM replay_finished').fetchone()[0]
            return {"counts": counts, "refreshed_checks": refreshed_checks, "oracle_expectation_conflicts": conflicts,
                    "oracle_expectation_corrections": corrections,
                    "verified": bool(counts.get("pass")) and not remaining and not conflicts and not any(counts.get(key) for key in ("fail", "unsupported", "error")),
                    "verification": str(directory / "verification.sqlite")}
        finally:
            state.close()
    finally:
        if lock is not None:
            lock.close()
        if archive is not None:
            archive.close()
        if batch_source is not None:
            batch_source.close()
        source.close()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--evidence", required=True, type=Path)
    parser.add_argument("--project-root", required=True, type=Path)
    parser.add_argument("--ast-index", default="target/release/ast-index", type=Path)
    parser.add_argument("--output-dir", required=True, type=Path)
    parser.add_argument("--limit", type=int, default=100)
    parser.add_argument("--case-id", action="append", default=[],
                        help="Replay only this exact recorded problem ID. Repeat to select more cases.")
    parser.add_argument("--native-index-evidence", type=Path,
                        help="Reuse the project index from a matching replay and its graph if Java dependencies match.")
    parser.add_argument("--oracle-evidence", type=Path, help="Supplemental captured operations from the identical target snapshot")
    parser.add_argument("--java-dependency-root", type=Path, action='append', default=[],
                        help="Attach an explicit Java source directory to the replay graph")
    parser.add_argument("--java-lombok-jar", type=Path, help="Trusted Lombok JAR for Java source attribution")
    parser.add_argument('--java-classpath-jar', type=Path, action='append', default=[],
                        help='JAR for compiler attribution of Java source calls, in classpath order')
    parser.add_argument('--java-classpath-extra-jar', type=Path, action='append', default=[],
                        help='Supplemental JAR appended after the recorded Java classpath')
    oracle = parser.add_mutually_exclusive_group()
    oracle.add_argument("--mcp-url", help="Read-only oracle for checks requiring new partition/normalization requests")
    oracle.add_argument("--mcp-name", help="Read-only MCP server name from the Codex configuration")
    args = parser.parse_args(argv)
    if args.limit < 1:
        parser.error("limit must be positive")
    try:
        mcp_url = discover_mcp_url(args.mcp_name) if args.mcp_name else args.mcp_url
        result = replay(args.evidence, args.project_root, args.ast_index, args.output_dir, args.limit,
                        mcp_url=mcp_url, oracle_evidence=args.oracle_evidence,
                        java_dependency_roots=tuple(args.java_dependency_root), case_ids=tuple(args.case_id),
                        native_index_evidence=args.native_index_evidence, java_lombok_jar=args.java_lombok_jar,
                        java_classpath_jars=args.java_classpath_jar,
                        java_classpath_extra_jars=args.java_classpath_extra_jar)
        print(canonical_json(result))
        return 0 if result["verified"] else 1
    except (ToolError, OSError) as error:
        print(f"replay failed: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
