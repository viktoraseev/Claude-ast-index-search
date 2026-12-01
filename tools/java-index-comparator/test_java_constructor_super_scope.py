"""Superclass caller scope from the retained constructor mismatch batch."""
import json
import subprocess
import unittest
from unittest.mock import patch

import call_hierarchy_contracts as contracts
from common import McpRemoteError
from java_structure import structure_server
import test_java_constructor_oracle_scope as scopes


class ConstructorSuperScopeTests(unittest.TestCase):
    setUp = scopes.ConstructorOracleScopeTests.setUp
    source = scopes.ConstructorOracleScopeTests.source
    response = scopes.ConstructorOracleScopeTests.response
    plan = scopes.ConstructorOracleScopeTests.plan
    check_name = scopes.ConstructorOracleScopeTests.check_name

    def prepare(self, body):
        (self.root / 'Probe.java').write_text('''package fixture;
class Item {
 Item() {}
}
''')
        (self.root / 'Child.java').write_text('''package fixture;
class Child extends Item {
%s
}
''' % body)
        compiled = subprocess.run(['javac', '-d', str(self.directory / 'compiled'),
                                   str(self.root / 'Probe.java'), str(self.root / 'Child.java')],
                                  capture_output=True, timeout=30)
        self.assertEqual(compiled.returncode, 0, 'synthetic superclass fixture must compile')
        self.fixture.cli('rebuild', '--force')
        self.fixture._call_hierarchy_graph_ready = False
        self.plan()

        def response(tool, request):
            if tool == 'ide_call_hierarchy':
                return {'element': {'file': 'Probe.java', 'line': 3}, 'calls': []}
            if tool == 'ide_find_references':
                return {'resolvedSymbol': {'kind': 'constructor', 'name': 'Item',
                                          'file': 'Probe.java', 'line': 3},
                        'usages': [], 'totalIsExact': True, 'hasMore': False}
            self.assertEqual(tool, 'ide_find_definition')
            if request.get('file') == 'Child.java':
                raise McpRemoteError('private diagnostic', 'not_found', {'private': 'detail'})
            if request['symbol'] == 'fixture.Item':
                return {'file': 'Probe.java', 'line': 2, 'symbolName': 'Item'}
            self.assertEqual(request['symbol'], 'fixture.Child')
            raise McpRemoteError('private scope diagnostic', 'not_found', {'private': 'detail'})

        self.oracle.call.side_effect = response

    def test_extends_definition_recovers_explicit_and_implicit_super_callers(self):
        for body, line in [(' Child() { super(); }', 3), (' Child() {}', 3), ('', 2)]:
            with self.subTest(body=body):
                self.prepare(body)
                original = self.oracle.call.side_effect
                parent = next(entry for entry in self.fixture.structure('Probe.java')
                              if entry['kind'] == 'class')
                call = next(entry for entry in self.fixture.structure('Child.java')
                            if entry.get('constructor_type') == 'Item')

                def response(tool, request):
                    if tool == 'ide_find_definition' and request.get('file') == 'Child.java':
                        self.assertEqual((request['line'], request['column']),
                                         (call['parent_line'], call['parent_column']))
                        return {'file': 'Probe.java', 'line': parent['line'],
                                'column': parent['column'], 'symbolName': 'Item'}
                    if tool == 'ide_find_definition' and request.get('symbol') == 'fixture.Child':
                        return {'file': 'Child.java', 'line': 2, 'symbolName': 'Child'}
                    return original(tool, request)

                self.oracle.call.side_effect = response
                result = self.check_name('Item')
                self.assertEqual(result['verdict'], 'pass', (result['error'], result['diff_json']))
                self.assertEqual(json.loads(result['expected_json'])['items'], [['Child.java', line, 'Child']])
                proof = json.loads(self.state.execute(
                    'SELECT proof_json FROM call_hierarchy_constructor_proofs WHERE check_id=?',
                    (result['id'],)).fetchone()[0])
                self.assertEqual(proof['syntax'], 'super_constructor')
                self.assertEqual(proof['arguments'], 0)
                with patch.object(contracts, 'native_callers', return_value=set()):
                    self.assertEqual(self.check_name('Item')['verdict'], 'fail')

    def test_unsearchable_super_callers_cannot_pass_after_native_edge_loss(self):
        # Both explicit and compiler-inserted super calls have lexical name
        # "super", not the constructor name used by the public CLI query.
        for body, line in [(' Child() { super(); }', 3), (' Child() {}', 3), ('', 2),
                           (' Child() {}\n Child(int ignored) { this(); }', 3)]:
            with self.subTest(body=body):
                self.prepare(body)
                mismatch = self.check_name('Item')
                self.assertEqual(mismatch['verdict'], 'fail', mismatch['error'])
                expected = json.loads(mismatch['expected_json'])
                self.assertEqual(expected['items'], [])
                self.assertEqual((expected['queries'], expected['declarations']), (2, 1))
                self.assertEqual(json.loads(mismatch['diff_json'])['unexpected'],
                                 [['Child.java', line, 'Child']])
                # First prove the edge with the real CLI. Then inject its loss:
                # incomplete MCP scope must not certify that native regression.
                with patch.object(contracts, 'native_callers', return_value=set()):
                    lost = self.check_name('Item')
                self.assertEqual(lost['id'], mismatch['id'])
                self.assertEqual(lost['verdict'], 'unsupported')
                self.assertIn('source scope', lost['error'])
                self.assertNotIn('private scope diagnostic', lost['error'])
                self.assertEqual(self.state.execute(
                    'SELECT status FROM coverage WHERE feature=?', (contracts.FEATURE,)).fetchone()[0],
                    'implemented', 'an unresolved Java caller remains applicable')

    def test_complete_super_references_pass_and_still_detect_native_edge_loss(self):
        for body, line, column in [(' Child() { super(); }', 3, 12), (' Child() {}', 3, 2), ('', 2, 7)]:
            with self.subTest(body=body):
                self.prepare(body)
                original = self.oracle.call.side_effect

                def response(tool, request):
                    self.assertNotEqual(tool, 'ide_find_definition', 'complete caller truth needs no scope probe')
                    result = original(tool, request)
                    if tool == 'ide_find_references':
                        result['usages'] = [{'file': 'Child.java', 'line': line,
                                             'column': column, 'type': 'REFERENCE'}]
                    return result

                self.oracle.call.side_effect = response
                result = self.check_name('Item')
                self.assertEqual(result['verdict'], 'pass', result['error'])
                self.assertEqual(json.loads(result['expected_json'])['items'], [['Child.java', line, 'Child']])
                self.assertEqual(json.loads(result['expected_json'])['queries'], 2)
                with patch.object(contracts, 'native_callers', return_value=set()):
                    self.assertEqual(self.check_name('Item')['verdict'], 'fail')

    def test_superclass_type_mention_without_delegation_is_not_a_super_call(self):
        self.prepare(' Child() {}\n Child(int ignored) { this(); }')
        entries = self.fixture.structure('Child.java')
        aliases = [entry for entry in entries if entry.get('constructor_type') == 'Item']
        self.assertEqual([(entry['name'], entry['line']) for entry in aliases], [('super', 3)])
        self.assertEqual([tuple(row) for row in self.state.execute(
            "SELECT name,line FROM call_hierarchy_usage_anchors WHERE path='Child.java' "
            "AND name='Item' ORDER BY line")], [('Item', 2), ('Item', 3)])

    def test_unrelated_super_call_with_incompatible_arity_needs_no_definition(self):
        (self.root / 'Probe.java').write_text('package fixture;\nclass Item {\n Item(int value) {}\n}\n')
        (self.root / 'Child.java').write_text(
            'package fixture;\nimport external.Item;\nclass Child extends Item { Child() {} }\n')
        external = self.directory / 'Item.java'
        external.write_text('package external;\npublic class Item { public Item() {} }\n')
        subprocess.run(['javac', '-d', str(self.directory / 'compiled'), str(external),
                        str(self.root / 'Probe.java'), str(self.root / 'Child.java')],
                       check=True, capture_output=True, timeout=30)
        self.fixture.cli('rebuild', '--force')
        self.plan()

        def response(tool, request):
            if tool == 'ide_call_hierarchy':
                return {'element': {'file': 'Probe.java', 'line': 3}, 'calls': []}
            if tool == 'ide_find_references':
                return {'resolvedSymbol': {'kind': 'constructor', 'name': 'Item',
                                          'file': 'Probe.java', 'line': 3},
                        'usages': [], 'totalIsExact': True, 'hasMore': False}
            self.assertEqual(tool, 'ide_find_definition')
            self.assertNotIn('file', request)
            if request['symbol'] == 'fixture.Item':
                return {'file': 'Probe.java', 'line': 2, 'symbolName': 'Item'}
            if request['symbol'] == 'fixture.Child':
                return {'file': 'Child.java', 'line': 3, 'symbolName': 'Child'}
            self.assertEqual(request['symbol'], 'external.Item')
            return {'file': str(external), 'line': 2, 'symbolName': 'Item'}

        self.oracle.call.side_effect = response
        result = self.check_name('Item')
        self.assertEqual(result['verdict'], 'pass', result['error'])
        self.assertEqual(json.loads(result['expected_json'])['items'], [])

    def test_unqualified_super_cannot_call_unimported_nested_type_in_another_file(self):
        (self.root / 'Probe.java').write_text('''package fixture;
class Host {
 static class RuntimeException {
  RuntimeException(String value) {}
 }
}
''')
        (self.root / 'Child.java').write_text('''package fixture;
class Child extends RuntimeException {
 Child() { super("value"); }
}
''')
        subprocess.run(['javac', '-d', str(self.directory / 'compiled'),
                        str(self.root / 'Probe.java'), str(self.root / 'Child.java')],
                       check=True, capture_output=True, timeout=30)
        self.fixture.cli('rebuild', '--force')
        self.plan()

        def response(tool, request):
            if tool == 'ide_call_hierarchy':
                return {'element': {'file': 'Probe.java', 'line': 4}, 'calls': []}
            if tool == 'ide_find_references':
                return {'resolvedSymbol': {'kind': 'constructor', 'name': 'RuntimeException',
                                          'file': 'Probe.java', 'line': 4},
                        'usages': [], 'totalIsExact': True, 'hasMore': False}
            self.assertEqual(tool, 'ide_find_definition')
            if request.get('file') == 'Child.java' or request['symbol'] == 'fixture.Child':
                return {'file': 'Child.java', 'line': 2, 'column': 7, 'symbolName': 'Child'}
            self.assertEqual(request['symbol'], 'fixture.Host.RuntimeException')
            return {'file': 'Probe.java', 'line': 3, 'symbolName': 'RuntimeException'}

        self.oracle.call.side_effect = response
        result = self.check_name('RuntimeException')
        self.assertEqual(result['verdict'], 'pass', result['error'])
        self.assertEqual(json.loads(result['expected_json'])['items'], [])
        self.assertTrue(any(call.args[1].get('file') == 'Child.java'
                            for call in self.oracle.call.call_args_list
                            if call.args[0] == 'ide_find_definition'))

    def test_single_type_import_of_other_class_does_not_make_nested_target_visible(self):
        source = self.root / 'Child.java'
        source.write_text('''package client;
import external.Item;
class Child extends Item {}
''')
        document = structure_server(self.fixture.database.parent).read(source, document=True)
        call = next(entry for entry in document['entries'] if entry['name'] == 'super')
        candidates = {
            ('Outer.java', 3, 10): ({'qualified_name': 'fixture.Outer.Item', 'top_level': False}, []),
            ('Item.java', 2, 7): ({'qualified_name': 'fixture.Item', 'top_level': True}, []),
        }
        self.assertTrue(contracts.super_type_outside_lexical_scope('Child.java', call, candidates, document))

        source.write_text(source.read_text().replace('import external.Item;', 'import static external.Outer.Item;'))
        document = structure_server(self.fixture.database.parent).read(source, document=True)
        self.assertFalse(contracts.super_type_outside_lexical_scope('Child.java', call, candidates, document))

    def test_qualified_generic_parent_and_enclosing_instance_keep_super_alias(self):
        source = self.root / 'Probe.java'
        source.write_text('''class Outer<T> {
 class Item { Item() {} }
}
class Child extends Outer<String>.Item {
 Child(Outer<String> outer) { outer.super(); }
}
class Base<T> { Base() {} }
class Generic extends Base<String> { Generic() {} }
''')
        compiled = subprocess.run(['javac', '-d', str(self.directory / 'compiled'), str(source)],
                                  capture_output=True, timeout=30)
        self.assertEqual(compiled.returncode, 0, 'synthetic qualified superclass fixture must compile')
        self.fixture.cli('rebuild', '--force')
        self.fixture.cli('graph', 'build')
        self.plan()
        aliases = [entry for entry in self.fixture.structure('Probe.java') if entry.get('constructor_type')]
        self.assertEqual([(entry['name'], entry['line'], entry['constructor_type']) for entry in aliases],
                         [('super', 5, 'Item'), ('super', 8, 'Base')])
        for name, caller in [('Item', 'Child'), ('Base', 'Generic')]:
            actual = self.fixture.cli('call-tree', name, '--depth', '1', '--in-file', '.java')
            self.assertEqual([row['name'] for row in actual['items']], [caller])


if __name__ == '__main__':
    unittest.main()
