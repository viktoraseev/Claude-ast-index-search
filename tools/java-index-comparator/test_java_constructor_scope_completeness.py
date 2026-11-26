"""Authored oracle scope regressions; CLI equality cannot certify partial truth."""
import json
import subprocess
import unittest
from unittest.mock import patch

import call_hierarchy_contracts as contracts
from common import McpRemoteError
import test_java_constructor_partial_scope as partial


class ConstructorScopeCompletenessTests(unittest.TestCase):
    setUp = partial.ConstructorPartialScopeTests.setUp
    source = partial.ConstructorPartialScopeTests.source
    response = partial.ConstructorPartialScopeTests.response
    plan = partial.ConstructorPartialScopeTests.plan
    check_name = partial.ConstructorPartialScopeTests.check_name
    prepare = partial.ConstructorPartialScopeTests.prepare

    def test_local_class_constructor_does_not_require_cross_file_scope(self):
        (self.root / 'Probe.java').write_text('''package fixture;
class Probe {
 static Object local() {
  class Item {
   Item(int value) {}
  }
  return new Item(1);
 }
}
''')
        (self.root / 'Use.java').write_text('''package fixture;
class Use {
 static Object external() { return new Other.Item(1); }
}
class Other { record Item(int value) {} }
''')
        compiled = subprocess.run(['javac', '-d', str(self.directory / 'compiled'),
                                   str(self.root / 'Probe.java'), str(self.root / 'Use.java')],
                                  capture_output=True, timeout=30)
        self.assertEqual(compiled.returncode, 0, 'authored local constructor sources must compile')
        self.fixture.cli('rebuild', '--force')
        self.plan()

        def response(tool, request):
            if tool == 'ide_call_hierarchy':
                return {'element': {'file': 'Probe.java', 'line': 5},
                        'calls': [{'file': 'Probe.java', 'line': 3, 'children': []}]}
            self.assertEqual(tool, 'ide_find_references')
            return {'resolvedSymbol': {'kind': 'constructor', 'name': 'Item',
                                      'file': 'Probe.java', 'line': 5},
                    'usages': [{'file': 'Probe.java', 'line': 7, 'type': 'METHOD_CALL'}],
                    'totalIsExact': True}

        self.oracle.call.side_effect = response
        result = self.check_name('Item')
        self.assertEqual(result['verdict'], 'pass', (result['error'], result['diff_json']))
        self.assertEqual(json.loads(result['actual_json'])['items'], [['Probe.java', 3, 'local']])

        probe = self.root / 'Probe.java'
        probe.write_text(probe.read_text().replace('return new Item(1);', 'return null;'))
        self.fixture.cli('rebuild', '--force')
        self.plan()

        def no_callers(tool, request):
            reply = response(tool, request)
            reply['calls' if tool == 'ide_call_hierarchy' else 'usages'] = []
            return reply

        self.oracle.call.side_effect = no_callers
        result = self.check_name('Item')
        self.assertEqual(result['verdict'], 'pass', (result['error'], result['diff_json']))
        self.assertEqual(json.loads(result['actual_json'])['items'], [])

    def test_searchable_constructor_cannot_certify_an_unsearchable_external_caller(self):
        self.prepare()
        original = self.oracle.call.side_effect

        def response(tool, request):
            if tool == 'ide_find_definition' and request.get('symbol') == 'fixture.Use':
                raise McpRemoteError('private scope diagnostic', 'not_found', {'private': 'detail'})
            return original(tool, request)

        self.oracle.call.side_effect = response
        # Exercise real production behavior first. A scope diagnostic must not
        # erase this real edge or replace the captured caller expectation.
        mismatch = self.check_name('Item')
        self.assertEqual(mismatch['verdict'], 'fail', mismatch['error'])
        expected = json.loads(mismatch['expected_json'])
        self.assertEqual(expected['items'], [['Probe.java', 4, 'local']])
        self.assertEqual(expected['queries'], 2)
        self.assertEqual(json.loads(mismatch['diff_json'])['unexpected'],
                         [['Use.java', 3, 'external']])
        # Inject a native regression after proving the real CLI has both
        # callers. Previously, the searchable declaration hid this loss.
        with patch.object(contracts, 'native_callers', return_value={('Probe.java', 4, 'local')}):
            lost = self.check_name('Item')
        self.assertEqual(lost['id'], mismatch['id'])
        self.assertEqual(lost['verdict'], 'unsupported')
        self.assertIn('source scope', lost['error'])
        self.assertNotIn('private scope diagnostic', lost['error'])
        self.assertEqual([tuple(row) for row in self.state.execute(
            'SELECT path,status FROM call_hierarchy_source_scopes WHERE check_id=? ORDER BY path',
            (lost['id'],))], [('Probe.java', 'confirmed'), ('Use.java', 'unresolved')])

    def test_empty_oracle_and_native_still_require_external_caller_scope(self):
        self.prepare()
        original = self.oracle.call.side_effect

        def response(tool, request):
            if tool == 'ide_find_definition' and request.get('symbol') == 'fixture.Use':
                return {'file': 'Use.java', 'line': 3, 'symbolName': 'external'}
            doc = original(tool, request)
            if tool == 'ide_call_hierarchy':
                doc['calls'] = []
            elif tool == 'ide_find_references':
                doc['usages'] = []
            return doc

        self.oracle.call.side_effect = response
        mismatch = self.check_name('Item')
        self.assertEqual(mismatch['verdict'], 'fail', mismatch['error'])
        self.assertEqual(json.loads(mismatch['expected_json'])['items'], [])
        self.assertEqual(len(json.loads(mismatch['actual_json'])['items']), 2)
        with patch.object(contracts, 'native_callers', return_value=set()):
            lost = self.check_name('Item')
        self.assertEqual(lost['id'], mismatch['id'])
        self.assertEqual(lost['verdict'], 'unsupported')
        self.assertIn('source scope', lost['error'])

    def test_confirmed_scope_preserves_a_real_matching_name_union(self):
        self.prepare()
        # The external creation names an implicit canonical constructor, not
        # the explicitly declared constructor selected by this name query.
        (self.root / 'Use.java').write_text('''package fixture;
class Use {
 static Object external() { return new Other.Item(1); }
}
class Other { record Item(int value) {} }
''')
        compiled = subprocess.run(['javac', '-d', str(self.directory / 'compiled'),
                                   str(self.root / 'Probe.java'), str(self.root / 'Use.java')],
                                  capture_output=True, timeout=30)
        self.assertEqual(compiled.returncode, 0, 'authored scope control must compile')
        self.fixture.cli('rebuild', '--force')
        self.plan()
        original = self.oracle.call.side_effect

        def response(tool, request):
            if tool == 'ide_find_definition' and request.get('symbol') == 'fixture.Use':
                return {'file': 'Use.java', 'line': 2, 'symbolName': 'Use'}
            return original(tool, request)

        self.oracle.call.side_effect = response
        result = self.check_name('Item')
        self.assertEqual(result['verdict'], 'pass', result['error'])
        expected = json.loads(result['expected_json'])
        self.assertEqual(expected['queries'], 2, 'scope probes do not rewrite caller metadata')
        self.assertEqual(expected['items'], [['Probe.java', 4, 'local']])
        self.assertEqual(json.loads(result['actual_json'])['items'], expected['items'])
        self.assertEqual([tuple(row) for row in self.state.execute(
            'SELECT path,status FROM call_hierarchy_source_scopes WHERE check_id=? ORDER BY path',
            (result['id'],))], [('Probe.java', 'confirmed'), ('Use.java', 'confirmed')])


if __name__ == '__main__':
    unittest.main()
