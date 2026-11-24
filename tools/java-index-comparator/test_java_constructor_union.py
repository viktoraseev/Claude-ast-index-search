"""Authored Java constructor unions retain uncertainty at individual overloads."""
import subprocess
import unittest

import test_call_tree_mcp_contracts as tree_tests


class JavaConstructorUnionTests(unittest.TestCase):
    def setUp(self):
        tree_tests.CallTreeMcpTests.setUp(self)

    def test_constructor_calls_in_enum_arguments_and_shared_field_declarations_keep_owners(self):
        source = self.root / 'Probe.java'
        source.write_text('''class Item {
    Item() {}
}
enum Probe {
    FIRST(new Item()), SECOND(new Item());
    Probe(Item item) {}
}
class Fields {
    Item first = new Item(), second = new Item();
    Object unrelated = new Object();
}
interface Slots { Item extra = new Item(); }
''')
        compiled = subprocess.run(['javac', '-d', str(self.directory / 'compiled'), str(source)],
                                  capture_output=True, timeout=30)
        self.assertEqual(compiled.returncode, 0, 'authored initializer fixture must compile')
        self.fixture.cli('rebuild', '--force')
        self.fixture.cli('graph', 'build')
        tree = self.fixture.cli('call-tree', 'Item', '--depth', '1', '--in-file', '.java')
        self.assertEqual(sorted((row['name'], row['line']) for row in tree['items']),
                         [('FIRST', 5), ('SECOND', 5), ('extra', 12), ('first', 9), ('second', 9)])
        for owner in ('Probe#FIRST', 'Probe#SECOND', 'Fields#first', 'Fields#second', 'Slots#extra'):
            edges = self.fixture.cli('graph', 'dependencies', owner)['items']
            self.assertTrue(any(row['other']['kind'] == 'function' and row['other']['name'] == 'Item'
                                for row in edges), owner)

    def test_unknown_overload_keeps_name_union_without_inventing_an_exact_edge(self):
        source = self.root / 'Probe.java'
        source.write_text('''class Probe {
    Probe(String text) { stringSeed(); }
    Probe(Throwable error) { errorSeed(); }
    static void stringSeed() {}
    static void errorSeed() {}
    static Probe create(String text) { return new Probe(text); }
    static Probe failure(Throwable error) { return new Probe(error); }
    static void unrelated() { new Object(); }
}
''')
        compiled = subprocess.run(['javac', '-d', str(self.directory / 'compiled'), str(source)],
                                  capture_output=True, timeout=30)
        self.assertEqual(compiled.returncode, 0, 'authored constructor fixture must compile')
        self.fixture.cli('rebuild', '--force')
        self.fixture.cli('graph', 'build')
        tree = self.fixture.cli('call-tree', 'Probe', '--depth', '1', '--in-file', '.java')
        self.assertEqual({row['name'] for row in tree['items']}, {'create', 'failure'})
        edges = self.fixture.cli('graph', 'dependencies', 'Probe.failure', '--include-ambiguous')['items']
        self.assertTrue(any(row['other']['kind'] == 'class' and row['confidence'] == 'scoped'
                            for row in edges), 'class dependency remains independently resolved')
        constructors = [row for row in edges if row['other']['kind'] == 'function']
        self.assertTrue(constructors, 'constructor candidates must survive uncertain overload binding')
        self.assertTrue(any(row['other']['line'] == 3 for row in constructors))
        self.assertFalse(any(row['other']['line'] == 2 and row['confidence'] != 'ambiguous'
                             for row in constructors), 'uncertainty is not an exact wrong-overload edge')
        tree = self.fixture.cli('call-tree', 'stringSeed', '--depth', '2', '--in-file', '.java')
        self.assertNotIn('failure', [row['name'] for row in tree['items'] if row['depth'] == 2])
        self.assertIn('create', [row['name'] for row in tree['items'] if row['depth'] == 2])

    def test_incompatible_constructor_candidates_do_not_become_a_name_union(self):
        source = self.root / 'Probe.java'
        valid = '''class Left {}
class Right {}
class Probe {
    Probe(Left value) {}
    Probe(Right value) {}
    static Probe accepted(Left value) { return new Probe(value); }
}
'''
        source.write_text(valid)
        compile_args = ['javac', '-d', str(self.directory / 'compiled'), str(source)]
        self.assertEqual(subprocess.run(compile_args, capture_output=True, timeout=30).returncode, 0)
        source.write_text(valid.replace('    static Probe accepted',
            '    static Probe rejected() { return new Probe("wrong"); }\n    static Probe accepted'))
        self.assertNotEqual(subprocess.run(compile_args, capture_output=True, timeout=30).returncode, 0)
        self.fixture.cli('rebuild', '--force')
        self.fixture.cli('graph', 'build')
        tree = self.fixture.cli('call-tree', 'Probe', '--depth', '1', '--in-file', '.java')
        self.assertEqual([row['name'] for row in tree['items']], ['accepted'])
        edges = self.fixture.cli('graph', 'dependencies', 'Probe.rejected', '--include-ambiguous')['items']
        self.assertFalse(any(row['other']['kind'] == 'function' for row in edges))
        self.assertTrue(any(row['other']['kind'] == 'class' and row['other']['name'] == 'Probe'
                            for row in edges))

    def test_implicit_super_calls_keep_constructor_owners_and_delegation_guards(self):
        source = self.root / 'Probe.java'
        source.write_text('''class Parent {
    Parent() {}
    Parent(int value) {}
}
class Probe extends Parent {
    Probe() {}
    Probe(int value) { this(); }
    Probe(String value) { super(1); }
}
''')
        compiled = subprocess.run(['javac', '-d', str(self.directory / 'compiled'), str(source)],
                                  capture_output=True, timeout=30)
        self.assertEqual(compiled.returncode, 0, 'authored implicit-super fixture must compile')
        self.fixture.cli('rebuild', '--force')
        self.fixture.cli('graph', 'build')
        tree = self.fixture.cli('call-tree', 'Parent', '--depth', '1', '--in-file', '.java')
        self.assertEqual({row['line'] for row in tree['items']}, {6, 8})
        implicit = self.fixture.cli('graph', 'dependencies', 'Probe#Probe')['items']
        self.assertTrue(any(row['subject']['line'] == 6
                            and row['other']['name'] == 'Parent' and row['other']['line'] == 2
                            and row['other']['kind'] == 'function' for row in implicit))


if __name__ == '__main__':
    unittest.main()
