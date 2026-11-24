"""Java constructor proof composition through the real CLI and authored MCP doubles."""
import json
import subprocess
import unittest
from unittest.mock import patch

import call_hierarchy_contracts as callers
import call_tree_acceptance as acceptance
import call_tree_mcp_contracts as trees
import mobile_contracts
import test_call_hierarchy_java_owners as owners


class ConstructorProofCompositionTests(unittest.TestCase):
    setUp = owners.JavaCallerOwnerTests.setUp
    source = owners.JavaCallerOwnerTests.source
    response = owners.JavaCallerOwnerTests.response
    plan = owners.JavaCallerOwnerTests.plan
    check_name = owners.JavaCallerOwnerTests.check_name

    def prepare(self, source):
        path = self.root / 'Probe.java'
        path.write_text(source)
        result = subprocess.run(['javac', '-d', str(self.directory / 'compiled'), str(path)],
                                capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 0, 'synthetic source must compile')
        # Only this disposable fixture is reset; archived evidence is immutable.
        self.state.execute('DELETE FROM checks')
        self.fixture.cli('rebuild', '--force')
        self.plan()
        trees.plan(self.state)

    def depth_two(self, name):
        row = self.state.execute('SELECT * FROM checks WHERE feature=? AND subject=?',
                                 (trees.FEATURE, name)).fetchone()
        self.fixture.evaluate(row)
        return self.state.execute('SELECT * FROM checks WHERE id=?', (row['id'],)).fetchone()

    def test_class_initializer_and_default_super_owners_are_terminal_branches(self):
        self.prepare('''class Parent { Parent() {} }
class Child extends Parent {}
class Holder { static { new Parent(); } }
class Unrelated { static void Child() {} }
''')
        entries = self.fixture.structure('Probe.java')
        sites = [entry for entry in entries if callers.constructor_usage(entry, 'Parent')]

        def response(tool, request):
            if tool == 'ide_call_hierarchy':
                return {'element': {'file': 'Probe.java', 'line': 1}, 'calls': []}
            self.assertEqual(tool, 'ide_find_references')
            return {'resolvedSymbol': {'kind': 'constructor', 'name': 'Parent',
                                      'file': 'Probe.java', 'line': 1},
                    'usages': [{'file': 'Probe.java', 'line': entry['line'],
                                'column': entry['column'], 'type': 'REFERENCE'} for entry in sites],
                    'totalIsExact': True, 'hasMore': False}

        self.oracle.call.side_effect = response
        direct = self.check_name('Parent')
        self.assertEqual(direct['verdict'], 'pass', direct['error'])
        expected_owners = [['Probe.java', 2, 'Child'], ['Probe.java', 3, 'Holder']]
        self.assertEqual(json.loads(direct['expected_json'])['items'], expected_owners)
        result = self.depth_two('Parent')
        self.assertEqual(result['verdict'], 'pass', result['error'])
        expected = json.loads(result['expected_json'])
        self.assertEqual(expected['items'], [[1, *owner, 'shown'] for owner in expected_owners])
        self.assertEqual(expected['branches'], [[1, [], *owner, 'shown'] for owner in expected_owners])
        self.assertEqual(expected['dependencies'], ['Parent'])
        # A terminal cannot disappear or acquire the same-name method's callers.
        actual = trees.native_tree(self.fixture, result)
        for items in (actual['items'][:1], actual['items'] + [
                {'depth': 2, 'path': 'Probe.java', 'line': 4, 'name': 'Child', 'status': 'shown'}]):
            with patch.object(trees, 'native_tree', return_value={**actual, 'items': items, 'count': len(items)}):
                self.assertEqual(self.depth_two('Parent')['verdict'], 'fail')

    def test_scope_probes_do_not_change_parent_caller_query_metadata(self):
        self.prepare('''package fixture;
class Item {
 Item(int value) {}
}
''')

        def response(tool, request):
            if tool == 'ide_call_hierarchy':
                return {'element': {'file': 'Probe.java', 'line': 3}, 'calls': []}
            if tool == 'ide_find_definition':
                self.assertEqual(request['symbol'], 'fixture.Item')
                return {'file': 'Probe.java', 'line': 2, 'symbolName': 'Item'}
            self.assertEqual(tool, 'ide_find_references')
            return {'resolvedSymbol': {'kind': 'constructor', 'name': 'Item',
                                      'file': 'Probe.java', 'line': 3},
                    'usages': [], 'totalIsExact': True, 'hasMore': False}

        self.oracle.call.side_effect = response
        direct = self.check_name('Item')
        self.assertEqual(direct['verdict'], 'pass', direct['error'])
        self.assertEqual(json.loads(direct['expected_json'])['queries'], 2)
        self.assertEqual(self.state.execute('SELECT count(*) FROM pages WHERE check_id=?',
                                            (direct['id'],)).fetchone()[0], 3)
        self.assertEqual(self.depth_two('Item')['verdict'], 'pass')
        mobile_contracts.inventory(self.state, self.root)
        self.state.execute("INSERT OR REPLACE INTO metadata VALUES ('java_files','1')")
        bindings = {key: 'synthetic-' + key for key in acceptance.BINDINGS}
        bindings['audit_scope'] = 'java'
        self.state.executemany('INSERT OR REPLACE INTO metadata VALUES (?,?)', bindings.items())
        acceptance.plan(self.state, java_only=True)
        # The source acceptance engine is independently tested; these are
        # authored oracle doubles, never a claim of live MCP equivalence.
        with patch.object(acceptance.engine, 'readiness', return_value={}):
            proof = acceptance.readiness(self.state, bindings)
            self.assertEqual(proof['target_executed_checks'], 2)
            self.state.execute('SAVEPOINT missing_reference')
            self.state.execute("DELETE FROM oracle_pages WHERE check_id=? AND response_id IN "
                               "(SELECT id FROM oracle_responses WHERE tool='ide_find_references')",
                               (direct['id'],))
            with self.assertRaises(acceptance.AcceptancePending):
                acceptance.readiness(self.state, bindings)
            self.state.execute('ROLLBACK TO missing_reference')
            self.state.execute('RELEASE missing_reference')
            self.state.execute('SAVEPOINT unrelated_page')
            self.fixture.oracle_store.page(direct['id'], 3, 'ide_find_file', {}, {})
            with self.assertRaises(acceptance.AcceptancePending):
                acceptance.readiness(self.state, bindings)
            self.state.execute('ROLLBACK TO unrelated_page')
            self.state.execute('RELEASE unrelated_page')
            self.state.execute("UPDATE call_hierarchy_source_scopes SET status='unresolved'")
            with self.assertRaises(acceptance.AcceptancePending):
                acceptance.readiness(self.state, bindings)

    def test_source_constructor_on_its_class_line_keeps_its_callable_branch(self):
        self.prepare('''class Parent { Parent() {} }
class Child extends Parent { Child() { super(); } }
class Uses { static Child make() { return new Child(); } }
''')
        entries = self.fixture.structure('Probe.java')

        def response(tool, request):
            if tool == 'ide_call_hierarchy':
                return {'element': {'file': 'Probe.java', 'line': request['line']}, 'calls': []}
            self.assertEqual(tool, 'ide_find_references')
            name = 'Parent' if request['line'] == 1 else 'Child'
            sites = [entry for entry in entries if callers.constructor_usage(entry, name)]
            return {'resolvedSymbol': {'kind': 'constructor', 'name': name,
                                      'file': 'Probe.java', 'line': request['line']},
                    'usages': [{'file': 'Probe.java', 'line': entry['line'],
                                'column': entry['column'], 'type': 'REFERENCE'} for entry in sites],
                    'totalIsExact': True, 'hasMore': False}

        self.oracle.call.side_effect = response
        for name in ('Parent', 'Child'):
            direct = self.check_name(name)
            self.assertEqual(direct['verdict'], 'pass', direct['error'])
        result = self.depth_two('Parent')
        self.assertEqual(result['verdict'], 'pass', result['error'])
        self.assertEqual(json.loads(result['expected_json'])['items'],
                         [[1, 'Probe.java', 2, 'Child', 'shown'], [2, 'Probe.java', 3, 'make', 'shown']])


if __name__ == '__main__':
    unittest.main()
