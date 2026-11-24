"""Small javac-checked constructor regressions from the current repair batch."""
import subprocess
import unittest

import test_call_tree_mcp_contracts as tree_tests


class JavaConstructorDispatchTests(unittest.TestCase):
    setUp = tree_tests.CallTreeMcpTests.setUp

    def build(self, source):
        path = self.root / 'Probe.java'
        path.write_text(source)
        compiled = subprocess.run(['javac', '-d', str(self.directory / 'compiled'), str(path)],
                                  capture_output=True, timeout=30)
        self.assertEqual(compiled.returncode, 0, 'synthetic constructor source must compile')
        self.fixture.cli('rebuild', '--force')
        self.fixture.cli('graph', 'build')

    def callers(self, name):
        return self.fixture.cli('call-tree', name, '--depth', '1', '--in-file', '.java')['items']

    def test_same_named_subclass_delegates_to_qualified_parent_constructor(self):
        self.build('''class Base {
 static class Item { Item(String text, int size) {} }
}
class Probe {
 static class Item extends Base.Item {
  Item(String text, int size) { super(text, size); }
 }
 static Item create() { return new Item("ok", 1); }
}
''')
        self.assertEqual({row['line'] for row in self.callers('Item')}, {6, 8})
        edges = self.fixture.cli('graph', 'dependencies', 'Probe.Item#Item')['items']
        self.assertTrue(any(row['other']['line'] == 2 and row['other']['kind'] == 'function'
                            for row in edges))

    def test_constructor_instantiating_itself_keeps_the_recursive_edge(self):
        self.build('''class Probe {
 private Probe(int depth) {
  if (depth > 0) { Runnable nested = () -> new Probe(depth - 1); }
 }
 static Probe create() { return new Probe(2); }
}
''')
        self.assertEqual({row['line'] for row in self.callers('Probe')}, {2, 5})

    def test_qualified_generic_parents_keep_constructor_and_interface_links(self):
        self.build('''package fixture;
class Base {
 static class Item<T> { Item(T value) {} }
 interface Slot<T> {}
}
class Probe {
 static class Item extends fixture.Base.Item<String> implements fixture.Base.Slot<String> {
  Item(String value) { super(value); }
 }
 interface Alias extends fixture.Base.Slot<String> {}
}
''')
        self.assertEqual({row['line'] for row in self.callers('Item')}, {8})
        edges = self.fixture.cli('graph', 'dependencies', 'Probe.Item#Item')['items']
        self.assertTrue(any(row['other']['line'] == 3 and row['other']['kind'] == 'function'
                            for row in edges))
        inheritance = self.fixture.cli('query',
            "SELECT parent_name, kind FROM inheritance ORDER BY parent_name, kind")
        self.assertEqual(sorted((row['parent_name'], row['kind']) for row in inheritance['rows']),
                         [('Item', 'extends'), ('Slot', 'extends'), ('Slot', 'implements')])

    def test_record_overload_accepts_source_proven_argument_subtypes(self):
        self.build('''class Parent {}
class Child extends Parent {}
record Item(String value) {
 Item(Parent value) { this("parent"); }
}
class Probe {
 static Item use(Child value) { return new Item(value); }
 static Item canonical() { return new Item("canonical"); }
}
''')
        self.assertEqual({row['name'] for row in self.callers('Item')}, {'use'})
        edges = self.fixture.cli('graph', 'dependencies', 'Probe.use')['items']
        self.assertTrue(any(row['other']['line'] == 4 and row['other']['kind'] == 'function'
                            for row in edges))

    def test_multiple_same_line_creations_retain_each_constructor(self):
        self.build('''class Item {
 Item(String value) {}
 Item(int value) {}
}
class Probe {
 static void use() { new Item("one"); new Item(2); }
}
''')
        self.assertEqual({row['name'] for row in self.callers('Item')}, {'use'})
        edges = self.fixture.cli('graph', 'dependencies', 'Probe.use')['items']
        self.assertEqual({row['other']['line'] for row in edges if row['other']['kind'] == 'function'}, {2, 3})

    def test_class_and_anonymous_initializers_retain_source_owners(self):
        self.build('''class Item { Item() {} }
class Probe {
 static { new Item(); }
 { new Item(); }
 Object field = new Object() {{ Runnable action = () -> new Item(); }};
}
''')
        self.assertEqual({(row['name'], row['line']) for row in self.callers('Item')},
                         {('Probe', 2), ('field', 5)})

    def test_implicit_default_constructor_has_a_noncallable_class_owner(self):
        self.build('''class Parent { Parent() {} }
class Probe extends Parent {}
class Delegated extends Parent { Delegated() { super(); } }
class Unrelated {}
''')
        self.assertEqual({(row['name'], row['line']) for row in self.callers('Parent')},
                         {('Probe', 2), ('Delegated', 3)})

    def test_record_signature_does_not_leak_to_another_same_named_class(self):
        self.build('''class Left { record Item(int value) {} }
class Right { static class Item { Item(String value) {} } }
class Probe {
 static Right.Item create() { return new Right.Item(System.getProperty("fixture")); }
}
''')
        self.assertEqual({row['name'] for row in self.callers('Item')}, {'create'})
        edges = self.fixture.cli('graph', 'dependencies', 'Probe.create')['items']
        self.assertTrue(any(row['other']['line'] == 2 and row['other']['kind'] == 'function'
                            for row in edges))

    def test_record_overload_uses_the_declared_type_of_enum_constants(self):
        self.build('''enum Flag { READY }
record Item(String name, int value) {
 Item(String name, Flag value) { this(name, value.ordinal()); }
}
class Probe {
 static Item create() { return new Item("fixture", Flag.READY); }
 static Item canonical() { return new Item("fixture", 1); }
}
''')
        self.assertEqual({row['name'] for row in self.callers('Item')}, {'create'})


if __name__ == '__main__':
    unittest.main()
