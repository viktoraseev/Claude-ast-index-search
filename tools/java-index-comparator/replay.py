#!/usr/bin/env python3
"""Replay a stored problem batch through the live production CLI fixture."""
import argparse
import hashlib
import json
from pathlib import Path
import sqlite3
import sys

from audit import Fixture, InvocationOracle, SCHEMA, check_scope_filter
from build_index import build_ast_index, capture_binary, freeze_binary
from common import McpRemoteError, StreamableHttpMcpClient, ToolError, adapter_digest, canonical_json, connect, file_sha256, source_snapshot, stable_id
from oracle_store import OracleStore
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
    error = McpRemoteError('recorded MCP operation failed; inspect private oracle diagnostic',
                           row['kind'], json.loads(row['response_json']))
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

    def call(self, tool, arguments):
        row = self.source.execute(
            "SELECT response_json FROM pages WHERE check_id=? AND tool=? AND request_json=? ORDER BY page LIMIT 1",
            (self.check_id, tool, canonical_json(arguments)),
        ).fetchone()
        if row is not None:
            return json.loads(row[0])
        if self.live is None:
            replay_diagnostic(self.source, tool, arguments, self.diagnostics)
            raise ToolError("supplemental oracle operation is missing; live oracle required")
        return self.live.call(tool, arguments)


def problem_batch(source, limit: int):
    """Stream the bounded failure batch and every recorded contract error."""
    scope, parameters = check_scope_filter(source)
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
                entries = json.loads(cached['entries_json'])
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
                                      'jdk_structure_sha256': hashlib.sha256(cached['entries_json'].encode()).hexdigest()}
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
    correction = constructor_reference_correction(source, state, check, current) if changed else None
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


def replay(evidence: Path, root: Path, binary: Path, output: Path, limit: int = 100, *, mcp_url: str | None = None, oracle_evidence: Path | None = None) -> dict:
    root, binary, output = root.resolve(), binary.resolve(), output.resolve()
    if output == root or root in output.parents:
        raise ToolError("replay artifacts must be outside the target project")
    source = connect(evidence, read_only=True)
    archive = None
    try:
        metadata = dict(source.execute("SELECT key,value FROM metadata"))
        snapshot, source_files = source_snapshot(root)
        inventory_hash = mobile_contracts.inventory_snapshot(root)
        if str(root) != metadata.get("project_root") or snapshot != metadata.get("snapshot_sha256"):
            raise ToolError("replay target differs from the captured source snapshot")
        if metadata.get('inventory_sha256', inventory_hash) != inventory_hash:
            raise ToolError('replay file-type inventory differs from captured evidence')
        if oracle_evidence is not None:
            archive = connect(oracle_evidence, read_only=True)
            archived_metadata = dict(archive.execute("SELECT key,value FROM metadata"))
            if archived_metadata.get('project_root') != str(root) or archived_metadata.get('snapshot_sha256') != snapshot:
                raise ToolError('supplemental oracle target differs from the captured source snapshot')
            if archived_metadata.get('inventory_sha256', inventory_hash) != inventory_hash:
                raise ToolError('supplemental oracle file-type inventory differs from target')
        binary, binary_hash = capture_binary(binary, output / 'binaries')
        epoch = stable_id({"evidence": str(evidence.resolve()), "snapshot": snapshot, "inventory": inventory_hash, "binary": binary_hash, "limit": limit,
                           "fixture": adapter_digest(), "mcp_url": mcp_url,
                           "oracle_evidence": str(oracle_evidence.resolve()) if oracle_evidence else None})[:20]
        directory = output / epoch
        binary = freeze_binary(binary, directory, binary_hash)
        database = directory / "index.sqlite"
        build_ast_index(str(binary), root, database, snapshot)
        state = connect(directory / "verification.sqlite")
        try:
            state.executescript(SCHEMA)
            state.execute('''CREATE TABLE IF NOT EXISTS replay_expectation_conflicts(
                check_id TEXT PRIMARY KEY REFERENCES checks(id), expected_json TEXT NOT NULL,
                verdict TEXT, diff_json TEXT, error TEXT
            )''')
            state.execute('''CREATE TABLE IF NOT EXISTS replay_expectation_corrections(
                check_id TEXT PRIMARY KEY REFERENCES checks(id), original_expected_json TEXT NOT NULL,
                expected_json TEXT NOT NULL, proof_json TEXT NOT NULL
            )''')
            with state:
                state.executemany("INSERT OR REPLACE INTO metadata VALUES (?,?)", {
                    "project_root": str(root), "snapshot_sha256": snapshot,
                    "binary_sha256": binary_hash, "original_evidence": str(evidence.resolve()),
                    "fixture_sha256": adapter_digest(),
                    "inventory_sha256": inventory_hash,
                    "audit_scope": metadata.get('audit_scope', 'all'),
                }.items())
                state.executemany("INSERT OR REPLACE INTO coverage VALUES (?,?,?)",
                                  source.execute("SELECT feature,status,reason FROM coverage"))
            live = None
            if mcp_url:
                client = StreamableHttpMcpClient(mcp_url)
                if model := metadata.get('mcp_idea_model'):
                    from idea_model import IdeaModelClient
                    client = IdeaModelClient(mcp_url, 120, model=Path(model), root=root, metrics=None)
                    if client.fingerprint != metadata.get('mcp_idea_model_sha256'):
                        raise ToolError('IntelliJ model differs from captured evidence')
                client.initialize()
                live = InvocationOracle(client, state)
                with state:
                    state.execute("DELETE FROM invocation_cache")
            if oracle_evidence is not None:
                with state:
                    state.execute("INSERT OR REPLACE INTO metadata VALUES ('supplemental_oracle_evidence',?)", (str(oracle_evidence.resolve()),))
            refreshed = 0
            snapshot_copied = False
            fixture = None
            hierarchy_ready = False
            has_text_snapshot = source.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='text_snapshot_dependencies'").fetchone()
            for check in problem_batch(source, limit):
                existing = state.execute("SELECT status FROM checks WHERE id=?", (check["id"],)).fetchone()
                if existing and existing[0] == "complete":
                    preserve_expected_truth(state, check, source)
                    continue
                with state:
                    state.execute("INSERT OR REPLACE INTO checks(id,feature,subject) VALUES (?,?,?)", (check["id"], check["feature"], check["subject"]))
                oracle = StoredOracle(source, check["id"], diagnostics=state, subject=check['subject'])
                batch_text = bool(has_text_snapshot and source.execute('SELECT 1 FROM text_snapshot_dependencies WHERE check_id=?', (check['id'],)).fetchone())
                if batch_text and not snapshot_copied:
                    text_snapshot.copy_snapshot(source, state, root)
                    snapshot_copied = True
                if fixture is None:
                    fixture = Fixture(root, binary, database, state, oracle, schedule_followups=False,
                                      batch_text=batch_text)
                else:
                    # One immutable source/index session, not one full-project
                    # fingerprint validation per case. Keep each recorded
                    # request stream separate; final source guards remain below.
                    fixture.client = oracle
                    fixture.batch_text = batch_text
                    if fixture._text_snapshot is not None:
                        fixture._text_snapshot.client = oracle
                if check['feature'] in call_hierarchy_contracts.FEATURES | graph_mcp_contracts.FEATURES | call_tree_mcp_contracts.FEATURES and not hierarchy_ready:
                    call_hierarchy_contracts.plan_methods(state, root, source_files, fixture.structure,
                                                          schedule_checks=False)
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
                fixture.evaluate(check)
                try:
                    oracle.assert_consumed()
                except ToolError as error:
                    with state:
                        state.execute("UPDATE checks SET verdict='error',error=? WHERE id=?", (str(error), check["id"]))
                outcome = state.execute("SELECT verdict FROM checks WHERE id=?", (check['id'],)).fetchone()[0]
                if (live is not None or archive is not None) and outcome in {'unsupported', 'error'}:
                    # New normalization may need narrower queries or references
                    # beyond a formerly unsupported response. Recollect the same
                    # feature/subject live; retain the original evidence unchanged.
                    refreshed_oracle = ArchiveOracle(archive, check['id'], live, diagnostics=state) if archive is not None else live
                    refreshed_fixture = Fixture(root, binary, database, state, refreshed_oracle, schedule_followups=False)
                    # The replay pins its source/index/binary for the whole batch.
                    # Changing only the oracle must not rebuild the same graph.
                    if check['feature'] in call_hierarchy_contracts.FEATURES | graph_mcp_contracts.FEATURES \
                            and getattr(fixture, '_call_hierarchy_graph_ready', False):
                        refreshed_fixture._call_hierarchy_graph_ready = True
                    refreshed_fixture.evaluate(check)
                    refreshed += 1
                preserve_expected_truth(state, check, source)
            if source_snapshot(root)[0] != snapshot or mobile_contracts.inventory_snapshot(root) != inventory_hash or file_sha256(binary) != binary_hash:
                raise ToolError("sources or binary changed during replay; verification is invalid")
            counts = {row[0]: row[1] for row in state.execute("SELECT verdict,count(*) FROM checks GROUP BY verdict")}
            remaining = state.execute("SELECT count(*) FROM checks WHERE status!='complete'").fetchone()[0]
            conflicts = state.execute('SELECT count(*) FROM replay_expectation_conflicts').fetchone()[0]
            corrections = state.execute('SELECT count(*) FROM replay_expectation_corrections').fetchone()[0]
            return {"counts": counts, "refreshed_checks": refreshed, "oracle_expectation_conflicts": conflicts,
                    "oracle_expectation_corrections": corrections,
                    "verified": bool(counts.get("pass")) and not remaining and not conflicts and not any(counts.get(key) for key in ("fail", "unsupported", "error")),
                    "verification": str(directory / "verification.sqlite")}
        finally:
            state.close()
    finally:
        if archive is not None:
            archive.close()
        source.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--evidence", required=True, type=Path)
    parser.add_argument("--project-root", required=True, type=Path)
    parser.add_argument("--ast-index", default="target/release/ast-index", type=Path)
    parser.add_argument("--output-dir", required=True, type=Path)
    parser.add_argument("--limit", type=int, default=100)
    parser.add_argument("--oracle-evidence", type=Path, help="Supplemental captured operations from the identical target snapshot")
    parser.add_argument("--mcp-url", help="Read-only oracle for checks requiring new partition/normalization requests")
    args = parser.parse_args()
    if args.limit < 1:
        parser.error("limit must be positive")
    try:
        result = replay(args.evidence, args.project_root, args.ast_index, args.output_dir, args.limit, mcp_url=args.mcp_url, oracle_evidence=args.oracle_evidence)
        print(canonical_json(result))
        return 0 if result["verified"] else 1
    except (ToolError, OSError) as error:
        print(f"replay failed: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
