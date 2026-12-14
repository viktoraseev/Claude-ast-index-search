"""Synthetic source/MCP adapter cases exercise the current production CLI."""
import json
import subprocess
import unittest
from unittest.mock import patch
from zipfile import ZipFile

import test_call_hierarchy_contracts as base_contracts
import call_hierarchy_contracts as contracts
from common import ToolError, canonical_json
from java_structure import java_classpath_snapshot, lombok_snapshot, structure_server
from replay import constructor_source_correction


class JavaCallerOwnerTests(unittest.TestCase):
    setUp = base_contracts.CallHierarchyContractsTests.setUp
    source = base_contracts.CallHierarchyContractsTests.source
    plan = base_contracts.CallHierarchyContractsTests.plan
    response = base_contracts.CallHierarchyContractsTests.response

    def check_name(self, name):
        check = self.state.execute('SELECT * FROM checks WHERE feature=? AND subject=?',
                                   (contracts.FEATURE, name)).fetchone()
        self.fixture.evaluate(check)
        return self.state.execute('SELECT * FROM checks WHERE id=?', (check['id'],)).fetchone()

    def test_exact_import_reference_does_not_count_as_a_caller(self):
        library = self.root / 'lib'
        library.mkdir()
        (library / 'Target.java').write_text('package lib;\n'
            'public class Target { public static int leaf() { return 1; } }\n')
        (self.root / 'Probe.java').write_text('import static lib.Target.leaf;\n'
            'class Probe {\n int value = leaf();\n}\n')
        self.fixture.cli('rebuild', '--force')
        contracts.plan_methods(self.state, self.root, [{'path': path} for path in ('Probe.java', 'lib/Target.java')],
                               self.fixture.structure)
        imported = next(entry for entry in self.fixture.structure('Probe.java') if entry['kind'] == 'import')
        valid = True

        def response(tool, request):
            if tool == 'ide_call_hierarchy':
                return {'element': {'file': 'lib/Target.java', 'line': 2}, 'calls': []}
            self.assertEqual(tool, 'ide_find_references')
            return {'resolvedSymbol': {'kind': 'method', 'name': 'leaf', 'file': 'lib/Target.java', 'line': 2},
                    'usages': [{'file': 'Probe.java', 'line': 1, 'column': imported['column'] + int(not valid),
                                'type': 'IMPORT'},
                               {'file': 'Probe.java', 'line': 3, 'type': 'METHOD_CALL'}],
                    'totalIsExact': True}

        self.oracle.call.side_effect = response
        result = self.check_name('leaf')
        self.assertEqual(result['verdict'], 'pass', result['error'])
        self.assertEqual(json.loads(result['expected_json'])['items'], [['Probe.java', 3, 'value']])
        valid = False
        result = self.check_name('leaf')
        self.assertEqual(result['verdict'], 'unsupported')
        self.assertIn('Java import anchor', result['error'])

    def test_junit_method_source_string_is_not_a_direct_caller(self):
        (self.root / 'Probe.java').write_text('import org.junit.jupiter.params.provider.MethodSource;\n'
            'class Probe {\n static int leaf() { return 1; }\n int value = leaf();\n'
            ' @MethodSource("leaf") void test() {}\n @Other("leaf") void unrelated() {}\n}\n')
        self.fixture.cli('rebuild', '--force')
        self.plan()
        string_column = len(' @MethodSource(') + 1
        annotation_line = 5

        def response(tool, request):
            if tool == 'ide_call_hierarchy':
                return {'element': {'file': 'Probe.java', 'line': 3}, 'calls': []}
            self.assertEqual(tool, 'ide_find_references')
            return {'resolvedSymbol': {'kind': 'method', 'name': 'leaf', 'file': 'Probe.java', 'line': 3},
                    'usages': [{'file': 'Probe.java', 'line': annotation_line,
                                'column': string_column, 'type': 'REFERENCE'},
                               {'file': 'Probe.java', 'line': 4, 'type': 'METHOD_CALL'}],
                    'totalIsExact': True}

        self.oracle.call.side_effect = response
        result = self.check_name('leaf')
        self.assertEqual(result['verdict'], 'pass', result['error'])
        self.assertEqual(json.loads(result['expected_json'])['items'], [['Probe.java', 4, 'value']])
        annotation_line = 6
        string_column = len(' @Other(') + 1
        result = self.check_name('leaf')
        self.assertEqual(result['verdict'], 'unsupported')
        self.assertIn('exact independent syntax classification', result['error'])

    def test_explicit_constructor_delegation_recovers_missing_incoming_owner(self):
        (self.root / 'Probe.java').write_text('class Probe {\n'
            ' Probe() {}\n'
            ' Probe(int value) { this(); }\n'
            '}\n')
        self.fixture.text_cli('rebuild', '--force')
        self.plan()
        source = self.fixture.structure('Probe.java')
        delegation = next(entry for entry in source if entry['name'] == 'this')
        constructors = {entry['line']: entry for entry in source if entry['kind'] == 'constructor'}
        target_line = 2

        def response(tool, request):
            if tool == 'ide_find_definition' and request.get('symbol') == 'Probe':
                return {'file': 'Probe.java', 'line': 1, 'symbolName': 'Probe'}
            if tool == 'ide_find_definition':
                self.assertEqual((request['line'], request['column']),
                                 (delegation['line'], delegation['column']))
                return {'file': 'Probe.java', 'line': target_line, 'symbolName': 'Probe',
                        'column': constructors[target_line]['column']}
            if tool == 'ide_call_hierarchy':
                return {'element': {'file': 'Probe.java', 'line': request['line']}, 'calls': []}
            self.assertEqual(tool, 'ide_find_references')
            return {'resolvedSymbol': {'kind': 'constructor', 'name': 'Probe',
                                      'file': 'Probe.java', 'line': request['line']},
                    'usages': [], 'totalIsExact': True}

        self.oracle.call.side_effect = response
        result = self.check_name('Probe')
        self.assertEqual(result['verdict'], 'pass', (result['error'], result['diff_json']))
        self.assertEqual(json.loads(result['expected_json'])['items'], [['Probe.java', 3, 'Probe']])
        current = json.loads(result['expected_json'])
        archived = dict(current, items=[], source=current['source'].removesuffix('; ' + contracts.DELEGATION_SOURCE))
        original = dict(result, expected_json=canonical_json(archived),
                        diff_json=canonical_json({'unexpected': current['items']}))
        proof = constructor_source_correction(self.state, original, result)
        self.assertEqual(proof['bindings'][0]['syntax'], 'this_delegation')
        self.assertEqual(proof['bindings'][0]['type'], ['Probe.java', 2, constructors[2]['column']])
        self.assertEqual(proof['bindings'][0]['constructors'], [[2, constructors[2]['column'], 0]])
        self.assertIsNone(constructor_source_correction(self.state, dict(original, diff_json='{}'), result))
        with patch.object(contracts, 'native_callers', return_value=set()):
            self.assertEqual(self.check_name('Probe')['verdict'], 'fail')
        target_line = 3
        self.assertEqual(self.check_name('Probe')['verdict'], 'pass')

    def test_this_definition_must_bind_a_compatible_overload_in_its_own_type(self):
        (self.root / 'Probe.java').write_text('''class Outer {
 static class Item {
  Item() {}
  Item(int value) { this(); }
  Item(int left, int right) {}
 }
}
class Other {
 static class Item {
  Item() {}
 }
}
''')
        self.plan()
        check = self.state.execute('SELECT * FROM checks WHERE feature=? AND subject=?',
                                   (contracts.FEATURE, 'Item')).fetchone()
        constructors = {entry['line']: entry for entry in self.fixture.structure('Probe.java')
                        if entry['kind'] == 'constructor'}
        self.oracle.call.side_effect = None
        for line in (5, 10, 3):
            with self.subTest(line=line):
                self.oracle.call.return_value = {'file': 'Probe.java', 'line': line,
                                                'column': constructors[line]['column'], 'symbolName': 'Item'}
                owners = set()
                if line != 3:
                    with self.assertRaisesRegex(contracts.UnsupportedHierarchy, 'distinct source overload'):
                        contracts.constructor_delegation_owners(self.fixture, check, owners)
                    self.assertEqual(owners, set())
                else:
                    self.assertEqual(contracts.constructor_delegation_owners(self.fixture, check, owners), 1)
                    self.assertEqual(owners, {('Probe.java', 4, 'Item')})

    def test_record_name_binding_can_recover_distinct_explicit_canonical_overload(self):
        (self.root / 'Probe.java').write_text('''record Item(String value) {
 Item(String value) { this.value = value; }
 Item(int value) { this(Integer.toString(value)); }
}
''')
        self.plan()
        check = self.state.execute('SELECT * FROM checks WHERE feature=? AND subject=?',
                                   (contracts.FEATURE, 'Item')).fetchone()
        record = next(entry for entry in self.fixture.structure('Probe.java')
                      if entry.get('type_kind') == 'RECORD')
        self.oracle.call.side_effect = None
        self.oracle.call.return_value = {'file': 'Probe.java', 'line': record['line'],
                                        'column': record['column'], 'symbolName': 'Item'}
        owners = set()
        self.assertEqual(contracts.constructor_delegation_owners(self.fixture, check, owners), 1)
        self.assertEqual(owners, {('Probe.java', 3, 'Item')})

    def test_enum_delegation_can_bind_the_only_distinct_same_arity_overload(self):
        (self.root / 'Probe.java').write_text('''enum Item {
 FIRST("sample");
 Item(String value) { this(value.length()); }
 Item(int value) {}
}
''')
        self.fixture.text_cli('rebuild', '--force')
        self.fixture.cli('graph', 'build')
        self.plan()
        check = self.state.execute('SELECT * FROM checks WHERE feature=? AND subject=?',
                                   (contracts.FEATURE, 'Item')).fetchone()
        caller = next(entry for entry in self.fixture.structure('Probe.java')
                      if entry['kind'] == 'constructor' and entry['line'] == 3)
        self.oracle.call.side_effect = None
        self.oracle.call.return_value = {'file': 'Probe.java', 'line': caller['line'],
                                         'column': caller['column'], 'symbolName': 'Item'}
        owners = set()
        self.assertEqual(contracts.constructor_delegation_owners(self.fixture, check, owners), 1)
        self.assertEqual(owners, {('Probe.java', 3, 'Item')})
        self.assertLessEqual(owners, contracts.native_callers(self.fixture, check))

    def test_enclosing_class_constructor_binding_can_report_incompatible_caller(self):
        (self.root / 'Probe.java').write_text('''class Item {
 Item(String value) { this(value.length(), false); }
 Item(int size, boolean flag) {}
}
''')
        self.fixture.text_cli('rebuild', '--force')
        self.fixture.cli('graph', 'build')
        self.plan()
        check = self.state.execute('SELECT * FROM checks WHERE feature=? AND subject=?',
                                   (contracts.FEATURE, 'Item')).fetchone()
        caller = next(entry for entry in self.fixture.structure('Probe.java')
                      if entry['kind'] == 'constructor' and entry['line'] == 2)
        self.oracle.call.side_effect = None
        self.oracle.call.return_value = {'file': 'Probe.java', 'line': caller['line'],
                                         'column': caller['column'], 'symbolName': 'Item'}
        owners = set()
        self.assertEqual(contracts.constructor_delegation_owners(self.fixture, check, owners), 1)
        self.assertEqual(owners, {('Probe.java', 2, 'Item')})
        self.assertLessEqual(owners, contracts.native_callers(self.fixture, check))

    def test_enclosing_constructor_binding_uses_javac_for_equal_arity(self):
        (self.root / 'Probe.java').write_text('''class Item {
\tItem() { this("value", false); }
\tItem(String value, boolean flag) {}
\tItem(int value, boolean flag) {}
}
class Unrelated { MissingDependency value; }
''')
        self.fixture.text_cli('rebuild', '--force')
        self.fixture.cli('graph', 'build')
        self.plan()
        check = self.state.execute('SELECT * FROM checks WHERE feature=? AND subject=?',
                                   (contracts.FEATURE, 'Item')).fetchone()
        caller = next(entry for entry in self.fixture.structure('Probe.java')
                      if entry['kind'] == 'constructor' and entry['line'] == 2)
        self.oracle.call.side_effect = None
        self.oracle.call.return_value = {'file': 'Probe.java', 'line': caller['line'],
                                         'column': caller['column'], 'symbolName': 'Item'}
        owners = set()
        with patch.object(self.fixture, 'javac_this_constructor', return_value=None):
            with self.assertRaisesRegex(contracts.UnsupportedHierarchy, 'distinct source overload'):
                contracts.constructor_delegation_owners(self.fixture, check, owners)
        self.assertFalse(owners)
        self.assertEqual(contracts.constructor_delegation_owners(self.fixture, check, owners), 1)
        self.assertEqual(owners, {('Probe.java', 2, 'Item')})
        proof = json.loads(self.state.execute(
            'SELECT proof_json FROM call_hierarchy_constructor_proofs WHERE check_id=?',
            (check['id'],)).fetchone()[0])
        self.assertEqual([(line, arity) for line, _, arity in proof['constructors']], [(3, 2)])
        self.assertEqual(owners, contracts.native_callers(self.fixture, check))

    def test_javac_this_binding_requires_clean_signatures_but_allows_unrelated_body_errors(self):
        source = self.root / 'Probe.java'
        source.write_text('class Item {\n'
            ' Item() { this("value"); }\n'
            ' Item(String value) {}\n'
            ' Item(Object value) {}\n'
            ' void unrelated() { Missing other = null; }\n'
            '}\n')
        site = next(entry for entry in self.fixture.structure('Probe.java')
                    if entry.get('usage_kind') == 'constructor_call' and entry['name'] == 'this')
        binding = self.fixture.javac_this_constructor('Probe.java', site['line'], site['column'])
        self.assertIsNotNone(binding)
        self.assertEqual(binding['first'][0], 3)
        source.write_text(source.read_text().replace('Item(Object value)', 'Item(Missing value)'))
        self.assertIsNone(self.fixture.javac_this_constructor('Probe.java', site['line'], site['column']))

    def test_constructor_probe_retries_with_roots_used_by_enclosing_type(self):
        dependency = self.root / 'dependency'
        api = dependency / 'api'
        api.mkdir(parents=True)
        (api / 'Value.java').write_text('package api; public class Value {}')
        unrelated = self.root / 'unrelated'
        other = unrelated / 'other'
        other.mkdir(parents=True)
        (other / 'Unused.java').write_text('package other; public class Unused {}')
        package = self.root / 'sample'
        package.mkdir()
        (package / 'Probe.java').write_text('''package sample;
import api.Value;
import other.Unused;
class Probe {
 static class Item {
  Item() { this(new Value()); }
  Item(Value value) {}
  Item(String value) {}
 }
}
''')
        self.state.execute('INSERT INTO metadata VALUES (?,?)', (
            'java_model_source_roots', canonical_json([str(dependency), str(unrelated)])))
        server = structure_server(self.fixture.database.parent)
        resolve = server.this_constructor

        def constructor(path, line, column, roots, *, classpath=()):
            return None if unrelated in roots else resolve(path, line, column, roots, classpath=classpath)

        with patch.object(server, 'this_constructor', side_effect=constructor) as compiler:
            binding = self.fixture.javac_this_constructor('sample/Probe.java', 6, 12)
        self.assertEqual(binding['first'][0], 7)
        self.assertEqual(compiler.call_count, 2)
        self.assertIn(dependency, compiler.call_args.args[-1])
        self.assertNotIn(unrelated, compiler.call_args.args[-1])

    def test_enclosing_record_constructor_binding_recognizes_implicit_canonical_target(self):
        (self.root / 'Probe.java').write_text('''record Item(String value) {
 Item(int value) { this(Integer.toString(value)); }
}
''')
        self.fixture.text_cli('rebuild', '--force')
        self.plan()
        caller = next(entry for entry in self.fixture.structure('Probe.java')
                      if entry['kind'] == 'constructor')
        record = next(entry for entry in self.fixture.structure('Probe.java')
                      if entry.get('type_kind') == 'RECORD')

        def response(tool, request):
            if tool == 'ide_find_definition':
                declaration = record if 'symbol' in request else caller
                return {'file': 'Probe.java', 'line': declaration['line'],
                        'column': declaration['column'], 'symbolName': 'Item'}
            if tool == 'ide_call_hierarchy':
                return {'element': {'file': 'Probe.java', 'line': request['line']}, 'calls': []}
            return {'resolvedSymbol': {'kind': 'constructor', 'name': 'Item',
                                      'file': 'Probe.java', 'line': request['line']},
                    'usages': [], 'totalIsExact': True}
        self.oracle.call.side_effect = response
        result = self.check_name('Item')
        self.assertEqual(result['verdict'], 'pass', (result['error'], result['diff_json']))
        self.assertEqual(json.loads(result['expected_json'])['items'], [])

    def test_enclosing_constructor_binding_requires_one_distinct_compatible_overload(self):
        for extra in ('', ' Item(Integer value) {}\n'):
            with self.subTest(ambiguous=bool(extra)):
                (self.root / 'Probe.java').write_text('''class Item {
 Item(int value) { this(null); }
 Item(String value) {}
%s}
''' % extra)
                self.plan()
                check = self.state.execute('SELECT * FROM checks WHERE feature=? AND subject=?',
                                           (contracts.FEATURE, 'Item')).fetchone()
                caller = next(entry for entry in self.fixture.structure('Probe.java')
                              if entry.get('kind') == 'constructor' and entry['line'] == 2)
                self.oracle.call.side_effect = None
                self.oracle.call.return_value = {'file': 'Probe.java', 'line': 2,
                                                'column': caller['column'], 'symbolName': 'Item'}
                owners = set()
                if extra:
                    with self.assertRaisesRegex(contracts.UnsupportedHierarchy, 'distinct source overload'):
                        contracts.constructor_delegation_owners(self.fixture, check, owners)
                    self.assertEqual(owners, set())
                else:
                    self.assertEqual(contracts.constructor_delegation_owners(self.fixture, check, owners), 1)
                    self.assertEqual(owners, {('Probe.java', 2, 'Item')})

    def test_exact_class_references_recover_only_constructor_syntax(self):
        (self.root / 'Probe.java').write_text('class Item {\n'
            ' Item() {}\n'
            '}\n'
            'class Use {\n'
            ' Item plain;\n'
            ' Item make() { return new Item(); }\n'
            ' java.util.function.Supplier<Item> factory = Item::new;\n'
            '}\n')
        self.fixture.text_cli('rebuild', '--force')
        self.plan()
        references = [{'file': 'Probe.java', 'line': entry['line'], 'column': entry['column'],
                       'type': 'REFERENCE'}
                      for entry in self.fixture.structure('Probe.java') if entry['kind'] == 'usage'
                      and entry['name'] == 'Item']

        def response(tool, request):
            if tool == 'ide_find_definition':
                return {'file': 'Probe.java', 'line': 1, 'symbolName': 'Item'}
            if tool == 'ide_call_hierarchy':
                return {'element': {'file': 'Probe.java', 'line': 2}, 'calls': []}
            self.assertEqual(tool, 'ide_find_references')
            type_query = request['line'] == 1
            return {'resolvedSymbol': {'kind': 'class' if type_query else 'constructor',
                                      'name': 'Item', 'file': 'Probe.java', 'line': request['line']},
                    'usages': references if type_query else [], 'totalIsExact': True}

        self.oracle.call.side_effect = response
        result = self.check_name('Item')
        self.assertEqual(result['verdict'], 'pass', (result['error'], result['diff_json']))
        self.assertEqual(json.loads(result['expected_json'])['items'],
                         [['Probe.java', 6, 'make'], ['Probe.java', 7, 'factory']])

    def test_javac_recovers_a_creation_omitted_from_mcp_incoming_searches(self):
        (self.root / 'Probe.java').write_text('class Item {\n'
            ' Item(int value) {}\n'
            ' Item(String value) {}\n'
            '}\n'
            'class Use {\n'
            ' Item make() { return new Item(1); }\n'
            '}\n')
        self.fixture.text_cli('rebuild', '--force')
        self.plan()

        def response(tool, request):
            if tool == 'ide_find_definition':
                return {'file': 'Probe.java', 'line': 1, 'symbolName': 'Item'}
            if tool == 'ide_call_hierarchy':
                return {'element': {'file': 'Probe.java', 'line': request['line']}, 'calls': []}
            self.assertEqual(tool, 'ide_find_references')
            return {'resolvedSymbol': {'kind': 'class' if request['line'] == 1 else 'constructor',
                                      'name': 'Item', 'file': 'Probe.java', 'line': request['line']},
                    'usages': [], 'totalIsExact': True}

        self.oracle.call.side_effect = response
        with patch.object(contracts, 'compiler_constructor_owners', return_value=0):
            baseline = self.check_name('Item')
        self.assertEqual(baseline['verdict'], 'fail')
        result = self.check_name('Item')
        self.assertEqual(result['verdict'], 'pass', (result['error'], result['diff_json']))
        expected = json.loads(result['expected_json'])
        self.assertIn(contracts.SOURCE_CONSTRUCTION, expected['source'])
        correction = constructor_source_correction(self.state, baseline, result)
        self.assertEqual(correction['source'], 'mcp-declaring-type+javac-construction')
        self.assertEqual(expected['items'], [['Probe.java', 6, 'make']])
        proof, = self.state.execute(
            'SELECT proof_json FROM call_hierarchy_constructor_proofs WHERE check_id=?', (result['id'],)
        ).fetchone()
        self.assertEqual(json.loads(proof)['constructors'][0][0], 2)

    def test_constructor_arity_rejects_a_false_incoming_owner_and_keeps_varargs(self):
        (self.root / 'Probe.java').write_text('class Item {\n'
            ' Item(int first, int... rest) {}\n'
            '}\n'
            'class Group { static class Item {} }\n'
            'class Use {\n'
            ' Group.Item wrong() { return new Group.Item(); }\n'
            ' Item correct() { return new Item(1, 2, 3); }\n'
            '}\n')
        self.fixture.text_cli('rebuild', '--force')
        self.plan()
        usages = [{'file': 'Probe.java', 'line': entry['line'], 'column': entry['column'], 'type': 'REFERENCE'}
                  for entry in self.fixture.structure('Probe.java')
                  if entry.get('usage_kind') == 'constructor_call' and entry['name'] == 'Item']

        def response(tool, request):
            if tool == 'ide_call_hierarchy':
                return {'element': {'file': 'Probe.java', 'line': 2}, 'calls': [
                    {'file': 'Probe.java', 'line': 6, 'children': []},
                    {'file': 'Probe.java', 'line': 7, 'children': []}]}
            self.assertEqual(tool, 'ide_find_references')
            line = request['line']
            return {'resolvedSymbol': {'kind': 'class' if line == 1 else 'constructor', 'name': 'Item',
                                      'file': 'Probe.java', 'line': line},
                    'usages': usages, 'totalIsExact': True}

        self.oracle.call.side_effect = response
        result = self.check_name('Item')
        self.assertEqual(result['verdict'], 'pass', (result['error'], result['diff_json']))
        self.assertEqual(json.loads(result['expected_json'])['items'], [['Probe.java', 7, 'correct']])

    def test_constructor_declaration_reference_classifies_implicit_super_call(self):
        (self.root / 'Probe.java').write_text('class Parent {\n Parent() {}\n}\n'
            'class Probe extends Parent {\n Probe() {}\n Probe(int value) { this(); }\n}\n')
        self.fixture.text_cli('rebuild', '--force')
        self.plan()
        constructor = next(entry for entry in self.fixture.structure('Probe.java')
                           if entry['kind'] == 'constructor' and entry['line'] == 5)
        reference_line = 5
        def response(tool, request):
            if tool == 'ide_call_hierarchy':
                return {'element': {'file': 'Probe.java', 'line': 2}, 'calls': []}
            return {'resolvedSymbol': {'kind': 'constructor', 'name': 'Parent',
                                      'file': 'Probe.java', 'line': 2},
                    'usages': [{'file': 'Probe.java', 'line': reference_line, 'column': constructor['column'],
                                'type': 'REFERENCE'}], 'totalIsExact': True, 'hasMore': False}
        self.oracle.call.side_effect = response
        result = self.check_name('Parent')
        self.assertEqual(result['verdict'], 'pass', result['error'])
        self.assertEqual(json.loads(result['expected_json'])['items'], [['Probe.java', 5, 'Probe']])
        with patch.object(contracts, 'native_callers', return_value=set()):
            self.assertEqual(self.check_name('Parent')['verdict'], 'fail')
        # A this()-delegating constructor does not independently call super().
        # A contradictory declaration reference cannot become empty truth.
        reference_line = 6
        self.assertEqual(self.check_name('Parent')['verdict'], 'unsupported')

    def test_ordinary_method_field_initializers_and_recursion_supplement_hierarchy(self):
        (self.root / 'Probe.java').write_text('class Probe {\n'
            ' static int leaf(int depth) { return depth == 0 ? 1 : leaf(depth - 1); }\n'
            ' int value = leaf(0);\n'
            ' java.util.function.IntUnaryOperator callback = Probe::leaf;\n}\n')
        self.fixture.text_cli('rebuild', '--force')
        self.plan()
        entries = self.fixture.structure('Probe.java')
        usages = [entry for entry in entries if entry.get('usage_kind') in {'call', 'method_reference'}]
        def response(tool, request):
            if tool == 'ide_call_hierarchy':
                return {'element': {'file': 'Probe.java', 'line': 2}, 'calls': []}
            self.assertEqual(tool, 'ide_find_references')
            return {'resolvedSymbol': {'kind': 'method', 'name': 'leaf', 'file': 'Probe.java', 'line': 2},
                    'usages': [{'file': 'Probe.java', 'line': entry['line'], 'column': entry['column'],
                                'type': 'REFERENCE'} for entry in usages],
                    'totalIsExact': True, 'hasMore': False}
        self.oracle.call.side_effect = response
        result = self.check_name('leaf')
        self.assertEqual(result['verdict'], 'pass', result['error'])
        self.assertEqual(json.loads(result['expected_json'])['items'],
                         [['Probe.java', 2, 'leaf'], ['Probe.java', 3, 'value'], ['Probe.java', 4, 'callback']])
        self.assertIn('supplements hierarchy', json.loads(result['expected_json'])['source'])
        # Successful reference normalization must still detect native omissions.
        with patch.object(contracts, 'native_callers', return_value=set()):
            self.assertEqual(self.check_name('leaf')['verdict'], 'fail')

    def test_exact_references_recover_an_ordinary_caller_omitted_from_hierarchy(self):
        (self.root / 'Probe.java').write_text('class Target {\n'
            ' int leaf() { return 1; }\n'
            '}\n'
            'class Use {\n'
            ' int missing(Target value) { return value.leaf(); }\n'
            ' int external(other.Target value) { return value.leaf(); }\n'
            '}\n')
        self.fixture.text_cli('rebuild', '--force')
        self.plan()
        site = next(entry for entry in self.fixture.structure('Probe.java')
                    if entry.get('usage_kind') == 'call' and entry['name'] == 'leaf'
                    and entry['line'] == 5)

        def response(tool, request):
            if tool == 'ide_call_hierarchy':
                return {'element': {'file': 'Probe.java', 'line': 2}, 'calls': []}
            if tool == 'ide_find_definition':
                return {'file': 'library.jar!/other/Target.java', 'line': 3, 'column': 6,
                        'symbolName': 'leaf'}
            self.assertEqual(tool, 'ide_find_references')
            return {'resolvedSymbol': {'kind': 'method', 'name': 'leaf', 'file': 'Probe.java', 'line': 2},
                    'usages': [{'file': 'Probe.java', 'line': site['line'], 'column': site['column'],
                                'type': 'REFERENCE'}],
                    'totalIsExact': True}

        self.oracle.call.side_effect = response
        result = self.check_name('leaf')
        self.assertEqual(result['verdict'], 'pass', (result['error'], result['diff_json']))
        self.assertEqual(json.loads(result['expected_json'])['items'], [['Probe.java', 5, 'missing']])
        with patch.object(contracts, 'native_callers', return_value=set()):
            self.assertEqual(self.check_name('leaf')['verdict'], 'fail')

    def test_javac_method_positions_bind_overloads_and_record_accessors_across_files(self):
        package = self.root / 'sample'
        package.mkdir(exist_ok=True)
        (package / 'Item.java').write_text('''package sample;
public record Item(int count) {
    public int scale(int value) { return value * 2; }
    public int scale(String value) { return value.length(); }
}
''')
        (self.root / 'Client.java').write_text('''import sample.Item;
import java.util.function.IntUnaryOperator;
class Client {
    int call(Item item) { return item.scale(1) + item.count(); }
    IntUnaryOperator reference(Item item) { return item::scale; }
    int unresolved(Missing item) { return item.scale(1); }
}
''')
        entries = self.fixture.structure('Client.java')
        sites = {(e['line'], e['column']) for e in entries if e.get('name') in {'scale', 'count'}
                 and e.get('usage_kind') in {'call', 'method_reference'}}
        self.assertEqual(len(sites), 4)
        with self.state:
            self.state.execute("INSERT INTO metadata VALUES ('jdk_fingerprint','test')")
        server = structure_server(self.fixture.database.parent)
        with patch.object(server, 'source_methods', return_value=None):
            self.assertEqual(self.fixture.javac_source_methods('Client.java', sites), [])
        self.assertEqual(self.state.execute('SELECT count(*) FROM java_call_attribution').fetchone()[0], 0)
        bindings = self.fixture.javac_source_methods('Client.java', sites)
        self.assertEqual([(b['line'], b['name'], b['first'][0]) for b in bindings],
                         [(4, 'scale', 3), (4, 'count', 2), (5, 'scale', 3)])
        self.assertTrue(all(b['file'] == (package / 'Item.java').as_uri() for b in bindings))
        with patch.object(server, 'source_methods', side_effect=AssertionError('unexpected compiler rerun')):
            self.assertEqual(self.fixture.javac_source_methods('Client.java', sites), bindings)
            subset = {(bindings[1]['line'], bindings[1]['column'])}
            self.assertEqual(self.fixture.javac_source_methods('Client.java', subset), [bindings[1]])
        with self.state:
            self.state.execute('DELETE FROM java_call_attribution')
        with patch.object(server, 'source_methods', side_effect=[None, [bindings[1]]]) as attribute:
            self.assertEqual(self.fixture.javac_source_methods('Client.java', subset), [bindings[1]])
            self.assertEqual([len(call.args[1]) for call in attribute.call_args_list], [4, 1])
        self.assertEqual(self.state.execute('SELECT count(*) FROM java_call_attribution').fetchone()[0], 1)
        with patch.object(server, 'source_methods', side_effect=AssertionError('unexpected compiler rerun')):
            self.assertEqual(self.fixture.javac_source_methods('Client.java', subset), [bindings[1]])
        with patch.object(server, 'source_methods', return_value=bindings) as attribute:
            self.assertEqual(self.fixture.javac_source_methods('Client.java', sites), bindings)
            attribute.assert_called_once()

    def test_javac_accepts_identical_external_import_copies(self):
        source = self.root / 'Probe.java'
        source.write_text('import dep.External;\n'
                          'class Probe { void leaf() {} void test(External value) { leaf(); } }\n')
        roots = [self.directory / name for name in ('dependency', 'dependency-mirror')]
        for root in roots:
            (root / 'dep').mkdir(parents=True)
            (root / 'dep/External.java').write_text('package dep; public class External {}\n')
        with self.state:
            self.state.execute('INSERT INTO metadata VALUES (?,?)',
                               ('java_dependency_sources', canonical_json([[str(root), 'test'] for root in roots])))
        site = next(entry for entry in self.fixture.structure('Probe.java')
                    if entry.get('usage_kind') == 'call')
        positions = {(site['line'], site['column'])}
        bindings = self.fixture.javac_source_methods('Probe.java', positions)
        self.assertEqual([binding['name'] for binding in bindings], ['leaf'])

        (roots[1] / 'dep/External.java').write_text('package dep; public interface External {}\n')
        self.assertEqual(self.fixture.javac_source_methods('Probe.java', positions), [])

    def test_javac_attribution_recognizes_jdk_system_modules(self):
        source = self.root / 'Probe.java'
        source.write_text('import com.sun.net.httpserver.HttpServer;\n'
                          'class Probe { void test(HttpServer server) { server.createContext("/"); } }\n')
        site = next(entry for entry in self.fixture.structure('Probe.java')
                    if entry.get('usage_kind') == 'call')
        line, column = site['line'], site['column']
        self.assertEqual(self.fixture.javac_source_methods('Probe.java', {(line, column)}), [
            {'line': line, 'column': column, 'name': 'createContext', 'platform_module': 'jdk.httpserver'},
        ])

    def test_sparse_javac_attribution_skips_large_unrequested_batch(self):
        source = self.root / 'Probe.java'
        calls = '\n'.join('valid();' for _ in range(300))
        source.write_text('class Probe { void valid() {} void test() {\n' + calls + '\n} }\n')
        server = structure_server(self.fixture.database.parent)
        with self.state:
            self.state.execute("INSERT INTO metadata VALUES ('jdk_fingerprint','test')")
        requested = {(2, 1)}
        with patch.object(server, 'source_methods', wraps=server.source_methods) as attribute:
            bindings = self.fixture.javac_source_methods('Probe.java', requested)
            self.assertEqual(len(bindings), 1)
            self.assertEqual(attribute.call_args.args[1], sorted(requested))
            attribute.assert_called_once()
        with patch.object(server, 'source_methods', side_effect=AssertionError('unexpected compiler rerun')):
            self.assertEqual(self.fixture.javac_source_methods('Probe.java', requested), bindings)

    def test_javac_method_attribution_reuses_a_bounded_batch_across_names(self):
        source = self.root / 'Probe.java'
        calls = '\n'.join('alpha(); beta();' for _ in range(32))
        source.write_text('class Probe { void alpha() {} void beta() {} void test() {\n' + calls + '\n} }\n')
        with self.state:
            self.state.execute("INSERT INTO metadata VALUES ('jdk_fingerprint','test')")
        server = structure_server(self.fixture.database.parent)
        with patch.object(server, 'source_methods', wraps=server.source_methods) as attribute:
            self.assertEqual(self.fixture.javac_source_methods('Probe.java', {(2, 1)})[0]['name'], 'alpha')
            self.assertEqual(self.fixture.javac_source_methods('Probe.java', {(2, 10)})[0]['name'], 'beta')
            attribute.assert_called_once()

    def test_javac_constructor_attribution_reuses_a_bounded_batch_across_names(self):
        source = self.root / 'Probe.java'
        calls = '\n'.join('new Alpha(); new Beta();' for _ in range(32))
        source.write_text('class Probe { void test() {\n' + calls + '\n} }\n'
                          'class Alpha { Alpha() {} } class Beta { Beta() {} }')
        with self.state:
            self.state.execute("INSERT INTO metadata VALUES ('jdk_fingerprint','test')")
        entries = self.fixture.structure('Probe.java')
        sites = {entry['name']: (entry['line'], entry['column']) for entry in entries
                 if entry.get('usage_kind') == 'constructor_call'}
        server = structure_server(self.fixture.database.parent)
        with patch.object(server, 'source_constructors', wraps=server.source_constructors) as attribute:
            first = self.fixture.javac_source_constructors('Probe.java', {sites['Alpha']})
            second = self.fixture.javac_source_constructors('Probe.java', {sites['Beta']})
        self.assertEqual([binding['name'] for binding in first + second], ['Alpha', 'Beta'])
        attribute.assert_called_once()
        self.assertGreaterEqual(len(attribute.call_args.args[1]), 64)

    def test_javac_worker_resolves_each_source_snapshot_and_recovers_after_exit(self):
        source = self.root / 'Probe.java'
        server = structure_server(self.fixture.database.parent)
        bindings = []
        for owner in ('Alpha', 'LongerOwner'):
            source.write_text(f'class Probe {{ void run() {{ {owner}.call(); }} }}\n'
                              f'class {owner} {{ static void call() {{}} }}\n')
            document = server.read(source, document=True)
            sites = [(entry['line'], entry['column']) for entry in document['entries']
                     if entry.get('usage_kind') == 'call']
            result = server.source_methods(source, sites, [self.root])
            self.assertEqual(len(result), 1)
            bindings.append(result)
        worker = server.source_worker
        self.assertEqual(server.worker_requests, 2)
        self.assertNotEqual(*bindings)
        worker.kill()
        worker.wait()
        self.assertEqual(server.source_methods(source, sites, [self.root]), bindings[-1])
        self.assertEqual(server.source_methods(source, sites, [self.root]), bindings[-1])
        self.assertIsNot(server.source_worker, worker)

    def test_javac_retries_unbound_sites_with_transitive_model_source_roots(self):
        api = self.root / 'api'
        model = self.root / 'model'
        (api / 'factory').mkdir(parents=True)
        (model / 'values').mkdir(parents=True)
        (api / 'factory' / 'Items.java').write_text(
            'package factory; public class Items { public static values.Item get() { return null; } }'
        )
        declaration = model / 'values' / 'Item.java'
        declaration.write_text('package values; public record Item(int leaf, int other) {}')
        (self.root / 'caller').mkdir()
        (self.root / 'caller' / 'Client.java').write_text(
            'package caller; import factory.Items; class Client { '
            'int read() { return Items.get().leaf() + Items.get().other(); } }'
        )
        with self.state:
            self.state.execute("INSERT INTO metadata VALUES ('jdk_fingerprint','test')")
            self.state.execute("INSERT INTO metadata VALUES ('java_model_source_roots',?)",
                               (json.dumps([str(api), str(model)]),))
        entries = self.fixture.structure('caller/Client.java')
        sites = {(entry['line'], entry['column']) for entry in entries if entry.get('name') == 'leaf'}
        other = {(entry['line'], entry['column']) for entry in entries if entry.get('name') == 'other'}
        self.assertEqual(len(sites), 1)
        server = structure_server(self.fixture.database.parent)
        with patch.object(server, 'source_methods', wraps=server.source_methods) as attribute:
            bindings = self.fixture.javac_source_methods('caller/Client.java', sites)
            self.assertEqual([(binding['file'], binding['name']) for binding in bindings],
                             [(declaration.as_uri(), 'leaf')])
            self.assertEqual(attribute.call_count, 2)
            self.assertEqual(len(attribute.call_args.args[1]), 4)
        with patch.object(server, 'source_methods', side_effect=AssertionError('unexpected compiler rerun')):
            self.assertEqual(self.fixture.javac_source_methods('caller/Client.java', sites), bindings)
            second = self.fixture.javac_source_methods('caller/Client.java', other)
            self.assertEqual([(binding['file'], binding['name']) for binding in second],
                             [(declaration.as_uri(), 'other')])

    def test_delombok_method_binding_maps_only_unchanged_source_declarations(self):
        dependency = self.root / 'dep'
        dependency.mkdir()
        original = dependency / 'Target.java'
        original.write_text('package dep; public class Target {\n'
                            ' public int leaf() { return 1; }\n'
                            ' public int changed() { return 1; }\n}\n')
        caller = self.root / 'Probe.java'
        caller.write_text('import dep.Target; interface Marker {} class Probe implements Marker { '
                          'int use(Target value) { return value.generated().leaf() + value.changed(); } }')
        server = structure_server(self.fixture.database.parent)
        positions = {(entry['line'], entry['column']) for entry in server.read(caller)
                     if entry['name'] in {'leaf', 'changed'}}
        run = subprocess.run

        def fake_lombok(command, **kwargs):
            if command[1:3] != ['-jar', str(self.root / 'lombok.jar')]:
                return run(command, **kwargs)
            kwargs['stdout'].write(b'package dep; public class Target {\n'
                                   b' public Target generated() { return this; }\n'
                                   b' public int leaf() { return 1; }\n'
                                   b' public int changed() { return 2; }\n}\n')
            return subprocess.CompletedProcess(command, 0)

        with patch('java_structure.subprocess.run', side_effect=fake_lombok):
            result = server.delombok_source_methods(caller, positions, [self.root], [original],
                                                    lombok=str(self.root / 'lombok.jar'), classpath=())
        anchor = next(entry for entry in server.read(original) if entry['name'] == 'leaf')
        self.assertEqual([(entry['name'], entry['file'], entry['first']) for entry in result],
                         [('leaf', original.as_uri(), [anchor['line'], anchor['column']])])

    def test_lombok_fallback_attributes_only_missing_positions_and_pins_cache(self):
        source = self.root / 'Probe.java'
        source.write_text('class Probe { void read() { ordinary(); generated(); } }')
        jar = self.root / 'lombok.jar'
        jar.write_bytes(b'processor identity for mocked compiler')
        self.fixture.lombok = lombok_snapshot(jar)
        with self.state:
            self.state.execute("INSERT INTO metadata VALUES ('jdk_fingerprint','test')")
        sites = {(e['line'], e['column']) for e in self.fixture.structure('Probe.java')
                 if e.get('usage_kind') == 'call'}
        first, second = sorted(sites)
        plain, generated = [{'line': line, 'column': column} for line, column in (first, second)]
        server = structure_server(self.fixture.database.parent)
        with patch.object(server, 'source_methods', side_effect=[[plain], [generated]]) as attribute:
            self.assertEqual(self.fixture.javac_source_methods('Probe.java', sites), [plain, generated])
            self.assertEqual(attribute.call_count, 2)
            self.assertEqual(attribute.call_args.args[1], [second])
            self.assertEqual(attribute.call_args.kwargs, {'lombok': str(jar)})
        with patch.object(server, 'source_methods', side_effect=AssertionError('unexpected compiler rerun')):
            self.assertEqual(self.fixture.javac_source_methods('Probe.java', sites), [plain, generated])
        jar.write_bytes(b'processor changed')
        with self.assertRaisesRegex(ToolError, 'Lombok processor changed'):
            self.fixture.javac_source_methods('Probe.java', sites)

    def test_lombok_fallback_explicitly_compiles_imported_annotated_source(self):
        dependency = self.root / 'model'
        dependency.mkdir()
        owner = dependency / 'Entry.java'
        owner.write_text('package model; import lombok.With; public record Entry(@With int n) {}')
        (dependency / 'Other.java').write_text('package model; public class Other {}')
        source = self.root / 'Probe.java'
        source.write_text(
            'import model.Entry; import model.Other; '
            'class Probe { void read(Entry entry) { entry.withN(1); } }'
        )
        jar = self.root / 'lombok.jar'
        jar.write_bytes(b'processor identity for mocked compiler')
        self.fixture.lombok = lombok_snapshot(jar)
        sites = {(e['line'], e['column']) for e in self.fixture.structure('Probe.java')
                 if e.get('usage_kind') == 'call'}
        binding = dict(zip(('line', 'column'), next(iter(sites))))
        server = structure_server(self.fixture.database.parent)
        with patch.object(server, 'source_methods', side_effect=[[], [], [binding]]) as attribute:
            self.assertEqual(self.fixture.javac_source_methods('Probe.java', sites), [binding])
            self.assertEqual(attribute.call_count, 3)
            self.assertEqual(attribute.call_args.kwargs,
                             {'lombok': str(jar), 'processor_sources': [owner]})

    def test_lombok_fallback_explicitly_compiles_referenced_same_package_source(self):
        main_root = self.root / 'main'
        package = main_root / 'model'
        package.mkdir(parents=True)
        owner = package / 'Entry.java'
        owner.write_text('package model; import lombok.With; public record Entry(@With int n) {}')
        (package / 'Unused.java').write_text('package model; import lombok.With; record Unused(@With int n) {}')
        source = self.root / 'test/model/Probe.java'
        source.parent.mkdir(parents=True)
        source.write_text('package model; class Probe { void read(Entry entry) { entry.withN(1); } }')
        jar = self.root / 'lombok.jar'
        jar.write_bytes(b'processor identity for mocked compiler')
        self.fixture.lombok = lombok_snapshot(jar)
        with self.state:
            self.state.execute('INSERT INTO metadata VALUES (?,?)',
                               ('java_model_source_roots', canonical_json([str(main_root)])))
        sites = {(e['line'], e['column']) for e in self.fixture.structure('test/model/Probe.java')
                 if e.get('usage_kind') == 'call'}
        binding = dict(zip(('line', 'column'), next(iter(sites))))
        server = structure_server(self.fixture.database.parent)
        with patch.object(server, 'source_methods', side_effect=[[], [], [binding]]) as attribute:
            self.assertEqual(self.fixture.javac_source_methods('test/model/Probe.java', sites), [binding])
            self.assertEqual(attribute.call_args.kwargs,
                             {'lombok': str(jar), 'processor_sources': [owner]})

    def test_javac_classpath_resolves_binary_return_type_and_pins_cache(self):
        dependency = self.root / 'BinaryType.java'
        dependency.write_text('package deps; public class BinaryType {}')
        classes = self.root / 'classes'
        subprocess.run(['javac', '-d', str(classes), str(dependency)], check=True, capture_output=True)
        jar = self.root / 'dependency.jar'
        with ZipFile(jar, 'w') as archive:
            archive.write(classes / 'deps/BinaryType.class', 'deps/BinaryType.class')
        source = self.root / 'Probe.java'
        source.write_text(
            'import deps.BinaryType; class Probe { BinaryType get() { return null; } '
            'void read() { get(); } }'
        )
        sites = {(e['line'], e['column']) for e in self.fixture.structure('Probe.java')
                 if e.get('usage_kind') == 'call'}
        with self.state:
            self.state.execute("INSERT INTO metadata VALUES ('jdk_fingerprint','test')")
        self.assertEqual(self.fixture.javac_source_methods('Probe.java', sites), [])
        self.fixture.java_classpath = java_classpath_snapshot([jar])
        bindings = self.fixture.javac_source_methods('Probe.java', sites)
        self.assertEqual([binding['name'] for binding in bindings], ['get'])
        server = structure_server(self.fixture.database.parent)
        with patch.object(server, 'source_methods', side_effect=AssertionError('unexpected compiler rerun')):
            self.assertEqual(self.fixture.javac_source_methods('Probe.java', sites), bindings)
        with jar.open('ab') as stream:
            stream.write(b'changed')
        with self.assertRaisesRegex(ToolError, 'Java classpath changed'):
            self.fixture.javac_source_methods('Probe.java', sites)

    def test_javac_this_binding_resolves_overload_with_binary_argument(self):
        dependency = self.root / 'BinaryType.java'
        dependency.write_text('package deps; public class BinaryType {}')
        classes = self.root / 'classes'
        subprocess.run(['javac', '-d', str(classes), str(dependency)], check=True, capture_output=True)
        jar = self.root / 'dependency.jar'
        with ZipFile(jar, 'w') as archive:
            archive.write(classes / 'deps/BinaryType.class', 'deps/BinaryType.class')
        (self.root / 'Probe.java').write_text(
            'import deps.BinaryType;\n'
            'class Probe {\n'
            ' Probe() { this(new BinaryType()); }\n'
            ' Probe(BinaryType value) {}\n'
            ' Probe(String value) {}\n'
            '}\n'
        )
        self.assertIsNone(self.fixture.javac_this_constructor('Probe.java', 3, 12))
        self.fixture.java_classpath = java_classpath_snapshot([jar])
        binding = self.fixture.javac_this_constructor('Probe.java', 3, 12)
        self.assertIsNotNone(binding)
        self.assertEqual(binding['first'][0], 4)

    def test_javac_reports_methods_loaded_from_explicit_classpath_archives(self):
        dependency = self.directory / 'BinaryType.java'
        dependency.write_text('package deps; public class BinaryType { public int value() { return 1; } }')
        classes = self.directory / 'classes'
        subprocess.run(['javac', '-d', str(classes), str(dependency)], check=True, capture_output=True)
        jar = self.directory / 'dependency.jar'
        with ZipFile(jar, 'w') as archive:
            archive.write(classes / 'deps/BinaryType.class', 'deps/BinaryType.class')
        (self.root / 'Probe.java').write_text(
            'import deps.BinaryType; class Probe { int read(BinaryType value) { return value.value(); } }'
        )
        entries = self.fixture.structure('Probe.java')
        sites = {(e['line'], e['column']) for e in entries if e.get('usage_kind') == 'call'}
        self.assertEqual(self.fixture.javac_source_methods('Probe.java', sites), [])
        self.fixture.java_classpath = java_classpath_snapshot([jar])
        bindings = self.fixture.javac_source_methods('Probe.java', sites)
        self.assertEqual(len(bindings), 1)
        self.assertEqual(bindings[0]['name'], 'value')
        self.assertEqual(bindings[0]['binary_owner'], 'deps.BinaryType')
        self.assertEqual(bindings[0]['classpath_archive'], jar.resolve().as_uri())

    def test_javac_diagnostic_limit_does_not_produce_empty_attribution(self):
        source = self.root / 'Probe.java'
        source.write_text('class Probe { void call() { missing(0); } }\n')
        server = structure_server(self.fixture.database.parent)
        self.assertEqual(server.source_methods(source, {(1, 29)}, [self.root]), [])
        methods = '\n'.join(f'void broken{i}() {{ ' + 'missing(0); ' * 100 + '}'
                            for i in range(201))
        source.write_text('class Probe { void call() { missing(0); }\n' + methods + '\n}\n')
        self.assertIsNone(server.source_methods(source, {(1, 29)}, [self.root]))

    def test_javac_outer_fields_require_resolved_intervening_hierarchy(self):
        source = self.root / 'Probe.java'
        source.write_text('''class Service {
    int action() { return 1; }
}
class Outer {
    Service service;
    class Nested extends MissingParent {
        int implicit() { return service.action(); }
        int explicit() { return Outer.this.service.action(); }
    }
}
''')
        sites = {(e['line'], e['column']) for e in self.fixture.structure('Probe.java')
                 if e.get('name') == 'action' and e.get('usage_kind') == 'call'}
        self.assertEqual(len(sites), 2)
        bindings = self.fixture.javac_source_methods('Probe.java', sites)
        self.assertEqual([binding['line'] for binding in bindings], [8])
        (self.root / 'MissingParent.java').write_text('class MissingParent {}')
        bindings = self.fixture.javac_source_methods('Probe.java', sites)
        self.assertEqual([binding['line'] for binding in bindings], [7, 8])

    def test_method_positions_confirm_exact_targets_and_identify_enclosing_fallback(self):
        (self.root / 'Probe.java').write_text('class Target {\n'
            ' int leaf() { return 1; } int different() { return 0; }\n'
            '}\n'
            'class Use {\n'
            ' int caller(Target value) { return value.leaf(); }\n'
            '}\n')
        self.fixture.text_cli('rebuild', '--force')
        self.plan()
        entries = self.fixture.structure('Probe.java')
        declaration = next(entry for entry in entries if entry['kind'] == 'method' and entry['name'] == 'leaf')
        site = next(entry for entry in entries if entry.get('usage_kind') == 'call' and entry['name'] == 'leaf')
        target = dict(file='Probe.java', line=2, column=declaration['column'], symbolName='leaf')

        def response(tool, request):
            if tool == 'ide_call_hierarchy':
                return {'element': {'file': 'Probe.java', 'line': 2}, 'calls': []}
            if tool == 'ide_find_references':
                return {'resolvedSymbol': {'kind': 'method', 'name': 'leaf',
                                           'file': 'Probe.java', 'line': 2},
                        'usages': [], 'totalIsExact': True}
            self.assertEqual(tool, 'ide_find_definition')
            self.assertEqual((request['line'], request['column']), (site['line'], site['column']))
            return target

        self.oracle.call.side_effect = response
        result = self.check_name('leaf')
        self.assertEqual(result['verdict'], 'pass', result['error'])
        target = dict(file='Probe.java', line=5, column=6, symbolName='caller')
        attributed = self.check_name('leaf')
        self.assertEqual(attributed['verdict'], 'pass', attributed['error'])
        row = self.state.execute(
            'SELECT path,line,name,proof_json FROM call_hierarchy_method_proofs WHERE check_id=?',
            (attributed['id'],),
        ).fetchone()
        self.assertEqual(tuple(row)[:3], ('Probe.java', 5, 'caller'))
        proof = json.loads(row['proof_json'])
        self.assertEqual(proof['site'], ['Probe.java', site['line'], site['column']])
        self.assertEqual(proof['declaration'], ['Probe.java', 2, declaration['column']])
        self.assertEqual(proof['javac_binding']['name'], 'leaf')
        with patch.object(contracts, 'native_callers', return_value=set()):
            lost = self.check_name('leaf')
        self.assertEqual(lost['verdict'], 'fail', lost['error'])
        with patch.object(self.fixture, 'javac_source_methods', return_value=[]):
            result = self.check_name('leaf')
        self.assertEqual(result['verdict'], 'unsupported')
        self.assertIn('enclosing callers', result['error'])
        target = dict(file='Probe.java', line=site['line'], column=site['column'], symbolName='leaf')
        with patch.object(self.fixture, 'javac_source_methods', return_value=[]):
            result = self.check_name('leaf')
        self.assertEqual(result['verdict'], 'unsupported')
        self.assertIn('non-callable locations', result['error'])
        different = next(entry for entry in entries if entry['kind'] == 'method' and entry['name'] == 'different')
        target = dict(file='Probe.java', line=different['line'], column=different['column'], symbolName='different')
        self.assertEqual(self.check_name('leaf')['verdict'], 'fail')

    def test_method_position_does_not_invent_recursion_from_enclosing_declaration(self):
        (self.root / 'Probe.java').write_text(
            'class Probe {\n String strip(String value) { return value.strip(); }\n}\n')
        (self.root / 'Other.java').write_text(
            'class Other {\n String strip() { return ""; }\n}\n')
        self.fixture.text_cli('rebuild', '--force')
        self.plan()
        declaration = next(entry for entry in self.fixture.structure('Probe.java')
                           if entry['kind'] == 'method' and entry['name'] == 'strip')

        def response(tool, request):
            if tool == 'ide_call_hierarchy':
                return {'element': {'file': request['file'], 'line': 2}, 'calls': []}
            if tool == 'ide_find_references':
                return {'resolvedSymbol': {'kind': 'method', 'name': 'strip',
                                           'file': request['file'], 'line': 2},
                        'usages': [], 'totalIsExact': True}
            self.assertEqual(tool, 'ide_find_definition')
            return {'file': 'Probe.java', 'line': 2, 'column': declaration['column'],
                    'symbolName': 'strip'}

        self.oracle.call.side_effect = response
        result = self.check_name('strip')
        self.assertEqual(result['verdict'], 'pass', result['error'])
        with patch.object(contracts, 'native_callers', return_value={('Probe.java', 2, 'strip')}):
            invented = self.check_name('strip')
        self.assertEqual(invented['verdict'], 'fail', invented['error'])
        with patch.object(self.fixture, 'javac_source_methods', return_value=[]):
            result = self.check_name('strip')
        self.assertEqual(result['verdict'], 'unsupported')
        self.assertIn('recursive caller coverage', result['error'])

        dependency = self.directory / 'dependency'
        (dependency / 'library').mkdir(parents=True)
        (dependency / 'library/Outside.java').write_text(
            'package library; public class Outside { public String strip() { return ""; } }\n')
        (self.root / 'Probe.java').write_text(
            'import library.Outside; class Probe {\n String strip(Outside value) { return value.strip(); }\n}\n')
        self.state.execute('INSERT INTO metadata VALUES (?,?)',
                           ('java_dependency_sources', json.dumps([[str(dependency), 'fixture']])))
        self.fixture.text_cli('rebuild', '--force')
        self.plan()
        with patch.object(contracts, 'native_callers', return_value=set()):
            result = self.check_name('strip')
        self.assertEqual(result['verdict'], 'pass', result['error'])
        with patch.object(contracts, 'native_callers', return_value={('Probe.java', 2, 'strip')}):
            invented = self.check_name('strip')
        self.assertEqual(invented['verdict'], 'fail', invented['error'])

    def test_override_uses_positional_evidence_when_incoming_queries_omit_the_caller(self):
        (self.root / 'Probe.java').write_text(
            'class Probe {\n'
            ' @Override public String toString() { return ""; }\n'
            ' String caller(Probe probe) { return probe.toString(); }\n'
            '}\n')
        self.fixture.text_cli('rebuild', '--force')
        self.plan()
        entries = self.fixture.structure('Probe.java')
        declaration = next(entry for entry in entries if entry['kind'] == 'method' and entry['name'] == 'toString')
        site = next(entry for entry in entries if entry.get('usage_kind') == 'call' and entry['name'] == 'toString')

        def response(tool, request):
            if tool == 'ide_call_hierarchy':
                return {'element': {'file': 'Probe.java', 'line': 2}, 'calls': []}
            if tool == 'ide_find_references':
                return {'resolvedSymbol': {'kind': 'method', 'name': 'toString',
                                           'file': 'Probe.java', 'line': 2},
                        'usages': [], 'totalIsExact': True}
            self.assertEqual(tool, 'ide_find_definition')
            self.assertEqual((request['line'], request['column']), (site['line'], site['column']))
            return dict(file='Probe.java', line=2, column=declaration['column'], symbolName='toString')

        self.oracle.call.side_effect = response
        result = self.check_name('toString')
        self.assertEqual(result['verdict'], 'pass', result['error'])
        self.assertEqual(json.loads(result['expected_json'])['items'], [['Probe.java', 3, 'caller']])

    def test_enum_constants_are_constructor_calls_with_constant_owners(self):
        (self.root / 'Probe.java').write_text('enum Probe {\n'
            ' FIRST("one"),\n SECOND("two");\n Probe(String value) {}\n}\n')
        self.fixture.text_cli('rebuild', '--force')
        self.plan()
        entries = self.fixture.structure('Probe.java')
        usages = [entry for entry in entries if entry.get('usage_kind') == 'constructor_call']
        self.assertEqual([(entry['name'], entry['line']) for entry in usages], [('Probe', 2), ('Probe', 3)])
        self.assertTrue(all(entry.get('implicit') is True for entry in usages))
        incoming = True
        exact_definition = True

        def response(tool, request):
            if tool == 'ide_call_hierarchy':
                return {'element': {'file': 'Probe.java', 'line': 4}, 'calls': []}
            if tool == 'ide_find_definition':
                if request.get('symbol') == 'Probe':
                    return {'file': 'Probe.java', 'line': 1, 'symbolName': 'Probe'}
                constant = next(entry for entry in entries if entry['kind'] == 'constant'
                                and (entry['line'], entry['column']) == (request['line'], request['column']))
                return {'file': 'Probe.java', 'line': constant['line'], 'column': constant['column'],
                        'symbolName': constant['name'], 'stale': not exact_definition}
            return {'resolvedSymbol': {'kind': 'constructor', 'name': 'Probe', 'file': 'Probe.java', 'line': 4},
                    'usages': [{'file': 'Probe.java', 'line': entry['line'], 'column': entry['column'],
                                'type': 'REFERENCE'} for entry in usages] if incoming else [],
                    'totalIsExact': True, 'hasMore': False}
        self.oracle.call.side_effect = response
        for incoming in (True, False):
            with self.subTest(incoming=incoming):
                result = self.check_name('Probe')
                self.assertEqual(result['verdict'], 'pass', (result['error'], result['diff_json']))
                self.assertEqual(json.loads(result['expected_json'])['items'],
                                 [['Probe.java', 2, 'FIRST'], ['Probe.java', 3, 'SECOND']])
        exact_definition = False
        with patch.object(contracts, 'native_callers', return_value=set()):
            result = self.check_name('Probe')
            self.assertEqual(result['verdict'], 'unsupported')
            self.assertIn('positional evidence', result['error'])

    def test_generated_getter_reference_cannot_call_a_different_source_overload(self):
        (self.root / 'Probe.java').write_text('import lombok.Getter;\n'
            'import java.util.function.ToIntFunction;\n'
            '@Getter class Probe {\n private int value;\n'
            ' int getValue(int left, int right) { return left + right; }\n'
            ' int direct() { return getValue(1, 2); }\n}\n'
            'enum Use {\n GET(Probe::getValue);\n'
            ' Use(ToIntFunction<Probe> callback) {}\n}\n')
        self.fixture.text_cli('rebuild', '--force')
        self.plan()
        def response(tool, request):
            if tool == 'ide_call_hierarchy':
                return {'element': {'file': 'Probe.java', 'line': 5},
                        'calls': [{'file': 'Probe.java', 'line': 6, 'children': []}]}
            self.assertEqual(tool, 'ide_find_references')
            return {'resolvedSymbol': {'kind': 'method', 'name': 'getValue',
                                      'file': 'Probe.java', 'line': 5},
                    'usages': [{'file': 'Probe.java', 'line': 6, 'type': 'METHOD_CALL'}],
                    'totalIsExact': True, 'hasMore': False}
        self.oracle.call.side_effect = response
        result = self.check_name('getValue')
        self.assertEqual(result['verdict'], 'pass', result['error'])
        self.assertEqual(json.loads(result['actual_json'])['items'], [['Probe.java', 6, 'direct']])
        # This remains applicable even though its generated overload has no
        # independent source method anchor. Missing the real caller must fail.
        self.assertEqual(self.state.execute('SELECT status FROM coverage WHERE feature=?',
                                           (contracts.FEATURE,)).fetchone()[0], 'implemented')
        from unittest.mock import patch
        with patch.object(contracts, 'native_callers', return_value=set()):
            self.assertEqual(self.check_name('getValue')['verdict'], 'fail')

    def test_qualified_nested_type_reference_remains_an_applicable_caller(self):
        (self.root / 'Probe.java').write_text('import java.util.function.*;\n'
            'class Outer {\n static class Item { int leaf() { return 1; } }\n}\n'
            'enum Probe {\n GET(Outer.Item::leaf);\n'
            ' Probe(ToIntFunction<Outer.Item> callback) {}\n}\n')
        self.fixture.text_cli('rebuild', '--force')
        self.plan()
        def response(tool, request):
            if tool == 'ide_call_hierarchy':
                return {'element': {'file': 'Probe.java', 'line': 3},
                        'calls': []}
            self.assertEqual(tool, 'ide_find_references')
            return {'resolvedSymbol': {'kind': 'method', 'name': 'leaf',
                                      'file': 'Probe.java', 'line': 3},
                    'usages': [{'file': 'Probe.java', 'line': 6, 'type': 'METHOD_REFERENCE'}],
                    'totalIsExact': True, 'hasMore': False}
        self.oracle.call.side_effect = response
        result = self.check_name('leaf')
        self.assertEqual(result['verdict'], 'pass', result['error'])
        self.assertEqual(json.loads(result['actual_json'])['items'], [['Probe.java', 6, 'GET']])
        self.assertEqual(self.state.execute('SELECT status FROM coverage WHERE feature=?',
                                           (contracts.FEATURE,)).fetchone()[0], 'implemented')
        # A qualified type is applicable even when production drops its caller.
        from unittest.mock import patch
        with patch.object(contracts, 'native_callers', return_value=set()):
            self.assertEqual(self.check_name('leaf')['verdict'], 'fail')


if __name__ == '__main__':
    unittest.main()
