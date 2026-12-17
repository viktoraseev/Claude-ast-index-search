import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from audit import Fixture, SCHEMA, run_command
import call_hierarchy_contracts as contracts
from common import McpRemoteError, adapter_digest, connect


class GraphBuildDeadlineTests(unittest.TestCase):
    def test_graph_build_has_a_separate_deadline(self):
        with patch('audit.subprocess.run', return_value=Mock(returncode=0, stdout='')) as run:
            run_command(['ast-index', '--format', 'json', 'graph', 'build'], Path.cwd(), {})
            self.assertEqual(run.call_args.kwargs['timeout'], 600)
            run_command(['ast-index', 'call-tree', 'Item'], Path.cwd(), {})
            self.assertEqual(run.call_args.kwargs['timeout'], 120)
            run_command(['ast-index', 'graph', 'build'], Path.cwd(), {}, timeout=30)
            self.assertEqual(run.call_args.kwargs['timeout'], 30)
            run_command(['ast-index', 'graph', 'build'], Path.cwd(), {'AST_INDEX_JAVA_MODEL': 'model'})
            self.assertEqual(run.call_args.kwargs['timeout'], 3600)

    def test_graph_build_deadline_can_be_extended_without_affecting_queries(self):
        environment = {'AST_INDEX_AUDIT_GRAPH_TIMEOUT': '1800'}
        with patch('audit.subprocess.run', return_value=Mock(returncode=0, stdout='')) as run:
            run_command(['ast-index', '--format', 'json', 'graph', 'build'], Path.cwd(), environment)
            self.assertEqual(run.call_args.kwargs['timeout'], 1800)
            run_command(['ast-index', 'call-tree', 'Item'], Path.cwd(), environment)
            self.assertEqual(run.call_args.kwargs['timeout'], 120)


class CallHierarchyContractsTests(unittest.TestCase):
    def setUp(self):
        boundary = Path(__file__).resolve().parents[2] / '.artifacts/tests'
        boundary.mkdir(parents=True, exist_ok=True)
        temporary = tempfile.TemporaryDirectory(prefix='call-hierarchy-', dir=boundary)
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.root = self.directory / 'project'
        self.root.mkdir()
        (self.root / '.git').mkdir()
        self.source('Probe.java', 'Probe', 'entry')
        self.state = connect(self.directory / 'evidence.sqlite')
        self.addCleanup(self.state.close)
        self.state.executescript(SCHEMA)
        self.oracle = Mock()
        self.oracle.call.side_effect = self.response
        binary = Path(os.environ.get('AST_INDEX_TEST_BINARY', 'target/release/ast-index')).resolve()
        self.fixture = Fixture(self.root, binary, self.directory / 'index.sqlite', self.state, self.oracle)
        self.fixture.text_cli('rebuild', '--force')
        self.plan()

    def source(self, path, class_name, caller):
        (self.root / path).write_text(f'package fixture;\nclass {class_name} {{\n'
            f' int leaf() {{ return 1; }}\n int {caller}() {{ return leaf(); }}\n}}\n')

    def plan(self):
        contracts.plan_methods(self.state, self.root,
            [{'path': path.name} for path in sorted(self.root.glob('*.java'))], self.fixture.structure)

    def test_method_inventory_resume_keeps_only_committed_source_checkpoints(self):
        from common import source_snapshot

        self.source('Second.java', 'Second', 'other')
        files = source_snapshot(self.root)[1]
        original_structure = self.fixture.structure
        interrupted = Mock(side_effect=[original_structure('Probe.java'), RuntimeError('interrupted')])
        with self.assertRaisesRegex(RuntimeError, 'interrupted'):
            contracts.plan_methods(self.state, self.root, files, interrupted)
        resumed = Mock(side_effect=original_structure)
        contracts.plan_methods(self.state, self.root, files, resumed)
        resumed.assert_called_once_with('Second.java')
        self.source('Second.java', 'Second', 'renamed')
        resumed.reset_mock()
        contracts.plan_methods(self.state, self.root, source_snapshot(self.root)[1], resumed)
        resumed.assert_called_once_with('Second.java')
        self.assertIsNone(self.state.execute(
            "SELECT 1 FROM call_hierarchy_anchors WHERE path='Second.java' AND name='other'",
        ).fetchone())
        self.assertIsNotNone(self.state.execute(
            "SELECT 1 FROM call_hierarchy_anchors WHERE path='Second.java' AND name='renamed'",
        ).fetchone())

    def test_jdk_conflict_is_recorded_without_changing_the_caller_verdict(self):
        (self.root / 'Probe.java').write_text('class Probe {\n'
            ' int length() { return 1; }\n'
            ' int entry(String text) { return text.length(); }\n}\n')
        self.fixture.text_cli('rebuild', '--force')
        self.plan()
        self.oracle.call.side_effect = None
        self.oracle.call.return_value = {
            'element': {'file': 'Probe.java', 'line': 2},
            'calls': [{'file': 'Probe.java', 'line': 3, 'children': []}],
        }
        row = self.state.execute('SELECT * FROM checks WHERE feature=? AND subject=?',
                                 (contracts.FEATURE, 'length')).fetchone()
        self.fixture.evaluate(row)
        checked = self.state.execute('SELECT * FROM checks WHERE id=?', (row['id'],)).fetchone()
        self.assertEqual(checked['verdict'], 'fail')
        self.assertEqual(json.loads(checked['expected_json'])['items'], [['Probe.java', 3, 'entry']])
        self.assertEqual(json.loads(checked['actual_json'])['items'], [])
        proof = self.state.execute(
            'SELECT bindings_json FROM call_hierarchy_jdk_conflicts WHERE check_id=?', (row['id'],),
        ).fetchone()
        self.assertEqual(json.loads(proof[0])[0]['owner'], 'java.lang.String')

    def response(self, tool, request):
        if tool == 'ide_find_references':
            return {'resolvedSymbol': {'kind': 'method', 'name': 'leaf',
                    'file': request['file'], 'line': request['line']},
                    'usages': [{'file': request['file'], 'line': 4, 'type': 'METHOD_CALL'}],
                    'totalIsExact': True, 'hasMore': False}
        self.assertEqual(tool, 'ide_call_hierarchy')
        self.assertEqual(request['depth'], 1)
        self.assertEqual(request['scope'], 'project_files')
        self.assertEqual(request['direction'], 'callers')
        calls = []
        if request['line'] == 3:
            calls = [{'file': request['file'], 'line': 4, 'children': []}]
        return {'element': {'file': request['file'], 'line': request['line']}, 'calls': calls}

    def evaluate(self):
        check = self.state.execute('SELECT * FROM checks WHERE feature=? AND subject=?',
                                   (contracts.FEATURE, 'leaf')).fetchone()
        self.fixture.evaluate(check)
        return self.state.execute('SELECT * FROM checks WHERE id=?', (check['id'],)).fetchone()

    def test_real_cli_behavior_and_request_bound_evidence(self):
        result = self.evaluate()
        self.assertEqual(result['verdict'], 'pass', result['error'])
        expected = json.loads(result['expected_json'])
        self.assertEqual(expected['items'], [['Probe.java', 4, 'entry']])
        self.assertTrue(expected['source'].startswith('live MCP'))
        self.assertEqual(self.state.execute('SELECT count(*) FROM oracle_pages').fetchone()[0], 1)
        self.assertEqual(self.oracle.call.call_count, 1)

    def test_incomplete_hierarchy_is_rejected_before_building_the_native_graph(self):
        self.oracle.call.return_value = {'element': {'file': 'Probe.java', 'line': 3},
                                         'calls': [], 'truncated': True}
        self.oracle.call.side_effect = None
        with patch.object(self.fixture, 'cli', wraps=self.fixture.cli) as cli:
            result = self.evaluate()
        self.assertEqual(result['verdict'], 'unsupported')
        self.assertIn('incomplete', result['error'])
        cli.assert_not_called()

    def test_wrong_oracle_edges_cannot_pass_on_json_shape_alone(self):
        def empty_results(tool, request):
            if tool == 'ide_find_definition':
                return {'file': 'Other.java', 'line': 2, 'column': 5, 'symbolName': 'other'}
            response = self.response(tool, request)
            response['calls' if tool == 'ide_call_hierarchy' else 'usages'] = []
            return response

        self.oracle.call.side_effect = empty_results
        result = self.evaluate()
        self.assertEqual(result['verdict'], 'fail')
        self.assertEqual(json.loads(result['diff_json'])['unexpected'], [['Probe.java', 4, 'entry']])

    def test_same_name_method_declarations_are_unioned(self):
        self.source('Peer.java', 'Peer', 'other')
        self.fixture.text_cli('rebuild', '--force')
        self.plan()
        result = self.evaluate()
        self.assertEqual(result['verdict'], 'pass', result['error'])
        self.assertEqual(json.loads(result['expected_json'])['queries'], 2)
        self.assertEqual(json.loads(result['expected_json'])['items'],
                         [['Peer.java', 4, 'other'], ['Probe.java', 4, 'entry']])

    def test_incomplete_or_wrong_anchor_is_explicitly_unsupported(self):
        for mutation in ('truncated', 'anchor'):
            def response(tool, request):
                value = self.response(tool, request)
                if mutation == 'truncated':
                    value['truncated'] = True
                else:
                    value['element']['line'] = 999
                return value
            self.oracle.call.side_effect = response
            self.assertEqual(self.evaluate()['verdict'], 'unsupported')

    def test_caller_cap_is_not_a_silent_prefix(self):
        with patch.object(contracts, 'MAX_CALLERS', 0):
            self.assertEqual(self.evaluate()['verdict'], 'unsupported')

    def test_method_declaration_caret_recovers_an_exact_oracle_anchor(self):
        anchor, = self.state.execute(
            "SELECT column FROM call_hierarchy_anchors WHERE path='Probe.java' AND name='leaf'"
        ).fetchone()
        observed = []
        valid = True

        def response(tool, request):
            observed.append((tool, request['column']))
            if tool == 'ide_find_references':
                self.assertEqual(request['column'], 2)
                return self.response(tool, request)
            if request['column'] == anchor:
                return {'element': {'file': 'Probe.java', 'line': 2}, 'calls': []}
            self.assertEqual(request['column'], 2)
            return {'element': {'file': 'Probe.java', 'line': 3,
                                'column': anchor if valid else anchor + 1}, 'calls': []}

        self.oracle.call.side_effect = response
        result = self.evaluate()
        self.assertEqual(result['verdict'], 'pass', result['error'])
        self.assertEqual(json.loads(result['expected_json'])['items'], [['Probe.java', 4, 'entry']])
        self.assertEqual(observed, [
            ('ide_call_hierarchy', anchor), ('ide_call_hierarchy', 2), ('ide_find_references', 2),
        ])
        valid = False
        self.assertEqual(self.evaluate()['verdict'], 'unsupported')

    def test_planning_resume_preserves_ids_and_completed_evidence(self):
        result = self.evaluate()
        self.plan()
        row = self.state.execute('SELECT * FROM checks WHERE id=?', (result['id'],)).fetchone()
        self.assertEqual(row['verdict'], 'pass')
        self.assertEqual(self.state.execute('SELECT count(*) FROM checks WHERE feature=?',
                                           (contracts.FEATURE,)).fetchone()[0], 2)

    def test_adapter_change_invalidates_evidence(self):
        before = adapter_digest()
        original = Path.read_bytes
        def changed(path):
            value = original(path)
            return value + b'\n# changed contract\n' if path.name == 'call_hierarchy_contracts.py' else value
        with patch.object(Path, 'read_bytes', changed):
            self.assertNotEqual(adapter_digest(), before)

    def test_implicit_record_accessor_uses_an_exact_usage_anchor(self):
        (self.root / 'Leaf.java').write_text('package fixture;\nrecord Leaf(int leaf) {}\n')
        (self.root / 'Use.java').write_text('package fixture;\nclass Use {\n int read(Leaf value) { return value.leaf(); }\n}\n')
        self.fixture.text_cli('rebuild', '--force')
        self.plan()
        anchor = self.state.execute("SELECT * FROM call_hierarchy_anchors WHERE kind='accessor'").fetchone()
        def response(tool, request):
            if tool == 'ide_find_references':
                return {'resolvedSymbol': {'kind': 'record component', 'name': 'leaf', 'file': 'Leaf.java', 'line': 2},
                        'usages': [{'file': 'Use.java', 'line': 3, 'type': 'METHOD_CALL'}],
                        'totalIsExact': True, 'hasMore': False}
            if request['file'] == 'Use.java':
                return {'element': {'file': 'Leaf.java', 'line': anchor['line'], 'column': anchor['column']},
                        'calls': [{'file': 'Use.java', 'line': 3, 'children': []}]}
            return self.response(tool, request)
        self.oracle.call.side_effect = response
        result = self.evaluate()
        self.assertEqual(result['verdict'], 'pass', {'error': result['error'], 'diff': result['diff_json']})
        self.assertEqual(json.loads(result['expected_json'])['declarations'], 2)
        self.assertEqual(json.loads(result['expected_json'])['items'],
                         [['Probe.java', 4, 'entry'], ['Use.java', 3, 'read']])

    def test_same_named_accessors_share_exact_alias_probes(self):
        (self.root / 'Leaf.java').write_text('record Leaf(int leaf) {}\n')
        (self.root / 'Other.java').write_text('record Other(int leaf) {}\n')
        (self.root / 'Use.java').write_text(
            'class Use { int read(Leaf a, Other b, Missing c) { return c.leaf() + a.leaf() + b.leaf(); } }\n')
        self.fixture.text_cli('rebuild', '--force')
        self.plan()
        anchors = self.state.execute("SELECT * FROM call_hierarchy_anchors WHERE kind='accessor' ORDER BY path").fetchall()
        self.state.execute("DELETE FROM call_hierarchy_usage_anchors WHERE path<>'Use.java'")
        sites = self.state.execute("SELECT * FROM call_hierarchy_usage_anchors WHERE name='leaf' AND path='Use.java' ORDER BY column").fetchall()
        selections = {site['column']: dict(file=anchor['path'], line=anchor['line'], column=anchor['column'])
                      for site, anchor in zip(sites[1:], anchors, strict=True)}

        def hierarchy(_, request):
            position = request['column']
            if position == sites[0]['column']:
                raise McpRemoteError('position has no callable', 'tool', {'isError': True, 'content': [
                    {'type': 'text', 'text': 'No method/function found at position'}]})
            return {'element': selections[position], 'calls': []}

        self.oracle.call.side_effect = hierarchy
        check = self.state.execute('SELECT * FROM checks WHERE feature=? AND subject=?', (contracts.FEATURE, 'leaf')).fetchone()
        probes = {}
        page = 0
        for anchor in anchors:
            response, page = contracts.accessor_response(self.fixture, check, anchor, page, probes)
            self.assertEqual(response['element']['file'], anchor['path'])
        response, page = contracts.accessor_response(self.fixture, check, anchors[0], page, probes)
        self.assertEqual(response['element']['file'], anchors[0]['path'])
        self.assertEqual(self.oracle.call.call_count, 3)
        self.assertEqual(page, 2)

    def test_cached_absence_of_field_owners_preserves_same_method_recursion(self):
        self.state.execute(
            'INSERT INTO call_hierarchy_usage_anchors VALUES (?, ?, ?, ?)',
            ('recursive', 'Second.java', 5, 9),
        )
        entries = [{'kind': 'method', 'name': 'recursive', 'line': 3, 'end_line': 6}]
        fixture = Mock(state=self.state)
        fixture.structure.return_value = entries
        fields = {}
        self.assertFalse(contracts.hierarchy_omits_source_owners(
            fixture, {'name': 'recursive', 'path': 'First.java', 'line': 3}, fields,
        ))
        self.assertEqual(fields, {'recursive': False})
        self.assertTrue(contracts.hierarchy_omits_source_owners(
            fixture, {'name': 'recursive', 'path': 'Second.java', 'line': 3}, fields,
        ))

    def test_accessor_method_reference_in_field_initializer_supplements_a_successful_hierarchy(self):
        (self.root / 'Leaf.java').write_text('record Leaf(int leaf) {}\n')
        (self.root / 'Use.java').write_text('class Use {\n java.util.function.ToIntFunction<Leaf> read = Leaf::leaf;\n}\n')
        self.fixture.text_cli('rebuild', '--force')
        self.plan()
        anchor = self.state.execute("SELECT * FROM call_hierarchy_anchors WHERE kind='accessor'").fetchone()
        def response(tool, request):
            if tool == 'ide_find_references':
                if request['file'] == 'Probe.java':
                    return self.response(tool, request)
                return {'resolvedSymbol': {'kind': 'record component', 'name': 'leaf', 'file': 'Leaf.java', 'line': 1},
                        'usages': [{'file': 'Use.java', 'line': 2, 'type': 'METHOD_REFERENCE'}],
                        'totalIsExact': True, 'hasMore': False}
            if request['file'] == 'Use.java':
                return {'element': {'file': 'Leaf.java', 'line': anchor['line'], 'column': anchor['column']},
                        'calls': []}
            return self.response(tool, request)
        self.oracle.call.side_effect = response
        result = self.evaluate()
        self.assertEqual(result['verdict'], 'pass', result['error'])
        self.assertEqual(json.loads(result['expected_json'])['items'],
                         [['Probe.java', 4, 'entry'], ['Use.java', 2, 'read']])

    def test_javadoc_member_reference_is_not_a_callable_owner(self):
        doc = ' /** See {@link #leaf()}. */\n'
        (self.root / 'Probe.java').write_text('class Probe {\n'
            ' int leaf() { return 1; }\n' + doc +
            ' int entry() { return leaf(); }\n}\n')
        self.fixture.text_cli('rebuild', '--force')
        self.plan()
        def response(tool, request):
            if tool == 'ide_find_references':
                return {'resolvedSymbol': {'kind': 'method', 'name': 'leaf', 'file': 'Probe.java', 'line': 2},
                        'usages': [{'file': 'Probe.java', 'line': 3, 'column': doc.index('leaf') + 1,
                                    'type': 'REFERENCE'},
                                   {'file': 'Probe.java', 'line': 4, 'type': 'METHOD_CALL'}],
                        'totalIsExact': True, 'hasMore': False}
            return {'element': {'file': 'Probe.java', 'line': 2}, 'calls': []}
        self.oracle.call.side_effect = response
        result = self.evaluate()
        self.assertEqual(result['verdict'], 'pass', result['error'])
        self.assertEqual(json.loads(result['expected_json'])['items'], [['Probe.java', 4, 'entry']])

    def test_hierarchy_owner_without_call_syntax_requires_selected_member_references(self):
        (self.root / 'Probe.java').write_text('class Probe {\n'
            ' int leaf() { return 1; }\n'
            ' int unrelated() { return 0; }\n'
            ' int entry() { return leaf(); }\n}\n')
        self.fixture.text_cli('rebuild', '--force')
        self.plan()
        def response(tool, request):
            if tool == 'ide_find_references':
                return {'resolvedSymbol': {'kind': 'method', 'name': 'leaf', 'file': 'Probe.java', 'line': 2},
                        'usages': [{'file': 'Probe.java', 'line': 4, 'type': 'METHOD_CALL'}],
                        'totalIsExact': True, 'hasMore': False}
            return {'element': {'file': 'Probe.java', 'line': 2},
                    'calls': [{'file': 'Probe.java', 'line': line, 'children': []} for line in (3, 4)]}
        self.oracle.call.side_effect = response
        result = self.evaluate()
        self.assertEqual(result['verdict'], 'pass', result['error'])
        self.assertEqual(json.loads(result['expected_json'])['items'], [['Probe.java', 4, 'entry']])

    def test_method_references_retry_the_declaration_after_hierarchy_caret_mismatch(self):
        column = self.state.execute(
            "SELECT column FROM call_hierarchy_anchors WHERE path='Probe.java' AND name='leaf'",
        ).fetchone()[0]

        def response(tool, request):
            value = self.response(tool, request)
            if tool == 'ide_call_hierarchy':
                value['element'].update(
                    line=1 if request['column'] == column else 3, column=column,
                )
            elif request['column'] != column:
                value['resolvedSymbol'].update(kind='class', name='Probe')
            return value

        self.oracle.call.side_effect = response
        result = self.evaluate()
        self.assertEqual(result['verdict'], 'pass', result['error'])
        self.assertEqual(json.loads(result['expected_json'])['items'], [['Probe.java', 4, 'entry']])
        self.assertEqual(
            [call.args[1]['column'] for call in self.oracle.call.call_args_list
             if call.args[0] == 'ide_find_references'],
            [2, column],
        )

    def test_method_caret_mismatches_can_be_recovered_by_positional_definitions(self):
        column = self.state.execute(
            "SELECT column FROM call_hierarchy_anchors WHERE path='Probe.java' AND name='leaf'",
        ).fetchone()[0]

        def response(tool, request):
            if tool == 'ide_find_definition':
                return {'file': 'Probe.java', 'line': 3, 'column': column, 'symbolName': 'leaf'}
            value = self.response(tool, request)
            if tool == 'ide_call_hierarchy':
                value['element'].update(
                    line=1 if request['column'] == column else 3, column=column,
                )
            else:
                value['resolvedSymbol'].update(kind='class', name='Probe')
            return value

        self.oracle.call.side_effect = response
        result = self.evaluate()
        self.assertEqual(result['verdict'], 'pass', result['error'])
        self.assertEqual(json.loads(result['expected_json'])['items'], [['Probe.java', 4, 'entry']])
        self.assertIn('ide_find_definition', [call.args[0] for call in self.oracle.call.call_args_list])

    def test_generated_accessor_references_bind_the_successful_usage_anchor(self):
        (self.root / 'Leaf.java').write_text('record Leaf(int leaf) {}\n')
        (self.root / 'Use.java').write_text('class Use {\n java.util.function.ToIntFunction<Leaf> read = Leaf::leaf;\n}\n')
        self.fixture.text_cli('rebuild', '--force')
        self.plan()
        anchor = self.state.execute("SELECT * FROM call_hierarchy_anchors WHERE kind='accessor'").fetchone()
        usage = next(entry for entry in self.fixture.structure('Use.java')
                     if entry['kind'] == 'usage' and entry['name'] == 'leaf')
        def response(tool, request):
            if tool == 'ide_find_references':
                if request['file'] == 'Probe.java':
                    return self.response(tool, request)
                generated = request['file'] == 'Use.java'
                return {'resolvedSymbol': {'kind': 'method' if generated else 'record component',
                        'name': 'leaf', 'file': 'Leaf.java', 'line': 1},
                        'usages': [{'file': 'Use.java', 'line': 2, 'column': usage.get('reference_column', usage['column'] - 6),
                                    'type': 'REFERENCE'}] if generated else [],
                        'totalIsExact': True, 'hasMore': False}
            if request['file'] == 'Use.java':
                return {'element': {'file': 'Leaf.java', 'line': 1, 'column': anchor['column']}, 'calls': []}
            return self.response(tool, request)
        self.oracle.call.side_effect = response
        result = self.evaluate()
        self.assertEqual(result['verdict'], 'pass', result['error'])
        self.assertIn(['Use.java', 2, 'read'], json.loads(result['expected_json'])['items'])
        reference = [call.args[1] for call in self.oracle.call.call_args_list if call.args[0] == 'ide_find_references']
        generated_reference = next(request for request in reference if request['file'] == 'Use.java')
        self.assertEqual(generated_reference['column'], usage['column'])

    def test_external_base_family_callers_require_exact_overridden_member_references(self):
        (self.root / 'Probe.java').write_text('class Probe implements Runnable {\n'
            ' @Override public void run() {}\n'
            ' void unrelated(Runnable other) { other.run(); }\n'
            ' void direct() { run(); }\n}\n')
        self.fixture.text_cli('rebuild', '--force')
        self.plan()
        check = self.state.execute('SELECT * FROM checks WHERE feature=? AND subject=?',
                                   (contracts.FEATURE, 'run')).fetchone()
        def response(tool, request):
            if tool == 'ide_find_references':
                return {'resolvedSymbol': {'kind': 'method', 'name': 'run', 'file': 'Probe.java', 'line': 2},
                        'usages': [{'file': 'Probe.java', 'line': 4, 'type': 'METHOD_CALL'}],
                        'totalIsExact': True, 'hasMore': False}
            return {'element': {'file': 'Probe.java', 'line': 2},
                    'calls': [{'file': 'Probe.java', 'line': line, 'children': []} for line in (3, 4)]}
        self.oracle.call.side_effect = response
        self.fixture.evaluate(check)
        result = self.state.execute('SELECT * FROM checks WHERE id=?', (check['id'],)).fetchone()
        self.assertEqual(result['verdict'], 'pass', result['error'])
        self.assertEqual(json.loads(result['expected_json'])['items'], [['Probe.java', 4, 'direct']])
        self.assertIn('exact MCP selected-member', json.loads(result['expected_json'])['source'])
        # An oracle-confirmed direct caller still fails when production omits it.
        with patch.object(contracts, 'native_callers', return_value=set()):
            self.fixture.evaluate(check)
        self.assertEqual(self.state.execute('SELECT verdict FROM checks WHERE id=?', (check['id'],)).fetchone()[0], 'fail')

    def test_unresolved_implicit_accessor_cannot_be_fabricated_as_empty(self):
        (self.root / 'Leaf.java').write_text('package fixture;\nrecord Leaf(int leaf) {}\n')
        self.fixture.text_cli('rebuild', '--force')
        self.plan()
        self.oracle.call.side_effect = lambda tool, request: (
            self.response(tool, request) if tool == 'ide_call_hierarchy' else {'usages': []})
        self.assertEqual(self.evaluate()['verdict'], 'unsupported')

    def test_unused_accessor_has_exact_mcp_component_reference_evidence(self):
        (self.root / 'Box.java').write_text('package fixture;\nrecord Box(int unused) {}\n')
        self.fixture.text_cli('rebuild', '--force')
        self.plan()
        def response(tool, request):
            self.assertEqual(tool, 'ide_find_references')
            return {'usages': [], 'resolvedSymbol': {'kind': 'record component', 'name': 'unused',
                    'file': 'Box.java', 'line': 2}, 'totalIsExact': True, 'hasMore': False}
        self.oracle.call.side_effect = response
        check = self.state.execute('SELECT * FROM checks WHERE feature=? AND subject=?',
                                   (contracts.FEATURE, 'unused')).fetchone()
        self.fixture.evaluate(check)
        result = self.state.execute('SELECT * FROM checks WHERE id=?', (check['id'],)).fetchone()
        self.assertEqual(result['verdict'], 'pass', result['error'])
        self.assertIn('reference locations', json.loads(result['expected_json'])['source'])

    def test_omitted_record_accessor_caller_requires_exact_positional_evidence(self):
        (self.root / 'Box.java').write_text('package fixture;\nrecord Box(int value) {}\n')
        (self.root / 'Use.java').write_text(
            'package fixture;\nclass Use { int read(Box box) { return box.value(); } }\n')
        self.fixture.text_cli('rebuild', '--force')
        self.plan()
        check = self.state.execute('SELECT * FROM checks WHERE feature=? AND subject=?',
                                   (contracts.FEATURE, 'value')).fetchone()
        anchor = self.state.execute("SELECT * FROM call_hierarchy_anchors WHERE name='value' AND kind='accessor'").fetchone()
        entries = self.fixture.structure('Use.java')
        caller = next(entry for entry in entries if entry['kind'] == 'method')
        site = next(entry for entry in entries if entry.get('usage_kind') == 'call')
        enclosing = dict(file='Use.java', line=caller['line'], column=caller['column'], symbolName='read')
        definition = enclosing

        def response(tool, request):
            if tool == 'ide_call_hierarchy':
                return {'element': enclosing, 'calls': []}
            if tool == 'ide_find_references':
                return {'usages': [], 'totalIsExact': True,
                        'resolvedSymbol': dict(kind='record component', file='Box.java',
                                               line=anchor['line'], name='value')}
            self.assertEqual(tool, 'ide_find_definition')
            self.assertEqual((request['file'], request['line'], request['column']),
                             ('Use.java', site['line'], site['column']))
            return definition

        self.oracle.call.side_effect = response
        self.fixture.evaluate(check)
        self.assertEqual(self.state.execute('SELECT verdict FROM checks WHERE id=?',
                                           (check['id'],)).fetchone()[0], 'unsupported')
        definition = dict(file='Box.java', line=anchor['line'], column=anchor['column'], symbolName='value')
        self.fixture.evaluate(check)
        result = self.state.execute('SELECT verdict,expected_json FROM checks WHERE id=?', (check['id'],)).fetchone()
        self.assertEqual(result['verdict'], 'pass')
        self.assertEqual(json.loads(result['expected_json'])['items'], [['Use.java', caller['line'], 'read']])

    def test_positional_record_component_cannot_match_a_builder_setter(self):
        (self.root / 'Box.java').write_text(
            'package fixture;\n@lombok.Builder(toBuilder = true) record Box(int value) {}\n')
        (self.root / 'Use.java').write_text(
            'package fixture;\nclass Use { void update(Box box) { box.toBuilder().value(\n'
            '    42); } }\n')
        (self.root / 'Other.java').write_text(
            'package fixture;\nclass Other { int value() { return 0; } }\n')
        self.fixture.text_cli('rebuild', '--force')
        self.plan()
        check = self.state.execute('SELECT * FROM checks WHERE feature=? AND subject=?',
                                   (contracts.FEATURE, 'value')).fetchone()
        anchor = self.state.execute("SELECT * FROM call_hierarchy_anchors "
                                    "WHERE name='value' AND kind='accessor'").fetchone()
        entries = self.fixture.structure('Use.java')
        caller = next(entry for entry in entries if entry['kind'] == 'method')
        site = next(entry for entry in entries if entry['name'] == 'value' and entry.get('usage_kind') == 'call')

        def response(tool, request):
            if tool == 'ide_call_hierarchy':
                if request['file'] == 'Other.java':
                    return {'element': dict(file='Other.java', line=request['line'], column=request['column']),
                            'calls': []}
                return {'element': dict(file='Use.java', line=caller['line'], column=caller['column']),
                        'calls': []}
            if tool == 'ide_find_references':
                if request['file'] == 'Other.java':
                    return {'usages': [], 'totalIsExact': True,
                            'resolvedSymbol': dict(kind='method', file='Other.java',
                                                   line=request['line'], name='value')}
                return {'usages': [], 'totalIsExact': True,
                        'resolvedSymbol': dict(kind='record component', file='Box.java',
                                               line=anchor['line'], name='value')}
            self.assertEqual(tool, 'ide_find_definition')
            self.assertEqual((request['file'], request['line'], request['column']),
                             ('Use.java', site['line'], site['column']))
            return dict(file='Box.java', line=anchor['line'], column=anchor['column'], symbolName='value')

        self.oracle.call.side_effect = response
        self.fixture.evaluate(check)
        result = self.state.execute('SELECT verdict,expected_json,error FROM checks WHERE id=?',
                                    (check['id'],)).fetchone()
        self.assertEqual(result['verdict'], 'pass', result['error'])
        self.assertEqual(json.loads(result['expected_json'])['items'], [])
        self.assertTrue(any(invocation.args[0] == 'ide_find_definition'
                            for invocation in self.oracle.call.call_args_list))

    def test_accessor_reference_fallback_cannot_hide_a_real_missing_caller(self):
        (self.root / 'Box.java').write_text('package fixture;\nrecord Box(int unused) {}\n')
        self.fixture.text_cli('rebuild', '--force')
        self.plan()
        self.oracle.call.side_effect = lambda tool, request: {
            'usages': [{'file': 'Probe.java', 'line': 4, 'column': 7, 'type': 'METHOD_CALL'}],
            'resolvedSymbol': {'kind': 'record component', 'name': 'unused', 'file': 'Box.java', 'line': 2},
            'totalIsExact': True, 'hasMore': False}
        check = self.state.execute('SELECT * FROM checks WHERE feature=? AND subject=?',
                                   (contracts.FEATURE, 'unused')).fetchone()
        self.fixture.evaluate(check)
        result = self.state.execute('SELECT * FROM checks WHERE id=?', (check['id'],)).fetchone()
        self.assertEqual(result['verdict'], 'fail', result['error'])
        self.assertEqual(json.loads(result['diff_json'])['missing'], [['Probe.java', 4, 'entry']])

    def test_constructor_references_supplement_hierarchy_with_exact_new_expression_syntax(self):
        (self.root / 'Item.java').write_text('class Item {\n Item() {}\n}\n')
        (self.root / 'Use.java').write_text('class Use {\n Item create() { return new Item(); }\n}\n')
        self.fixture.text_cli('rebuild', '--force')
        self.plan()
        usage = next(entry for entry in self.fixture.structure('Use.java')
                     if entry.get('usage_kind') == 'constructor_call')
        def response(tool, request):
            if tool == 'ide_call_hierarchy':
                return {'element': {'file': 'Item.java', 'line': 2}, 'calls': []}
            return {'resolvedSymbol': {'kind': 'constructor', 'name': 'Item', 'file': 'Item.java', 'line': 2},
                    'usages': [{'file': 'Use.java', 'line': 2, 'column': usage['column'], 'type': 'REFERENCE'}],
                    'totalIsExact': True, 'hasMore': False}
        self.oracle.call.side_effect = response
        check = self.state.execute('SELECT * FROM checks WHERE feature=? AND subject=?',
                                   (contracts.FEATURE, 'Item')).fetchone()
        self.fixture.evaluate(check)
        result = self.state.execute('SELECT * FROM checks WHERE id=?', (check['id'],)).fetchone()
        self.assertEqual(result['verdict'], 'pass', result['error'])
        self.assertEqual(json.loads(result['expected_json'])['items'], [['Use.java', 2, 'create']])
        self.assertIn('supplements hierarchy', json.loads(result['expected_json'])['source'])

    def test_owner_identity_respects_public_overload_union_and_exact_columns(self):
        entries = [{'kind': 'method', 'name': 'entry', 'line': 4, 'column': 7},
                   {'kind': 'method', 'name': 'entry', 'line': 4, 'column': 40}]
        with patch.object(self.fixture, 'structure', return_value=entries):
            self.assertEqual(contracts.owner(self.fixture, {'file': 'Probe.java', 'line': 4}),
                             ('Probe.java', 4, 'entry'))
        entries[1]['name'] = 'other'
        with patch.object(self.fixture, 'structure', return_value=entries):
            with self.assertRaises(contracts.UnsupportedHierarchy):
                contracts.owner(self.fixture, {'file': 'Probe.java', 'line': 4})
            self.assertEqual(contracts.owner(self.fixture, {'file': 'Probe.java', 'line': 4, 'column': 40}),
                             ('Probe.java', 4, 'other'))


if __name__ == '__main__':
    unittest.main()
