"""Partial local MCP constructor results do not prove cross-file source scope."""
import json
import subprocess
import unittest
from unittest.mock import patch

import call_hierarchy_contracts as contracts
from common import McpRemoteError
import test_java_constructor_oracle_scope as scope_tests


class ConstructorPartialScopeTests(unittest.TestCase):
    setUp = scope_tests.ConstructorOracleScopeTests.setUp
    source = scope_tests.ConstructorOracleScopeTests.source
    response = scope_tests.ConstructorOracleScopeTests.response
    plan = scope_tests.ConstructorOracleScopeTests.plan
    check_name = scope_tests.ConstructorOracleScopeTests.check_name

    def prepare(self, external='new Item(1)', *, definition=True):
        (self.root / 'Probe.java').write_text('''package fixture;
record Item(int value) {
 Item { if (value < 0) throw new IllegalArgumentException(); }
 static Item local() { return new Item(1); }
}
''')
        (self.root / 'Use.java').write_text('''package fixture;
class Use {
 static Object external() { return %s; }
}
''' % external)
        compiled = subprocess.run(['javac', '-d', str(self.directory / 'compiled'),
                                   str(self.root / 'Probe.java'), str(self.root / 'Use.java')],
                                  capture_output=True, timeout=30)
        self.assertEqual(compiled.returncode, 0, 'authored partial-scope sources must compile')
        self.fixture.cli('rebuild', '--force')
        self.plan()

        def response(tool, request):
            if tool == 'ide_call_hierarchy':
                return {'element': {'file': 'Probe.java', 'line': 3},
                        'calls': [{'file': 'Probe.java', 'line': 4, 'children': []}]}
            if tool == 'ide_find_references':
                if request['line'] == 2:
                    return {'resolvedSymbol': {'kind': 'record', 'name': 'Item', 'file': 'Probe.java', 'line': 2},
                            'usages': [], 'totalIsExact': True}
                return {'resolvedSymbol': {'kind': 'constructor', 'name': 'Item',
                                          'file': 'Probe.java', 'line': 3},
                        'usages': [{'file': 'Probe.java', 'line': 4, 'type': 'METHOD_CALL'}],
                        'totalIsExact': True, 'hasMore': False}
            self.assertEqual(tool, 'ide_find_definition')
            self.assertEqual(request, {'project_path': str(self.root),
                                      'language': 'Java', 'symbol': 'fixture.Item'})
            if isinstance(definition, Exception):
                raise definition
            return {'file': 'Probe.java', 'line': 2 if definition else 4, 'symbolName': 'Item'}

        self.oracle.call.side_effect = response

    def test_nonempty_local_truth_keeps_mismatch_and_records_unresolved_scope(self):
        self.prepare(definition=False)
        result = self.check_name('Item')
        self.assertEqual(result['verdict'], 'fail')
        expected = json.loads(result['expected_json'])
        self.assertEqual(expected['items'], [['Probe.java', 4, 'local']])
        self.assertEqual(expected['queries'], 2, 'scope probes cannot rewrite caller-truth metadata')
        self.assertEqual(json.loads(result['diff_json'])['unexpected'], [['Use.java', 3, 'external']])
        scopes = list(self.state.execute('SELECT status FROM call_hierarchy_source_scopes WHERE check_id=?',
                                         (result['id'],)))
        self.assertEqual([row[0] for row in scopes], ['unresolved'])
        # Simulate the production regression the partial oracle could conceal.
        with patch.object(contracts, 'native_callers', return_value={('Probe.java', 4, 'local')}):
            lost = self.check_name('Item')
        self.assertEqual(lost['id'], result['id'])
        self.assertEqual(lost['verdict'], 'unsupported')
        self.assertIn('source scope', lost['error'])

    def test_remote_scope_error_cannot_authorize_a_partial_native_pass(self):
        self.prepare(definition=McpRemoteError('private diagnostic', 'not_found', {'private': 'detail'}))
        with patch.object(contracts, 'native_callers', return_value={('Probe.java', 4, 'local')}):
            result = self.check_name('Item')
        self.assertEqual(result['verdict'], 'unsupported')
        self.assertNotIn('private diagnostic', result['error'])

    def test_bound_declaring_type_does_not_waive_the_missing_oracle_caller(self):
        self.prepare()
        result = self.check_name('Item')
        self.assertEqual(result['verdict'], 'fail')
        scopes = list(self.state.execute('SELECT status FROM call_hierarchy_source_scopes WHERE check_id=?',
                                         (result['id'],)))
        self.assertEqual([row[0] for row in scopes], ['confirmed'])
        self.assertEqual(json.loads(result['diff_json'])['unexpected'], [['Use.java', 3, 'external']])

    def test_type_only_mentions_do_not_manufacture_constructor_invocations(self):
        self.prepare('Item.class', definition=False)
        result = self.check_name('Item')
        self.assertEqual(result['verdict'], 'pass', result['error'])
        self.assertEqual(json.loads(result['actual_json'])['items'], [['Probe.java', 4, 'local']])
        self.assertFalse(any(call.args[0] == 'ide_find_definition'
                             for call in self.oracle.call.call_args_list))


if __name__ == '__main__':
    unittest.main()
