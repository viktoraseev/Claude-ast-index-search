#!/usr/bin/env python3
"""Resumable, live differential checks against Index MCP Server.

One fixture executes the actual ast-index CLI for each planned check. Every
round has an isolated rebuilt index and a durable evidence database. Reference
results are consumed only after complete pagination; unknown contracts prevent
the round from being declared successful.
"""

from __future__ import annotations

import argparse
from collections import Counter
from contextlib import closing
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
import fcntl
import fnmatch
from functools import lru_cache
from itertools import islice
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import tempfile
import time
import tomllib
from typing import Any

from common import (
    StreamableHttpMcpClient, ToolError, McpRemoteError, McpRequestTimeout, canonical_json, connect,
    discover_mcp_url, java_identifier_candidates, now_ms, source_snapshot, stable_id,
    java_code_without_literals, adapter_digest,
    file_sha256, is_archive_member_path, java_files, oracle_response_id, reject_invalid_adapter_snapshot,
    verify_adapter_snapshot,
)
from build_index import (build_ast_index, capture_binary, freeze_binary, java_dependency_snapshots,
                         native_file_size_limit, prepare_java_dependency_graph)
from java_structure import (encode_structure, java_classpath_snapshot, jdk_fingerprint,
                            lombok_snapshot, structure_json, structure_server)
from oracle_store import Metrics, OracleStore, Reply, ReplyCache, SCHEMA as ORACLE_SCHEMA
import mobile_contracts
import perl_contracts
import annotation_contracts
import text_snapshot
import lifecycle_contracts
import root_contracts
import cache_collision_contracts
import module_contracts
import arc_module_contracts
import install_contracts
import profile_contracts
import delegate_contracts
import route_contracts
import android_contracts
import android_syntax_contracts
import java_resource_contracts
import vcs_contracts
import rank_contracts
import stack_contracts
import context_contracts
import explore_contracts
import explore_freshness_contracts
import explore_result_contracts
import explore_acceptance
import graph_contracts
import java_receiver_contracts
import java_exception_scope_contracts
import java_local_interface_contracts
import java_colliding_type_contracts
import java_generic_field_contracts
import java_array_receiver_contracts
import java_local_class_contracts
import graph_mcp_contracts
import call_tree_mcp_contracts
import java_callable_site_contracts
import java_overload_context_contracts
import java_pattern_scope_contracts
import java_type_binding_contracts
import java_type_access_contracts
import java_inherited_type_contracts
import java_parent_contracts
import unused_dep_contracts
import java_dependency_contracts
import java_dependency_result_contracts
import java_nested_array_contracts
import java_array_result_contracts
import java_wildcard_result_contracts
import java_wildcard_formal_contracts
import java_on_demand_contracts
import android_dependency_contracts
import format_contracts
import navigation_format_contracts
import file_view_contracts
import outline_contracts
import file_scope_contracts
import navigation_scope_contracts
import caller_scope_contracts
import caller_format_contracts
import search_format_contracts
import module_format_contracts
import insight_scope_contracts
import analysis_scope_contracts
import exploration_format_contracts
import management_format_contracts
import lifecycle_format_contracts
import mutation_format_contracts
import project_format_contracts
import module_scope_contracts
import module_root_contracts
import module_alias_contracts
import java_module_binding_contracts
import java_inherited_import_contracts
import selector_error_contracts
import operation_error_contracts
import scan_error_contracts
import root_error_contracts
import publication_error_contracts
import publication_recovery_contracts
import freshness_error_contracts
import watch_vcs_error_contracts
import watch_event_contracts
import watch_scope_contracts
import graph_root_contracts
import graph_directory_contracts
import graph_ambiguity_contracts
import call_hierarchy_contracts
import parent_acceptance
import scope_acceptance
import java_resource_scope_contracts
import java_resource_definition_contracts
import java_resource_metadata_contracts
import resource_acceptance
import call_tree_acceptance
import graph_acceptance
import unused_acceptance
import java_common_bound_contracts
import java_dependency_gap_contracts
import java_classpath_contracts
import graph_overload_contracts

PARENT_POLICIES = (parent_acceptance, scope_acceptance, resource_acceptance, call_tree_acceptance, graph_acceptance, explore_acceptance, unused_acceptance)
SMOKE_SAMPLE = "SELECT id FROM checks WHERE feature='class-qualified' ORDER BY subject LIMIT ?"


SCHEMA = """
CREATE TABLE IF NOT EXISTS metadata(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS coverage(
    feature TEXT PRIMARY KEY, status TEXT NOT NULL, reason TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS checks(
    id TEXT PRIMARY KEY, feature TEXT NOT NULL, subject TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending', verdict TEXT,
    expected_json TEXT, actual_json TEXT, diff_json TEXT,
    error TEXT, completed_at INTEGER,
    UNIQUE(feature,subject)
);
CREATE INDEX IF NOT EXISTS checks_status ON checks(status, feature, subject);
CREATE INDEX IF NOT EXISTS checks_verdict ON checks(verdict);
CREATE INDEX IF NOT EXISTS checks_schedule ON checks(
    status,(feature='outline' OR feature GLOB 'outline:*'),feature,subject
);
CREATE INDEX IF NOT EXISTS checks_outline_blockers ON checks(id)
    WHERE NOT (feature='outline' OR feature GLOB 'outline:*')
      AND (status!='complete' OR verdict IS NOT 'pass');
CREATE TABLE IF NOT EXISTS source_structures(
    path TEXT PRIMARY KEY, modified INTEGER NOT NULL, size INTEGER NOT NULL, entries_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS java_call_attribution(
    request_key TEXT PRIMARY KEY, bindings_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS source_injection_targets(
    name TEXT NOT NULL, path TEXT NOT NULL, line INTEGER NOT NULL,
    PRIMARY KEY(name,path,line)
);
""" + ORACLE_SCHEMA + mobile_contracts.SCHEMA + text_snapshot.SCHEMA + android_contracts.SCHEMA + call_hierarchy_contracts.SCHEMA + graph_mcp_contracts.SCHEMA + parent_acceptance.SCHEMA + scope_acceptance.SCHEMA


class Unsupported(ToolError):
    pass


class SearchCollectionCap(Unsupported):
    pass


def check_scope_filter(state: sqlite3.Connection):
    """Keep legacy foreign rows durable without scheduling/counting Java work."""
    scope = state.execute("SELECT value FROM metadata WHERE key='audit_scope'").fetchone()
    if scope is None or scope[0] != 'java':
        return '1', ()
    excluded = tuple(sorted(JAVA_EXCLUDED_FEATURES))
    return 'feature NOT IN (' + ','.join('?' for _ in excluded) + ')', excluded


def next_check(state: sqlite3.Connection):
    """Defer outline until all other applicable contracts actually pass.

    The expression/partial indexes keep this O(log N), rather than repeatedly
    scanning all deferred files or all completed checks on large projects.
    """
    scope, parameters = check_scope_filter(state)
    check = state.execute(f"""SELECT * FROM checks WHERE status='pending' AND {scope}
        ORDER BY (feature='outline' OR feature GLOB 'outline:*'),feature,subject LIMIT 1""", parameters).fetchone()
    if check is None:
        return None
    if check['feature'] == 'module-route':
        if child := arc_module_contracts.pending_target_route(state):
            return child
    acceptance = next((policy for policy in PARENT_POLICIES
                       if check['feature'] == policy.FEATURE), None)
    if acceptance is not None:
        child = acceptance.pending_children(state)
        if child is not None:
            return child
    if check['feature'] == 'outline' or check['feature'].startswith('outline:'):
        if state.execute(f"SELECT 1 FROM coverage WHERE status='pending' AND {scope} LIMIT 1", parameters).fetchone():
            return None
        if state.execute(f"""SELECT 1 FROM checks
            WHERE NOT (feature='outline' OR feature GLOB 'outline:*')
              AND (status!='complete' OR verdict IS NOT 'pass') AND {scope} LIMIT 1""", parameters).fetchone():
            return None
    return check


class InvocationOracle:
    READ_ONLY = {"ide_find_class", "ide_find_symbol", "ide_find_file", "ide_find_definition", "ide_find_references",
                 "ide_find_implementations", "ide_type_hierarchy", "ide_search_text", "ide_call_hierarchy"}
    INDEX_RETRY_DELAYS = (1, 2, 4, 8, 16, 30)

    def __init__(self, client: Any, state: sqlite3.Connection, *, metrics=None,
                 max_entries=256, max_bytes=16 * 1024 * 1024):
        self.client, self.state = client, state
        self.metrics = metrics or Metrics(state)
        self.store = OracleStore(state, self.metrics)
        self.memory = ReplyCache(max_entries, max_bytes)

    def call(self, tool: str, arguments: dict[str, Any]) -> Any:
        reusable = tool in self.READ_ONLY and "cursor" not in arguments
        key = stable_id({"tool": tool, "arguments": arguments}) if reusable else None
        if reusable:
            cached = self.memory.get(key)
            if cached is not None:
                self.metrics.record('oracle.memory_hit')
                return cached
            row = self.state.execute("""SELECT r.* FROM oracle_cache c JOIN oracle_responses r
                ON r.id=c.response_id WHERE c.request_key=?""", (key,)).fetchone()
            if row is not None:
                started = time.perf_counter()
                cached = Reply(json.loads(row['response_json']), self.state, row['id'], tool,
                               row['request_json'], len(row['response_json'].encode()))
                self.metrics.record('oracle.disk_decode', time.perf_counter() - started)
                self.memory.put(key, cached)
                return cached
        response = self._request_with_index_wait(tool, arguments, self.INDEX_RETRY_DELAYS if reusable else ())
        return self._capture_reply(tool, arguments, response, key)

    def _request_with_index_wait(self, tool, arguments, delays):
        delays = iter(delays)
        while True:
            try:
                return self._network_call(tool, arguments)
            except (McpRemoteError, McpRequestTimeout) as error:
                self._capture_failure(tool, arguments, error)
                delay = next(delays, None) if isinstance(error, McpRemoteError) and error.index_not_ready() else None
                if delay is None:
                    raise
                time.sleep(delay)

    def _capture_failure(self, tool, arguments, error):
        # This runs on the SQLite-owning thread, never on a network worker.
        with self.state:
            self.store.capture_failure(tool, arguments, error)
            self.metrics.flush()

    def _network_call(self, tool, arguments):
        started = time.perf_counter()
        try:
            return self.client.call(tool, arguments)
        finally:
            self.metrics.record('mcp.tool.' + tool, time.perf_counter() - started)

    def _capture_reply(self, tool, arguments, response, key):
        # Usable cursor pages expire independently and cannot be reused. A
        # bounded prefix proof is different: paginated() rejects it on every
        # use, before following its cursor, and refines the query instead.
        with self.state:
            capture = self.store.capture(tool, arguments, response)
            field = {'ide_find_class': 'classes', 'ide_find_symbol': 'symbols', 'ide_find_file': 'files'}.get(tool)
            rows = capture.get(field) if isinstance(capture, Reply) and field else None
            bounded_prefix = (isinstance(rows, list) and len(rows) >= 500
                              and all(isinstance(row, dict) for row in rows)
                              and not (capture.get('hasMore') and not capture.get('nextCursor')))
            if key is not None and isinstance(capture, Reply) and not any(capture.get(flag) for flag in ('stale', 'truncated', 'incomplete')) and \
                    (bounded_prefix or not any(capture.get(flag) for flag in ('hasMore', 'nextCursor'))):
                self.state.execute('INSERT OR REPLACE INTO oracle_cache VALUES (?,?)', (key, capture.response_id))
                self.memory.put(key, capture)
            self.metrics.flush()
        return capture if isinstance(capture, Reply) else response

    def prefetch(self, tool, requests, *, workers=4):
        """Network workers never touch SQLite; pages remain demand-recorded."""
        if tool not in self.READ_ONLY or not 1 <= workers <= 4:
            raise ToolError('prefetch requires a read-only tool and 1..4 workers')
        if getattr(self.client, 'parallel_safe', False) is not True:
            workers = 1
        started = time.perf_counter()

        def uncached():
            for arguments in requests:
                if 'cursor' in arguments:
                    raise ToolError('cursor pages cannot be prefetched or reused')
                key = stable_id({'tool': tool, 'arguments': arguments})
                if self.memory.get(key) is None and not self.state.execute('SELECT 1 FROM oracle_cache WHERE request_key=?', (key,)).fetchone():
                    yield key, arguments

        if workers == 1:
            for _, arguments in uncached():
                response = self.call(tool, arguments)
                if isinstance(response, dict) and any(response.get(flag) for flag in ('stale', 'truncated')):
                    raise Unsupported('MCP prefetch snapshot is stale or truncated')
        else:
            iterator = iter(uncached())
            with ThreadPoolExecutor(max_workers=workers) as executor:
                futures, pending_keys = {}, set()
                first_error = None

                def refill():
                    # Consume lazily, with at most `workers` requests retained.
                    # A slow peer never prevents an idle worker taking work.
                    nonlocal first_error
                    while len(futures) < workers:
                        try:
                            key, arguments = next(iterator)
                        except StopIteration:
                            break
                        except ToolError as error:
                            first_error = first_error or error
                            break
                        if key not in pending_keys:
                            futures[executor.submit(self._network_call, tool, arguments)] = key, arguments
                            pending_keys.add(key)

                refill()
                while futures:
                    completed, _ = wait(futures, return_when=FIRST_COMPLETED)
                    for future in completed:
                        key, arguments = futures.pop(future)
                        pending_keys.remove(key)
                        try:
                            network_reply = future.result()
                        except (McpRemoteError, McpRequestTimeout) as error:
                            self._capture_failure(tool, arguments, error)
                            if first_error is not None or not isinstance(error, McpRemoteError) or not error.index_not_ready():
                                first_error = first_error or error
                                continue
                            time.sleep(self.INDEX_RETRY_DELAYS[0])
                            try:
                                network_reply = self._request_with_index_wait(tool, arguments, self.INDEX_RETRY_DELAYS[1:])
                            except (ToolError, OSError, subprocess.TimeoutExpired) as retry_error:
                                first_error = retry_error
                                continue
                        except (ToolError, OSError, subprocess.TimeoutExpired) as error:
                            first_error = first_error or error
                            continue
                        response = self._capture_reply(tool, arguments, network_reply, key)
                        if isinstance(response, dict) and any(response.get(flag) for flag in ('stale', 'truncated')):
                            first_error = first_error or Unsupported('MCP prefetch snapshot is stale or truncated')
                    # On an error, stop scheduling, but drain the bounded set
                    # already in flight and durably capture all its outcomes.
                    if first_error is None:
                        refill()
                if first_error is not None:
                    raise first_error
        self.metrics.record('oracle.prefetch_wall', time.perf_counter() - started)


INTERNAL_FEATURES = {'unused-symbols', 'version', 'list-roots', 'subtree:list', 'map'}

LIVE_FEATURES = rank_contracts.FEATURES | vcs_contracts.FEATURES | INTERNAL_FEATURES | lifecycle_contracts.FEATURES | root_contracts.FEATURES | install_contracts.FEATURES | delegate_contracts.FEATURES | {"api", "class", "class-qualified", "symbol", "file", "outline", "imports",
                 "search", "implementations", "hierarchy", "refs", "usages", "callers",
                 "stats", "query", "schema", "db-path", "outline:constructors", "search:files", "search:content", "annotations", "symbol:options", "class:options", "symbol:qualified-pattern", "class:qualified-pattern", "search:references", "search:ranking", "todo", "deprecated", "deeplinks", "suppress", "inject"}

SUPPRESSION_PATTERN = r'@(?:[\w$]+:)?(?:[\w$]+\.)*Suppress(?:Warnings)?\b'


def grep_locations(output: str, root: Path, header_pattern: str, limit: int):
    """Validate counts as well as locations; a JSON/text shape is not coverage."""
    lines = output.splitlines()
    header = re.fullmatch(header_pattern, lines[0]) if lines else None
    if not header or any(re.search(r'\.\.\. and \d+ more', line) for line in lines):
        raise Unsupported('unrecognized or incomplete grep output')
    items = [{'path': match[1], 'line': int(match[2])} for line in lines[1:]
             if (match := re.fullmatch(r'  (\S.*):(\d+)', line))]
    if len(items) != int(header[1]) or len(items) > limit:
        raise Unsupported('grep result count does not match rendered locations')
    return location_keys(items, root)


def coverage_sources(state: sqlite3.Connection) -> dict[str, int]:
    """Keep independent and hybrid checks out of pure MCP coverage totals."""
    prefixes = ('live MCP', 'hybrid MCP/JDK', 'hybrid MCP/source', 'independent JDK',
                'live CLI against database state', 'internal CLI', 'independent source/state')
    return {prefix: state.execute(
        "SELECT count(*) FROM coverage WHERE status='implemented' AND reason LIKE ?",
        (prefix + '%',),
    ).fetchone()[0] for prefix in prefixes}


def location_keys(items: list[dict[str, Any]], root: Path) -> set[tuple[str, int]]:
    result = set()
    for item in items:
        file = relative_path(item.get("file", item.get("path")), root)
        if not file.endswith(".java"):
            continue
        line = item.get("line")
        if not isinstance(line, int) or line < 1:
            raise Unsupported("invalid reference line")
        result.add((file, line))
    return result


def complete_items(value: Any, field: str = "items") -> list[dict[str, Any]]:
    if not isinstance(value, dict) or not isinstance(value.get(field), list):
        raise Unsupported(f"CLI JSON has no {field} array")
    pagination = value.get("pagination", {})
    if not isinstance(pagination, dict):
        raise Unsupported("invalid CLI pagination metadata")
    if field != "items":
        pagination = pagination.get(field, {})
    if not isinstance(pagination, dict):
        raise Unsupported("invalid CLI section pagination")
    if any(pagination.get(key) for key in ("has_more", "hasMore", "truncated")):
        raise Unsupported("ast-index results are truncated")
    if any(not isinstance(item, dict) for item in value[field]):
        raise Unsupported("CLI result contains a non-object")
    return value[field]


def run_command(command: list[str], root: Path, environment: dict[str, str], timeout: int | None = None) -> str:
    if timeout is None:
        arguments = command[3:] if command[1:2] == ['--format'] else command[1:]
        # Graph construction visits the full project before the first caller
        # check. Keep the shorter deadline for individual CLI operations.
        timeout = 120
        if arguments[:2] == ['graph', 'build']:
            try:
                default_timeout = 3600 if environment.get('AST_INDEX_JAVA_MODEL') else 600
                timeout = int(environment.get('AST_INDEX_AUDIT_GRAPH_TIMEOUT', default_timeout))
                if timeout <= 0:
                    raise ValueError
            except ValueError as error:
                raise ToolError('AST_INDEX_AUDIT_GRAPH_TIMEOUT must be a positive number of seconds') from error
    result = subprocess.run(command, cwd=root, env=environment, capture_output=True, text=True, timeout=timeout)
    if result.returncode:
        # Project data may be present in stdout; keep it in evidence, not logs.
        raise ToolError(f"command failed ({result.returncode}): {command[1:3]}")
    return result.stdout


def relative_path(value: Any, root: Path) -> str:
    if not isinstance(value, str) or not value:
        raise Unsupported("missing file path")
    if is_archive_member_path(value):
        raise Unsupported("result belongs to a library archive outside the target source tree")
    path = Path(value)
    if path.is_absolute():
        try:
            return path.relative_to(root).as_posix()
        except ValueError as error:
            raise Unsupported("result is outside the target root") from error
    if ".." in path.parts:
        raise Unsupported("result path traverses outside target")
    return path.as_posix()


def type_keys(items: list[dict[str, Any]], root: Path, name: str, *, qualified: bool = False) -> set[tuple[Any, ...]]:
    result = set()
    for item in items:
        if not isinstance(item, dict):
            raise Unsupported("declaration result contains a non-object")
        if item.get("name") != name:
            continue
        file = relative_path(item.get("file", item.get("path")), root)
        if not file.endswith(".java"):
            continue
        line = item.get("line")
        if not isinstance(line, int) or line < 1:
            raise Unsupported("invalid declaration line")
        # IntelliJ reports records, enums and interfaces as CLASS in this
        # endpoint. Class navigation checks identity, not enum spelling.
        key = (name, file, line)
        if qualified:
            key += (item.get("qualifiedName", item.get("qualified_name")) or "",)
        result.add(key)
    return result


@lru_cache(maxsize=16)
def java_callable_context(path: Path, modified: int, size: int) -> dict[tuple[str, int], tuple[bool, bool]]:
    """Identify constructor and anonymous-member scope without changing source.

    This also distinguishes invocations from method references in the caller
    contract. Source declarations never become oracle results. Cache at most sixteen files,
    keyed by their stat values so replays cannot reuse stale source context.
    """
    code = java_code_without_literals(path.read_text(encoding="utf-8"))
    raw_tokens = list(re.finditer(r"[\w$]+|[^\s]", code))
    tokens = []
    index = 0
    while index < len(raw_tokens):
        if raw_tokens[index].group() != "@" or (index + 1 < len(raw_tokens) and raw_tokens[index + 1].group() == "interface"):
            tokens.append(raw_tokens[index])
            index += 1
            continue
        # Annotation arguments can contain array initializer braces. They are
        # not Java declaration scopes and must not reset the member header.
        index += 2
        while index + 1 < len(raw_tokens) and raw_tokens[index].group() == ".":
            index += 2
        if index < len(raw_tokens) and raw_tokens[index].group() == "(":
            depth = 1
            index += 1
            while index < len(raw_tokens) and depth:
                depth += (raw_tokens[index].group() == "(") - (raw_tokens[index].group() == ")")
                index += 1
    contexts = {}
    scopes: list[tuple[bool, str | None]] = []
    boundary = 0
    line, previous = 1, 0
    for index, token in enumerate(tokens):
        line += code.count("\n", previous, token.start())
        previous = token.start()
        value = token.group()
        if value == "{":
            header = " ".join(t.group() for t in tokens[boundary:index])
            owner = re.search(r"\b(?:class|interface|enum|record)\s+([\w$]+)", header)
            anonymous = bool(re.search(r"\bnew\b", header)) and header.endswith(")")
            scopes.append((anonymous, owner.group(1) if owner else None))
            boundary = index + 1
        elif value == "}":
            if scopes:
                scopes.pop()
            boundary = index + 1
        elif value == ";":
            boundary = index + 1
        elif index + 1 < len(tokens) and tokens[index + 1].group() == "(" and re.fullmatch(r"[\w$]+", value):
            header = " ".join(t.group() for t in tokens[boundary:index])
            # A constructor has no return type and is immediately inside its
            # named type body. A legal method named after its class stays in scope.
            prefix = re.sub(r"@\s*[\w$]+(?:\s*\.\s*[\w$]+)*(?:\s*\([^)]*\))?", "", header)
            prefix = re.sub(r"\b(?:public|protected|private)\b", "", prefix).strip()
            prefix = re.sub(r"^<[^>]+>\s*", "", prefix).strip()
            constructor = bool(scopes and scopes[-1][1] == value and not prefix)
            contexts[(value, line)] = (constructor, any(scope[0] for scope in scopes))
    return contexts


def callable_context(root: Path, file: str, name: str, line: int) -> tuple[bool, bool]:
    path = root / file
    if not path.is_file():
        return False, False
    stat = path.stat()
    return java_callable_context(path, stat.st_mtime_ns, stat.st_size).get((name, line), (False, False))


def declaration_keys(items: list[dict[str, Any]], root: Path, name: str) -> Counter:
    kinds = {
        "class": "type", "interface": "type", "enum": "type", "record": "type",
        "method": "method", "function": "method", "constructor": "method",
        "field": "field", "property": "field", "enum_constant": "field",
        "constant": "field", "symbol": "declaration",
    }
    result = Counter()
    for item in items:
        if not isinstance(item, dict):
            raise Unsupported("declaration result contains a non-object")
        if item.get("name") != name:
            continue
        file = relative_path(item.get("file", item.get("path")), root)
        if not file.endswith(".java"):
            continue
        kind = str(item.get("kind", "")).lower()
        if kind not in kinds:
            raise Unsupported(f"unknown Java declaration kind: {kind}")
        line = item.get("line")
        if not isinstance(line, int) or line < 1:
            raise Unsupported("invalid declaration line")
        _, anonymous = callable_context(root, file, name, line)
        qualified = item.get("qualifiedName", item.get("qualified_name")) or ""
        if anonymous and kinds[kind] == "method":
            # Anonymous types have no Java FQN. IntelliJ attributes their
            # methods to a named outer type; compare name/file/line here.
            qualified = ""
        # Go to Symbol reports enum constants as CLASS and ordinary fields as
        # SYMBOL. Its kind is not an authoritative Java declaration category.
        # Class navigation has its own contract; here compare declaration identity.
        result[(name, "declaration", file, line, qualified)] += 1
    return result


class Fixture:
    def __init__(self, root: Path, binary: Path, database: Path, state: sqlite3.Connection, client: Any,
                 *, schedule_followups: bool = True, batch_text: bool = False,
                 symbol_initials: set[str] | None = None, dependency_graph: Path | None = None,
                 reuse_search_output: bool = False, lombok=None, java_classpath=(), source_files=None):
        self.root, self.binary, self.state, self.client = root, binary, state, client
        client_metrics = getattr(client, 'metrics', None)
        self.metrics = client_metrics if isinstance(client_metrics, Metrics) else Metrics(state)
        self.oracle_store = OracleStore(state, self.metrics)
        self.database = database
        self.dependency_graph = dependency_graph
        self.lombok = lombok
        self.java_classpath = java_classpath
        self.source_files = source_files
        structure_digest = file_sha256(Path(__file__).with_name('JavaStructure.java'))
        old_structure = state.execute("SELECT value FROM metadata WHERE key='structure_sha256'").fetchone()
        if old_structure is None or old_structure[0] != structure_digest:
            with state:
                state.execute('DELETE FROM source_structures')
                state.execute('DELETE FROM java_call_attribution')
                state.execute("INSERT OR REPLACE INTO metadata VALUES ('structure_sha256',?)", (structure_digest,))
        self.schedule_followups = schedule_followups
        self._injection_ready = False
        self._inventory_ready = False
        self._arc_module_graph = None
        self._arc_module_results = None
        self._arc_java_sources = None
        self._java_dependency_results = None
        self._java_on_demand_results = None
        self._android_dependency_results = None
        self.batch_text = batch_text
        self._text_batch_unavailable = False
        self._text_snapshot = None
        self.symbol_initials = symbol_initials
        self._symbol_prefetch_ready = False
        self.reuse_search_output = reuse_search_output
        self._reference_counts_ready = False
        self._lifecycle_results = None
        self._lifecycle_error = None
        self._root_results = None
        self._root_error = None
        self._install_results = None
        self._install_error = None
        self._android_results = None
        self._android_syntax_results = None
        self._java_resource_results = None
        self._context_results = None
        self._explore_results = None
        self._unused_dep_results = None
        self._graph_results = None
        self._receiver_results = None
        self._exception_scope_results = None
        self._local_interface_results = None
        self._colliding_type_results = None
        self._generic_field_results = None
        self._array_receiver_results = None
        self._local_class_results = None
        self._pattern_scope_results = None
        self._type_access_results = None
        self._inherited_type_results = None
        self._parent_results = None
        self._type_binding_results = None
        self._format_results = None
        self._navigation_format_results = None
        self._file_view_results = None
        self._outline_span_results = None
        self._file_scope_results = None
        self._navigation_scope_results = None
        self._caller_scope_results = None
        self._caller_format_results = None
        self._search_format_results = None
        self._insight_scope_results = None
        self._analysis_scope_results = None
        self._exploration_format_results = None
        self._management_format_results = None
        self._lifecycle_format_results = None
        self._mutation_format_results = None
        self._project_format_results = None
        self._module_format_results = None
        self._module_scope_results = None
        self._module_root_results = None
        self._module_alias_results = None
        self._java_module_binding_results = None
        self._java_dependency_result_results = None
        self._java_inherited_import_results = None
        self._selector_error_results = None
        self._operation_error_results = None
        self._scan_error_results = None
        self._root_error_results = None
        self._publication_recovery_results = None
        self._publication_error_results = None
        self._freshness_error_results = None
        self._watch_vcs_error_results = None
        self._watch_event_results = None
        self._watch_scope_results = None
        self._graph_root_results = None
        self._graph_directory_results = None
        self._graph_ambiguity_results = None
        self._vcs_results = None
        self._vcs_budget_results = None
        self._rank_results = None
        self.environment = {
            **os.environ, "AST_INDEX_DB_PATH": str(database),
            "AST_INDEX_ROOT": str(root),
            "AST_INDEX_CACHE_DIR": str(database.parent / "cache"), "NO_COLOR": "1",
        }
        roots = state.execute("SELECT value FROM metadata WHERE key='java_model_source_roots'").fetchone()
        if java_classpath and roots:
            jdk = state.execute("SELECT value FROM metadata WHERE key='jdk_fingerprint'").fetchone()
            config = {'classpath': [str(path) for path, _ in java_classpath],
                      'source_roots': json.loads(roots[0]),
                      'dependency_identity': stable_id([(str(path), digest) for path, digest in java_classpath]),
                      'jdk_identity': jdk[0] if jdk else None}
            idea = state.execute("SELECT value FROM metadata WHERE key='mcp_idea_model'").fetchone()
            if idea:
                from idea_model import compiler_scopes, model_fingerprint
                model = Path(idea[0])
                mirror = state.execute("SELECT value FROM metadata WHERE key='mcp_text_mirror'").fetchone()
                fingerprint = state.execute(
                    "SELECT value FROM metadata WHERE key='mcp_idea_model_sha256'").fetchone()
                if not fingerprint or model_fingerprint(model, Path(mirror[0]) if mirror else None) != fingerprint[0]:
                    raise ToolError('Java graph model differs from captured evidence')
                config['scopes'] = compiler_scopes(model, root, config['classpath'])
                config['source_roots'] = sorted({path for scope in config['scopes'] for path in scope['roots']})
            model_path = database.parent / ('native-java-' + stable_id(config) + '.json')
            with tempfile.TemporaryDirectory(dir=database.parent) as staging:
                manifest = Path(staging) / 'model.json'
                manifest.write_text(canonical_json(config), encoding='utf-8')
                manifest.replace(model_path)
            self.environment['AST_INDEX_JAVA_MODEL'] = str(model_path)

    def structure(self, file: str) -> list[dict[str, Any]]:
        path = self.root / relative_path(file, self.root)
        if not path.is_file():
            return []
        stat = path.stat()
        cached = self.state.execute("SELECT entries_json FROM source_structures WHERE path=? AND modified=? AND size=?",
                                    (file, stat.st_mtime_ns, stat.st_size)).fetchone()
        if cached:
            return json.loads(structure_json(cached[0]))
        entries = structure_server(self.database.parent).read(path)
        with self.state:
            self.state.execute("INSERT OR REPLACE INTO source_structures VALUES (?,?,?,?)",
                               (file, stat.st_mtime_ns, stat.st_size, encode_structure(entries)))
        return entries

    def java_dependency_source_roots(self):
        row = self.state.execute("SELECT value FROM metadata WHERE key='java_dependency_sources'").fetchone()
        return {Path(path).resolve() for path, _ in json.loads(row[0])} if row else set()

    def javac_source_methods(self, file: str, positions):
        return self._javac_source_calls(file, positions, 'source_methods')

    def javac_source_constructors(self, file: str, positions):
        return self._javac_source_calls(file, positions, 'source_constructors')

    def _javac_source_calls(self, file: str, positions, attribution):
        path = self.root / relative_path(file, self.root)
        server = structure_server(self.database.parent)
        document = server.read(path, document=True)
        package = Path(*document['package'].split('.'))
        roots = [self.root]
        models = self.state.execute("SELECT value FROM metadata WHERE key='java_model_source_roots'").fetchone()
        selected = self.java_dependency_source_roots()
        roots.extend(sorted(selected))
        model_roots = set()
        if models:
            model_roots = {Path(item).resolve() for item in json.loads(models[0])
                           if Path(item).resolve().is_relative_to(self.root)}
            roots.extend(sorted(model_roots))
        if package.parts and path.parent.parts[-len(package.parts):] == package.parts:
            candidate = path.parents[len(package.parts)]
            if candidate.is_relative_to(self.root):
                roots.append(candidate)
        roots = list(dict.fromkeys(root.resolve() for root in roots))
        selected.update(root for root in roots if (root / package).is_dir())
        imported_sources = set()
        for imported in document['imports']:
            parts = imported.split('.')
            if parts[-1] == '*':
                selected.update(root for root in roots if root.joinpath(*parts[:-1]).is_dir())
                parts.pop()
            while len(parts) > 1:
                suffix = Path(*parts).with_suffix('.java')
                matches = [root for root in roots if (root / suffix).is_file()]
                if len(matches) > 1:
                    copies = [root / suffix for root in matches]
                    if any(copy.resolve().is_relative_to(self.root) for copy in copies) \
                            or len({file_sha256(copy) for copy in copies}) != 1:
                        return []
                    # Mirrored dependency sources can contain byte-identical copies.
                    # Use the same first root that the sorted javac source path uses.
                    matches = [min(matches)]
                if matches:
                    selected.update(matches)
                    imported_sources.add(matches[0] / suffix)
                    break
                parts.pop()
        source_roots = sorted(selected)
        expanded_roots = sorted(selected | model_roots)
        requested = set(positions)
        positions = sorted(requested)
        # Audit and replay databases already pin the source snapshot, dependency
        # roots, adapter and JDK. Fixtures without that identity remain live.
        checkpoint = self.state.execute(
            "SELECT 1 FROM metadata WHERE key='jdk_fingerprint'").fetchone()
        classpath = tuple(jar for jar, _ in self.java_classpath)
        if classpath and java_classpath_snapshot(classpath) != self.java_classpath:
            raise ToolError('Java classpath changed during Java attribution')

        def attributed(attempts, roots, *, sparse=False, processor=None, processor_sources=()):
            attribute = getattr(server, attribution)
            extra = {}
            if classpath:
                extra['classpath'] = classpath
            if processor is not None:
                jar, _ = processor
                if lombok_snapshot(jar) != processor:
                    raise ToolError('Lombok processor changed during Java attribution')
                extra['lombok'] = jar
                if processor_sources:
                    extra['processor_sources'] = processor_sources
            if not checkpoint:
                return attribute(path, attempts[-1], roots, **extra)
            root_keys = list(map(str, roots))
            requests = []
            for sites in attempts:
                identity = [attribution, str(path), sites, root_keys]
                if classpath:
                    identity.append({'classpath': self.java_classpath})
                if processor is not None:
                    identity.append(processor)
                    if processor_sources:
                        identity.append(list(map(str, processor_sources)))
                requests.append((sites, stable_id(identity)))
            for _, request_key in requests:
                cached = self.state.execute(
                    'SELECT bindings_json FROM java_call_attribution WHERE request_key=?',
                    (request_key,)).fetchone()
                if cached is not None:
                    return json.loads(cached[0])
            # Keep large full-file retries out of new sparse requests while
            # still allowing an existing full-file checkpoint to serve them.
            for sites, request_key in requests[-1:] if sparse else requests:
                bindings = attribute(path, sites, roots, **extra)
                if bindings is not None:
                    with self.state:
                        self.state.execute('INSERT OR REPLACE INTO java_call_attribution VALUES (?,?)',
                                           (request_key, canonical_json(bindings)))
                    return bindings
            return None

        if checkpoint:
            # Javac analyzes the entire file even when asked about one site.
            # Capture nearby sites in the same attribution, bounded by argv size.
            kinds = ({'call', 'method_reference'} if attribution == 'source_methods'
                     else {'constructor_call', 'constructor_reference'})
            file_sites = {(entry['line'], entry['column']) for entry in document['entries']
                          if entry.get('usage_kind') in kinds}
            if requested <= file_sites and len(file_sites) <= 2048:
                positions = sorted(file_sites)
        def attribute_sites(sites, roots, **options):
            exact = sorted(sites)
            attempts = [positions, exact] if len(positions) > len(exact) else [exact]
            # A bounded file batch can serve later checks for other names.
            return attributed(attempts, roots,
                              sparse=len(positions) > max(256, 32 * len(exact)),
                              **options)

        bindings = attribute_sites(requested, source_roots)
        found = [binding for binding in bindings or []
                 if (binding['line'], binding['column']) in requested]
        missing = requested - {(binding['line'], binding['column']) for binding in found}
        if missing and expanded_roots != source_roots:
            # An imported declaration can expose a type from a different
            # module even when the caller never imports that type itself.
            expanded = attribute_sites(missing, expanded_roots)
            found.extend(binding for binding in expanded or []
                         if (binding['line'], binding['column']) in missing)
        if self.lombok:
            processor_sources = []
            processor_roots = [source_roots]
            if expanded_roots != source_roots:
                processor_roots.append(expanded_roots)
            if missing:
                # Lombok visits explicitly compiled units. A source loaded on
                # demand by javac can expose declarations but omit generated members.
                referenced_sources = imported_sources.copy()
                if not package.parts or path.parent.parts[-len(package.parts):] == package.parts:
                    names = {entry['name'] for entry in document['entries']
                             if entry.get('usage_kind') in {'value', 'constructor_call', 'constructor_reference'}
                             and re.fullmatch(r'[A-Za-z_$][\w$]*', entry['name'])}
                    package_dirs = {root / package for root in selected if (root / package).is_dir()}
                    package_dirs.add(path.parent)
                    same_package = {}
                    for directory in sorted(package_dirs):
                        for candidate in directory.iterdir():
                            if candidate.suffix == '.java' and candidate.stem in names and candidate.is_file():
                                same_package.setdefault(candidate.stem, set()).add(candidate)
                    referenced_sources.update(next(iter(candidates)) for candidates in same_package.values()
                                              if len(candidates) == 1)
                for referenced in sorted(referenced_sources - {path}):
                    with referenced.open('rb') as stream:
                        header = stream.read(65536)
                    if re.search(rb'\bimport\s+lombok\.|@lombok\.', header):
                        processor_sources.append(referenced)
                        if len(processor_sources) > 16:
                            processor_sources.clear()
                            break
            processor_attempts = [(roots, ()) for roots in processor_roots]
            if processor_sources:
                processor_attempts.extend((roots, processor_sources) for roots in processor_roots)
            for roots, sources in processor_attempts:
                missing = requested - {(binding['line'], binding['column']) for binding in found}
                if not missing:
                    break
                generated = attributed([sorted(missing)], roots, processor=self.lombok,
                                       processor_sources=sources)
                found.extend(binding for binding in generated or []
                             if (binding['line'], binding['column']) in missing)
            missing = requested - {(binding['line'], binding['column']) for binding in found}
            if missing and attribution == 'source_methods':
                local_sources = [source for source in processor_sources if source.resolve().is_relative_to(self.root)]
                if local_sources:
                    found.extend(server.delombok_source_methods(path, missing, expanded_roots, local_sources,
                                                               lombok=self.lombok[0], classpath=classpath))
        return sorted(found, key=lambda binding: (binding['line'], binding['column']))

    def javac_this_constructor(self, file: str, line: int, column: int):
        path = self.root / relative_path(file, self.root)
        classpath = tuple(jar for jar, _ in self.java_classpath)
        if classpath and java_classpath_snapshot(classpath) != self.java_classpath:
            raise ToolError('Java classpath changed during scan. Evidence is invalid')
        roots = [self.root]
        for entry in self.structure(file):
            qualified = entry.get('qualified_name')
            if entry['kind'] not in {'class', 'enum', 'interface'} or not qualified:
                continue
            package = tuple(qualified.split('.')[:-1])
            if not package or path.parts[-len(package)-1:-1] != package:
                continue
            source_root = path.parents[len(package)]
            if source_root.is_relative_to(self.root) and source_root != self.root:
                roots.append(source_root)
            break
        row = self.state.execute(
            "SELECT value FROM metadata WHERE key='java_dependency_sources'").fetchone()
        if row:
            roots.extend(Path(root) for root, _ in json.loads(row[0]))
        row = self.state.execute(
            "SELECT value FROM metadata WHERE key='java_model_source_roots'").fetchone()
        server = structure_server(self.database.parent)
        if row:
            model_roots = [candidate for item in json.loads(row[0])
                           if (candidate := Path(item).resolve()).is_relative_to(self.root)]
            available = list(dict.fromkeys([*roots, *model_roots]))
            document = server.read(path, document=True)
            imported_roots = {}
            for name in document['imports']:
                parts = name.split('.')
                matches_for_import = set()
                if parts[-1] == '*':
                    matches_for_import.update(base for base in available if base.joinpath(*parts[:-1]).is_dir())
                    parts.pop()
                while len(parts) > 1:
                    suffix = Path(*parts).with_suffix('.java')
                    matches = [base for base in available if (base / suffix).is_file()]
                    if len(matches) > 1:
                        return None
                    if matches:
                        matches_for_import.update(matches)
                        break
                    parts.pop()
                imported_roots[name.rsplit('.', 1)[-1]] = (
                    imported_roots.get(name.rsplit('.', 1)[-1], set()) | matches_for_import)
                roots.extend(sorted(matches_for_import))
        binding = server.this_constructor(path, line, column, list(dict.fromkeys(roots)), classpath=classpath)
        if binding is not None or not row:
            return binding
        enclosing_types = [entry for entry in document['entries']
                           if entry.get('type_kind') and entry['line'] <= line <= entry['end_line']]
        if not enclosing_types:
            return None
        owner = max(enclosing_types, key=lambda entry: (entry['line'], -entry['end_line']))
        lines = path.read_text().splitlines()
        owner_source = '\n'.join(lines[owner['line'] - 1:owner['end_line']])
        identifiers = set(re.findall(r'[\w$]+', owner_source))
        package = Path(*document['package'].split('.'))
        selected = {base for base in model_roots if (base / package).is_dir()}
        for name in identifiers | {'*'}:
            selected.update(imported_roots.get(name, ()))
        if not selected or selected == set(roots):
            return None
        return server.this_constructor(path, line, column, sorted(selected), classpath=classpath)

    def native_navigation_items(self, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        excluded = Counter()
        for file in {relative_path(item.get("path", item.get("file")), self.root) for item in items}:
            if file.endswith('.java'):
                excluded.update((file, entry['name'], entry['line']) for entry in self.structure(file)
                                if entry['kind'] in {'constructor', 'accessor'})
        result = []
        for item in items:
            key = (relative_path(item.get('path', item.get('file')), self.root), item['name'], item['line'])
            if item.get('kind') == 'import':
                continue
            if item.get('kind') == 'function' and excluded[key]:
                excluded[key] -= 1
            else:
                result.append(item)
        return result

    def structure_check(self, check: sqlite3.Row):
        file = relative_path(check['subject'], self.root)
        if not (self.root / file).is_file():
            raise ToolError('source file disappeared during structure verification')
        entries = self.structure(file)
        annotations = {'@' + name for name in (
            'RestController Controller Service Repository Component Entity Table Configuration Bean GetMapping '
            'PostMapping PutMapping DeleteMapping PatchMapping RequestMapping Autowired Override Transactional '
            'SpringBootApplication EnableAutoConfiguration Test BeforeEach AfterEach BeforeAll AfterAll Inject '
            'Singleton Provides Binds Module Data Value Builder AllArgsConstructor NoArgsConstructor Getter Setter Slf4j Log4j2'
        ).split()}
        special = {(entry['name'], entry['line']) for entry in entries
                   if entry['kind'] in {'constructor', 'component', 'accessor'}}
        expected = Counter()
        for entry in entries:
            kind, name = entry['kind'], entry['name']
            if kind == 'parent':
                continue
            if kind == 'annotation':
                if name in annotations:
                    expected[(name, kind, entry['line'])] += 1
            elif kind in {'constructor', 'component', 'accessor', 'method'} and (name, entry['line']) in special:
                expected[(name, 'property' if kind == 'component' else 'function', entry['line'])] += 1
        actual = {'outline': self.cli('outline', file, '--full'),
                  'index': self.cli('symbol', '--pattern', '*', '--in-file', file, '--limit', '1000000')}
        expected_keys = Counter()
        actual_keys = Counter()
        for section, field in (('outline', 'symbols'), ('index', 'items')):
            for key, count in expected.items():
                # Java outlines intentionally omit annotation usages; symbol lookup includes them.
                if section != 'outline' or key[1] != 'annotation':
                    expected_keys[(section, *key)] += count
            for item in complete_items(actual[section], field):
                if section == 'index' and relative_path(item['path'], self.root) != file:
                    continue
                if item['kind'] == 'annotation' or (item['kind'] in {'function', 'property'}
                                                   and (item['name'], item['line']) in special):
                    actual_keys[(section, item['name'], item['kind'], item['line'])] += 1
        return entries, actual, expected_keys, actual_keys

    def native_command(self, *arguments: str) -> tuple[list[str], dict[str, str]]:
        if self.dependency_graph is not None and arguments[0] in {'graph', 'call-tree'}:
            environment = {
                **self.environment, "AST_INDEX_DB_PATH": str(self.dependency_graph),
                "AST_INDEX_CACHE_DIR": str(self.dependency_graph.parent / 'cache'),
            }
            if arguments[:2] not in {('graph', 'build'), ('graph', 'status')}:
                return [str(self.binary), '--local', *arguments], environment
            return [str(self.binary), *arguments], environment
        return [str(self.binary), *arguments], self.environment

    def restore_call_graph(self):
        graph = self.cli('graph', 'status').get('graph', {})
        self._call_hierarchy_graph_ready = graph.get('built') is True and graph.get('stale') is False

    def cli(self, *arguments: str, timeout: int | None = None) -> Any:
        started = time.perf_counter()
        command, environment = self.native_command(*arguments)
        command[1:1] = ["--format", "json"]
        try:
            value = run_command(command, self.root, environment, timeout)
        finally:
            self.metrics.record('cli.' + arguments[0], time.perf_counter() - started)
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError as error:
            raise Unsupported("command does not provide the expected JSON contract") from error
        return parsed

    def text_cli(self, *arguments: str) -> str:
        started = time.perf_counter()
        command, environment = self.native_command(*arguments)
        try:
            return run_command(command, self.root, environment)
        finally:
            self.metrics.record('cli.' + arguments[0], time.perf_counter() - started)

    def call_hierarchy_check(self, check: sqlite3.Row):
        try:
            return call_hierarchy_contracts.exercise(self, check)
        except call_hierarchy_contracts.UnsupportedHierarchy as error:
            raise Unsupported(str(error)) from error

    def graph_mcp_check(self, check: sqlite3.Row):
        try:
            return graph_mcp_contracts.exercise(self, check)
        except graph_mcp_contracts.ScopeUnsupported as error:
            raise Unsupported(str(error)) from error

    def call_tree_mcp_check(self, check: sqlite3.Row):
        try:
            return call_tree_mcp_contracts.exercise(self, check)
        except graph_mcp_contracts.ScopeUnsupported as error:
            raise Unsupported(str(error)) from error

    def paginated(self, check_id: str, tool: str, arguments: dict[str, Any], field: str) -> list[dict[str, Any]]:
        items = []
        cursors = set()
        # Several oracle operations (e.g. overloads) share one check. Preserve
        # every operation, in call order, for exact request-bound replay.
        page = self.state.execute("SELECT coalesce(max(page)+1,0) FROM oracle_pages WHERE check_id=?", (check_id,)).fetchone()[0]
        while True:
            response = self.client.call(tool, arguments)
            self.oracle_store.page(check_id, page, tool, arguments, response)
            # Current Index MCP uses `usages`; older captures use `references`.
            response_field = field
            if tool == "ide_find_references" and isinstance(response, dict) and field not in response:
                response_field = "usages"
            if not isinstance(response, dict) or not isinstance(response.get(response_field), list):
                raise Unsupported(f"MCP {tool} did not return {field}")
            if response.get("stale") or response.get("truncated"):
                raise Unsupported("MCP pagination snapshot is stale or truncated")
            if any(not isinstance(item, dict) for item in response[response_field]):
                raise Unsupported(f"MCP {field} contains a non-object")
            items.extend(response[response_field])
            cursor = response.get("nextCursor")
            if response.get("hasMore") and not cursor:
                raise Unsupported("MCP hasMore=true without nextCursor")
            if cursor and cursor in cursors:
                raise Unsupported("MCP returned a repeated cursor")
            # A broad navigation answer at the existing collection bound is
            # unusable as complete truth even when it has a cursor. Refine the
            # query before fetching pages that will be discarded anyway; large
            # real-project prefixes can lose their cursor during collection.
            if tool in {"ide_find_class", "ide_find_symbol", "ide_find_file"} and len(items) >= 500:
                raise SearchCollectionCap("search reached navigation collection cap; query needs partitioning")
            if not cursor:
                # Text at the collection bound is not complete truth either.
                if tool == "ide_search_text" and len(items) >= 5000:
                    raise SearchCollectionCap("text search reached server collection cap; query needs partitioning")
                if tool == "ide_find_references" and response.get("totalIsExact") is False:
                    raise Unsupported("MCP reference total is not exact")
                break
            cursors.add(cursor)
            page += 1
            arguments = {"project_path": str(self.root), "pageSize": 500, "cursor": cursor}
        return items

    def class_check(self, check: sqlite3.Row) -> tuple[Any, Any, set[Any], set[Any]]:
        subject = check["subject"]
        expected = self.paginated(check["id"], "ide_find_class", {
            "project_path": str(self.root), "query": subject, "language": "Java",
            "matchMode": "exact", "scope": "project_files", "includeGenerated": False,
            "pageSize": 500,
        }, "classes")
        actual = self.cli("class", subject, "--limit", "1000000")
        if not isinstance(actual, dict) or not isinstance(actual.get("items"), list):
            raise Unsupported("class JSON has no items")
        pagination = actual.get("pagination", {})
        if pagination.get("has_more") or pagination.get("hasMore") or pagination.get("truncated"):
            raise Unsupported("ast-index class results are truncated")
        qualified = check["feature"] == "class-qualified"
        return expected, actual, type_keys(expected, self.root, subject, qualified=qualified), type_keys(actual["items"], self.root, subject, qualified=qualified)

    def symbol_check(self, check: sqlite3.Row) -> tuple[Any, Any, set[Any], set[Any]]:
        subject = check["subject"]
        legacy_full_name = getattr(self.client, 'legacy_full_name_symbol', False) is True
        expected = self.oracle_symbols(check, subject, full_name=legacy_full_name)
        actual = self.cli("symbol", subject, "--limit", "1000000")
        if not isinstance(actual, dict) or not isinstance(actual.get("items"), list):
            raise Unsupported("symbol JSON has no items")
        if any(actual.get("pagination", {}).get(key) for key in ("has_more", "hasMore", "truncated")):
            raise Unsupported("ast-index symbol results are truncated")
        actual_keys = declaration_keys(self.native_navigation_items(actual["items"]), self.root, subject)
        if not legacy_full_name:
            expected = self.validate_navigation(check, subject, expected, actual_keys)
        return expected, actual, declaration_keys(expected, self.root, subject), actual_keys

    def file_check(self, check: sqlite3.Row) -> tuple[Any, Any, set[Any], set[Any]]:
        subject = check["subject"]
        expected = self.paginated(check["id"], "ide_find_file", {
            "project_path": str(self.root), "query": subject,
            "scope": "project_files", "includeGenerated": False, "pageSize": 500,
        }, "files")
        actual = self.cli("file", subject, "--limit", "1000000")
        if not isinstance(actual, list) or any(not isinstance(path, str) for path in actual):
            raise Unsupported("file JSON must be a string array")
        expected_keys = {relative_path(item.get("path"), self.root) for item in expected if item.get("name") == subject}
        actual_keys = {relative_path(path, self.root) for path in actual if Path(path).name == subject}
        return expected, actual, expected_keys, actual_keys

    def oracle_symbols(self, check: sqlite3.Row, name: str, *, types: bool = False,
                       full_name: bool = False) -> list[dict[str, Any]]:
        arguments = {
            "project_path": str(self.root), "query": name, "language": "Java",
            "scope": "project_files", "includeGenerated": False, "pageSize": 500,
        }
        if types:
            arguments["matchMode"] = "exact"
            items = self.paginated(check["id"], "ide_find_class", arguments, "classes")
        elif full_name:
            # Legacy captures stored the full response as their expectation.
            # Symbol comparison still selects exact Java declarations by name.
            return self.paginated(check['id'], 'ide_find_symbol', arguments, 'symbols')
        else:
            # Outline used to prime this shared cache first. Delaying outline
            # must not serialize the same expensive searches in search/refs.
            # Prime only when another check actually needs symbol navigation.
            if (not self._symbol_prefetch_ready and self.symbol_initials and
                    isinstance(self.client, InvocationOracle) and
                    getattr(self.client.client, 'parallel_safe', False) is True):
                self.client.prefetch('ide_find_symbol', ({**arguments, 'query': initial}
                                                       for initial in sorted(self.symbol_initials)))
                self._symbol_prefetch_ready = True
            # Complete broad symbol searches contain the exact-name subset.
            # Reuse short queries across checks; refine only the collection cap,
            # never stale pages, invalid responses, or real transport errors.
            for width in range(1, len(name) + 1):
                try:
                    items = self.paginated(check["id"], "ide_find_symbol", {**arguments, "query": name[:width]}, "symbols")
                    break
                except SearchCollectionCap:
                    if width == len(name):
                        raise
        return [item for item in items if item.get("name") == name
                and relative_path(item.get("file", item.get("path")), self.root).endswith(".java")]

    def validate_navigation(self, check, name, expected, actual_keys):
        """Confirm a broad-query mismatch with Go-to-Symbol's full-name query."""
        if declaration_keys(expected, self.root, name) == actual_keys:
            return expected
        items = self.paginated(check['id'], 'ide_find_symbol', {
            'project_path': str(self.root), 'query': name, 'language': 'Java',
            'scope': 'project_files', 'includeGenerated': False, 'pageSize': 500,
        }, 'symbols')
        return [item for item in items if item.get('name') == name
                and relative_path(item.get('file', item.get('path')), self.root).endswith('.java')]

    def outline_check(self, check: sqlite3.Row) -> tuple[Any, Any, set[Any], set[Any]]:
        file = relative_path(check["subject"], self.root)
        code = java_code_without_literals((self.root / file).read_text(encoding="utf-8"))
        # Keep legal dollar/Unicode identifiers, but never ask Go-to-Symbol
        # about numeric literals: Java declaration names cannot start with digits.
        candidates = sorted({name for name in re.findall(r"(?<![\w$])[_$\w]+", code)
                             if not name[0].isdigit()})
        if isinstance(self.client, InvocationOracle) and getattr(self.client.client, 'parallel_safe', False) is True:
            self.client.prefetch('ide_find_symbol', ({
                'project_path': str(self.root), 'query': initial, 'language': 'Java',
                'scope': 'project_files', 'includeGenerated': False, 'pageSize': 500,
            } for initial in sorted({name[0] for name in candidates})))
        expected = []
        for name in candidates:
            expected.extend(item for item in self.oracle_symbols(check, name)
                            if relative_path(item.get("file", item.get("path")), self.root) == file)
        actual = self.cli("outline", file, "--full")
        if not isinstance(actual, dict):
            raise Unsupported("unknown outline output")
        if actual.get("skipped"):
            raise Unsupported("Java outline was skipped")
        items = [{**item, "path": file} for item in complete_items(actual, "symbols")
                 if item.get("kind") != "annotation"]
        def keys(values):
            result = Counter()
            for name in {item["name"] for item in values}:
                for key, count in declaration_keys(values, self.root, name).items():
                    result[key[:4]] += count
            return result
        native = self.native_navigation_items(items)
        if keys(expected) != keys(native):
            refined = []
            for name in sorted({item['name'] for item in expected + native}):
                actual_name_keys = declaration_keys(native, self.root, name)
                confirmed = self.validate_navigation(check, name,
                    [item for item in expected if item['name'] == name], actual_name_keys)
                refined.extend(item for item in confirmed
                               if relative_path(item.get('file', item.get('path')), self.root) == file)
            expected = refined
        return expected, actual, keys(expected), keys(native)

    def imports_check(self, check: sqlite3.Row) -> tuple[Any, Any, set[Any], set[Any]]:
        file = relative_path(check["subject"], self.root)
        references = self.oracle_text(check, {
            "project_path": str(self.root), "query": "import", "wholeWord": True,
            "context": "code", "filePattern": "*.java", "paths": [file], "pageSize": 500,
        })
        source = (self.root / file).read_text(encoding="utf-8")
        source_lines = source.splitlines(keepends=True)
        expected = []
        for reference in references:
            if relative_path(reference.get("file"), self.root) != file:
                raise Unsupported("import oracle returned a different file")
            line, column = reference.get("line"), reference.get("column")
            if not isinstance(line, int) or not isinstance(column, int) or not 1 <= line <= len(source_lines) or column < 1:
                raise Unsupported("invalid import oracle position")
            # IntelliJ columns count UTF-16 code units. Only server-confirmed
            # import anchors are rendered into the CLI's statement representation.
            row = source_lines[line - 1]
            units, character = 0, 0
            while units < column - 1 and character < len(row):
                units += 2 if ord(row[character]) > 0xffff else 1
                character += 1
            if units != column - 1:
                raise Unsupported("import column is not a character boundary")
            tail = row[character:] + "".join(source_lines[line:])
            end = tail.find(";")
            if end < 0 or not re.match(r"import\b", tail):
                raise Unsupported("import oracle anchor does not match the source snapshot")
            code = java_code_without_literals(tail[:end + 1])
            match = re.fullmatch(r"import\s+(static\s+)?([\w$.*\s]+?)\s*;", code)
            if not match:
                raise Unsupported("unrecognized server-confirmed import statement")
            expected.append(("static " if match[1] else "") + re.sub(r"\s+", "", match[2]))
        output = self.text_cli("imports", file)
        lines = output.splitlines()
        if not lines or lines[0] != f"Imports in {file}:":
            raise Unsupported("unrecognized import output")
        actual = []
        for line in lines[1:]:
            value = line.strip()
            if not value or value == "No imports found." or re.fullmatch(r"Total: \d+ imports", value):
                continue
            if not re.fullmatch(r"(?:static\s+)?[\w$.*]+;?", value):
                raise Unsupported("unrecognized Java import entry")
            actual.append(value.rstrip(";"))
        return expected, actual, set(expected), set(actual)

    def search_check(self, check: sqlite3.Row) -> tuple[Any, Any, set[Any], set[Any]]:
        expected = self.oracle_symbols(check, check["subject"])
        actual = self.cli("search", check["subject"], "--limit", "1000000")
        items = complete_items(actual, "symbols")
        actual_keys = declaration_keys(self.native_navigation_items(items), self.root, check['subject'])
        expected = self.validate_navigation(check, check['subject'], expected, actual_keys)
        return expected, actual, declaration_keys(expected, self.root, check['subject']), actual_keys

    def native_search_output(self, query: str):
        # The completed navigation check records the exact unmodified CLI
        # response for this immutable audit epoch.
        if self.reuse_search_output:
            captured = self.state.execute("""
                SELECT actual_json FROM checks
                WHERE feature='search' AND subject=? AND status='complete'
                  AND actual_json IS NOT NULL
            """, (query,)).fetchone()
            if captured is not None:
                self.metrics.record('cli.search_reuse')
                return json.loads(captured[0])
        return self.cli('search', query, '--limit', '1000000')

    def search_files_check(self, check: sqlite3.Row):
        name = check['subject']
        expected = self.paginated(check['id'], 'ide_find_file', {
            'project_path': str(self.root), 'query': name, 'scope': 'project_files',
            'includeGenerated': False, 'pageSize': 500,
        }, 'files')
        actual = self.native_search_output(name)
        def paths(items, *, oracle=False):
            return {relative_path(item['path'], self.root) for item in items
                    if item['path'].endswith('.java') and (not oracle or name.lower() in item['path'].lower())}
        if not isinstance(actual, dict) or not isinstance(actual.get('files'), list):
            raise Unsupported('search JSON has no files array')
        pagination = actual.get('pagination', {})
        if not isinstance(pagination, dict) or not isinstance(pagination.get('files', {}), dict):
            raise Unsupported('invalid search file pagination')
        page = pagination.get('files', {})
        if any(page.get(key) for key in ('has_more', 'hasMore', 'truncated')):
            raise Unsupported('search file results are truncated')
        if any(not isinstance(path, str) for path in actual['files']):
            raise Unsupported('search file result contains a non-path')
        return expected, actual, paths(expected, oracle=True), paths([{'path': path} for path in actual['files']])

    def oracle_text(self, check: sqlite3.Row, arguments: dict[str, Any]):
        try:
            return self.paginated(check['id'], 'ide_search_text', arguments, 'matches')
        except SearchCollectionCap:
            if 'paths' in arguments:
                # A single file still reaching the cap is incomplete evidence.
                raise
            def partition(paths):
                try:
                    matches = self.paginated(check['id'], 'ide_search_text',
                                             {**arguments, 'paths': paths}, 'matches')
                except SearchCollectionCap:
                    if len(paths) == 1:
                        raise
                    middle = len(paths) // 2
                    yield from partition(paths[:middle])
                    yield from partition(paths[middle:])
                    return
                allowed = set(paths)
                if any(relative_path(item.get('file', item.get('path')), self.root) not in allowed
                       for item in matches):
                    raise Unsupported('MCP text partition returned a match outside its requested files')
                yield from matches

            items = []
            paths = (path.relative_to(self.root).as_posix() for path in java_files(self.root))
            while group := list(islice(paths, text_snapshot.TextSnapshot.GROUP_FILES)):
                items.extend(partition(group))
            return items

    def text_search_check(self, check: sqlite3.Row):
        annotation = check['feature'] == 'annotations'
        query = '@' + check['subject'].lstrip('@') if annotation else check['subject']
        arguments = {
            'project_path': str(self.root), 'query': query, 'caseSensitive': True,
            'context': 'all', 'filePattern': '*.java', 'pageSize': 500,
        }
        if self.batch_text and not self._text_batch_unavailable and text_snapshot.TextSnapshot.eligible(query):
            try:
                if self._text_snapshot is None:
                    self._text_snapshot = text_snapshot.TextSnapshot(self.root, self.state, self.client, self.metrics)
                expected = self._text_snapshot.search(check['id'], query)
            except text_snapshot.SnapshotUnavailable:
                self._text_batch_unavailable = True
                self.metrics.record('oracle.text_snapshot_fallback')
                expected = self.oracle_text(check, arguments)
        else:
            expected = self.oracle_text(check, arguments)
        if annotation:
            actual = self.text_cli('annotations', check['subject'], '--limit', '1000000')
            lines = actual.splitlines()
            header = re.fullmatch(r'Classes with .+ \((\d+)\):', lines[0]) if lines else None
            if not header:
                raise Unsupported('unrecognized annotations output')
            items = [{'path': match[1], 'line': int(match[2])} for line in lines[1:]
                     if (match := re.fullmatch(r'  (\S.*):(\d+)', line))]
            if len(items) != int(header[1]) or len(items) >= 1000000:
                raise Unsupported('incomplete annotations output')
        else:
            actual = self.native_search_output(query)
            items = complete_items(actual, 'content_matches')
        return expected, actual, location_keys(expected, self.root), location_keys(items, self.root)

    def semantic_check(self, check: sqlite3.Row) -> tuple[Any, Any, set[Any], set[Any]]:
        feature, name = check["feature"], check["subject"]
        definitions = self.oracle_symbols(check, name, types=feature in {"implementations", "hierarchy"})
        items, parents, children = [], set(), set()
        for definition in definitions:
            location_keys([definition], self.root)
            file = relative_path(definition.get("file", definition.get("path")), self.root)
            anchors = [item for item in self.structure(file) if item['name'] == name
                       and item.get('line') == definition['line'] and item['kind'] not in {'parent', 'usage', 'import', 'accessor'}]
            column = (anchors[0].get('column') if len(anchors) == 1 else None) or definition.get('column') or 1
            arguments = {
                "project_path": str(self.root), "file": file,
                "line": definition["line"], "column": column,
                "scope": "project_files", "includeGenerated": False, "pageSize": 500,
            }
            if feature == "hierarchy":
                response = self.client.call("ide_type_hierarchy", {k: v for k, v in arguments.items() if k != "pageSize"})
                page = self.state.execute("SELECT coalesce(max(page)+1,0) FROM pages WHERE check_id=?", (check["id"],)).fetchone()[0]
                with self.state:
                    self.state.execute("INSERT INTO pages VALUES (?,?,?,?,?)", (check["id"], page, canonical_json({k: v for k, v in arguments.items() if k != "pageSize"}), canonical_json(response), "ide_type_hierarchy"))
                if not isinstance(response, dict) or any(not isinstance(response.get(field), list) for field in ("supertypes", "subtypes")):
                    raise Unsupported("unknown hierarchy response")
                if any(response.get(key) for key in ("stale", "truncated", "hasMore", "nextCursor")):
                    raise Unsupported("incomplete hierarchy response")
                # The CLI exposes explicit parents, including external types, while
                # project-only IDE hierarchy omits libraries and adds implicit JVM parents.
                # Parse those source edges independently; retain MCP for child navigation.
                parents.update(entry['name'].rsplit('.', 1)[-1] for entry in self.structure(arguments['file'])
                               if entry['kind'] == 'parent' and entry['owner'] == name)
                children.update((item["name"].rsplit(".", 1)[-1], relative_path(item.get("file", item.get("path")), self.root))
                                for item in response["subtypes"])
            else:
                tool, field = ("ide_find_implementations", "implementations") if feature == "implementations" else ("ide_find_references", "references")
                page_start = self.state.execute('SELECT coalesce(max(page)+1,0) FROM pages WHERE check_id=?', (check['id'],)).fetchone()[0]
                found = self.paginated(check["id"], tool, arguments, field)
                response = json.loads(self.state.execute('SELECT response_json FROM pages WHERE check_id=? AND page=?', (check['id'], page_start)).fetchone()[0])
                resolved = response.get('resolvedSymbol')
                if tool == 'ide_find_references' and resolved is not None:
                    if not isinstance(resolved, dict) or resolved.get('name') != name:
                        # Enum-constant positions can resolve the enum constructor
                        # even on the constant's identifier. Request its FQN member.
                        qualified = definition.get('qualifiedName')
                        if not isinstance(qualified, str) or not qualified:
                            raise Unsupported('reference oracle resolved a different declaration without an FQN')
                        member = any(anchor['kind'] in {'constant', 'property', 'method'} for anchor in anchors)
                        if member:
                            owner, separator, segment = qualified.rpartition('.')
                            if not separator or segment != name:
                                raise Unsupported('cannot form a qualified reference member')
                            qualified = owner + '#' + segment
                        request = {key: value for key, value in arguments.items() if key not in {'file', 'line', 'column'}}
                        request.update(language='Java', symbol=qualified)
                        page_start = self.state.execute('SELECT coalesce(max(page)+1,0) FROM pages WHERE check_id=?', (check['id'],)).fetchone()[0]
                        found = self.paginated(check['id'], tool, request, field)
                        response = json.loads(self.state.execute('SELECT response_json FROM pages WHERE check_id=? AND page=?', (check['id'], page_start)).fetchone()[0])
                        if not isinstance(response.get('resolvedSymbol'), dict) or response['resolvedSymbol'].get('name') != name:
                            raise Unsupported('qualified reference oracle resolved a different declaration')
                items.extend(found)
        if feature == "hierarchy":
            actual = self.text_cli("hierarchy", name, "--limit", "1000000")
            actual_parents, actual_children = set(), set()
            for line in actual.splitlines():
                value = line.strip()
                parent = re.fullmatch(r"(.+) \((?:extends|implements)\)", value)
                child = re.fullmatch(r"(.+) \[[\w_]+\]: (.+)", value)
                if parent:
                    actual_parents.add(parent[1].rsplit(".", 1)[-1])
                elif child:
                    actual_children.add((child[1].rsplit(".", 1)[-1], relative_path(child[2], self.root)))
                elif not value or value.startswith(("Hierarchy for '", "Parents:", "Children (")):
                    continue
                elif value == f"Class '{name}' not found.":
                    actual_parents.add("<missing target>")
                else:
                    raise Unsupported("unrecognized hierarchy output")
            return {"parents": sorted(parents), "children": sorted(children)}, actual, {("parent", p) for p in parents} | {("child", *c) for c in children}, {("parent", p) for p in actual_parents} | {("child", *c) for c in actual_children}
        actual = self.cli(feature, name, "--limit", "1000000")
        if feature == "implementations":
            return items, actual, location_keys(items, self.root), location_keys(complete_items(actual), self.root)
        syntax = []
        if feature in {'refs', 'usages', 'callers'}:
            for path in java_files(self.root):
                file = path.relative_to(self.root).as_posix()
                syntax.extend({**entry, 'file': file} for entry in self.structure(file)
                              if entry['kind'] != 'parent' and entry['name'] == name
                              and not entry.get('implicit', False))
        imports = [item for item in items if str(item.get("type", "")).upper() == "IMPORT"]
        usages = [item for item in items if str(item.get("type", "")).upper() != "IMPORT"]
        # Name-only CLI references span all Java namespaces. The syntax oracle
        # supplies lexical sites (including same-name external members), while
        # the IDE still confirms project declarations and their semantic sites.
        lexical_locations = {(entry['file'], entry['line']) for entry in syntax if entry['kind'] == 'usage'}
        # IDE enum constructor edges can point at constants where the type's
        # identifier never appears. Name-only CLI references require an explicit
        # syntactic mention, so retain semantic sites only within that scope.
        usages = [item for item in usages if location_keys([item], self.root) <= lexical_locations]
        usages.extend(entry for entry in syntax if entry['kind'] == 'usage')
        imports.extend(entry for entry in syntax if entry['kind'] == 'import')
        definitions = definitions + [{**entry, 'kind': 'function'} for entry in syntax if entry['kind'] in {'constructor', 'accessor'}]
        expected = {"definitions": definitions, "imports": imports, "usages": usages}
        if feature == "refs":
            def keys(value):
                declarations = declaration_keys(value["definitions"], self.root, name)
                return {("definition", d[2], d[3]) for d in declarations} | {("import", *loc) for loc in location_keys(value["imports"], self.root)} | {("usage", *loc) for loc in location_keys(value["usages"], self.root)}
            for field in expected:
                complete_items(actual, field)
            return expected, actual, keys(expected), keys(actual)
        expected_locations = location_keys(usages, self.root)
        if feature == "callers":
            # Callers is a lexical call-site command. Semantic references such
            # as method references (obj::run) do not meet that CLI contract.
            calls = set()
            for file, line in expected_locations:
                path = self.root / file
                stat = path.stat()
                if (name, line) in java_callable_context(path, stat.st_mtime_ns, stat.st_size):
                    calls.add((file, line))
            expected_locations = calls
        return expected, actual, expected_locations, location_keys(complete_items(actual), self.root)

    def grep_check(self, check: sqlite3.Row):
        feature = check['feature']
        patterns = {
            'todo': r'//.*(TODO|FIXME|HACK)|#.*(TODO|FIXME|HACK)',
            'deprecated': r'@Deprecated|@Obsolete|@available\s*\([^)]*deprecated|#\[deprecated|#.*DEPRECATED|=head.*DEPRECATED|@deprecated|\[\[deprecated',
            'deeplinks': r'[Dd]eep[Ll]ink|@DeepLink|DeepLinkHandler|@AppLink|NavDeepLink|android:scheme|openURL|application\([^)]*open:|handleOpen|CFBundleURLSchemes|UniversalLink|NSUserActivity',
        }
        expected = self.oracle_text(check, {
            'project_path': str(self.root), 'query': patterns[feature], 'regex': True,
            'caseSensitive': True, 'context': 'all', 'filePattern': '*.java', 'pageSize': 500,
        })
        actual = self.text_cli(feature, '--limit', '1000000')
        if any(re.search(r'\.\.\. and \d+ more', line) for line in actual.splitlines()):
            raise Unsupported('grep output omits collected locations')
        items = [{'path': match[1], 'line': int(match[2])} for line in actual.splitlines()
                 if (match := re.fullmatch(r'  (\S.*):(\d+)', line))]
        return expected, actual, location_keys(expected, self.root), location_keys(items, self.root)

    def suppression_check(self, check: sqlite3.Row):
        query = json.loads(check['subject'])['query']
        pattern = SUPPRESSION_PATTERN
        if query:
            literal = re.escape(query)
            pattern = f'(?:{pattern}).*(?i:{literal})|(?i:{literal}).*(?:{pattern})'
        expected = self.oracle_text(check, {
            'project_path': str(self.root), 'query': pattern, 'regex': True,
            'caseSensitive': True, 'context': 'all', 'filePattern': '*.java', 'pageSize': 500,
        })
        arguments = [] if query is None else [query]
        actual = self.text_cli('suppress', *arguments, '--limit', '1000000')
        locations = grep_locations(actual, self.root, r'@Suppress annotations \((\d+)\):', 1000000)
        if len(locations) >= 1000000:
            raise Unsupported('suppression result reached CLI collection limit')
        return expected, actual, location_keys(expected, self.root), locations

    def mobile_text_check(self, check: sqlite3.Row):
        """Execute lexical searches; absent languages are independent evidence."""
        if not self._inventory_ready:
            mobile_contracts.inventory(self.state, self.root)
            self._inventory_ready = True
        feature = check['feature']
        contracts = perl_contracts if feature in perl_contracts.EXTENSIONS else mobile_contracts
        query = json.loads(check['subject'])['query']
        status, reason = contracts.applicability(self.state, feature)
        if status == 'pending':
            raise Unsupported(reason)
        expected = set()
        for row in contracts.applicable_paths(self.state, feature):
            file = row['path']
            path = self.root / file
            if file_sha256(path) != row['sha256']:
                raise ToolError('lexical source changed after inventory')
            pattern = contracts.query_pattern(feature, query, row['extension'])
            # Partition by inventory file before querying, so every pagination
            # chain has an explicit language/root scope and the Java fallback
            # cannot silently erase Kotlin/Swift matches at the collection cap.
            matches = self.paginated(check['id'], 'ide_search_text', {
                'project_path': str(self.root), 'query': pattern, 'regex': True,
                'caseSensitive': True, 'context': 'all',
                'filePattern': '*' + row['extension'], 'paths': [file], 'pageSize': 500,
            }, 'matches')
            locations = set()
            for match in matches:
                line = match.get('line')
                if relative_path(match.get('file', match.get('path')), self.root) != file or not isinstance(line, int) or line < 1:
                    raise Unsupported('lexical text oracle returned an invalid scope/location')
                locations.add(line)
            # Only one file is retained at a time, and oracle columns on the
            # same line collapse into the CLI's line-oriented identity.
            with path.open(encoding='utf-8') as source:
                for number, line in enumerate(source, 1):
                    if number not in locations:
                        continue
                    locations.remove(number)
                    if not re.search(pattern, line):
                        raise Unsupported('lexical oracle anchor differs from source snapshot')
                    if contracts.accepts(feature, query, line):
                        expected.add((file, number))
                        if len(expected) >= 1000000:
                            raise Unsupported('lexical search exceeds bounded CLI collection limit')
            if locations:
                raise Unsupported('lexical oracle line exceeds source snapshot')
        ordered = sorted(expected)
        if len(ordered) >= 1000000:
            raise Unsupported('lexical search exceeds bounded CLI collection limit')
        arguments = [] if query is None else [query]
        outputs, expected_keys, actual_keys = {}, set(), set()
        for limit in sorted({0, 1, 3, 1000000}):
            output = self.text_cli(feature, *arguments, '--limit', str(limit))
            outputs[str(limit)] = output
            actual = contracts.output_locations(feature, output, self.root, limit)
            expected_keys.update((limit, index, *location) for index, location in enumerate(ordered[:limit]))
            actual_keys.update((limit, index, *location) for index, location in enumerate(actual))
        return {'source': reason, 'locations': ordered}, outputs, expected_keys, actual_keys

    def annotation_function_check(self, check: sqlite3.Row):
        if not self._inventory_ready:
            mobile_contracts.inventory(self.state, self.root)
            self._inventory_ready = True
        feature = check['feature']
        query = json.loads(check['subject'])['query']
        status, reason = annotation_contracts.applicability(self.state, feature, self.root)
        if status == 'pending':
            raise Unsupported(reason)
        expected = {}
        pattern = annotation_contracts.pattern(feature)
        applicable = annotation_contracts.applicable_paths(self.state, feature) if status == 'implemented' else ()
        for row in applicable:
            if row['size'] > annotation_contracts.MAX_SOURCE_BYTES:
                raise Unsupported('annotation source exceeds bounded parser size')
            path = self.root / row['path']
            fingerprint = file_sha256(path)
            stat = path.stat()
            if stat.st_size != row['size'] or stat.st_mtime_ns != row['modified'] or (row['sha256'] and fingerprint != row['sha256']):
                raise ToolError('annotation source changed after inventory')
            matches = self.paginated(check['id'], 'ide_search_text', {
                'project_path': str(self.root), 'query': pattern, 'regex': True,
                'caseSensitive': True, 'context': 'all',
                'filePattern': '*' + row['extension'], 'paths': [row['path']], 'pageSize': 500,
            }, 'matches')
            anchors = set()
            for match in matches:
                line = match.get('line')
                if relative_path(match.get('file', match.get('path')), self.root) != row['path'] or type(line) is not int or line < 1:
                    raise Unsupported('annotation oracle returned an invalid scope/location')
                anchors.add(line)
            remaining = anchors.copy()
            with path.open(encoding='utf-8') as source:
                for number, line in enumerate(source, 1):
                    if number in remaining:
                        if not re.search(pattern, line):
                            raise Unsupported('annotation oracle anchor differs from source')
                        remaining.remove(number)
            if remaining:
                raise Unsupported('annotation oracle line exceeds source')
            try:
                for entry in annotation_contracts.declarations(self, row):
                    if entry['annotation'] not in annotation_contracts.ANNOTATIONS[feature]:
                        continue
                    if entry['anchor'] not in anchors:
                        raise Unsupported('independent declaration has no MCP annotation anchor')
                    accepts = ((entry['return_type'] is not None and entry['return_type'].endswith(query))
                               if feature == 'provides' else
                               (not query or query.lower() in entry['name'].lower()))
                    if accepts:
                        line = entry['anchor'] if feature == 'provides' else entry['line']
                        identity = (row['path'], line, entry['declaration'])
                        expected[identity] = ((row['path'], line) if feature == 'provides' else
                                              (row['path'], line, entry['name']))
                        if len(expected) >= 1000000:
                            raise Unsupported('annotation functions exceed bounded CLI limit')
            except annotation_contracts.UnresolvedSyntax as error:
                raise Unsupported(str(error)) from error
            if file_sha256(path) != fingerprint:
                raise ToolError('annotation source changed during comparison')
        ordered = [expected[identity] for identity in sorted(expected)]
        arguments = [] if query is None else [query]
        outputs, expected_keys, actual_keys = {}, set(), set()
        if annotation_contracts.java_scope(self.state):
            # Native provides has no language filter. Compare every Java result
            # from the full page; foreign rows must not consume the Java limit.
            full_limit = 1000000
            output = self.text_cli(feature, *arguments, '--limit', str(full_limit))
            outputs[str(full_limit)] = output
            full = annotation_contracts.output_locations(feature, output, self.root, full_limit)
            if len(full) >= full_limit:
                raise Unsupported('mixed-language annotation result reached CLI collection limit')
            java = [entry for entry in full if Path(entry[0]).suffix == '.java']
            expected_keys.update(('java', index, *entry) for index, entry in enumerate(ordered))
            actual_keys.update(('java', index, *entry) for index, entry in enumerate(java))
            for limit in (0, 1, 3):
                output = self.text_cli(feature, *arguments, '--limit', str(limit))
                outputs[str(limit)] = output
                actual = annotation_contracts.output_locations(feature, output, self.root, limit)
                expected_keys.update(('native-prefix', limit, index, *entry)
                                     for index, entry in enumerate(full[:limit]))
                actual_keys.update(('native-prefix', limit, index, *entry)
                                   for index, entry in enumerate(actual))
            return {'source': reason, 'locations': ordered}, outputs, expected_keys, actual_keys
        for limit in (0, 1, 3, 1000000):
            output = self.text_cli(feature, *arguments, '--limit', str(limit))
            outputs[str(limit)] = output
            actual = annotation_contracts.output_locations(feature, output, self.root, limit)
            expected_keys.update((limit, index, *location) for index, location in enumerate(ordered[:limit]))
            actual_keys.update((limit, index, *location) for index, location in enumerate(actual))
        return {'source': reason, 'locations': ordered}, outputs, expected_keys, actual_keys

    def injection_check(self, check: sqlite3.Row):
        name = check['subject']
        if not self._injection_ready:
            # Sources are frozen for an audit/replay invocation and validated
            # again at its end. Rebuild derived truth for every new fixture;
            # an interrupted build is never a reusable completeness marker.
            with self.state:
                self.state.execute('DELETE FROM source_injection_targets')
            for path in java_files(self.root):
                file = path.relative_to(self.root).as_posix()
                entries = self.structure(file)
                with self.state:
                    self.state.executemany('INSERT OR IGNORE INTO source_injection_targets VALUES (?,?,?)',
                        ((target['name'], file, target['line']) for entry in entries
                         if entry['kind'] == 'annotation' for target in entry.get('injection_targets', [])))
            self._injection_ready = True
        expected = [{'file': row['path'], 'line': row['line']} for row in self.state.execute(
            'SELECT path,line FROM source_injection_targets WHERE name=? ORDER BY path,line', (name,))]
        actual = self.text_cli('inject', name, '--limit', '1000000')
        locations = grep_locations(actual, self.root, r"Injection points for '.+' \((\d+)\):", 1000000)
        if len(locations) >= 1000000:
            raise Unsupported('injection result reached CLI collection limit')
        return expected, actual, location_keys(expected, self.root), locations

    def option_check(self, check: sqlite3.Row):
        file = relative_path(check['subject'], self.root)
        command = check['feature'].split(':')[0]
        qualified_contract = check['feature'].endswith(':qualified-pattern')
        kind_map = {'constructor': 'function', 'method': 'function', 'accessor': 'function',
                    'component': 'property'}
        significant = set(('RestController Controller Service Repository Component Entity Table Configuration Bean '
            'GetMapping PostMapping PutMapping DeleteMapping PatchMapping RequestMapping Autowired Override Transactional '
            'SpringBootApplication EnableAutoConfiguration Test BeforeEach AfterEach BeforeAll AfterAll Inject Singleton '
            'Provides Binds Module Data Value Builder AllArgsConstructor NoArgsConstructor Getter Setter Slf4j Log4j2').split())
        entries = []
        paths = (entry['path'] for entry in self.source_files) if self.source_files is not None else (
            path.relative_to(self.root).as_posix() for path in java_files(self.root)
        )
        for relative in paths:
            if file not in relative:
                continue
            for item in self.structure(relative):
                if item['kind'] in {'parent', 'usage'} or (item['kind'] == 'annotation' and item['name'].lstrip('@') not in significant):
                    continue
                kind = kind_map.get(item['kind'], item['kind'])
                if command == 'class' and kind not in {'class', 'interface', 'enum'}:
                    continue
                entries.append({**item, 'kind': kind, 'path': relative})
        expected, actual = Counter(), Counter()
        outputs = {}
        def record(label, arguments, selected, *, content=False):
            value = self.cli(command, *arguments, '--in-file', file, '--limit', '1000000')
            outputs[label] = value
            items = complete_items(value)
            for item in selected:
                expected[(label, item['name'], item['kind'], item['path'], item['line'])] += 1
            for item in items:
                actual[(label, item['name'], item['kind'], relative_path(item['path'], self.root), item['line'])] += 1
            if qualified_contract:
                for item in selected:
                    expected[(label, 'qualified', item['name'], item['kind'], item['path'], item['line'], item.get('qualified_name'))] += 1
                for item in items:
                    actual[(label, 'qualified', item['name'], item['kind'], relative_path(item['path'], self.root), item['line'], item.get('qualified_name'))] += 1
            pagination = value.get('pagination', {})
            expected[(label, 'total', len(selected))] += 1
            actual[(label, 'total', pagination.get('total'))] += 1
            if content:
                spans = {(i['path'], i['name'], i['kind'], i['line']): i for i in selected
                         if i['kind'] != 'annotation' and i.get('end_line', i['line']) >= i['line']}
                for item in items:
                    key = (relative_path(item['path'], self.root), item['name'], item['kind'], item['line'])
                    oracle = spans.get(key)
                    if oracle is None:
                        continue
                    lines = (self.root / key[0]).read_text(encoding='utf-8').splitlines()
                    start, end = oracle['line'], oracle['end_line']
                    # Source display has a documented 60-line window. Compare
                    # source lines and range, rather than merely checking JSON keys.
                    snippet = item.get('content')
                    rendered = []
                    if isinstance(snippet, str):
                        for row in snippet.splitlines():
                            match = re.fullmatch(r'\s*(\d+)\t(.*)', row)
                            if not match:
                                raise Unsupported('invalid numbered source body')
                            rendered.append((int(match[1]), match[2]))
                    expected_rows = list(enumerate(lines[start - 1:min(end, start + 59)], start))
                    expected[(label, 'body', *key, canonical_json(expected_rows), end, end >= start + 60)] += 1
                    actual[(label, 'body', *key, canonical_json(rendered), item.get('end_line'), item.get('truncated'))] += 1
        if qualified_contract:
            # Qualified patterns must use independent syntax names, not names
            # read from the same native index that the CLI searches.
            patterns = {'*.*'}
            for entry in entries:
                qualified = entry.get('qualified_name')
                if qualified and '.' in qualified:
                    patterns.add(qualified.rsplit('.', 1)[0] + '.*')
                    break
            for pattern in sorted(patterns):
                record('qualified:' + pattern, ['--pattern', pattern], [entry for entry in entries
                    if fnmatch.fnmatchcase((entry.get('qualified_name') or entry['name']).lower(), pattern.lower())])
            if command == 'symbol' and entries:
                seed = entries[0]['name']
                pattern = next((value for value in sorted(patterns) if value != '*.*'), '*.*')
                for kind in sorted({entry['kind'] for entry in entries}):
                    record('qualified-kind:' + kind, ['--pattern', pattern, '--type', kind], [entry for entry in entries
                        if entry['kind'] == kind and fnmatch.fnmatchcase(
                            (entry.get('qualified_name') or entry['name']).lower(), pattern.lower())])
                    record('fuzzy-kind:' + kind, [seed, '--fuzzy', '--type', kind], [entry for entry in entries
                        if entry['kind'] == kind and seed.lower() in entry['name'].lower()])
            return entries, outputs, expected, actual
        record('pattern', ['--pattern', '*'], entries)
        if entries:
            seed = next((i['name'] for i in entries if i['kind'] in {'class', 'interface', 'enum'}), entries[0]['name'])
            pattern = seed[:max(1, len(seed) // 2)] + '*'
            selected = [i for i in entries if fnmatch.fnmatchcase(i['name'].lower(), pattern.lower())]
            record('glob', ['--pattern', pattern], selected)
            record('fuzzy', [seed, '--fuzzy'], [i for i in entries if seed.lower() in i['name'].lower()])
        # A negative scope still executes the full command and must return no declarations.
        record('module', ['--pattern', '*', '--module', '__audit_absent_module__'], [])
        if command == 'symbol':
            for kind in sorted({i['kind'] for i in entries}):
                selected = [i for i in entries if i['kind'] == kind]
                record('kind:' + kind, ['--pattern', '*', '--type', kind, '--with-content'], selected, content=True)
        return entries, outputs, expected, actual

    def search_aggregation_check(self, check: sqlite3.Row):
        query = check['subject']
        if not self._reference_counts_ready:
            with closing(connect(self.database, read_only=True)) as source, self.state:
                self.state.execute('DROP TABLE IF EXISTS temp.audit_reference_counts')
                self.state.execute('''CREATE TEMP TABLE audit_reference_counts(
                    normalized BLOB NOT NULL, name TEXT NOT NULL, frequency INTEGER NOT NULL,
                    PRIMARY KEY(normalized, name)
                ) WITHOUT ROWID''')
                rows = source.execute('SELECT name,count(*) FROM refs GROUP BY name')
                self.state.executemany(
                    'INSERT OR REPLACE INTO audit_reference_counts VALUES (?,?,?)',
                    ((name.lower().encode('utf-8'), name, frequency) for name, frequency in rows),
                )
            self._reference_counts_ready = True
        # UTF-8 never uses 0xff, so both ends of the byte range implement the
        # same prefix predicate as Python's lower().startswith(), including Unicode.
        prefix = query.lower().encode('utf-8')
        expected = [tuple(row) for row in self.state.execute('''
            SELECT name,frequency FROM audit_reference_counts
            WHERE normalized >= ? AND normalized < ?
            ORDER BY frequency DESC,name
        ''', (prefix, prefix + b'\xff'))]
        actual = self.native_search_output(query)
        items = complete_items(actual, 'references')
        actual_keys = {(index, item['name'], item['usage_count']) for index, item in enumerate(items)}
        return expected, actual, {(index, *item) for index, item in enumerate(expected)}, actual_keys

    def search_ranking_check(self, check: sqlite3.Row):
        query = check['subject']
        full = self.cli('search', query, '--fuzzy', '--limit', '1000000')
        items = complete_items(full, 'symbols')
        files = full.get('files')
        if not isinstance(files, list):
            raise Unsupported('search has no file ranking')
        # Relevance tiers are public search semantics: exact matches precede
        # other fuzzy matches. Compare identities and limited-page stability too.
        expected, actual = set(), set()
        for section, values in [('symbols', items), ('files', files)]:
            tiers = []
            for value in values:
                name = value['name'] if section == 'symbols' else Path(value).name
                tiers.append(0 if name.lower() == query.lower() else 1)
            expected.add((section, 'tiers', tuple(sorted(tiers))))
            actual.add((section, 'tiers', tuple(tiers)))
        outputs = {'full': full}
        for limit in (1, 3):
            page = self.cli('search', query, '--fuzzy', '--limit', str(limit))
            outputs[str(limit)] = page
            for section in ('symbols', 'files', 'references', 'content_matches'):
                values = page.get(section)
                if not isinstance(values, list):
                    raise Unsupported('missing search page section')
                expected.add((section, limit, canonical_json(full[section][:limit])))
                actual.add((section, limit, canonical_json(values)))
                metadata = page.get('pagination', {}).get(section, {})
                expected.add((section, limit, 'total', len(full[section])))
                actual.add((section, limit, 'total', metadata.get('total')))
                expected.add((section, limit, 'more', len(full[section]) > limit))
                actual.add((section, limit, 'more', metadata.get('truncated')))
        return full, outputs, expected, actual

    def introspection_check(self, check: sqlite3.Row) -> tuple[Any, Any, set[Any], set[Any]]:
        feature = check["feature"]
        if feature == "db-path":
            expected = str(self.database.resolve())
            actual = self.text_cli("db-path").strip()
            resolved = str(Path(actual).resolve()) if Path(actual).is_absolute() else actual
            return expected, actual, {expected}, {resolved}
        source = connect(self.database, read_only=True)
        try:
            if feature == "query":
                sql = "SELECT path FROM files ORDER BY path"
                expected = [row[0] for row in source.execute(sql)]
                actual = self.cli("query", sql, "--limit", "1000000")
                if not isinstance(actual, dict) or not isinstance(actual.get("rows"), list):
                    raise Unsupported("unknown query output")
                return expected, actual, set(expected), {row["path"] for row in actual["rows"]}
            if feature == "stats":
                tables = {"file_count": "files", "symbol_count": "symbols", "refs_count": "refs",
                          "module_count": "modules", "xml_usages_count": "xml_usages", "resources_count": "resources",
                          "storyboard_usages_count": "storyboard_usages", "ios_assets_count": "ios_assets"}
                expected = {key: source.execute(f"SELECT count(*) FROM {table}").fetchone()[0] for key, table in tables.items()}
                actual = self.cli("stats")
                if not isinstance(actual, dict) or not isinstance(actual.get("stats"), dict):
                    raise Unsupported("unknown statistics output")
                return expected, actual, set(expected.items()), set(actual["stats"].items())
            expected = {}
            for row in source.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' AND name NOT LIKE '%_fts%' ORDER BY name"):
                table = row[0]
                quoted = '"' + table.replace('"', '""') + '"'
                expected[table] = {
                    "columns": [{"name": column[1], "type": column[2], "not_null": bool(column[3]), "primary_key": bool(column[5])}
                                for column in source.execute(f"PRAGMA table_info({quoted})")],
                    "row_count": source.execute(f"SELECT count(*) FROM {quoted}").fetchone()[0],
                }
            actual = self.cli("schema")
            if not isinstance(actual, dict):
                raise Unsupported("unknown schema output")
            return expected, actual, {(key, canonical_json(value)) for key, value in expected.items()}, {(key, canonical_json(value)) for key, value in actual.items()}
        finally:
            source.close()

    def analysis_management_check(self, check: sqlite3.Row):
        """Validate read-only internal contracts; these do not claim MCP equivalence."""
        feature = check['feature']
        if feature == 'version':
            manifest = Path(__file__).resolve().parents[2] / 'Cargo.toml'
            expected = 'ast-index v' + tomllib.loads(manifest.read_text())['package']['version']
            actual = self.text_cli('version').strip()
            return expected, actual, {expected}, {actual}
        source = connect(self.database, read_only=True)
        try:
            if feature in {'list-roots', 'subtree:list'}:
                expected = [dict(row) for row in source.execute(
                    'SELECT name,canonical_path,original_path FROM subtrees ORDER BY name')]
                actual = self.cli('list-roots') if feature == 'list-roots' else self.cli('subtree', 'list')
                if not isinstance(actual, list):
                    raise Unsupported('root listing has no array')
                return expected, actual, {(canonical_json(expected),)}, {(canonical_json(actual),)}
            # The command promises potentially unused *indexed* symbols. This
            # checks its selection and limits, not correctness of the index.
            rows = source.execute('''SELECT s.name,s.kind,s.line,f.path FROM symbols s
                JOIN files f ON f.id=s.file_id
                WHERE s.kind IN ('class','interface','function','object','enum','protocol','struct')
                AND NOT EXISTS (SELECT 1 FROM refs r WHERE r.name=s.name)
                AND NOT EXISTS (SELECT 1 FROM xml_usages x WHERE x.class_name=s.name)
                AND NOT EXISTS (SELECT 1 FROM storyboard_usages b WHERE b.class_name=s.name)
                ORDER BY f.path,s.line''')
            expected = [dict(row) for row in rows]
            outputs, expected_keys, actual_keys = {}, set(), set()
            modes = [('full', [], expected),
                     ('exports', ['--export-only'], [item for item in expected if re.match('[A-Z]', item['name'])]),
                     ('absent-module', ['--module', '__audit_absent_module__'], [])]
            # Exercise a real path scope and every configured module name too.
            if expected:
                prefix = str(Path(expected[0]['path']).parent)
                prefix = '' if prefix == '.' else prefix + '/'
                modes.append(('path-module', ['--module', prefix],
                              [item for item in expected if item['path'].startswith(prefix)]))
            for row in source.execute('SELECT name,path FROM modules ORDER BY name'):
                if not row['path']:
                    continue
                prefix = row['path'].rstrip('/') + '/'
                modes.append(('named-module:' + row['name'], ['--module', row['name']],
                              [item for item in expected if item['path'].startswith(prefix)]))
            def identity(item):
                return item['name'], item['kind'], relative_path(item['path'], self.root), item['line']
            for mode, arguments, selected in modes:
                for limit in (1, 3, 1000000):
                    output = self.cli('unused-symbols', *arguments, '--limit', str(limit))
                    if not isinstance(output, list):
                        raise Unsupported('unused-symbols has no result array')
                    outputs[mode + ':' + str(limit)] = output
                    expected_keys.update((mode, limit, index, *identity(item)) for index, item in enumerate(selected[:limit]))
                    actual_keys.update((mode, limit, index, *identity(item)) for index, item in enumerate(output))
            return expected, outputs, expected_keys, actual_keys
        finally:
            source.close()

    def map_check(self, check: sqlite3.Row):
        """Check presentation against indexed declarations, not MCP equivalence.

        Stream DB rows and retain at most twenty symbols per directory. Inheritance
        belongs to a symbol ID, even when several files declare the same name.
        """
        module = json.loads(check['subject'])['module']
        source = connect(self.database, read_only=True)
        try:
            file_count = source.execute('SELECT count(*) FROM files').fetchone()[0]
            module_count = source.execute('SELECT count(*) FROM modules').fetchone()[0]
            depth = 3 if file_count > 5000 else 2

            attached = {row[0] for row in source.execute('SELECT canonical_path FROM subtrees')}

            def directory(path, owner):
                parts = path.split('/')
                prefix = '/'.join(parts[:min(depth, len(parts) - 1)])
                if attached:
                    root = Path(owner) if owner else self.root
                    if root != self.root and str(root) not in attached:
                        raise Unsupported('map contains an unregistered owning root')
                    return str(root / prefix).rstrip('/') + '/'
                return prefix + '/' if prefix else '.'

            counts, kinds, symbols = Counter(), {}, {}
            for row in source.execute('SELECT path,root_path FROM files'):
                if module is None or row['path'].startswith(module):
                    counts[directory(row['path'], row['root_path'])] += 1
            # Order candidates before retaining each group's bounded top slice.
            rows = source.execute('''SELECT s.id,s.name,s.kind,s.line,f.path,f.root_path FROM symbols s
                JOIN files f ON f.id=s.file_id WHERE s.parent_id IS NULL
                AND s.kind IN ('class','interface','struct','enum','object','protocol','trait','actor','package')
                ORDER BY CASE s.kind WHEN 'class' THEN 0 WHEN 'interface' THEN 1
                    WHEN 'protocol' THEN 1 WHEN 'trait' THEN 1 WHEN 'struct' THEN 2
                    WHEN 'enum' THEN 3 WHEN 'object' THEN 4 WHEN 'actor' THEN 5 ELSE 10 END,
                    s.name COLLATE BINARY,f.path COLLATE BINARY,s.line,s.id''')
            for row in rows:
                if module is not None and not row['path'].startswith(module):
                    continue
                group = directory(row['path'], row['root_path'])
                kinds.setdefault(group, Counter())[row['kind']] += 1
                selected = symbols.setdefault(group, [])
                if len(selected) < 20:
                    parents = [entry[0] for entry in source.execute(
                        'SELECT DISTINCT parent_name FROM inheritance WHERE child_id=? ORDER BY parent_name COLLATE BINARY',
                        (row['id'],))]
                    item = {'name': row['name'], 'kind': row['kind'], 'file': Path(row['path']).name}
                    if parents:
                        item['parents'] = parents
                    selected.append(item)
            ordered = sorted(counts if module is None else symbols, key=lambda path: (-counts[path], path))
            outputs, expected_keys, actual_keys = {}, set(), set()
            for limit in sorted({0, 1, 3, len(ordered)}):
                for per_dir in ([None] if module is None else [0, 1, 5, 20]):
                    arguments = ['--limit', str(limit)]
                    if module is not None:
                        arguments += ['--module', module, '--per-dir', str(per_dir)]
                    expected = {'file_count': file_count, 'module_count': module_count, 'groups': []}
                    for path in ordered[:limit]:
                        group = {'path': path, 'file_count': counts[path]}
                        if module is None:
                            if kinds.get(path):
                                group['kinds'] = dict(kinds[path])
                        else:
                            group['symbols'] = symbols[path][:per_dir]
                        expected['groups'].append(group)
                    if module is None:
                        expected.update(showing=min(limit, len(ordered)), total_dirs=len(ordered))
                    label = source.execute("SELECT value FROM metadata WHERE key='project_label'").fetchone()
                    if label:
                        expected['project'] = label[0]
                    actual = self.cli('map', *arguments)
                    key = (limit, per_dir if per_dir is not None else -1)
                    outputs[str(key)] = actual
                    expected_keys.add((*key, canonical_json(expected)))
                    actual_keys.add((*key, canonical_json(actual)))
            return {'module': module, 'directories': len(ordered)}, outputs, expected_keys, actual_keys
        finally:
            source.close()

    def api_check(self, check: sqlite3.Row):
        """Compare public declarations with javac within indexed Java file scope.

        File scope comes from the native index; visibility does not. This is
        independent syntax coverage, never MCP navigation equivalence.
        """
        module = json.loads(check['subject'])['module']
        prefix = module.rstrip('/') + '/' if module not in ('', '.') else ''
        source = connect(self.database, read_only=True)
        expected = set()
        try:
            query = "SELECT path FROM files WHERE path LIKE '%.java'"
            parameters = ()
            if prefix:
                # A directory prefix ends in '/'. The next ASCII character
                # gives the exclusive high bound for its indexed path range.
                query += " AND path >= ? AND path < ?"
                parameters = (prefix, prefix[:-1] + '0')
            for row in source.execute(query + " ORDER BY path", parameters):
                file = row['path']
                expected.update((file, entry['line']) for entry in self.structure(file)
                                if entry.get('public_api'))
        finally:
            source.close()
        outputs, expected_keys, actual_keys = {}, set(), set()
        ordered = sorted(expected)
        modules = [module or '.']
        dotted = module.strip('/').replace('/', '.')
        if '/' in module.strip('/') and not (self.root / dotted).exists():
            modules.append(dotted)
        for mode, limit in ((mode, limit) for mode in range(len(modules)) for limit in (0, 1, 3, 1000000)):
            output = self.text_cli('api', modules[mode], '--limit', str(limit))
            lines = output.splitlines()
            header = re.fullmatch(r"Public API of '.+' \((\d+)\):", lines[0]) if lines else None
            if not header:
                raise Unsupported('unrecognized public API output')
            locations = []
            for line in lines[1:]:
                if line.startswith('    ') or not line.strip() or line.strip() == 'No public API found.':
                    continue
                match = re.fullmatch(r'  (.+):(\d+)', line)
                if not match or int(match[2]) < 1:
                    raise Unsupported('unrecognized public API location')
                locations.append((relative_path(match[1], self.root), int(match[2])))
            if len(locations) != int(header[1]) or len(locations) > limit or len(set(locations)) != len(locations):
                raise Unsupported('public API count differs from unique rendered locations')
            java_locations = [item for item in locations if item[0].endswith('.java')]
            # Java declarations are ordered and selected before foreign results.
            # Other languages remain outside the syntax comparison.
            outputs[f'{mode}:{limit}'] = java_locations
            expected_keys.update((mode, limit, index, *item) for index, item in enumerate(ordered[:limit]))
            actual_keys.update((mode, limit, index, *item) for index, item in enumerate(java_locations))
        return {'source': 'independent javac; native indexed Java file scope', 'locations': ordered}, outputs, expected_keys, actual_keys

    def lifecycle_check(self, check: sqlite3.Row):
        if self._lifecycle_error is not None:
            raise self._lifecycle_error
        if self._lifecycle_results is None:
            try:
                self._lifecycle_results = lifecycle_contracts.exercise(self.binary, self.database.parent / 'lifecycle-fixtures')
            except (ToolError, OSError, subprocess.TimeoutExpired) as error:
                self._lifecycle_error = error
                raise
        expected, actual = (section[check['feature']] for section in self._lifecycle_results)
        return {'source': lifecycle_contracts.REASON, 'samples': expected}, actual, \
            {(key, canonical_json(value)) for key, value in expected.items()}, \
            {(key, canonical_json(value)) for key, value in actual.items()}

    def root_check(self, check: sqlite3.Row):
        if self._root_error is not None:
            raise self._root_error
        if self._root_results is None:
            try:
                self._root_results = root_contracts.exercise(self.binary, self.database.parent / 'root-fixtures')
            except (ToolError, OSError, subprocess.TimeoutExpired) as error:
                self._root_error = error
                raise
        expected, actual = (section[check['feature']] for section in self._root_results)
        return {'source': root_contracts.REASON, 'samples': expected}, actual, \
            {(key, canonical_json(value)) for key, value in expected.items()}, \
            {(key, canonical_json(value)) for key, value in actual.items()}

    def cache_collision_check(self, check: sqlite3.Row):
        if getattr(self, '_cache_collision_results', None) is None:
            self._cache_collision_results = cache_collision_contracts.exercise(self.binary, self.database.parent)
        expected, actual = (dict(section[check['feature']]) for section in self._cache_collision_results)
        expected['acceptance_complete'] = True
        actual['acceptance_complete'] = cache_collision_contracts.acceptance_complete(expected, actual)
        return {'source': cache_collision_contracts.REASON, 'samples': expected}, actual, \
            {(key, canonical_json(value)) for key, value in expected.items()}, \
            {(key, canonical_json(value)) for key, value in actual.items()}

    def install_check(self, check: sqlite3.Row):
        if self._install_error is not None:
            raise self._install_error
        if self._install_results is None:
            try:
                self._install_results = install_contracts.exercise(self.binary, self.database.parent)
            except (ToolError, OSError, subprocess.TimeoutExpired) as error:
                self._install_error = error
                raise
        expected, actual = (section[check['feature']] for section in self._install_results)
        return {'source': install_contracts.REASON, 'samples': expected}, actual, \
            {(key, canonical_json(value)) for key, value in expected.items()}, \
            {(key, canonical_json(value)) for key, value in actual.items()}

    def module_check(self, check: sqlite3.Row):
        if not self._inventory_ready:
            mobile_contracts.inventory(self.state, self.root)
            self._inventory_ready = True
        feature = check['feature']
        if feature == 'module-route' and module_contracts.arc_primary_scope(self.state):
            if self._arc_module_graph is None:
                self._arc_module_graph = arc_module_contracts.load_graph(self)
            if self._arc_module_graph[0]:
                return arc_module_contracts.verify_target_routes(self, self._arc_module_graph[0])
        if feature == arc_module_contracts.FEATURE or (
                feature in module_contracts.ARC_PRIMARY_FEATURES and module_contracts.arc_primary_scope(self.state)):
            if self._arc_module_results is None:
                self._arc_module_results = arc_module_contracts.verify(self)
            if feature == arc_module_contracts.FEATURE:
                return self._arc_module_results
            return arc_module_contracts.project_primary(self._arc_module_results, feature)
        if check['feature'] in {arc_module_contracts.ROUTE_FEATURE, arc_module_contracts.UNUSED_FEATURE}:
            if self._arc_module_graph is None:
                self._arc_module_graph = arc_module_contracts.load_graph(self)
            verify = (arc_module_contracts.verify_routes if check['feature'] == arc_module_contracts.ROUTE_FEATURE
                      else arc_module_contracts.verify_unused)
            return verify(self, *self._arc_module_graph, check['subject'])
        return module_contracts.verify(self, check['feature'])

    def profile_check(self, check: sqlite3.Row):
        if not self._inventory_ready:
            mobile_contracts.inventory(self.state, self.root)
            self._inventory_ready = True
        return profile_contracts.verify(self, check['feature'])

    def delegate_check(self, check: sqlite3.Row):
        expected, actual = (section[check['feature']] for section in
                            delegate_contracts.exercise(self.binary, self.database.parent))
        return {'source': delegate_contracts.REASON, 'samples': expected}, actual, \
            {(key, canonical_json(value)) for key, value in expected.items()}, \
            {(key, canonical_json(value)) for key, value in actual.items()}

    def route_check(self, check: sqlite3.Row):
        expected, actual = route_contracts.exercise(self.binary, self.database.parent, check['feature'])
        return {'source': route_contracts.REASON, 'samples': expected}, actual, \
            {(key, canonical_json(value)) for key, value in expected.items()}, \
            {(key, canonical_json(value)) for key, value in actual.items()}

    def android_check(self, check: sqlite3.Row):
        reason = android_contracts.REASON
        if check['subject'] == 'target-absence':
            expected, actual = android_contracts.verify_absence(self, check['feature'])
        elif check['subject'] == android_contracts.EMPTY_DOMAIN_SUBJECT:
            expected, actual = android_contracts.exercise_empty_source_domain(self, check['feature'])
            reason = android_contracts.EMPTY_DOMAIN_REASON
        else:
            if self._android_results is None:
                self._android_results = android_contracts.exercise(self.binary, self.database.parent)
            expected, actual = (section[check['feature']] for section in self._android_results)
        return {'source': reason, 'samples': expected}, actual, \
            {(key, canonical_json(value)) for key, value in expected.items()}, \
            {(key, canonical_json(value)) for key, value in actual.items()}

    def android_syntax_check(self, check: sqlite3.Row):
        if self._android_syntax_results is None:
            self._android_syntax_results = android_syntax_contracts.exercise(self.binary, self.database.parent)
        expected, actual = (section[check['feature']] for section in self._android_syntax_results)
        return {'source': android_syntax_contracts.REASON, 'samples': expected}, actual, \
            {(key, canonical_json(value)) for key, value in expected.items()}, \
            {(key, canonical_json(value)) for key, value in actual.items()}

    def java_resource_check(self, check: sqlite3.Row):
        if self._java_resource_results is None:
            self._java_resource_results = java_resource_contracts.exercise(self.binary, self.database.parent)
        expected, actual = (section[check['feature']] for section in self._java_resource_results)
        return {'source': java_resource_contracts.reason(check['feature']), 'samples': expected}, actual, \
            {(key, canonical_json(value)) for key, value in expected.items()}, \
            {(key, canonical_json(value)) for key, value in actual.items()}

    def context_check(self, check: sqlite3.Row):
        if self._context_results is None:
            self._context_results = context_contracts.exercise(self.binary, self.database.parent)
        expected, actual = (section[check['feature']] for section in self._context_results)
        return {'source': context_contracts.REASON, 'samples': expected}, actual, \
            {(key, canonical_json(value)) for key, value in expected.items()}, \
            {(key, canonical_json(value)) for key, value in actual.items()}

    def explore_budget_check(self, check: sqlite3.Row):
        if self._explore_results is None:
            self._explore_results = explore_contracts.exercise(self.binary, self.database.parent)
        expected, actual = (section[check['feature']] for section in self._explore_results)
        return {'source': explore_contracts.REASON, 'samples': expected}, actual, \
            {(key, canonical_json(value)) for key, value in expected.items()}, \
            {(key, canonical_json(value)) for key, value in actual.items()}

    def unused_dep_check(self, check: sqlite3.Row):
        if check['feature'] == 'unused-deps:target':
            return unused_dep_contracts.verify_target(self)
        if self._unused_dep_results is None:
            self._unused_dep_results = unused_dep_contracts.exercise(self.binary, self.database.parent)
        expected, actual = (section[check['feature']] for section in self._unused_dep_results)
        return {'source': unused_dep_contracts.REASON, 'samples': expected}, actual, \
            {(key, canonical_json(value)) for key, value in expected.items()}, \
            {(key, canonical_json(value)) for key, value in actual.items()}

    def java_dependency_check(self, check: sqlite3.Row):
        if self._java_dependency_results is None:
            self._java_dependency_results = java_dependency_contracts.exercise(self.binary, self.database.parent)
        expected, actual = (section[check['feature']] for section in self._java_dependency_results)
        return {'source': java_dependency_contracts.REASON, 'samples': expected}, actual, \
            {(key, canonical_json(value)) for key, value in expected.items()}, \
            {(key, canonical_json(value)) for key, value in actual.items()}

    def android_dependency_check(self, check: sqlite3.Row):
        if check['feature'] in android_dependency_contracts.JAVA_FEATURES:
            if getattr(self, '_android_dependency_java_results', None) is None:
                self._android_dependency_java_results = android_dependency_contracts.exercise_java(self.binary, self.database.parent)
            expected, actual = (section[check['feature']] for section in self._android_dependency_java_results)
            return {'source': android_dependency_contracts.JAVA_REASON, 'samples': expected}, actual, \
                {(key, canonical_json(value)) for key, value in expected.items()}, \
                {(key, canonical_json(value)) for key, value in actual.items()}
        if self._android_dependency_results is None:
            self._android_dependency_results = android_dependency_contracts.exercise(self.binary, self.database.parent)
        expected, actual = (section[check['feature']] for section in self._android_dependency_results)
        return {'source': android_dependency_contracts.REASON, 'samples': expected}, actual, \
            {(key, canonical_json(value)) for key, value in expected.items()}, \
            {(key, canonical_json(value)) for key, value in actual.items()}

    def java_on_demand_check(self, check: sqlite3.Row):
        if self._java_on_demand_results is None:
            self._java_on_demand_results = java_on_demand_contracts.exercise(self.binary, self.database.parent)
        expected, actual = (section[check['feature']] for section in self._java_on_demand_results)
        return {'source': java_on_demand_contracts.REASON, 'samples': expected}, actual, \
            {(key, canonical_json(value)) for key, value in expected.items()}, \
            {(key, canonical_json(value)) for key, value in actual.items()}

    def graph_check(self, check: sqlite3.Row):
        if self._graph_results is None:
            self._graph_results = graph_contracts.exercise(self.binary, self.database.parent)
        expected, actual = (section[check['feature']] for section in self._graph_results)
        return {'source': graph_contracts.REASON, 'samples': expected}, actual, \
            {(key, canonical_json(value)) for key, value in expected.items()}, \
            {(key, canonical_json(value)) for key, value in actual.items()}

    def caller_scope_check(self, check: sqlite3.Row):
        if self._caller_scope_results is None:
            self._caller_scope_results = caller_scope_contracts.exercise(self.binary, self.database.parent)
        expected, actual = (section[check['feature']] for section in self._caller_scope_results)
        return {'source': caller_scope_contracts.REASON, 'samples': expected}, actual, \
            {(key, canonical_json(value)) for key, value in expected.items()}, \
            {(key, canonical_json(value)) for key, value in actual.items()}

    def receiver_check(self, check: sqlite3.Row):
        if self._receiver_results is None:
            self._receiver_results = java_receiver_contracts.exercise(self.binary, self.database.parent)
        expected, actual = (section[check['feature']] for section in self._receiver_results)
        return {'source': java_receiver_contracts.REASON, 'samples': expected}, actual, \
            {(key, canonical_json(value)) for key, value in expected.items()}, \
            {(key, canonical_json(value)) for key, value in actual.items()}

    def exception_scope_check(self, check: sqlite3.Row):
        if self._exception_scope_results is None:
            self._exception_scope_results = java_exception_scope_contracts.exercise(self.binary, self.database.parent)
        expected, actual = (section[check['feature']] for section in self._exception_scope_results)
        return {'source': java_exception_scope_contracts.REASON, 'samples': expected}, actual, \
            {(key, canonical_json(value)) for key, value in expected.items()}, \
            {(key, canonical_json(value)) for key, value in actual.items()}

    def local_class_check(self, check: sqlite3.Row):
        if self._local_class_results is None:
            self._local_class_results = java_local_class_contracts.exercise(self.binary, self.database.parent)
        expected, actual = (section[check['feature']] for section in self._local_class_results)
        return {'source': java_local_class_contracts.REASON, 'samples': expected}, actual, \
            {(key, canonical_json(value)) for key, value in expected.items()}, \
            {(key, canonical_json(value)) for key, value in actual.items()}

    def local_interface_check(self, check: sqlite3.Row):
        if self._local_interface_results is None:
            self._local_interface_results = java_local_interface_contracts.exercise(self.binary, self.database.parent)
        expected, actual = (section[check['feature']] for section in self._local_interface_results)
        return {'source': java_local_interface_contracts.REASON, 'samples': expected}, actual, \
            {(key, canonical_json(value)) for key, value in expected.items()}, \
            {(key, canonical_json(value)) for key, value in actual.items()}

    def colliding_type_check(self, check: sqlite3.Row):
        if self._colliding_type_results is None:
            self._colliding_type_results = java_colliding_type_contracts.exercise(self.binary, self.database.parent)
        expected, actual = (section[check['feature']] for section in self._colliding_type_results)
        return {'source': java_colliding_type_contracts.REASON, 'samples': expected}, actual, \
            {(key, canonical_json(value)) for key, value in expected.items()}, \
            {(key, canonical_json(value)) for key, value in actual.items()}

    def generic_field_check(self, check: sqlite3.Row):
        if self._generic_field_results is None:
            self._generic_field_results = java_generic_field_contracts.exercise(self.binary, self.database.parent)
        expected, actual = (section[check['feature']] for section in self._generic_field_results)
        return {'source': java_generic_field_contracts.REASON, 'samples': expected}, actual, \
            {(key, canonical_json(value)) for key, value in expected.items()}, \
            {(key, canonical_json(value)) for key, value in actual.items()}

    def array_receiver_check(self, check: sqlite3.Row):
        if self._array_receiver_results is None:
            self._array_receiver_results = java_array_receiver_contracts.exercise(self.binary, self.database.parent)
        expected, actual = (section[check['feature']] for section in self._array_receiver_results)
        return {'source': java_array_receiver_contracts.REASON, 'samples': expected}, actual, \
            {(key, canonical_json(value)) for key, value in expected.items()}, \
            {(key, canonical_json(value)) for key, value in actual.items()}

    def parent_check(self, check: sqlite3.Row):
        if self._parent_results is None:
            self._parent_results = java_parent_contracts.exercise(self.binary, self.database.parent)
        expected, actual = (section[check['feature']] for section in self._parent_results)
        return {'source': java_parent_contracts.REASON, 'samples': expected}, actual, \
            {(key, canonical_json(value)) for key, value in expected.items()}, \
            {(key, canonical_json(value)) for key, value in actual.items()}

    def inherited_type_check(self, check: sqlite3.Row):
        if self._inherited_type_results is None:
            self._inherited_type_results = java_inherited_type_contracts.exercise(self.binary, self.database.parent)
        expected, actual = (section[check['feature']] for section in self._inherited_type_results)
        return {'source': java_inherited_type_contracts.REASON, 'samples': expected}, actual, \
            {(key, canonical_json(value)) for key, value in expected.items()}, \
            {(key, canonical_json(value)) for key, value in actual.items()}

    def type_access_check(self, check: sqlite3.Row):
        if self._type_access_results is None:
            self._type_access_results = java_type_access_contracts.exercise(self.binary, self.database.parent)
        expected, actual = (section[check['feature']] for section in self._type_access_results)
        return {'source': java_type_access_contracts.REASON, 'samples': expected}, actual, \
            {(key, canonical_json(value)) for key, value in expected.items()}, \
            {(key, canonical_json(value)) for key, value in actual.items()}

    def pattern_scope_check(self, check: sqlite3.Row):
        if self._pattern_scope_results is None:
            self._pattern_scope_results = java_pattern_scope_contracts.exercise(self.binary, self.database.parent)
        expected, actual = (section[check['feature']] for section in self._pattern_scope_results)
        return {'source': java_pattern_scope_contracts.REASON, 'samples': expected}, actual, \
            {(key, canonical_json(value)) for key, value in expected.items()}, \
            {(key, canonical_json(value)) for key, value in actual.items()}

    def type_binding_check(self, check: sqlite3.Row):
        if self._type_binding_results is None:
            self._type_binding_results = java_type_binding_contracts.exercise(self.binary, self.database.parent)
        expected, actual = (section[check['feature']] for section in self._type_binding_results)
        return {'source': java_type_binding_contracts.REASON, 'samples': expected}, actual, \
            {(key, canonical_json(value)) for key, value in expected.items()}, \
            {(key, canonical_json(value)) for key, value in actual.items()}

    def format_check(self, check: sqlite3.Row):
        if self._format_results is None:
            self._format_results = format_contracts.exercise(self.binary, self.database.parent)
        expected, actual = (section[check['feature']] for section in self._format_results)
        return {'source': format_contracts.REASON, 'samples': expected}, actual, \
            {(key, canonical_json(value)) for key, value in expected.items()}, \
            {(key, canonical_json(value)) for key, value in actual.items()}

    def navigation_format_check(self, check: sqlite3.Row):
        if self._navigation_format_results is None:
            self._navigation_format_results = navigation_format_contracts.exercise(self.binary, self.database.parent)
        expected, actual = (section[check['feature']] for section in self._navigation_format_results)
        return {'source': navigation_format_contracts.REASON, 'samples': expected}, actual, \
            {(key, canonical_json(value)) for key, value in expected.items()}, \
            {(key, canonical_json(value)) for key, value in actual.items()}

    def caller_format_check(self, check: sqlite3.Row):
        if self._caller_format_results is None:
            self._caller_format_results = caller_format_contracts.exercise(self.binary, self.database.parent)
        expected, actual = (section[check['feature']] for section in self._caller_format_results)
        return {'source': caller_format_contracts.REASON, 'samples': expected}, actual, \
            {(key, canonical_json(value)) for key, value in expected.items()}, \
            {(key, canonical_json(value)) for key, value in actual.items()}

    def search_format_check(self, check: sqlite3.Row):
        if self._search_format_results is None:
            self._search_format_results = search_format_contracts.exercise(self.binary, self.database.parent)
        expected, actual = (section[check['feature']] for section in self._search_format_results)
        return {'source': search_format_contracts.REASON, 'samples': expected}, actual, \
            {(key, canonical_json(value)) for key, value in expected.items()}, \
            {(key, canonical_json(value)) for key, value in actual.items()}

    def insight_scope_check(self, check: sqlite3.Row):
        if self._insight_scope_results is None:
            self._insight_scope_results = insight_scope_contracts.exercise(self.binary, self.database.parent)
        expected, actual = (section[check['feature']] for section in self._insight_scope_results)
        return {'source': insight_scope_contracts.REASON, 'samples': expected}, actual, \
            {(key, canonical_json(value)) for key, value in expected.items()}, \
            {(key, canonical_json(value)) for key, value in actual.items()}

    def exploration_format_check(self, check: sqlite3.Row):
        if self._exploration_format_results is None:
            self._exploration_format_results = exploration_format_contracts.exercise(self.binary, self.database.parent)
        expected, actual = (section[check['feature']] for section in self._exploration_format_results)
        return {'source': exploration_format_contracts.REASON, 'samples': expected}, actual, \
            {(key, canonical_json(value)) for key, value in expected.items()}, \
            {(key, canonical_json(value)) for key, value in actual.items()}

    def analysis_scope_check(self, check: sqlite3.Row):
        if self._analysis_scope_results is None:
            self._analysis_scope_results = analysis_scope_contracts.exercise(self.binary, self.database.parent)
        expected, actual = (section[check['feature']] for section in self._analysis_scope_results)
        return {'source': analysis_scope_contracts.REASON, 'samples': expected}, actual, \
            {(key, canonical_json(value)) for key, value in expected.items()}, \
            {(key, canonical_json(value)) for key, value in actual.items()}

    def lifecycle_format_check(self, check: sqlite3.Row):
        if self._lifecycle_format_results is None:
            self._lifecycle_format_results = lifecycle_format_contracts.exercise(self.binary, self.database.parent)
        expected, actual = (section[check['feature']] for section in self._lifecycle_format_results)
        return {'source': lifecycle_format_contracts.REASON, 'samples': expected}, actual, \
            {(key, canonical_json(value)) for key, value in expected.items()}, \
            {(key, canonical_json(value)) for key, value in actual.items()}

    def management_format_check(self, check: sqlite3.Row):
        if self._management_format_results is None:
            self._management_format_results = management_format_contracts.exercise(self.binary, self.database.parent)
        expected, actual = (section[check['feature']] for section in self._management_format_results)
        return {'source': management_format_contracts.REASONS[check['feature']], 'samples': expected}, actual, \
            {(key, canonical_json(value)) for key, value in expected.items()}, \
            {(key, canonical_json(value)) for key, value in actual.items()}

    def mutation_format_check(self, check: sqlite3.Row):
        if self._mutation_format_results is None:
            self._mutation_format_results = mutation_format_contracts.exercise(self.binary, self.database.parent)
        expected, actual = (section[check['feature']] for section in self._mutation_format_results)
        return {'source': mutation_format_contracts.REASON, 'samples': expected}, actual, \
            {(key, canonical_json(value)) for key, value in expected.items()}, \
            {(key, canonical_json(value)) for key, value in actual.items()}

    def selector_error_check(self, check: sqlite3.Row):
        if self._selector_error_results is None:
            self._selector_error_results = selector_error_contracts.exercise(self.binary, self.database.parent)
        expected, actual = (section[check['feature']] for section in self._selector_error_results)
        required = selector_error_contracts.acceptance_keys(check['feature'])
        # A fixture returning matching partial samples is still incomplete.
        # Preserve every comparison and independently require execution keys.
        expected, actual = dict(expected), dict(actual)
        complete = required <= expected.keys() and required <= actual.keys()
        expected['acceptance_complete'], actual['acceptance_complete'] = True, complete
        return {'source': selector_error_contracts.REASON, 'samples': expected}, actual, \
            {(key, canonical_json(value)) for key, value in expected.items()}, \
            {(key, canonical_json(value)) for key, value in actual.items()}

    def operation_error_check(self, check: sqlite3.Row):
        if self._operation_error_results is None:
            self._operation_error_results = operation_error_contracts.exercise(self.binary, self.database.parent)
        expected, actual = (dict(section[check['feature']]) for section in self._operation_error_results)
        required = operation_error_contracts.acceptance_keys(check['feature'])
        expected['acceptance_complete'] = True
        actual['acceptance_complete'] = required <= expected.keys() and required <= actual.keys()
        return {'source': operation_error_contracts.REASON, 'samples': expected}, actual, \
            {(key, canonical_json(value)) for key, value in expected.items()}, \
            {(key, canonical_json(value)) for key, value in actual.items()}

    def scan_error_check(self, check: sqlite3.Row):
        if self._scan_error_results is None:
            self._scan_error_results = scan_error_contracts.exercise(self.binary, self.database.parent)
        expected, actual = (dict(section[check['feature']]) for section in self._scan_error_results)
        expected['acceptance_complete'] = True
        actual['acceptance_complete'] = scan_error_contracts.acceptance_complete(expected, actual)
        return {'source': scan_error_contracts.REASON, 'samples': expected}, actual, \
            {(key, canonical_json(value)) for key, value in expected.items()}, \
            {(key, canonical_json(value)) for key, value in actual.items()}

    def root_error_check(self, check: sqlite3.Row):
        if self._root_error_results is None:
            self._root_error_results = root_error_contracts.exercise(self.binary, self.database.parent)
        expected, actual = (dict(section[check['feature']]) for section in self._root_error_results)
        actual['acceptance_complete'] = root_error_contracts.acceptance_complete(expected, actual)
        expected['acceptance_complete'] = True
        return {'source': root_error_contracts.REASON, 'samples': expected}, actual, \
            {(key, canonical_json(value)) for key, value in expected.items()}, \
            {(key, canonical_json(value)) for key, value in actual.items()}

    def project_format_check(self, check: sqlite3.Row):
        if self._project_format_results is None:
            self._project_format_results = project_format_contracts.exercise(self.binary, self.database.parent)
        expected, actual = (section[check['feature']] for section in self._project_format_results)
        return {'source': project_format_contracts.REASONS[check['feature']], 'samples': expected}, actual, \
            {(key, canonical_json(value)) for key, value in expected.items()}, \
            {(key, canonical_json(value)) for key, value in actual.items()}

    def publication_error_check(self, check: sqlite3.Row):
        if self._publication_error_results is None:
            self._publication_error_results = publication_error_contracts.exercise(self.binary, self.database.parent)
        expected, actual = (dict(section[check['feature']]) for section in self._publication_error_results)
        actual['acceptance_complete'] = publication_error_contracts.acceptance_complete(expected, actual)
        expected['acceptance_complete'] = True
        return {'source': publication_error_contracts.REASON, 'samples': expected}, actual, \
            {(key, canonical_json(value)) for key, value in expected.items()}, \
            {(key, canonical_json(value)) for key, value in actual.items()}

    def publication_recovery_check(self, check: sqlite3.Row):
        if self._publication_recovery_results is None:
            self._publication_recovery_results = publication_recovery_contracts.exercise(self.binary, self.database.parent)
        expected, actual = (dict(section[check['feature']]) for section in self._publication_recovery_results)
        actual['acceptance_complete'] = publication_recovery_contracts.acceptance_complete(expected, actual)
        expected['acceptance_complete'] = True
        return {'source': publication_recovery_contracts.REASON, 'samples': expected}, actual, \
            {(key, canonical_json(value)) for key, value in expected.items()}, \
            {(key, canonical_json(value)) for key, value in actual.items()}

    def freshness_error_check(self, check: sqlite3.Row):
        if self._freshness_error_results is None:
            self._freshness_error_results = freshness_error_contracts.exercise(self.binary, self.database.parent)
        expected, actual = (dict(section[check['feature']]) for section in self._freshness_error_results)
        actual['acceptance_complete'] = freshness_error_contracts.acceptance_complete(expected, actual)
        expected['acceptance_complete'] = True
        return {'source': freshness_error_contracts.REASON, 'samples': expected}, actual, \
            {(key, canonical_json(value)) for key, value in expected.items()}, \
            {(key, canonical_json(value)) for key, value in actual.items()}

    def watch_event_check(self, check: sqlite3.Row):
        if self._watch_event_results is None:
            self._watch_event_results = watch_event_contracts.exercise(self.binary, self.database.parent)
        expected, actual = (dict(section[check['feature']]) for section in self._watch_event_results)
        actual['acceptance_complete'] = watch_event_contracts.acceptance_complete(expected, actual)
        expected['acceptance_complete'] = True
        return {'source': watch_event_contracts.REASON, 'samples': expected}, actual, \
            {(key, canonical_json(value)) for key, value in expected.items()}, \
            {(key, canonical_json(value)) for key, value in actual.items()}

    def watch_scope_check(self, check: sqlite3.Row):
        if self._watch_scope_results is None:
            self._watch_scope_results = watch_scope_contracts.exercise(self.binary, self.database.parent)
        expected, actual = (dict(section[check['feature']]) for section in self._watch_scope_results)
        actual['acceptance_complete'] = watch_scope_contracts.acceptance_complete(expected, actual)
        expected['acceptance_complete'] = True
        return {'source': watch_scope_contracts.REASON, 'samples': expected}, actual, \
            {(key, canonical_json(value)) for key, value in expected.items()}, \
            {(key, canonical_json(value)) for key, value in actual.items()}

    def watch_vcs_error_check(self, check: sqlite3.Row):
        if self._watch_vcs_error_results is None:
            self._watch_vcs_error_results = {}
        if check['feature'] not in self._watch_vcs_error_results:
            self._watch_vcs_error_results[check['feature']] = watch_vcs_error_contracts.exercise(
                self.binary, self.database.parent, {check['feature']})
        expected, actual = (dict(section[check['feature']])
                            for section in self._watch_vcs_error_results[check['feature']])
        actual['acceptance_complete'] = watch_vcs_error_contracts.acceptance_complete(check['feature'], expected, actual)
        expected['acceptance_complete'] = True
        return {'source': watch_vcs_error_contracts.REASON, 'samples': expected}, actual, \
            {(key, canonical_json(value)) for key, value in expected.items()}, \
            {(key, canonical_json(value)) for key, value in actual.items()}

    def graph_root_check(self, check: sqlite3.Row):
        if self._graph_root_results is None:
            self._graph_root_results = graph_root_contracts.exercise(self.binary, self.database.parent)
        expected, actual = (section[check['feature']] for section in self._graph_root_results)
        return {'source': graph_root_contracts.REASON, 'samples': expected}, actual, \
            {(key, canonical_json(value)) for key, value in expected.items()}, \
            {(key, canonical_json(value)) for key, value in actual.items()}

    def graph_directory_check(self, check: sqlite3.Row):
        if self._graph_directory_results is None:
            self._graph_directory_results = graph_directory_contracts.exercise(self.binary, self.database.parent)
        expected, actual = (section[check['feature']] for section in self._graph_directory_results)
        return {'source': graph_directory_contracts.REASON, 'samples': expected}, actual, \
            {(key, canonical_json(value)) for key, value in expected.items()}, \
            {(key, canonical_json(value)) for key, value in actual.items()}

    def graph_ambiguity_check(self, check: sqlite3.Row):
        if self._graph_ambiguity_results is None:
            self._graph_ambiguity_results = graph_ambiguity_contracts.exercise(self.binary, self.database.parent)
        expected, actual = (section[check['feature']] for section in self._graph_ambiguity_results)
        return {'source': graph_ambiguity_contracts.REASON, 'samples': expected}, actual, \
            {(key, canonical_json(value)) for key, value in expected.items()}, \
            {(key, canonical_json(value)) for key, value in actual.items()}

    def module_root_check(self, check: sqlite3.Row):
        if self._module_root_results is None:
            self._module_root_results = module_root_contracts.exercise(self.binary, self.database.parent)
        expected, actual = (section[check['feature']] for section in self._module_root_results)
        return {'source': module_root_contracts.REASON, 'samples': expected}, actual, \
            {(key, canonical_json(value)) for key, value in expected.items()}, \
            {(key, canonical_json(value)) for key, value in actual.items()}

    def java_module_binding_check(self, check: sqlite3.Row):
        if self._java_module_binding_results is None:
            self._java_module_binding_results = java_module_binding_contracts.exercise(self.binary, self.database.parent)
        expected, actual = (section[check['feature']] for section in self._java_module_binding_results)
        return {'source': java_module_binding_contracts.REASON, 'samples': expected}, actual, \
            {(key, canonical_json(value)) for key, value in expected.items()}, \
            {(key, canonical_json(value)) for key, value in actual.items()}

    def java_dependency_result_check(self, check: sqlite3.Row):
        if self._java_dependency_result_results is None:
            self._java_dependency_result_results = java_dependency_result_contracts.exercise(self.binary, self.database.parent)
        expected, actual = (section[check['feature']] for section in self._java_dependency_result_results)
        return {'source': java_dependency_result_contracts.REASON, 'samples': expected}, actual, \
            {(key, canonical_json(value)) for key, value in expected.items()}, \
            {(key, canonical_json(value)) for key, value in actual.items()}

    def java_nested_array_check(self, check: sqlite3.Row):
        if getattr(self, '_java_nested_array_results', None) is None:
            self._java_nested_array_results = java_nested_array_contracts.exercise(self.binary, self.database.parent)
        expected, actual = (section[check['feature']] for section in self._java_nested_array_results)
        return {'source': java_nested_array_contracts.REASON, 'samples': expected}, actual, \
            {(key, canonical_json(value)) for key, value in expected.items()}, \
            {(key, canonical_json(value)) for key, value in actual.items()}

    def java_array_result_check(self, check: sqlite3.Row):
        if getattr(self, '_java_array_result_results', None) is None:
            self._java_array_result_results = java_array_result_contracts.exercise(self.binary, self.database.parent)
        expected, actual = (section[check['feature']] for section in self._java_array_result_results)
        return {'source': java_array_result_contracts.REASON, 'samples': expected}, actual, \
            {(key, canonical_json(value)) for key, value in expected.items()}, \
            {(key, canonical_json(value)) for key, value in actual.items()}

    def java_wildcard_result_check(self, check: sqlite3.Row):
        if getattr(self, '_java_wildcard_result_results', None) is None:
            self._java_wildcard_result_results = java_wildcard_result_contracts.exercise(self.binary, self.database.parent)
        expected, actual = (section[check['feature']] for section in self._java_wildcard_result_results)
        return {'source': java_wildcard_result_contracts.REASON, 'samples': expected}, actual, \
            {(key, canonical_json(value)) for key, value in expected.items()}, \
            {(key, canonical_json(value)) for key, value in actual.items()}

    def java_wildcard_formal_check(self, check: sqlite3.Row):
        if getattr(self, '_java_wildcard_formal_results', None) is None:
            self._java_wildcard_formal_results = java_wildcard_formal_contracts.exercise(self.binary, self.database.parent)
        expected, actual = (section[check['feature']] for section in self._java_wildcard_formal_results)
        return {'source': java_wildcard_formal_contracts.REASON, 'samples': expected}, actual, \
            {(key, canonical_json(value)) for key, value in expected.items()}, \
            {(key, canonical_json(value)) for key, value in actual.items()}

    def java_inherited_import_check(self, check: sqlite3.Row):
        if self._java_inherited_import_results is None:
            self._java_inherited_import_results = java_inherited_import_contracts.exercise(self.binary, self.database.parent)
        expected, actual = (section[check['feature']] for section in self._java_inherited_import_results)
        return {'source': java_inherited_import_contracts.REASON, 'samples': expected}, actual, \
            {(key, canonical_json(value)) for key, value in expected.items()}, \
            {(key, canonical_json(value)) for key, value in actual.items()}

    def module_scope_check(self, check: sqlite3.Row):
        if self._module_scope_results is None:
            self._module_scope_results = module_scope_contracts.exercise(self.binary, self.database.parent)
        expected, actual = (section[check['feature']] for section in self._module_scope_results)
        return {'source': module_scope_contracts.REASON, 'samples': expected}, actual, \
            {(key, canonical_json(value)) for key, value in expected.items()}, \
            {(key, canonical_json(value)) for key, value in actual.items()}

    def module_alias_check(self, check: sqlite3.Row):
        if self._module_alias_results is None:
            self._module_alias_results = module_alias_contracts.exercise(self.binary, self.database.parent)
        expected, actual = (section[check['feature']] for section in self._module_alias_results)
        return {'source': module_alias_contracts.REASON, 'samples': expected}, actual, \
            {(key, canonical_json(value)) for key, value in expected.items()}, \
            {(key, canonical_json(value)) for key, value in actual.items()}

    def module_format_check(self, check: sqlite3.Row):
        if self._module_format_results is None:
            self._module_format_results = module_format_contracts.exercise(self.binary, self.database.parent)
        expected, actual = (section[check['feature']] for section in self._module_format_results)
        return {'source': module_format_contracts.REASON, 'samples': expected}, actual, \
            {(key, canonical_json(value)) for key, value in expected.items()}, \
            {(key, canonical_json(value)) for key, value in actual.items()}

    def file_view_check(self, check: sqlite3.Row):
        if self._file_view_results is None:
            self._file_view_results = file_view_contracts.exercise(self.binary, self.database.parent)
        expected, actual = (section[check['feature']] for section in self._file_view_results)
        return {'source': file_view_contracts.REASON, 'samples': expected}, actual, \
            {(key, canonical_json(value)) for key, value in expected.items()}, \
            {(key, canonical_json(value)) for key, value in actual.items()}

    def outline_span_check(self, check: sqlite3.Row):
        if self._outline_span_results is None:
            self._outline_span_results = outline_contracts.exercise(self.binary, self.database.parent)
        expected, actual = (section[check['feature']] for section in self._outline_span_results)
        return {'source': outline_contracts.REASON, 'samples': expected}, actual, \
            {(key, canonical_json(value)) for key, value in expected.items()}, \
            {(key, canonical_json(value)) for key, value in actual.items()}

    def file_scope_check(self, check: sqlite3.Row):
        if self._file_scope_results is None:
            self._file_scope_results = file_scope_contracts.exercise(self.binary, self.database.parent)
        expected, actual = (section[check['feature']] for section in self._file_scope_results)
        return {'source': file_scope_contracts.REASON, 'samples': expected}, actual, \
            {(key, canonical_json(value)) for key, value in expected.items()}, \
            {(key, canonical_json(value)) for key, value in actual.items()}

    def navigation_scope_check(self, check: sqlite3.Row):
        if self._navigation_scope_results is None:
            self._navigation_scope_results = navigation_scope_contracts.exercise(self.binary, self.database.parent)
        expected, actual = (section[check['feature']] for section in self._navigation_scope_results)
        return {'source': navigation_scope_contracts.REASON, 'samples': expected}, actual, \
            {(key, canonical_json(value)) for key, value in expected.items()}, \
            {(key, canonical_json(value)) for key, value in actual.items()}

    def stack_check(self, check: sqlite3.Row):
        expected, actual = stack_contracts.exercise(self.binary, self.database.parent)
        return {'source': stack_contracts.REASON, 'samples': expected}, actual, \
            {(key, canonical_json(value)) for key, value in expected.items()}, \
            {(key, canonical_json(value)) for key, value in actual.items()}

    def vcs_check(self, check: sqlite3.Row):
        if self._vcs_results is None:
            self._vcs_results = vcs_contracts.exercise(self.binary, self.database.parent)
        expected, actual = (dict(section[check['feature']]) for section in self._vcs_results)
        if check['feature'] == 'search:rank-history':
            if self._vcs_budget_results is None:
                self._vcs_budget_results = vcs_contracts.exclusion_budget(self.binary, self.database.parent)
            for output, section in zip((expected, actual), self._vcs_budget_results):
                output.update({'budget:' + key: value for key, value in section.items()})
        return {'source': vcs_contracts.REASON, 'samples': expected}, actual, \
            {(key, canonical_json(value)) for key, value in expected.items()}, \
            {(key, canonical_json(value)) for key, value in actual.items()}

    def rank_check(self, check: sqlite3.Row):
        if self._rank_results is None:
            expected, actual = rank_contracts.exercise(self.binary, self.database.parent)
            for output, section in zip((expected, actual), rank_contracts.budget(self.binary, self.database.parent)):
                output.update({'budget:' + key: value for key, value in section.items()})
            self._rank_results = expected, actual
        expected, actual = self._rank_results
        return {'source': rank_contracts.REASON, 'samples': expected}, actual, \
            {(key, canonical_json(value)) for key, value in expected.items()}, \
            {(key, canonical_json(value)) for key, value in actual.items()}

    def parent_acceptance_check(self, check: sqlite3.Row):
        policy = next(policy for policy in PARENT_POLICIES if check['feature'] == policy.FEATURE)
        try:
            return policy.exercise(self)
        except parent_acceptance.AcceptancePending as error:
            with self.state:
                self.state.execute("UPDATE coverage SET status='pending' WHERE feature=?", (check['feature'],))
            raise Unsupported(str(error)) from error

    def unused_semantic_source_check(self, check: sqlite3.Row):
        module = next(module for module in (java_common_bound_contracts, java_dependency_gap_contracts,
                                            java_classpath_contracts) if check['feature'] in module.FEATURES)
        expected, actual = module.exercise(self.binary, self.database.parent)
        return {'source': module.REASON, 'samples': expected}, actual, \
            {(key, canonical_json(value)) for key, value in expected.items()}, \
            {(key, canonical_json(value)) for key, value in actual.items()}

    def explore_semantic_source_check(self, check: sqlite3.Row):
        module = (explore_freshness_contracts if check['feature'] in explore_freshness_contracts.FEATURES
                  else explore_result_contracts)
        expected, actual = module.exercise(self.binary, self.database.parent)
        return {'source': module.REASON, 'samples': expected}, actual, \
            {(key, canonical_json(value)) for key, value in expected.items()}, \
            {(key, canonical_json(value)) for key, value in actual.items()}

    def java_callable_site_check(self, check: sqlite3.Row):
        module = (graph_overload_contracts if check['feature'] in graph_overload_contracts.FEATURES else
                  java_callable_site_contracts if check['feature'] in java_callable_site_contracts.FEATURES
                  else java_overload_context_contracts)
        expected, actual = module.exercise(self.binary, self.database.parent)
        return {'source': module.REASON, 'samples': expected}, actual, \
            {(key, canonical_json(value)) for key, value in expected.items()}, \
            {(key, canonical_json(value)) for key, value in actual.items()}

    def java_resource_scope_check(self, check: sqlite3.Row):
        if getattr(self, '_java_resource_scope_results', None) is None:
            self._java_resource_scope_results = java_resource_scope_contracts.exercise(self.binary, self.database.parent)
        expected, actual = (section[check['feature']] for section in self._java_resource_scope_results)
        return {'source': java_resource_scope_contracts.REASON, 'samples': expected}, actual, \
            {(key, canonical_json(value)) for key, value in expected.items()}, \
            {(key, canonical_json(value)) for key, value in actual.items()}

    def java_resource_definition_check(self, check: sqlite3.Row):
        module = (java_resource_definition_contracts if check['feature'] in java_resource_definition_contracts.FEATURES
                  else java_resource_metadata_contracts)
        attribute = '_' + module.__name__ + '_results'
        if getattr(self, attribute, None) is None:
            setattr(self, attribute, module.exercise(self.binary, self.database.parent))
        expected, actual = (section[check['feature']] for section in getattr(self, attribute))
        return {'source': module.REASON, 'samples': expected}, actual, \
            {(key, canonical_json(value)) for key, value in expected.items()}, \
            {(key, canonical_json(value)) for key, value in actual.items()}

    def evaluate(self, check: sqlite3.Row) -> None:
        started = time.perf_counter()
        with self.metrics.checkpoint('checkpoint.start'):
            self.state.execute("DELETE FROM oracle_pages WHERE check_id=?", (check["id"],))
            self.state.execute("UPDATE checks SET status='running' WHERE id=?", (check["id"],))
        try:
            handler = {"class": self.class_check, "class-qualified": self.class_check, "symbol": self.symbol_check,
                       "file": self.file_check, "outline": self.outline_check, "outline:constructors": self.structure_check, "imports": self.imports_check,
                       "search": self.search_check, "search:files": self.search_files_check,
                       "symbol:options": self.option_check, "class:options": self.option_check,
                       "symbol:qualified-pattern": self.option_check, "class:qualified-pattern": self.option_check,
                       "todo": self.grep_check, "deprecated": self.grep_check, "deeplinks": self.grep_check,
                       "suppress": self.suppression_check, "inject": self.injection_check,
                       "search:references": self.search_aggregation_check, "search:ranking": self.search_ranking_check,
                       "search:content": self.text_search_check, "annotations": self.text_search_check, **dict.fromkeys(("implementations", "hierarchy", "refs", "usages", "callers"), self.semantic_check)}.get(check["feature"])
            if check["feature"] in {"stats", "query", "schema", "db-path"}:
                handler = self.introspection_check
            if check['feature'] in INTERNAL_FEATURES:
                handler = self.map_check if check['feature'] == 'map' else self.analysis_management_check
            if check['feature'] in lifecycle_contracts.FEATURES:
                handler = self.lifecycle_check
            if check['feature'] in root_contracts.FEATURES:
                handler = self.root_check
            if check['feature'] in install_contracts.FEATURES:
                handler = self.install_check
            if check['feature'] in delegate_contracts.FEATURES:
                handler = self.delegate_check
            if check['feature'] in module_contracts.FEATURES or check['feature'] in {
                arc_module_contracts.FEATURE, arc_module_contracts.ROUTE_FEATURE, arc_module_contracts.UNUSED_FEATURE,
            }:
                handler = self.module_check
            if check['feature'] in profile_contracts.FEATURES:
                handler = self.profile_check
            if check['feature'] in route_contracts.FEATURES:
                handler = self.route_check
            if check['feature'] in vcs_contracts.FEATURES:
                handler = self.vcs_check
            if check['feature'] in rank_contracts.FEATURES:
                handler = self.rank_check
            if check['feature'] in context_contracts.FEATURES:
                handler = self.context_check
            if check['feature'] in explore_contracts.FEATURES:
                handler = self.explore_budget_check
            if check['feature'] in unused_dep_contracts.FEATURES | {'unused-deps:target'}:
                handler = self.unused_dep_check
            if check['feature'] in java_dependency_contracts.FEATURES:
                handler = self.java_dependency_check
            if check['feature'] in java_on_demand_contracts.FEATURES:
                handler = self.java_on_demand_check
            if check['feature'] in android_dependency_contracts.FEATURES | android_dependency_contracts.JAVA_FEATURES:
                handler = self.android_dependency_check
            if check['feature'] in graph_contracts.FEATURES:
                handler = self.graph_check
            if check['feature'] in java_parent_contracts.FEATURES:
                handler = self.parent_check
            if check['feature'] in java_inherited_type_contracts.FEATURES:
                handler = self.inherited_type_check
            if check['feature'] in java_type_access_contracts.FEATURES:
                handler = self.type_access_check
            if check['feature'] in java_exception_scope_contracts.FEATURES:
                handler = self.exception_scope_check
            if check['feature'] in java_local_class_contracts.FEATURES:
                handler = self.local_class_check
            if check['feature'] in java_colliding_type_contracts.FEATURES:
                handler = self.colliding_type_check
            if check['feature'] in java_generic_field_contracts.FEATURES:
                handler = self.generic_field_check
            if check['feature'] in java_array_receiver_contracts.FEATURES:
                handler = self.array_receiver_check
            if check['feature'] in java_local_interface_contracts.FEATURES:
                handler = self.local_interface_check
            if check['feature'] in java_pattern_scope_contracts.FEATURES:
                handler = self.pattern_scope_check
            if check['feature'] in java_receiver_contracts.FEATURES:
                handler = self.receiver_check
            if check['feature'] in caller_scope_contracts.FEATURES:
                handler = self.caller_scope_check
            if check['feature'] in java_type_binding_contracts.FEATURES:
                handler = self.type_binding_check
            if check['feature'] in navigation_format_contracts.FEATURES:
                handler = self.navigation_format_check
            if check['feature'] in caller_format_contracts.FEATURES:
                handler = self.caller_format_check
            if check['feature'] in search_format_contracts.FEATURES:
                handler = self.search_format_check
            if check['feature'] in format_contracts.FEATURES:
                handler = self.format_check
            if check['feature'] in insight_scope_contracts.FEATURES:
                handler = self.insight_scope_check
            if check['feature'] in analysis_scope_contracts.FEATURES:
                handler = self.analysis_scope_check
            if check['feature'] in exploration_format_contracts.FEATURES:
                handler = self.exploration_format_check
            if check['feature'] in lifecycle_format_contracts.FEATURES:
                handler = self.lifecycle_format_check
            if check['feature'] in mutation_format_contracts.FEATURES:
                handler = self.mutation_format_check
            if check['feature'] in project_format_contracts.FEATURES:
                handler = self.project_format_check
            if check['feature'] in selector_error_contracts.FEATURES:
                handler = self.selector_error_check
            if check['feature'] in operation_error_contracts.FEATURES:
                handler = self.operation_error_check
            if check['feature'] in scan_error_contracts.FEATURES:
                handler = self.scan_error_check
            if check['feature'] in root_error_contracts.FEATURES:
                handler = self.root_error_check
            if check['feature'] in cache_collision_contracts.FEATURES:
                handler = self.cache_collision_check
            if check['feature'] in publication_recovery_contracts.FEATURES:
                handler = self.publication_recovery_check
            if check['feature'] in publication_error_contracts.FEATURES:
                handler = self.publication_error_check
            if check['feature'] in freshness_error_contracts.FEATURES:
                handler = self.freshness_error_check
            if check['feature'] in watch_vcs_error_contracts.FEATURES:
                handler = self.watch_vcs_error_check
            if check['feature'] in watch_event_contracts.FEATURES:
                handler = self.watch_event_check
            if check['feature'] in watch_scope_contracts.FEATURES:
                handler = self.watch_scope_check
            if check['feature'] in management_format_contracts.FEATURES:
                handler = self.management_format_check
            if check['feature'] in graph_root_contracts.FEATURES:
                handler = self.graph_root_check
            if check['feature'] in graph_directory_contracts.FEATURES:
                handler = self.graph_directory_check
            if check['feature'] in graph_ambiguity_contracts.FEATURES:
                handler = self.graph_ambiguity_check
            if check['feature'] in module_root_contracts.FEATURES:
                handler = self.module_root_check
            if check['feature'] in java_module_binding_contracts.FEATURES:
                handler = self.java_module_binding_check
            if check['feature'] in java_dependency_result_contracts.FEATURES:
                handler = self.java_dependency_result_check
            if check['feature'] in java_nested_array_contracts.FEATURES:
                handler = self.java_nested_array_check
            if check['feature'] in java_array_result_contracts.FEATURES:
                handler = self.java_array_result_check
            if check['feature'] in java_wildcard_result_contracts.FEATURES:
                handler = self.java_wildcard_result_check
            if check['feature'] in java_wildcard_formal_contracts.FEATURES:
                handler = self.java_wildcard_formal_check
            if check['feature'] in java_inherited_import_contracts.FEATURES:
                handler = self.java_inherited_import_check
            if check['feature'] in module_alias_contracts.FEATURES:
                handler = self.module_alias_check
            if check['feature'] in module_scope_contracts.FEATURES:
                handler = self.module_scope_check
            if check['feature'] in module_format_contracts.FEATURES:
                handler = self.module_format_check
            if check['feature'] in call_hierarchy_contracts.FEATURES:
                handler = self.call_hierarchy_check
            if check['feature'] in graph_mcp_contracts.FEATURES:
                handler = self.graph_mcp_check
            if check['feature'] in call_tree_mcp_contracts.FEATURES:
                handler = self.call_tree_mcp_check
            if check['feature'] in java_callable_site_contracts.FEATURES | java_overload_context_contracts.FEATURES | graph_overload_contracts.FEATURES:
                handler = self.java_callable_site_check
            if check['feature'] in file_view_contracts.FEATURES:
                handler = self.file_view_check
            if check['feature'] in outline_contracts.FEATURES:
                handler = self.outline_span_check
            if check['feature'] in file_scope_contracts.FEATURES:
                handler = self.file_scope_check
            if check['feature'] in navigation_scope_contracts.FEATURES:
                handler = self.navigation_scope_check
            if check['feature'] in stack_contracts.FEATURES:
                handler = self.stack_check
            if check['feature'] in android_contracts.FEATURES:
                handler = self.android_check
            if check['feature'] in android_syntax_contracts.FEATURES:
                handler = self.android_syntax_check
            if check['feature'] in java_resource_contracts.FEATURES:
                handler = self.java_resource_check
            if check['feature'] in java_resource_scope_contracts.FEATURES:
                handler = self.java_resource_scope_check
            if check['feature'] == 'api':
                handler = self.api_check
            if check['feature'] in java_resource_definition_contracts.FEATURES | java_resource_metadata_contracts.FEATURES:
                handler = self.java_resource_definition_check
            if check['feature'] in {policy.FEATURE for policy in PARENT_POLICIES}:
                handler = self.parent_acceptance_check
            if check['feature'] in explore_freshness_contracts.FEATURES | explore_result_contracts.FEATURES:
                handler = self.explore_semantic_source_check
            if check['feature'] in java_common_bound_contracts.FEATURES | java_dependency_gap_contracts.FEATURES | java_classpath_contracts.FEATURES:
                handler = self.unused_semantic_source_check
            if check['feature'] in mobile_contracts.EXTENSIONS or check['feature'] in perl_contracts.EXTENSIONS:
                handler = self.mobile_text_check
            if check['feature'] in annotation_contracts.EXTENSIONS:
                handler = self.annotation_function_check
            if handler is None:
                raise Unsupported(f"no live handler for {check['feature']}")
            expected, actual, expected_keys, actual_keys = handler(check)
            missing_keys, unexpected_keys = expected_keys - actual_keys, actual_keys - expected_keys
            missing = sorted(missing_keys.elements() if isinstance(missing_keys, Counter) else missing_keys)
            unexpected = sorted(unexpected_keys.elements() if isinstance(unexpected_keys, Counter) else unexpected_keys)
            verdict = "fail" if missing or unexpected else "pass"
            with self.metrics.checkpoint('checkpoint.finish'):
                # Lexical candidates include keywords, locals and external
                # symbols. Only confirmed project declarations have semantic
                # reference contracts; do not manufacture empty oracle scopes.
                followups = []
                if self.schedule_followups and check["feature"] == "symbol" and any(item.get("name") == check["subject"] for item in expected):
                    followups.extend(("refs", "usages"))
                    if any(item.get("name") == check["subject"] and str(item.get("kind", "")).lower() in {"method", "function"} for item in expected):
                        followups.append("callers")
                if self.schedule_followups and check["feature"] == "class" and any(item.get("name") == check["subject"] for item in expected):
                    followups.extend(("implementations", "hierarchy"))
                for feature in followups:
                    self.state.execute("INSERT OR IGNORE INTO checks(id,feature,subject) VALUES (?,?,?)", (
                        stable_id({"feature": feature, "subject": check["subject"]}), feature, check["subject"],
                    ))
                self.state.execute(
                    """UPDATE checks SET status='complete',verdict=?,expected_json=?,actual_json=?,
                    diff_json=?,error=NULL,completed_at=? WHERE id=?""",
                    (verdict, canonical_json(expected), canonical_json(actual),
                     canonical_json({"missing": missing, "unexpected": unexpected}), now_ms(), check["id"]),
                )
                if check['feature'] in {policy.FEATURE for policy in PARENT_POLICIES}:
                    policy = next(policy for policy in PARENT_POLICIES if check['feature'] == policy.FEATURE)
                    self.state.execute('UPDATE coverage SET status=?,reason=? WHERE feature=?',
                                       ('implemented' if verdict == 'pass' else 'pending',
                                        policy.REASON, check['feature']))
        except (ToolError, OSError, subprocess.TimeoutExpired) as error:
            verdict = "unsupported" if isinstance(error, Unsupported) else "error"
            with self.metrics.checkpoint('checkpoint.finish'):
                self.state.execute(
                    "UPDATE checks SET status='complete',verdict=?,error=?,completed_at=? WHERE id=?",
                    (verdict, str(error), now_ms(), check["id"]),
                )
        finally:
            self.metrics.record('check.' + check['feature'], time.perf_counter() - started)


JAVA_EXCLUDED_FEATURES = (set(mobile_contracts.EXTENSIONS) | set(perl_contracts.EXTENSIONS)
                          | android_syntax_contracts.FEATURES
                          | android_dependency_contracts.LEGACY_FEATURES
                          | {'composables', 'previews', 'swiftui', 'async-funcs',
                             'storyboard-usages', 'asset-usages', 'deeplinks:non-java',
                             'suppress:non-java', 'inject:non-java'})


def required_features(help_text: str = '') -> set[str]:
    features = set(re.findall(r"^  ([a-z][a-z-]+)\s{2,}\S", help_text, re.MULTILINE))
    # The human help template omits some actual clap commands. Use the enum
    # shipped with this repository too, so a new command cannot disappear.
    source = Path(__file__).resolve().parents[2] / "src/main.rs"
    if source.is_file():
        body = source.read_text().split("enum Commands {", 1)[1].split("\n}", 1)[0]
        for variant in re.findall(r"^    ([A-Z][A-Za-z0-9]*)\s*(?:\{|,)", body, re.MULTILINE):
            name = re.sub(r"([a-z0-9])([A-Z])", r"\1-\2", re.sub(r"(.)([A-Z][a-z]+)", r"\1-\2", variant)).lower()
            features.add(name)
    if not {"class", "symbol", "file"}.issubset(features):
        raise Unsupported("cannot enumerate required CLI commands")
    features.update({"global:format", "global:walk-up", "global:subtree", "global:local",
                     "global:scope-command-matrix", "search:rank-presets",
                     "module-route:budgets", "detect-stacks:composition-budgets",
                     "android:syntax-resolution", "xml-usages:target", "resource-usages:target"})
    features.update(LIVE_FEATURES)
    features.update(route_contracts.FEATURES)
    features.update(android_syntax_contracts.FEATURES)
    features.update(java_resource_contracts.FEATURES)
    features.update(context_contracts.PENDING)
    features.update(explore_contracts.FEATURES)
    features.update(graph_contracts.FEATURES)
    features.update(java_receiver_contracts.FEATURES)
    features.update(java_pattern_scope_contracts.FEATURES)
    features.update(java_exception_scope_contracts.FEATURES)
    features.update(java_local_interface_contracts.FEATURES)
    features.update(java_colliding_type_contracts.FEATURES)
    features.update(java_generic_field_contracts.FEATURES)
    features.update(java_array_receiver_contracts.FEATURES)
    features.update(java_local_class_contracts.FEATURES)
    features.update(java_type_binding_contracts.FEATURES)
    features.update(java_type_access_contracts.FEATURES)
    features.update(java_inherited_type_contracts.FEATURES)
    features.update(unused_dep_contracts.FEATURES | unused_dep_contracts.PENDING.keys() | {'unused-deps:target'})
    features.update(java_dependency_contracts.FEATURES)
    features.update(java_dependency_result_contracts.FEATURES)
    features.update(java_nested_array_contracts.FEATURES)
    features.update(java_array_result_contracts.FEATURES)
    features.update(java_wildcard_result_contracts.FEATURES)
    features.update(java_wildcard_formal_contracts.FEATURES)
    features.update(java_on_demand_contracts.FEATURES)
    features.update(android_dependency_contracts.FEATURES | android_dependency_contracts.JAVA_FEATURES)
    features.update(format_contracts.FEATURES)
    features.update(navigation_format_contracts.FEATURES)
    features.update(file_view_contracts.FEATURES)
    features.update(outline_contracts.FEATURES)
    features.update(file_scope_contracts.FEATURES)
    features.update(navigation_scope_contracts.FEATURES)
    features.update(caller_scope_contracts.FEATURES)
    features.update(caller_format_contracts.FEATURES)
    features.update(search_format_contracts.FEATURES)
    features.update(java_parent_contracts.FEATURES)
    features.update(insight_scope_contracts.FEATURES | insight_scope_contracts.PENDING.keys())
    features.update(analysis_scope_contracts.FEATURES)
    features.update(exploration_format_contracts.FEATURES)
    features.update(management_format_contracts.FEATURES)
    features.update(lifecycle_format_contracts.FEATURES)
    features.update(mutation_format_contracts.FEATURES)
    features.update(project_format_contracts.FEATURES)
    features.update(module_format_contracts.FEATURES)
    features.update(module_scope_contracts.FEATURES)
    features.update(module_root_contracts.FEATURES)
    features.update(java_module_binding_contracts.FEATURES)
    features.update(java_inherited_import_contracts.FEATURES)
    features.update(module_alias_contracts.FEATURES)
    features.update(selector_error_contracts.FEATURES)
    features.update(operation_error_contracts.FEATURES)
    features.update(scan_error_contracts.FEATURES)
    features.update(root_error_contracts.FEATURES)
    features.update(publication_recovery_contracts.FEATURES)
    features.update(publication_error_contracts.FEATURES)
    features.update(freshness_error_contracts.FEATURES)
    features.update(watch_vcs_error_contracts.FEATURES)
    features.update(watch_event_contracts.FEATURES)
    features.update(watch_scope_contracts.FEATURES)
    features.update(cache_collision_contracts.FEATURES)
    features.update(graph_root_contracts.FEATURES)
    features.update(graph_directory_contracts.FEATURES)
    features.update(java_resource_scope_contracts.FEATURES)
    features.update(java_resource_definition_contracts.FEATURES)
    features.update(java_resource_metadata_contracts.FEATURES)
    features.update(graph_ambiguity_contracts.FEATURES)
    features.update(call_hierarchy_contracts.FEATURES)
    features.update(graph_mcp_contracts.FEATURES)
    features.update(call_tree_mcp_contracts.FEATURES)
    features.update(java_callable_site_contracts.FEATURES)
    features.update(java_overload_context_contracts.FEATURES)
    features.update(graph_overload_contracts.FEATURES)
    features.update(explore_freshness_contracts.FEATURES | explore_result_contracts.FEATURES)
    features.update(java_common_bound_contracts.FEATURES | java_dependency_gap_contracts.FEATURES)
    features.update(java_classpath_contracts.FEATURES)
    return features


def plan(state: sqlite3.Connection, source_files: list[dict[str, Any]], help_text: str, candidates: Any = (), root: Path | None = None, *, java_only: bool = False) -> None:
    if java_only:
        unused_acceptance.retain_note(state, state)
    features = required_features(help_text)
    # A base navigation handler does not establish coverage of source bodies,
    # search ranking, or constructor/annotation entries omitted by Go-to-Symbol.
    pending_contracts = {
        "global:scope-command-matrix": "Combined path filters and Java API/module/map/analysis/graph/conventions/explore scope contracts remain unresolved; root fixture covers navigation and text searches",
        "deeplinks:non-java": "non-Java deeplink scopes require separate text/applicability contracts",
        "suppress:non-java": "Kotlin suppression scope requires a separate text/applicability contract",
        "inject:non-java": "Kotlin injection scope requires a separate syntax/applicability contract",
    }
    type_names = {Path(entry["path"]).stem for entry in source_files}
    candidate_names = set(candidates)
    annotation_names = set()
    suppression_queries = {None, '', '__audit_absent_suppression__'}
    if root is not None:
        for entry in source_files:
            content = (root / entry["path"]).read_text(encoding="utf-8")
            code = java_code_without_literals(content)
            annotation_names.update(re.findall(r"@([\w$]+)", code))
            type_names.update(re.findall(r"\b(?:class|interface|enum|record)\s+([\w$]+)", code))
            for line in content.splitlines():
                if re.search(SUPPRESSION_PATTERN, line):
                    for query in re.findall(r'"([^"\n]+)"', line):
                        suppression_queries.update((query, query.upper()))
    with state:
        state.execute("INSERT OR REPLACE INTO metadata VALUES ('audit_scope',?)",
                      ('java' if java_only else 'all',))
        for feature in sorted(features):
            state.execute("INSERT OR REPLACE INTO coverage VALUES (?,?,?)", (
                feature, "implemented" if feature in LIVE_FEATURES else "pending",
                (rank_contracts.REASON if feature in rank_contracts.FEATURES else
                 vcs_contracts.REASON if feature in vcs_contracts.FEATURES else
                 delegate_contracts.REASON if feature in delegate_contracts.FEATURES else
                 install_contracts.REASON if feature in install_contracts.FEATURES else
                 root_contracts.REASON if feature in root_contracts.FEATURES else
                 lifecycle_contracts.REASON if feature in lifecycle_contracts.FEATURES else
                 "internal CLI/DB read-only analysis and management contracts; not MCP equivalence" if feature in INTERNAL_FEATURES else
                 "independent JDK syntax against outline and indexed symbols" if feature == "outline:constructors" else
                 "independent JDK syntax: public API visibility and ordered limits within native indexed Java file scope; not MCP equivalence" if feature == "api" else
                 "live MCP text locations (Java deeplink scope)" if feature == "deeplinks" else
                 "live MCP text locations (Java suppression scope)" if feature == "suppress" else
                 "independent JDK syntax: injection declaration type locations (Java scope)" if feature == "inject" else
                 "live MCP text locations" if feature in {"annotations", "search:content", "todo", "deprecated"} else
                 "independent JDK syntax: qualified patterns and combined fuzzy/kind filters" if feature in {"symbol:qualified-pattern", "class:qualified-pattern"} else
                 "independent JDK syntax: patterns, filters, fuzzy lookup and source bodies" if feature in {"symbol:options", "class:options"} else
                 "internal CLI/DB reference aggregation and ordering; not MCP equivalence" if feature == "search:references" else
                 "internal CLI relevance tiers, limited-page stability and totals; not MCP equivalence" if feature == "search:ranking" else
                 "hybrid MCP/JDK declarations/semantic sites plus independent name-only lexical scope" if feature in {"refs", "usages", "callers"} else
                 "hybrid MCP/JDK child navigation and explicit source parent edges" if feature == "hierarchy" else
                 "live MCP code anchors rendered as import statements" if feature == "imports" else
                 "live CLI against database state" if feature in {"stats", "query", "schema", "db-path"} else
                 "live MCP navigation identity") if feature in LIVE_FEATURES else pending_contracts.get(feature, "comparison contract not implemented yet"),
            ))
        for feature, reason in pending_contracts.items():
            state.execute("INSERT OR IGNORE INTO coverage VALUES (?,'pending',?)", (feature, reason))
        for name in sorted(type_names):
            for feature in ("class", "class-qualified"):
                state.execute("INSERT OR IGNORE INTO checks(id,feature,subject) VALUES (?,?,?)", (
                    stable_id({"feature": feature, "subject": name}), feature, name,
                ))
        for name in sorted(candidate_names):
            for feature in ("symbol", "search", "search:content", "search:references", "search:ranking"):
                state.execute("INSERT OR IGNORE INTO checks(id,feature,subject) VALUES (?,?,?)", (
                    stable_id({"feature": feature, "subject": name}), feature, name,
                ))
        for name in sorted(type_names | candidate_names):
            state.execute('INSERT OR IGNORE INTO checks(id,feature,subject) VALUES (?,?,?)', (
                stable_id({'feature': 'inject', 'subject': name}), 'inject', name,
            ))
        for query in sorted(suppression_queries, key=lambda value: (value is not None, value or '')):
            subject = canonical_json({'query': query})
            state.execute('INSERT OR IGNORE INTO checks(id,feature,subject) VALUES (?,?,?)', (
                stable_id({'feature': 'suppress', 'subject': subject}), 'suppress', subject,
            ))
        for name in sorted({Path(entry["path"]).name for entry in source_files}):
            for feature in ('file', 'search:files'):
                state.execute("INSERT OR IGNORE INTO checks(id,feature,subject) VALUES (?,?,?)", (
                    stable_id({"feature": feature, "subject": name}), feature, name,
                ))
        for name in sorted(annotation_names):
            state.execute("INSERT OR IGNORE INTO checks(id,feature,subject) VALUES (?,?,?)", (
                stable_id({"feature": 'annotations', "subject": name}), 'annotations', name,
            ))
        for entry in source_files:
            for feature in ("outline", "imports", "outline:constructors", "symbol:options", "class:options", "symbol:qualified-pattern", "class:qualified-pattern"):
                state.execute("INSERT OR IGNORE INTO checks(id,feature,subject) VALUES (?,?,?)", (
                    stable_id({"feature": feature, "subject": entry["path"]}), feature, entry["path"],
                ))
        for module in [None, '', *sorted({str(Path(entry['path']).parent) + '/' for entry in source_files
                                        if str(Path(entry['path']).parent) != '.'})]:
            subject = canonical_json({'module': module})
            state.execute("INSERT OR IGNORE INTO checks(id,feature,subject) VALUES (?,?,?)", (
                stable_id({'feature': 'map', 'subject': subject}), 'map', subject,
            ))
            if module is not None:
                state.execute("INSERT OR IGNORE INTO checks(id,feature,subject) VALUES (?,?,?)", (
                    stable_id({'feature': 'api', 'subject': subject}), 'api', subject,
                ))
        for feature in ("stats", "query", "schema", "db-path", "todo", "deprecated", "deeplinks", *sorted(INTERNAL_FEATURES - {'map'})):
            state.execute("INSERT OR IGNORE INTO checks(id,feature,subject) VALUES (?,?,?)", (
                stable_id({"feature": feature, "subject": "index-state"}), feature, "index-state",
            ))
        for feature in sorted(lifecycle_contracts.FEATURES | root_contracts.FEATURES | install_contracts.FEATURES | delegate_contracts.FEATURES):
            subject = 'disposable-fixture'
            state.execute('INSERT OR IGNORE INTO checks(id,feature,subject) VALUES (?,?,?)',
                          (stable_id({'feature': feature, 'subject': subject}), feature, subject))
    if java_only:
        if root is not None:
            mobile_contracts.inventory(state, root)
        with state:
            for feature in sorted(JAVA_EXCLUDED_FEATURES):
                state.execute('INSERT OR REPLACE INTO coverage VALUES (?,?,?)',
                              (feature, 'out-of-scope', 'explicit Java-only repair scope; not checked and not passing'))
    else:
        mobile_contracts.plan_mobile(state, root)
        perl_contracts.plan_perl(state, root)
    annotation_contracts.plan_annotations(state, root)
    module_contracts.plan_modules(state, root)
    if java_only and root is not None:
        arc_module_contracts.plan(state, root)
    profile_contracts.plan_profiles(state, root)
    route_contracts.plan_routes(state, root)
    android_contracts.plan_android(state, root)
    if java_only:
        with state:
            state.execute("UPDATE coverage SET reason=? WHERE feature='android:syntax-resolution' AND status='pending'",
                          ('Java compiler visibility/shadowing, merged dependency R classes, '
                           'computed/manifest namespaces, attached-root resource resolution and '
                           'additional Java-referenced resource definition types remain unresolved; '
                           'executed lexical/import/literal-namespace fixtures do not establish '
                           'target Java resource equivalence; XML-only syntax and namespace/entity '
                           'parsing are explicitly out-of-scope, not passing',))
    else:
        android_syntax_contracts.plan_syntax(state, root)
    java_resource_contracts.plan_java_resources(state, root)
    java_resource_definition_contracts.plan_definitions(state, root)
    java_resource_metadata_contracts.plan_metadata(state, root)
    vcs_contracts.plan_vcs(state, root)
    rank_contracts.plan_rank(state, root)
    stack_contracts.plan_stacks(state, root)
    context_contracts.plan_context(state, root)
    explore_contracts.plan_explore(state, root)
    graph_contracts.plan_graph(state, root)
    java_receiver_contracts.plan_receivers(state, root)
    java_exception_scope_contracts.plan_scopes(state, root)
    java_local_interface_contracts.plan_interfaces(state, root)
    java_colliding_type_contracts.plan_types(state, root)
    java_generic_field_contracts.plan_fields(state, root)
    java_array_receiver_contracts.plan_arrays(state, root)
    java_local_class_contracts.plan_classes(state, root)
    java_pattern_scope_contracts.plan_scopes(state, root)
    java_callable_site_contracts.plan_sites(state, root)
    java_overload_context_contracts.plan_contexts(state, root)
    graph_overload_contracts.plan_contracts(state, root)
    java_type_binding_contracts.plan_types(state, root)
    java_type_access_contracts.plan_access(state, root)
    java_inherited_type_contracts.plan_types(state, root)
    unused_dep_contracts.plan_unused(state, root)
    java_dependency_contracts.plan_dependencies(state, root)
    java_on_demand_contracts.plan_imports(state, root)
    android_dependency_contracts.plan_dependencies(state, root, java_only=java_only)
    format_contracts.plan_formats(state, root)
    file_view_contracts.plan_views(state, root)
    outline_contracts.plan_spans(state, root)
    file_scope_contracts.plan_scope(state, root)
    navigation_scope_contracts.plan_scope(state, root)
    caller_scope_contracts.plan_scope(state, root)
    module_format_contracts.plan_formats(state, root)
    navigation_format_contracts.plan_formats(state, root)
    caller_format_contracts.plan_formats(state, root)
    search_format_contracts.plan_formats(state, root)
    exploration_format_contracts.plan_formats(state, root)
    java_parent_contracts.plan_parents(state, root)
    insight_scope_contracts.plan_scope(state, root)
    module_scope_contracts.plan_scope(state, root)
    graph_root_contracts.plan_scope(state, root)
    graph_directory_contracts.plan_scope(state, root)
    java_resource_scope_contracts.plan_scope(state, root)
    module_root_contracts.plan_scope(state, root)
    analysis_scope_contracts.plan_scope(state, root)
    management_format_contracts.plan_formats(state, root)
    lifecycle_format_contracts.plan_formats(state, root)
    mutation_format_contracts.plan_formats(state, root)
    project_format_contracts.plan_formats(state, root)
    graph_ambiguity_contracts.plan_contracts(state, root)
    module_alias_contracts.plan_aliases(state, root)
    java_module_binding_contracts.plan_binding(state, root)
    java_dependency_result_contracts.plan_results(state, root)
    java_nested_array_contracts.plan_slots(state, root)
    java_array_result_contracts.plan_results(state, root)
    java_wildcard_result_contracts.plan_results(state, root)
    java_wildcard_formal_contracts.plan_formals(state, root)
    java_inherited_import_contracts.plan_imports(state, root)
    selector_error_contracts.plan_errors(state, root)
    operation_error_contracts.plan_errors(state, root)
    scan_error_contracts.plan_errors(state, root)
    root_error_contracts.plan_errors(state, root)
    publication_recovery_contracts.plan_errors(state, root)
    publication_error_contracts.plan_errors(state, root)
    freshness_error_contracts.plan_errors(state, root)
    watch_vcs_error_contracts.plan_errors(state, root)
    watch_event_contracts.plan_events(state, root)
    watch_scope_contracts.plan_scope(state, root)
    cache_collision_contracts.plan_cache(state, root)
    parent_acceptance.plan(state, java_only=java_only and root is not None)
    scope_acceptance.plan(state, java_only=java_only and root is not None)
    resource_acceptance.plan(state, java_only=java_only and root is not None)
    call_tree_acceptance.plan(state, java_only=java_only and root is not None)
    graph_acceptance.plan(state, java_only=java_only and root is not None)
    explore_freshness_contracts.plan_contracts(state, root)
    explore_result_contracts.plan_contracts(state, root)
    explore_acceptance.plan(state, java_only=java_only and root is not None)
    java_common_bound_contracts.plan_contracts(state, root)
    java_dependency_gap_contracts.plan_contracts(state, root)
    java_classpath_contracts.plan_contracts(state, root)
    unused_acceptance.plan(state, java_only=java_only and root is not None)


def scan(arguments: argparse.Namespace) -> dict[str, Any]:
    root = Path(arguments.project_root).expanduser().resolve()
    output = Path(arguments.output_dir).expanduser().resolve()
    if output == root or root in output.parents:
        raise ToolError("artifact directory must be outside the target project")
    output.mkdir(parents=True, exist_ok=True)
    with (output / "scan.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise ToolError("another audit is already running in this artifact directory") from error
        return scan_locked(arguments)


def restore_text_evidence(state, source_path, root, metadata, server, *, automatic=False):
    """Reuse request-verified text without carrying over previous verdicts."""
    keys = ('project_root', 'snapshot_sha256', 'mcp_idea_model', 'mcp_idea_model_sha256')
    with closing(connect(source_path, read_only=True)) as source:
        previous = dict(source.execute('SELECT key,value FROM metadata'))
        if automatic and (previous.get('text_snapshot_complete') != 'true'
                          or previous.get('fixture_invalidated') == '1'):
            return
        reject_invalid_adapter_snapshot(previous)
        if any(previous.get(key) != metadata.get(key) for key in keys) \
                or previous.get('mcp_server') != canonical_json(server):
            if automatic:
                return
            raise ToolError('text evidence belongs to a different source or MCP snapshot')
        text_snapshot.copy_snapshot(source, state, root)


def restore_oracle_evidence(state, source_path, metadata, server):
    """Load complete request-bound replies for a fresh production check."""
    keys = ('project_root', 'snapshot_sha256', 'inventory_sha256',
            'mcp_idea_model', 'mcp_idea_model_sha256')
    with closing(connect(source_path, read_only=True)) as source, state:
        previous = dict(source.execute('SELECT key,value FROM metadata'))
        reject_invalid_adapter_snapshot(previous)
        if any(previous.get(key) != metadata.get(key) for key in keys) \
                or previous.get('mcp_server') != canonical_json(server):
            raise ToolError('oracle evidence belongs to a different source or MCP snapshot')
        rows = source.execute('''SELECT c.request_key,r.* FROM oracle_cache c
            JOIN oracle_responses r ON r.id=c.response_id''')
        for row in rows:
            tool, request, response = row['tool'], row['request_json'], row['response_json']
            try:
                arguments, reply = json.loads(request), json.loads(response)
            except (UnicodeError, json.JSONDecodeError):
                raise ToolError('invalid archived oracle response JSON') from None
            if not isinstance(arguments, dict) or not isinstance(reply, dict) \
                    or tool not in InvocationOracle.READ_ONLY \
                    or row['request_key'] != stable_id({'tool': tool, 'arguments': arguments}) \
                    or row['id'] != oracle_response_id(tool, request, response):
                raise ToolError('archived oracle request or response identity does not match')
            # Cursor-bearing results are tied to the original IDE session.
            if 'cursor' in arguments or any(reply.get(key) for key in (
                'stale', 'truncated', 'incomplete', 'hasMore', 'nextCursor'
            )):
                continue
            state.execute('INSERT OR IGNORE INTO oracle_responses VALUES (?,?,?,?)',
                          (row['id'], tool, request, response))
            state.execute('INSERT OR IGNORE INTO oracle_cache VALUES (?,?)',
                          (row['request_key'], row['id']))


def scan_locked(arguments: argparse.Namespace) -> dict[str, Any]:
    root = Path(arguments.project_root).expanduser().resolve()
    binary = Path(arguments.ast_index).expanduser().resolve()
    if not root.is_dir() or not binary.is_file():
        raise ToolError("target root or ast-index binary does not exist")
    output = Path(arguments.output_dir).expanduser().resolve()
    if output == root or root in output.parents:
        raise ToolError("artifact directory must be outside the target project")
    url = arguments.mcp_url or discover_mcp_url(arguments.mcp_name)
    snapshot, source_files = source_snapshot(root)
    inventory_hash = mobile_contracts.inventory_snapshot(root)
    if not source_files:
        raise Unsupported("target has no Java source files; language contract needed")
    binary, binary_hash = capture_binary(binary, output / 'binaries')
    contract = adapter_digest()
    model_arg = getattr(arguments, 'mcp_idea_model', None)
    model = Path(model_arg).expanduser().resolve() if model_arg else None
    text_mirror = getattr(arguments, 'mcp_text_mirror', None)
    if text_mirror is not None and model is None:
        raise ToolError('--mcp-text-mirror requires --mcp-idea-model')
    model_client = None
    if model is not None:
        from idea_model import IdeaModelClient
        model_client = IdeaModelClient(url, arguments.timeout, model=model, root=root, metrics=None,
                                       text_mirror=text_mirror)
        model_client.verify_text_mirror(source_files)
    text_mode = getattr(arguments, 'text_mode', 'batch')
    dependency_roots = getattr(arguments, 'java_dependency_root', ())
    dependencies = java_dependency_snapshots(root, dependency_roots)
    lombok = lombok_snapshot(getattr(arguments, 'java_lombok_jar', None))
    classpath_entries = getattr(arguments, 'java_classpath_jar', ())
    classpath = java_classpath_snapshot(classpath_entries)
    jdk = jdk_fingerprint()
    file_size_limit = native_file_size_limit()
    epoch = stable_id({"root": str(root), "snapshot": snapshot, "inventory": inventory_hash, "text_mode": text_mode,
                       "binary": binary_hash, "contract": contract, "jdk": jdk,
                       "native_max_file_size": file_size_limit,
                       **({'java_dependency_sources': dependencies} if dependencies else {}),
                       **({'java_lombok_processor': lombok} if lombok else {}),
                       **({'java_classpath': classpath} if classpath else {}),
                       **({'idea_model': [str(model), model_client.fingerprint]} if model_client else {})})[:20]
    directory = output / epoch
    directory.mkdir(parents=True, exist_ok=True)
    binary = freeze_binary(binary, directory, binary_hash)
    state = connect(directory / "evidence.sqlite")
    try:
        state.executescript(SCHEMA)
        reject_invalid_adapter_snapshot(dict(state.execute('SELECT key,value FROM metadata')))
        metadata = {
            "project_root": str(root), "snapshot_sha256": snapshot,
            "binary_sha256": binary_hash, "java_files": str(len(source_files)),
            "fixture_sha256": contract, "text_mode": text_mode, "jdk_fingerprint": jdk,
        }
        if dependencies:
            metadata['java_dependency_sources'] = canonical_json(dependencies)
        if file_size_limit is not None:
            metadata['native_max_file_size'] = file_size_limit
        if lombok:
            metadata['java_lombok_processor'] = canonical_json(lombok)
        if classpath:
            metadata['java_classpath'] = canonical_json(classpath)
        if model_client is not None:
            metadata.update(mcp_idea_model=str(model), mcp_idea_model_sha256=model_client.fingerprint)
            if model_client.text_mirror is not None:
                metadata['mcp_text_mirror'] = str(model_client.text_mirror)
            metadata['java_model_source_roots'] = canonical_json(sorted(map(str, model_client.java_source_roots)))
        with state:
            state.executemany("INSERT OR REPLACE INTO metadata VALUES (?,?)", metadata.items())
            state.execute("""UPDATE checks SET status='pending',verdict=NULL,error=NULL,completed_at=NULL
                             WHERE status='running' OR verdict='error'""")
            # Keep case evidence, not cached answers from an earlier IDE session.
            state.execute("DELETE FROM invocation_cache")
        metrics = Metrics(state)
        client = model_client or StreamableHttpMcpClient(url, arguments.timeout, metrics=metrics)
        client.metrics = metrics
        server = client.initialize()
        tools = client.tools()
        required = {"ide_find_class", "ide_find_symbol", "ide_find_file", "ide_find_references",
                    "ide_find_implementations", "ide_type_hierarchy", "ide_search_text", "ide_call_hierarchy"}
        missing = required - tools.keys()
        if missing:
            raise Unsupported("Index MCP Server lacks tools required by live contracts: " + ", ".join(sorted(missing)))
        if "ide_project_status" in tools:
            status = client.call("ide_project_status", {'project_path': str(root)})
            if not any(os.path.normpath(p.get("path", "")) == str(model or root) and p.get("open") for p in status.get("projects", [])):
                raise ToolError("target project is not open in Index MCP Server")
        with state:
            state.execute("INSERT OR REPLACE INTO metadata VALUES ('mcp_server',?)", (canonical_json(server),))
        seed = getattr(arguments, 'text_evidence', None)
        automatic = seed is None
        if automatic and (previous := getattr(arguments, 'previous_audit', None)):
            candidate = Path(previous).resolve()
            if candidate != (directory / 'evidence.sqlite').resolve() and candidate.is_file():
                seed = candidate
        if seed is not None and text_mode == 'batch' and not state.execute(
            "SELECT 1 FROM metadata WHERE key='text_snapshot_complete' AND value='true'"
        ).fetchone():
            seed = seed.expanduser().resolve()
            if seed == (directory / 'evidence.sqlite').resolve():
                raise ToolError('text evidence must be a separate completed snapshot')
            restore_text_evidence(state, seed, root, metadata, server, automatic=automatic)
        oracle_seed = getattr(arguments, 'oracle_evidence', None)
        if oracle_seed is not None:
            oracle_seed = oracle_seed.expanduser().resolve()
            if oracle_seed == (directory / 'evidence.sqlite').resolve():
                raise ToolError('oracle evidence must be a separate snapshot')
            restore_oracle_evidence(state, oracle_seed,
                                    {**metadata, 'inventory_sha256': inventory_hash}, server)
        database = directory / "index.sqlite"
        build_ast_index(str(binary), root, database, snapshot, 4, False)
        dependency_graph = prepare_java_dependency_graph(binary, root, database, snapshot, dependencies)
        planned = state.execute("SELECT value FROM metadata WHERE key='planned_symbol_initials'").fetchone()
        fixture = Fixture(root, binary, database, state, InvocationOracle(client, state, metrics=metrics),
                          batch_text=text_mode == 'batch',
                          symbol_initials=set(json.loads(planned[0])) if planned else None,
                          dependency_graph=dependency_graph, reuse_search_output=True, lombok=lombok,
                          java_classpath=classpath, source_files=source_files)
        if planned is None:
            candidates = java_identifier_candidates(root)
            fixture.symbol_initials = {name[0] for name in candidates}
            help_text = run_command([str(binary), "--help"], root, fixture.environment)
            plan(state, source_files, help_text, candidates, root, java_only=True)
            call_hierarchy_contracts.plan_methods(state, root, source_files, fixture.structure)
            graph_mcp_contracts.plan(state)
            call_tree_mcp_contracts.plan(state)
            call_tree_acceptance.plan(state, java_only=True)
            graph_acceptance.plan(state, java_only=True)
            with state:
                # The epoch pins the inputs. A partially planned run has no marker.
                state.execute("INSERT INTO metadata VALUES ('planned_symbol_initials',?)",
                              (canonical_json(sorted(fixture.symbol_initials)),))
        else:
            fixture.restore_call_graph()
        smoke = getattr(arguments, 'mcp_smoke', False)
        limit = arguments.case_limit or (10 if smoke else None)
        processed = 0
        check_scope, scope_parameters = check_scope_filter(state)
        problem_query = f"SELECT count(*) FROM checks WHERE verdict='fail' AND {check_scope}"
        problem_parameters = scope_parameters
        if smoke:
            problem_query = f"SELECT count(*) FROM checks WHERE verdict='fail' AND id IN ({SMOKE_SAMPLE})"
            problem_parameters = (limit,)
        problems = state.execute(problem_query, problem_parameters).fetchone()[0]
        while problems < arguments.problem_limit and (limit is None or processed < limit):
            if smoke:
                check = state.execute(f"""SELECT * FROM checks
                    WHERE id IN ({SMOKE_SAMPLE}) AND status='pending'
                    ORDER BY subject LIMIT 1""", (limit,)).fetchone()
            else:
                check = next_check(state)
            if check is None:
                break
            fixture.evaluate(check)
            processed += 1
            if processed % 128 == 0:
                verify_adapter_snapshot(state, contract, adapter_digest())
            problems = state.execute(problem_query, problem_parameters).fetchone()[0]
            verdict = state.execute("SELECT verdict FROM checks WHERE id=?", (check["id"],)).fetchone()[0]
            if verdict == "error":
                break
        verify_adapter_snapshot(state, contract, adapter_digest())
        if java_dependency_snapshots(root, dependency_roots) != dependencies:
            raise ToolError('Java dependency sources changed during scan. Evidence is invalid')
        if lombok and lombok_snapshot(lombok[0]) != lombok:
            raise ToolError('Lombok processor changed during scan. Evidence is invalid')
        if java_classpath_snapshot(classpath_entries) != classpath:
            raise ToolError('Java classpath changed during scan. Evidence is invalid')
        # Source changes invalidate evidence rather than manufacturing defects.
        if source_snapshot(root)[0] != snapshot or mobile_contracts.inventory_snapshot(root) != inventory_hash or file_sha256(binary) != binary_hash:
            raise ToolError("target sources or binary changed while scanning; evidence is invalid")
        if model_client is not None and model_client.model_fingerprint() != model_client.fingerprint:
            raise ToolError("IntelliJ model changed while scanning; evidence is invalid")
        if model_client is not None:
            model_client.verify_text_mirror(source_files)
        counts = {row[0]: row[1] for row in state.execute(
            f"SELECT verdict,count(*) FROM checks WHERE status='complete' AND {check_scope} GROUP BY verdict", scope_parameters
        )}
        remaining = state.execute(f"SELECT count(*) FROM checks WHERE status!='complete' AND {check_scope}", scope_parameters).fetchone()[0]
        pending_features = state.execute(f"SELECT count(*) FROM coverage WHERE status='pending' AND {check_scope}", scope_parameters).fetchone()[0]
        summary = {
            "java_files": len(source_files), "processed_this_run": processed,
            "counts": counts, "remaining_checks": remaining,
            "deferred_outline_checks": state.execute("""SELECT count(*) FROM checks
                WHERE status!='complete' AND (feature='outline' OR feature GLOB 'outline:*')""").fetchone()[0],
            "unimplemented_features": pending_features,
            "scope": "java",
            "out_of_scope_features": state.execute("SELECT count(*) FROM coverage WHERE status='out-of-scope'").fetchone()[0],
            "coverage_sources": coverage_sources(state),
            "inapplicable_features": state.execute("SELECT count(*) FROM coverage WHERE status='inapplicable'").fetchone()[0],
            "performance": metrics.summary(),
            "complete": remaining == 0 and pending_features == 0 and not any(counts.get(key, 0) for key in ("fail", "unsupported", "error")),
            "evidence": str(directory / "evidence.sqlite"),
        }
        if smoke:
            sample = state.execute(f"""SELECT feature,verdict FROM checks
                WHERE id IN ({SMOKE_SAMPLE}) ORDER BY subject""", (limit,))
            summary["first_checks"] = []
            passed = 0
            for row in sample:
                if len(summary["first_checks"]) < 10:
                    summary["first_checks"].append(dict(row))
                passed += row["verdict"] == "pass"
            summary["smoke_passed"] = passed == limit
        elif arguments.case_limit is not None and arguments.case_limit <= 10:
            rows = state.execute(f"SELECT id,feature,subject,verdict,error FROM checks WHERE status='complete' AND {check_scope} ORDER BY feature,subject LIMIT ?", (*scope_parameters, arguments.case_limit)).fetchall()
            summary["first_checks"] = [{"feature": row["feature"], "verdict": row["verdict"]} for row in rows]
        return summary
    finally:
        state.close()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project-root", required=True)
    parser.add_argument("--output-dir", required=True)
    parser.add_argument("--ast-index", default="target/release/ast-index")
    parser.add_argument("--mcp-name", default="intellij-index")
    parser.add_argument("--mcp-url")
    parser.add_argument("--mcp-idea-model", help="Opened IntelliJ model directory for an external source tree")
    parser.add_argument("--mcp-text-mirror", help="Directory inside the IntelliJ model containing copies of the Java sources")
    parser.add_argument('--java-dependency-root', action='append', default=[],
                        help='Separate Java source directory used for graph and call-tree resolution')
    parser.add_argument('--java-lombok-jar', type=Path,
                        help='Trusted Lombok JAR used to retry unresolved Java source positions')
    parser.add_argument('--java-classpath-jar', type=Path, action='append', default=[],
                        help='JAR for compiler attribution of Java source calls, in classpath order')
    parser.add_argument("--timeout", type=float, default=120)
    parser.add_argument('--text-mode', choices=('batch', 'scalar'), default='batch',
                        help='MCP full-line acquisition or legacy per-name searches; native CLI checks stay unchanged')
    parser.add_argument('--text-evidence', type=Path,
                        help='Revalidate a completed MCP text snapshot for the same project and server')
    parser.add_argument('--previous-audit', type=Path,
                        help='Use the previous round for text only when its completed snapshot still matches')
    parser.add_argument('--oracle-evidence', type=Path,
                        help='Reuse complete MCP replies for exactly the same project and server snapshot')
    parser.add_argument("--case-limit", type=int)
    parser.add_argument("--mcp-smoke", action="store_true",
                        help="Compare the first ten Java class lookups with Index MCP and report sample status")
    parser.add_argument("--problem-limit", type=int, default=100,
                        help="Stop after this many mismatches. Unsupported checks remain in the evidence.")
    arguments = parser.parse_args()
    if arguments.text_evidence is not None and arguments.text_mode != 'batch':
        parser.error("--text-evidence requires batch text mode")
    if arguments.case_limit is not None and arguments.case_limit < 1 or arguments.problem_limit < 1:
        parser.error("limits must be positive")
    try:
        summary = scan(arguments)
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        passed = summary["smoke_passed"] if arguments.mcp_smoke else summary["complete"]
        return 0 if passed else 1
    except (ToolError, OSError, sqlite3.Error, subprocess.TimeoutExpired) as error:
        print(f"error: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
