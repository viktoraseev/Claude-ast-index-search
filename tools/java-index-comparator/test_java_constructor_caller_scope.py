"""Partial cross-file MCP results cannot conceal unsearchable Java callers."""
import json
import subprocess
import unittest
from unittest.mock import patch

import call_hierarchy_contracts as contracts
from common import McpRemoteError
import test_java_constructor_oracle_scope as scope_tests


class ConstructorCallerScopeTests(unittest.TestCase):
    setUp = scope_tests.ConstructorOracleScopeTests.setUp
    source = scope_tests.ConstructorOracleScopeTests.source
    response = scope_tests.ConstructorOracleScopeTests.response
    plan = scope_tests.ConstructorOracleScopeTests.plan
    check_name = scope_tests.ConstructorOracleScopeTests.check_name

    def prepare(self, *, type_only=False, complete=False, definition=None):
        sources = {
            'Probe.java': 'package fixture;\nclass Item {\n Item(int value) {}\n}\n',
            'Known.java': 'package fixture;\nclass Known {\n'
                          ' static Item create() { return new Item(1); }\n}\n',
            'Hidden.java': 'package fixture;\nclass Hidden {\n'
                           ' static final int COUNT = 2;\n'
                           ' static Object create() { return %s; }\n}\n'
                           % ('Item.class' if type_only else 'new Item(COUNT)'),
        }
        for path, source in sources.items():
            (self.root / path).write_text(source)
        compiled = subprocess.run(['javac', '-d', str(self.directory / 'compiled'),
                                   *(str(self.root / path) for path in sources)],
                                  capture_output=True, timeout=30)
        self.assertEqual(compiled.returncode, 0, 'authored constructor callers must compile')
        self.fixture.cli('rebuild', '--force')
        self.plan()

        def response(tool, request):
            callers = [('Known.java', 3)]
            if complete and not type_only:
                callers.append(('Hidden.java', 4))
            if tool == 'ide_call_hierarchy':
                return {'element': {'file': 'Probe.java', 'line': 3},
                        'calls': [{'file': path, 'line': line, 'children': []}
                                  for path, line in callers]}
            if tool == 'ide_find_references':
                if request['line'] == 2:
                    return {'resolvedSymbol': {'kind': 'class', 'name': 'Item',
                                               'file': 'Probe.java', 'line': 2},
                            'usages': [{'file': 'Known.java', 'line': 3, 'type': 'REFERENCE',
                                       'column': sources['Known.java'].splitlines()[2].rindex('Item') + 1}],
                            'totalIsExact': True}
                return {'resolvedSymbol': {'kind': 'constructor', 'name': 'Item',
                                           'file': 'Probe.java', 'line': 3},
                        'usages': [{'file': path, 'line': line, 'type': 'METHOD_CALL'}
                                   for path, line in callers],
                        'totalIsExact': True, 'hasMore': False}
            self.assertEqual(tool, 'ide_find_definition')
            self.assertEqual(request, {'project_path': str(self.root),
                                      'language': 'Java', 'symbol': 'fixture.Hidden'})
            if definition is None:
                raise McpRemoteError('private diagnostic', 'not_found', {'private': 'detail'})
            return definition

        self.oracle.call.side_effect = response

    def test_constructor_anchors_reuse_caller_scope_without_hiding_failure(self):
        self.prepare()
        check = self.state.execute('SELECT * FROM checks WHERE feature=? AND subject=?',
                                   (contracts.FEATURE, 'Item')).fetchone()
        anchor = {'name': 'Item', 'path': 'Probe.java'}
        reported = {('Known.java', 3, 'create')}
        inspected = {}
        self.assertFalse(contracts.constructor_caller_source_scopes(
            self.fixture, check, anchor, reported, inspected))
        self.assertFalse(contracts.constructor_caller_source_scopes(
            self.fixture, check, {**anchor, 'path': 'Known.java'}, reported, inspected))
        self.assertEqual(self.oracle.call.call_count, 1)
        self.assertEqual(self.state.execute(
            'SELECT status FROM call_hierarchy_source_scopes WHERE check_id=?', (check['id'],)
        ).fetchone()[0], 'unresolved')

    def test_missing_caller_scope_retains_real_edges_and_cannot_become_a_partial_pass(self):
        self.prepare()
        actual = self.fixture.cli('call-tree', 'Item', '--depth', '1', '--in-file', '.java')
        self.assertEqual({(row['path'], row['line']) for row in actual['items']},
                         {('Known.java', 3), ('Hidden.java', 4)})
        result = self.check_name('Item')
        self.assertEqual(result['verdict'], 'fail')
        expected = json.loads(result['expected_json'])
        self.assertEqual(expected['items'], [['Known.java', 3, 'create']])
        self.assertEqual(expected['queries'], 2, 'scope diagnostics do not change oracle truth')
        self.assertEqual(expected['declarations'], 1)
        self.assertEqual(json.loads(result['diff_json'])['unexpected'],
                         [['Hidden.java', 4, 'create']])
        with patch.object(contracts, 'native_callers', return_value={('Known.java', 3, 'create')}):
            lost = self.check_name('Item')
        self.assertEqual(lost['id'], result['id'])
        self.assertEqual(lost['verdict'], 'unsupported')
        self.assertIn('source scope', lost['error'])
        self.assertNotIn('private diagnostic', lost['error'])
        scopes = list(self.state.execute('SELECT path,status FROM call_hierarchy_source_scopes '
                                         'WHERE check_id=?', (result['id'],)))
        self.assertEqual([tuple(row) for row in scopes], [('Hidden.java', 'unresolved')])

    def test_resolved_caller_scope_never_discards_a_mismatch(self):
        self.prepare(definition={'file': 'Hidden.java', 'line': 2, 'symbolName': 'Hidden'})
        result = self.check_name('Item')
        self.assertEqual(result['verdict'], 'fail')
        self.assertEqual(json.loads(result['diff_json'])['unexpected'],
                         [['Hidden.java', 4, 'create']])
        self.assertEqual([row[0] for row in self.state.execute(
            'SELECT status FROM call_hierarchy_source_scopes WHERE check_id=?', (result['id'],))],
            ['confirmed'])
        self.assertEqual(json.loads(result['expected_json'])['queries'], 2)

    def test_wrong_full_name_identity_or_stale_definition_cannot_confirm_scope(self):
        self.prepare()
        original = self.oracle.call.side_effect
        definition = {'file': 'Hidden.java', 'line': 2, 'symbolName': 'Hidden'}
        for response in (dict(definition, file='Known.java'), dict(definition, line=4),
                         dict(definition, symbolName='Item'), dict(definition, stale=True)):
            with self.subTest(response=response):
                self.oracle.call.side_effect = lambda tool, request: (
                    response if tool == 'ide_find_definition' else original(tool, request))
                with patch.object(contracts, 'native_callers', return_value={('Known.java', 3, 'create')}):
                    self.assertEqual(self.check_name('Item')['verdict'], 'unsupported')

    def test_complete_caller_files_and_type_only_mentions_need_no_scope_probe(self):
        for options in ({'complete': True}, {'type_only': True}):
            with self.subTest(options=options):
                self.prepare(**options)
                self.oracle.reset_mock()
                result = self.check_name('Item')
                self.assertEqual(result['verdict'], 'pass', result['error'])
                self.assertEqual([call.args[0] for call in self.oracle.call.call_args_list],
                                 ['ide_call_hierarchy', 'ide_find_references'])


if __name__ == '__main__':
    unittest.main()
