from contextlib import closing, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from audit import SCHEMA
from common import ToolError, canonical_json, connect, oracle_response_id, source_snapshot, stable_id
from java_structure import java_classpath_snapshot
from replay import ArchiveOracle, StoredOracle, method_binding_correction, problem_batch, replay, seed_native_indexes


class ReplayTests(unittest.TestCase):
    def test_native_index_seed_requires_matching_replay_inputs(self):
        source = self.directory / 'seed'
        source.mkdir()
        evidence = source / 'verification.sqlite'
        with closing(connect(evidence)) as state, state:
            state.executescript('CREATE TABLE metadata(key,value); CREATE TABLE replay_finished(check_id);')
            state.executemany('INSERT INTO metadata VALUES (?,?)', [
                ('project_root', str(self.root)), ('snapshot_sha256', 'source'),
                ('binary_sha256', 'binary'), ('java_dependency_sources', '[]'),
            ])
            state.execute("INSERT INTO replay_finished VALUES ('case')")
        with closing(connect(source / 'index.sqlite')) as index, index:
            index.execute('CREATE TABLE metadata(key,value)')
            index.execute("INSERT INTO metadata VALUES ('audit_source_snapshot','source')")
        target = self.directory / 'new'
        with self.assertRaisesRegex(ToolError, 'does not match'):
            seed_native_indexes(evidence, target, self.root, 'source', 'other-binary', [])
        self.assertFalse(target.exists())
        with patch.dict(os.environ, {'AST_INDEX_MAX_FILE_SIZE': '4194304'}):
            with self.assertRaisesRegex(ToolError, 'different AST_INDEX_MAX_FILE_SIZE'):
                seed_native_indexes(evidence, target, self.root, 'source', 'binary', [])
        self.assertFalse(target.exists())
        seed_native_indexes(evidence, target, self.root, 'source', 'binary', [])
        self.assertTrue((target / 'index.sqlite').is_file())
        added_dependencies = [(str(self.root / 'dep'), 'digest')]
        changed_target = self.directory / 'new-dependencies'
        seed_native_indexes(evidence, changed_target, self.root, 'source', 'binary', added_dependencies)
        self.assertTrue((changed_target / 'index.sqlite').is_file())
        self.assertFalse((changed_target / 'dependency-graph/index.sqlite').exists())
        compiler = {'java_classpath': '["library"]', 'java_model_source_roots': '["source"]',
                    'mcp_idea_model_sha256': 'model', 'jdk_fingerprint': 'jdk'}
        with closing(connect(evidence)) as state, state:
            state.executemany('INSERT INTO metadata VALUES (?,?)', compiler.items())
        for key in compiler:
            destination = self.directory / key
            seed_native_indexes(evidence, destination, self.root, 'source', 'binary', [],
                                compiler={**compiler, key: 'other'})
            self.assertFalse(destination.exists())

    def test_method_binding_correction_requires_identical_replies_and_a_witness(self):
        extra = ["A.java", 2, "caller"]
        check = {"id": "case", "feature": "call-tree:mcp-direct-callers",
                 "expected_json": canonical_json({"items": []}),
                 "diff_json": canonical_json({"unexpected": [extra]})}
        current = {"verdict": "pass", "expected_json": canonical_json({"items": [extra]}),
                   "actual_json": canonical_json({"items": [extra]})}
        with closing(connect(self.directory / "proof.sqlite")) as state:
            state.executescript(SCHEMA)
            row = self.source.execute("SELECT * FROM pages WHERE check_id='case'").fetchone()
            with state:
                state.execute("INSERT INTO metadata VALUES ('jdk_fingerprint','test')")
                state.execute("INSERT INTO checks(id,feature,subject) VALUES ('case','call-tree:mcp-direct-callers','A')")
                state.execute("INSERT INTO pages VALUES (?,?,?,?,?)", tuple(row))
            self.assertIsNone(method_binding_correction(self.source, state, check, current))
            with state:
                state.execute("INSERT INTO call_hierarchy_method_proofs VALUES (?,?,?,?,?)",
                              ("case", *extra, canonical_json({"site": ["A.java", 2, 4]})))
            self.assertIsNotNone(method_binding_correction(self.source, state, check, current))
            with state:
                state.execute("DELETE FROM pages WHERE check_id='case'")
            self.assertIsNone(method_binding_correction(self.source, state, check, current))

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.directory = Path(self.temporary.name).resolve()
        self.root = self.directory / "project"
        self.root.mkdir()
        (self.root / "A.java").write_text("package p; class A {}\n")
        self.binary = self.directory / "binary"
        self.binary.write_bytes(b"original binary")
        self.evidence = self.directory / "evidence.sqlite"
        self.source = connect(self.evidence)
        self.addCleanup(self.source.close)
        self.source.executescript(SCHEMA)
        self.arguments = {"project_path": str(self.root), "query": "A", "language": "Java",
                          "matchMode": "exact", "scope": "project_files", "includeGenerated": False, "pageSize": 500}
        with self.source:
            self.source.executemany("INSERT INTO metadata VALUES (?,?)", {
                "project_root": str(self.root), "snapshot_sha256": source_snapshot(self.root)[0],
            }.items())
            self.source.execute("INSERT INTO checks(id,feature,subject,status,verdict) VALUES ('case','class-qualified','A','complete','fail')")
            self.source.execute("INSERT INTO pages VALUES ('case',0,?,?,?)", (
                canonical_json(self.arguments), canonical_json({"classes": [{"name": "A", "file": "A.java", "line": 1, "qualifiedName": "p.A"}]}), "ide_find_class"))

    def test_scope_and_tool_are_bound_to_the_recorded_reference(self):
        with self.assertRaisesRegex(ToolError, "tool differs"):
            StoredOracle(self.source, "case").call("ide_find_symbol", self.arguments)
        with self.assertRaisesRegex(ToolError, "scope/query"):
            StoredOracle(self.source, "case").call("ide_find_class", {**self.arguments, "scope": "project_and_libraries"})

    def test_supplemental_archive_never_reuses_a_different_query_or_scope(self):
        from unittest.mock import Mock
        live = Mock()
        live.call.return_value = {'classes': []}
        oracle = ArchiveOracle(self.source, 'case', live)
        self.assertTrue(oracle.call('ide_find_class', self.arguments)['classes'])
        live.call.assert_not_called()
        query = {**self.arguments, 'query': 'Other'}
        oracle.call('ide_find_class', query)
        live.call.assert_called_once_with('ide_find_class', query)
        with self.assertRaisesRegex(ToolError, 'operation is missing'):
            ArchiveOracle(self.source, 'case').call('ide_find_class', {**self.arguments, 'scope': 'project_test_files'})

    def test_large_read_only_archive_indexes_exact_requests_and_keeps_first_reply(self):
        request = canonical_json(self.arguments)
        with self.source:
            self.source.execute("INSERT INTO pages VALUES ('case',512,?,?,?)",
                                (request, canonical_json({'classes': []}), 'ide_find_class'))
        with closing(connect(self.evidence, read_only=True)) as archived:
            with self.assertRaisesRegex(ToolError, 'operation is missing'):
                with ArchiveOracle(archived, 'case') as oracle:
                    self.assertTrue(oracle.call('ide_find_class', self.arguments)['classes'])
                    oracle.call('ide_find_symbol', self.arguments)
            self.assertIsNone(archived.execute(
                "SELECT name FROM sqlite_temp_master WHERE type='table' AND name GLOB 'replay_requests_*'"
            ).fetchone())
            self.assertEqual(archived.execute('SELECT count(*) FROM pages').fetchone()[0], 2)

    def test_supplemental_snapshot_is_validated_before_build(self):
        archive = self.directory / 'archive.sqlite'
        other = connect(archive)
        other.executescript(SCHEMA)
        with other:
            other.execute("INSERT INTO metadata VALUES ('project_root','different')")
        other.close()
        with patch('replay.build_ast_index') as build:
            with self.assertRaisesRegex(ToolError, 'supplemental oracle target'):
                replay(self.evidence, self.root, self.binary, self.directory / 'replays', oracle_evidence=archive)
            build.assert_not_called()

    def test_supplemental_archive_requires_the_same_idea_model(self):
        archive = self.directory / 'archive.sqlite'
        with self.source:
            self.source.execute("INSERT INTO metadata VALUES ('mcp_idea_model_sha256','original')")
        with closing(connect(archive)) as other:
            other.executescript(SCHEMA)
            with other:
                other.executemany('INSERT INTO metadata VALUES (?,?)', [
                    ('project_root', str(self.root)), ('snapshot_sha256', source_snapshot(self.root)[0]),
                    ('mcp_idea_model_sha256', 'different'),
                ])
        with patch('replay.build_ast_index') as build:
            with self.assertRaisesRegex(ToolError, 'supplemental oracle IntelliJ model'):
                replay(self.evidence, self.root, self.binary, self.directory / 'replays', oracle_evidence=archive)
            build.assert_not_called()

    def test_verification_can_supply_an_archive_for_the_same_idea_model(self):
        model_metadata = {'mcp_idea_model': str(self.directory / 'idea-model'),
                          'mcp_idea_model_sha256': 'original-model-fingerprint'}
        with self.source:
            self.source.executemany('INSERT INTO metadata VALUES (?,?)', model_metadata.items())
        with patch('replay.build_ast_index'), patch('audit.Fixture.cli', return_value={
            'items': [{'name': 'A', 'path': 'A.java', 'line': 1, 'qualified_name': 'p.A'}]
        }):
            first = replay(self.evidence, self.root, self.binary, self.directory / 'first')
            archive = Path(first['verification'])
            with closing(connect(archive, read_only=True)) as state:
                metadata = dict(state.execute('SELECT key,value FROM metadata'))
            self.assertEqual({key: metadata[key] for key in model_metadata}, model_metadata)
            resumed = replay(self.evidence, self.root, self.binary, self.directory / 'second',
                             oracle_evidence=archive)
        self.assertTrue(resumed['verified'], resumed['counts'])

    def test_live_replay_binds_new_text_mirror_to_original_model_and_sources(self):
        from idea_model import model_fingerprint
        from prepare_text_mirror import create_model, prepare
        model = self.directory / 'model'
        create_model(self.root, model)
        original = model_fingerprint(model)
        with self.source:
            self.source.executemany('INSERT INTO metadata VALUES (?,?)', [
                ('mcp_idea_model', str(model)), ('mcp_idea_model_sha256', original)])
        mirror, _ = prepare(self.root, model)
        with patch('replay.build_ast_index'), patch('idea_model.IdeaModelClient.initialize', return_value={}), \
                patch('audit.Fixture.cli', return_value={'items': [
                    {'name': 'A', 'path': 'A.java', 'line': 1, 'qualified_name': 'p.A'}]}):
            def verify(archive=None):
                return replay(self.evidence, self.root, self.binary, self.directory / 'replay',
                              mcp_url='fixture', oracle_evidence=archive)
            result = verify()
            self.assertTrue(result['verified'], result['counts'])
            with closing(connect(Path(result['verification']), read_only=True)) as state:
                metadata = dict(state.execute('SELECT key,value FROM metadata'))
            self.assertEqual(metadata['mcp_text_mirror'], str(mirror))
            self.assertEqual(metadata['mcp_idea_model_sha256'], model_fingerprint(model, mirror))
            self.assertEqual(dict(self.source.execute('SELECT key,value FROM metadata'))['mcp_idea_model_sha256'], original)
            self.assertTrue(verify(Path(result['verification']))['verified'])
            (model / '.idea/compiler.xml').write_text('<project/>')
            with self.assertRaisesRegex(ToolError, 'model differs'):
                verify()

    def test_supplemental_query_can_extend_original_evidence_without_replacing_it(self):
        archive = self.directory / 'archive.sqlite'
        extra = dict(self.arguments, query='B')
        # Keep the failure cursor open when the first case refreshes a long
        # request stream and removes its temporary lookup index.
        with self.source:
            self.source.execute("INSERT INTO pages VALUES ('case',512,?,?,?)",
                                (canonical_json(self.arguments), canonical_json({'classes': []}), 'ide_find_class'))
            self.source.execute(
                "INSERT INTO checks(id,feature,subject,status,verdict) "
                "VALUES ('next','class-qualified','B','complete','fail')")
            self.source.execute("INSERT INTO pages VALUES ('next',0,?,?,?)",
                                (canonical_json(extra), canonical_json({'classes': []}), 'ide_find_class'))
        with closing(connect(archive)) as supplemental:
            supplemental.executescript(SCHEMA)
            with supplemental:
                supplemental.executemany('INSERT INTO metadata VALUES (?,?)', self.source.execute(
                    'SELECT key,value FROM metadata'))
                supplemental.execute("INSERT INTO checks(id,feature,subject) VALUES ('case','class-qualified','A')")
                supplemental.execute("INSERT INTO pages VALUES ('case',0,?,?,'ide_find_class')",
                                     (canonical_json(self.arguments), canonical_json({'classes': []})))
                request, payload = map(canonical_json, (extra, {'classes': []}))
                ident = oracle_response_id('ide_find_class', request, payload)
                supplemental.execute('INSERT INTO oracle_responses VALUES (?,?,?,?)',
                                     (ident, 'ide_find_class', request, payload))
                supplemental.execute('INSERT INTO oracle_cache VALUES (?,?)',
                                     (stable_id({'tool': 'ide_find_class', 'arguments': extra}), ident))

        def check(fixture, row):
            if row['id'] == 'next':
                fixture.client.call('ide_find_class', extra)
                return [], [], set(), set()
            original = fixture.client.call('ide_find_class', self.arguments)
            additional = fixture.client.call('ide_find_class', extra)
            expected = {item['name'] for item in original['classes'] + additional['classes']}
            return sorted(expected), ['A'], expected, {'A'}

        with patch('replay.build_ast_index'), patch('audit.Fixture.class_check', new=check):
            result = replay(self.evidence, self.root, self.binary, self.directory / 'combined',
                            oracle_evidence=archive)
        self.assertTrue(result['verified'], result['counts'])
        self.assertEqual(result['counts'], {'pass': 2})
        self.assertEqual(result['refreshed_checks'], 1)

    def test_failure_limit_does_not_drop_unsupported_or_error_contracts(self):
        with self.source:
            for subject, verdict in (("second", "fail"), ("unknown", "unsupported"), ("broken", "error")):
                self.source.execute("INSERT INTO checks(id,feature,subject,status,verdict) VALUES (?,'symbol',?,'complete',?)",
                                    (subject, subject, verdict))
        self.assertEqual([row["id"] for row in problem_batch(self.source, 1)], ["case", "unknown", "broken"])
        self.assertEqual(
            [row["id"] for row in problem_batch(self.source, 1, ("second", "unknown"))],
            ["second", "unknown"],
        )
        with self.assertRaisesRegex(ToolError, "not a recorded problem"):
            list(problem_batch(self.source, 1, ("second", "missing")))

    def test_call_hierarchy_replay_replans_source_anchors_without_new_checks(self):
        from common import stable_id
        from audit import Fixture
        import call_hierarchy_contracts
        import json
        artifacts = Path(__file__).resolve().parents[2] / '.artifacts/tests'
        artifacts.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=artifacts) as directory:
            root = Path(directory) / 'project'
            root.mkdir()
            (root / '.git').mkdir()
            (root / 'A.java').write_text('class A {\n int leaf() { return 1; }\n int entry() { return leaf(); }\n}\n')
            binary = Path(os.environ.get('AST_INDEX_TEST_BINARY', 'target/release/ast-index')).resolve()
            evidence = Path(directory) / 'evidence.sqlite'
            state = connect(evidence)
            try:
                state.executescript(SCHEMA)
                fixture = Fixture(root, binary, Path(directory) / 'index.sqlite', state, None)
                fixture.text_cli('rebuild', '--force')
                anchor = next(entry for entry in fixture.structure('A.java') if entry.get('name') == 'leaf')
                with state:
                    state.executemany('INSERT INTO metadata VALUES (?,?)', {
                        'project_root': str(root), 'snapshot_sha256': source_snapshot(root)[0], 'audit_scope': 'java',
                    }.items())
                    state.execute("INSERT INTO checks(id,feature,subject,status,verdict) VALUES ('calls',?,'leaf','complete','fail')",
                                  (call_hierarchy_contracts.FEATURE,))
                    request = dict(project_path=str(root), file='A.java', line=anchor['line'], column=anchor['column'],
                                   direction='callers', depth=1, scope='project_files', includeGenerated=False)
                    response = {'element': {'file': 'A.java', 'line': anchor['line']},
                                'calls': [{'file': 'A.java', 'line': 3, 'children': []}]}
                    state.execute('INSERT INTO pages VALUES (?,?,?,?,?)',
                                  ('calls', 0, canonical_json(request), canonical_json(response), 'ide_call_hierarchy'))
            finally:
                state.close()
            result = replay(evidence, root, binary, Path(directory) / 'replays')
            self.assertTrue(result['verified'], result['counts'])
            self.assertEqual(result['counts'], {'pass': 1})

    def test_replay_executes_fixture_and_does_not_reuse_old_actual_results(self):
        output = self.directory / "replays"
        with patch("replay.build_ast_index"), patch("audit.Fixture.cli", return_value={"items": [{"name": "A", "path": "A.java", "line": 1}]}) as cli:
            result = replay(self.evidence, self.root, self.binary, output)
            self.assertFalse(result["verified"])
            self.assertEqual(result["counts"], {"fail": 1})
            cli.assert_called_once_with("class", "A", "--limit", "1000000")
        self.binary.write_bytes(b"fixed binary")
        with patch("replay.build_ast_index"), patch("audit.Fixture.cli", return_value={"items": [{"name": "A", "path": "A.java", "line": 1, "qualified_name": "p.A"}]}):
            result = replay(self.evidence, self.root, self.binary, output)
            self.assertTrue(result["verified"])
            self.assertEqual(result["counts"], {"pass": 1})

    def test_java_classpath_extra_jars_keep_the_original_ordered_classpath(self):
        baseline = self.directory / 'baseline.jar'
        extra = self.directory / 'extra.jar'
        baseline.write_bytes(b'baseline dependency')
        extra.write_bytes(b'additional dependency')
        original = canonical_json(java_classpath_snapshot((baseline,)))
        with self.source:
            self.source.execute("INSERT INTO metadata VALUES ('java_classpath',?)", (original,))
        output = self.directory / 'replays'
        actual = {'items': [{'name': 'A', 'path': 'A.java', 'line': 1, 'qualified_name': 'p.A'}]}
        with patch('replay.build_ast_index') as build, patch('audit.Fixture.cli', return_value=actual):
            with self.assertRaisesRegex(ToolError, 'Java classpath used by the evidence'):
                replay(self.evidence, self.root, self.binary, output,
                       java_classpath_jars=(extra,), java_classpath_extra_jars=(baseline,))
            build.assert_not_called()
            result = replay(self.evidence, self.root, self.binary, output,
                            java_classpath_jars=(baseline,), java_classpath_extra_jars=(extra,))
        self.assertTrue(result['verified'])
        with closing(connect(Path(result['verification']), read_only=True)) as verification:
            combined, = verification.execute(
                "SELECT value FROM metadata WHERE key='java_classpath'").fetchone()
        self.assertEqual(combined, canonical_json(java_classpath_snapshot((baseline, extra))))
        self.assertEqual(self.source.execute(
            "SELECT value FROM metadata WHERE key='java_classpath'").fetchone()[0], original)

    def test_java_dependencies_supply_graph_signatures_without_widening_caller_scope(self):
        from argparse import Namespace
        from audit import Fixture, scan_locked
        from call_hierarchy_contracts import FEATURE
        from case_fixture import main as run_case_fixture

        artifacts = Path('.artifacts/tests').resolve()
        artifacts.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=artifacts) as directory:
            directory = Path(directory)
            root, dependency = directory / 'project', directory / 'dependency'
            root.mkdir()
            dependency.mkdir()
            (root / 'Probe.java').write_text('''import library.Box;
class Item { int leaf() { return 1; } }
class Probe { int use(Box<Item> box) { return box.get().leaf(); } }
''')
            (dependency / 'Box.java').write_text('''package library;
public class Box<T> {
 public T get() { return null; }
 int leaf() { return 0; }
 int unrelated() { return leaf(); }
}
''')
            binary = Path(os.environ.get('AST_INDEX_TEST_BINARY', 'target/release/ast-index')).resolve()
            evidence = directory / 'evidence.sqlite'
            with closing(connect(evidence)) as state:
                state.executescript(SCHEMA)
                fixture = Fixture(root, binary, directory / 'source-index.sqlite', state, None)
                leaf = next(item for item in fixture.structure('Probe.java') if item.get('name') == 'leaf'
                            and item['kind'] == 'method')
                request = dict(project_path=str(root), file='Probe.java', line=leaf['line'],
                               column=leaf['column'], direction='callers', depth=1,
                               scope='project_files', includeGenerated=False)
                result = {'element': {'file': 'Probe.java', 'line': 2},
                          'calls': [{'file': 'Probe.java', 'line': 3, 'children': []}]}
                with state:
                    state.executemany('INSERT OR REPLACE INTO metadata VALUES (?,?)', (
                        ('project_root', str(root)), ('snapshot_sha256', source_snapshot(root)[0]),
                        ('audit_scope', 'java'),
                    ))
                    state.execute("INSERT INTO checks(id,feature,subject,status,verdict) "
                                  "VALUES ('case',?,'leaf','complete','fail')", (FEATURE,))
                    state.execute("INSERT INTO pages VALUES ('case',0,?,?,'ide_call_hierarchy')",
                                  (canonical_json(request), canonical_json(result)))
            output = directory / 'replays'
            self.assertEqual(replay(evidence, root, binary, output)['counts'], {'fail': 1})
            summary = StringIO()
            with redirect_stdout(summary):
                status = run_case_fixture([
                    '--evidence', str(evidence), '--project-root', str(root),
                    '--ast-index', str(binary), '--output-dir', str(output),
                    '--java-dependency-root', str(dependency),
                ])
            checked = json.loads(summary.getvalue())
            self.assertEqual(status, 0, checked)
            self.assertTrue(checked['verified'], checked['counts'])
            baseline = Path(checked['verification']).parent / 'index.sqlite'
            with closing(connect(baseline, read_only=True)) as state:
                self.assertEqual(state.execute('SELECT count(*) FROM subtrees').fetchone()[0], 0)
            arguments = Namespace(project_root=root, ast_index=binary, output_dir=directory / 'scan',
                                  mcp_url='http://unused', timeout=10, problem_limit=100,
                                  case_limit=1, java_dependency_root=[dependency])
            with patch('audit.StreamableHttpMcpClient') as factory, patch('audit.next_check') as next_check:
                client = factory.return_value
                client.initialize.return_value = {}
                client.tools.return_value = dict.fromkeys((
                    'ide_find_class', 'ide_find_symbol', 'ide_find_file', 'ide_find_references',
                    'ide_find_implementations', 'ide_type_hierarchy', 'ide_search_text', 'ide_call_hierarchy',
                ))
                client.call.return_value = result
                next_check.side_effect = lambda state: state.execute(
                    "SELECT * FROM checks WHERE feature=? AND subject='leaf'", (FEATURE,)).fetchone()
                scan = scan_locked(arguments)
                client.call.assert_called_once_with('ide_call_hierarchy', request)
                cli = Fixture.cli

                def reuse_graph(fixture, *args, **kwargs):
                    if args == ('graph', 'build'):
                        raise AssertionError('unexpected rebuild of a current graph')
                    return cli(fixture, *args, **kwargs)

                with patch('audit.plan', side_effect=AssertionError('unexpected replanning')), \
                        patch.object(Fixture, 'cli', reuse_graph):
                    resumed = scan_locked(arguments)
            self.assertEqual(scan['counts'], {'pass': 1})
            self.assertEqual(resumed['counts'], scan['counts'])
            self.assertEqual(resumed['remaining_checks'], scan['remaining_checks'])

    def test_resume_rechecks_a_verdict_interrupted_before_oracle_validation(self):
        output = self.directory / 'replays'
        actual = {'items': [{'name': 'A', 'path': 'A.java', 'line': 1, 'qualified_name': 'p.A'}]}
        with patch('replay.build_ast_index'), patch('audit.Fixture.cli', return_value=actual) as cli:
            with patch.object(StoredOracle, 'assert_consumed', side_effect=KeyboardInterrupt):
                with self.assertRaises(KeyboardInterrupt):
                    replay(self.evidence, self.root, self.binary, output)
            result = replay(self.evidence, self.root, self.binary, output)
            self.assertEqual(cli.call_count, 2)
            self.assertTrue(result['verified'], result['counts'])
            replay(self.evidence, self.root, self.binary, output)
            self.assertEqual(cli.call_count, 2)

    def test_changed_adapter_invalidates_replay_even_if_the_old_adapter_is_restored(self):
        output = self.directory / 'replays'
        actual = {'items': [{'name': 'A', 'path': 'A.java', 'line': 1, 'qualified_name': 'p.A'}]}
        with patch('replay.build_ast_index'), patch('audit.Fixture.cli', return_value=actual) as cli:
            with patch('replay.adapter_digest', side_effect=['original', 'modified']):
                with self.assertRaisesRegex(ToolError, 'adapter changed during execution'):
                    replay(self.evidence, self.root, self.binary, output)
            with patch('replay.adapter_digest', return_value='original'):
                with self.assertRaisesRegex(ToolError, 'evidence was invalidated'):
                    replay(self.evidence, self.root, self.binary, output)
            self.assertEqual(cli.call_count, 1)

    def test_busy_replay_does_not_rebuild_the_same_graph(self):
        with (
            patch('replay.fcntl.flock', side_effect=BlockingIOError),
            patch('replay.build_ast_index') as build,
        ):
            with self.assertRaisesRegex(ToolError, 'another replay'):
                replay(self.evidence, self.root, self.binary, self.directory / 'replays')
            build.assert_not_called()

    def test_legacy_full_name_symbol_replay_uses_the_captured_request(self):
        arguments = {key: value for key, value in self.arguments.items() if key != 'matchMode'}
        arguments['query'] = 'Example'
        item = {'name': 'Example', 'file': 'A.java', 'line': 1, 'kind': 'class'}
        symbols = [item, {**item, 'name': 'ExampleHelper'}]
        with self.source:
            self.source.execute('DROP VIEW pages')
            self.source.execute('CREATE TABLE pages(check_id, page, request_json, response_json)')
            self.source.execute("UPDATE checks SET feature='symbol', subject='Example', expected_json=?",
                                (canonical_json(symbols),))
            self.source.execute("INSERT INTO pages VALUES ('case', 0, ?, ?)", (
                canonical_json(arguments), canonical_json({'symbols': symbols})))

        with patch('replay.build_ast_index'), patch('audit.Fixture.cli', return_value={'items': []}) as cli:
            result = replay(self.evidence, self.root, self.binary, self.directory / 'replays')

        self.assertEqual(result['counts'], {'fail': 1})
        self.assertEqual(result['oracle_expectation_conflicts'], 0)
        cli.assert_called_once_with('symbol', 'Example', '--limit', '1000000')
        with closing(connect(Path(result['verification']), read_only=True)) as verification:
            diff = verification.execute("SELECT diff_json FROM checks WHERE id='case'").fetchone()[0]
        self.assertNotIn('ExampleHelper', diff)

    def test_replay_preserves_the_captured_java_scope(self):
        with self.source:
            self.source.execute("INSERT INTO metadata VALUES ('audit_scope','java')")
        with patch('replay.build_ast_index'), patch('audit.Fixture.cli', return_value={
                'items': [{'name': 'A', 'path': 'A.java', 'line': 1, 'qualified_name': 'p.A'}]}):
            result = replay(self.evidence, self.root, self.binary, self.directory / 'replays')
        self.assertTrue(result['verified'])
        state = connect(Path(result['verification']), read_only=True)
        try:
            self.assertEqual(state.execute("SELECT value FROM metadata WHERE key='audit_scope'").fetchone()[0], 'java')
        finally:
            state.close()

    def test_unused_recorded_operations_prevent_a_replay_pass(self):
        with self.source:
            self.source.execute("INSERT INTO pages VALUES ('case',1,?,?,?)", (
                canonical_json({"file": "A.java", "line": 1}), canonical_json({"references": []}), "ide_find_references"))
        with patch("replay.build_ast_index"), patch("audit.Fixture.cli", return_value={"items": [{"name": "A", "path": "A.java", "line": 1, "qualified_name": "p.A"}]}):
            result = replay(self.evidence, self.root, self.binary, self.directory / "replays")
        self.assertFalse(result["verified"])
        self.assertEqual(result["counts"], {"error": 1})

    def test_changed_sources_fail_before_native_build(self):
        (self.root / "A.java").write_text("package p; class Changed {}\n")
        with patch("replay.build_ast_index") as build:
            with self.assertRaisesRegex(ToolError, "source snapshot"):
                replay(self.evidence, self.root, self.binary, self.directory / "replays")
            build.assert_not_called()

    def test_revalidated_batch_preserves_pending_coverage(self):
        with self.source:
            self.source.execute("INSERT INTO coverage VALUES ('symbol:options','pending','missing contract')")
        with patch("replay.build_ast_index"), patch("audit.Fixture.cli", return_value={"items": []}):
            result = replay(self.evidence, self.root, self.binary, self.directory / "replays")
        state = connect(Path(result["verification"]), read_only=True)
        try:
            self.assertEqual(tuple(state.execute("SELECT * FROM coverage").fetchone()),
                             ('symbol:options', 'pending', 'missing contract'))
            metadata = dict(state.execute("SELECT key,value FROM metadata"))
            self.assertIn("fixture_sha256", metadata)
            self.assertEqual(metadata["original_evidence"], str(self.evidence))
        finally:
            state.close()

    def test_changed_descriptor_fails_before_build_even_with_preserved_stat(self):
        from mobile_contracts import inventory_snapshot
        for name in ('pom.xml', 'gradle.properties', 'libs.versions.toml', 'plugins/android.gradle',
                     'build/Generated.java'):
            with self.subTest(input=name):
                path = self.root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text('public-synthetic-one\n')
                with self.source:
                    self.source.execute("INSERT OR REPLACE INTO metadata VALUES ('inventory_sha256',?)",
                                        (inventory_snapshot(self.root),))
                stamp = path.stat()
                path.write_text('public-synthetic-two\n')
                os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
                self.assertEqual(path.stat().st_size, stamp.st_size)
                self.assertEqual(path.stat().st_mtime_ns, stamp.st_mtime_ns)
                with patch('replay.build_ast_index') as build:
                    with self.assertRaisesRegex(ToolError, 'inventory differs'):
                        replay(self.evidence, self.root, self.binary, self.directory / 'replays')
                    build.assert_not_called()


if __name__ == "__main__":
    unittest.main()
