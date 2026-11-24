"""Current-batch record constructors: canonical signatures compete with overloads."""
import unittest

import test_java_constructor_dispatch as dispatch


class JavaRecordConstructorSelectionTests(unittest.TestCase):
    setUp = dispatch.JavaConstructorDispatchTests.setUp
    build = dispatch.JavaConstructorDispatchTests.build
    callers = dispatch.JavaConstructorDispatchTests.callers

    def test_varargs_overload_does_not_capture_canonical_collection_calls(self):
        self.build('''import java.util.List;
record Item(List<String> values) {
 Item(String... values) { this(List.of(values)); }
}
class Probe {
 static Item canonical(List<String> values) { return new Item(values); }
 static Item factory() { return new Item(List.of("one")); }
 static Item expanded() { return new Item("one", "two"); }
 static Item empty() { return new Item(); }
 static Item array(String[] values) { return new Item(values); }
}
''')
        self.assertEqual({row['name'] for row in self.callers('Item')},
                         {'expanded', 'empty', 'array'})
        for owner in ('canonical', 'factory'):
            edges = self.fixture.cli('graph', 'dependencies', 'Probe.' + owner,
                                     '--include-ambiguous')['items']
            self.assertFalse(any(row['other']['kind'] == 'function' for row in edges), owner)
            self.assertTrue(any(row['other']['kind'] == 'class' for row in edges), owner)

    def test_constructor_references_use_functional_inputs_and_canonical_competitor(self):
        self.build('''import java.util.function.Function;
import java.util.function.LongFunction;
record Item<T>(T value) {
 Item(long value) { this(null); }
}
class Probe {
 Function<String, Item<String>> canonical = Item<String>::new;
 LongFunction<Item<String>> overloaded = Item<String>::new;
}
''')
        self.assertEqual({row['name'] for row in self.callers('Item')}, {'overloaded'})
        edges = self.fixture.cli('graph', 'dependencies', 'Probe.canonical',
                                 '--include-ambiguous')['items']
        self.assertFalse(any(row['other']['kind'] == 'function' for row in edges))

    def test_constructor_references_distinguish_canonical_arity_from_source_overload(self):
        self.build('''import java.util.function.BiFunction;
import java.util.function.LongFunction;
record Item(int first, int second) {
 Item(long value) { this((int) value, 0); }
}
class Probe {
 BiFunction<Integer, Integer, Item> canonical = Item::new;
 LongFunction<Item> overloaded = Item::new;
}
''')
        self.assertEqual({row['name'] for row in self.callers('Item')}, {'overloaded'})

    def test_constructor_reference_overloads_keep_exact_branch_identity(self):
        self.build('''import java.util.function.Function;
import java.util.function.LongFunction;
class Item {
 Item(String value) { textSeed(); }
 Item(long value) { numberSeed(); }
 static void textSeed() {}
 static void numberSeed() {}
}
class Probe {
 Function<String, Item> text = Item::new;
 LongFunction<Item> number = Item::new;
}
''')
        self.assertEqual({row['name'] for row in self.callers('Item')}, {'text', 'number'})
        for seed, wanted in [('textSeed', 'text'), ('numberSeed', 'number')]:
            tree = self.fixture.cli('call-tree', seed, '--depth', '2', '--in-file', '.java')
            self.assertEqual({row['name'] for row in tree['items'] if row['depth'] == 2}, {wanted})

    def test_custom_sam_name_cannot_borrow_jdk_primitive_inputs(self):
        self.build('''interface LongFunction<T> { T create(String value); }
class Item {
 Item(String value) {}
 Item(long value) {}
}
class Probe { LongFunction<Item> reference = Item::new; }
''')
        edges = self.fixture.cli('graph', 'dependencies', 'Probe.reference',
                                 '--include-ambiguous')['items']
        constructors = [row for row in edges if row['other']['kind'] == 'function']
        self.assertEqual({row['other']['line'] for row in constructors}, {3, 4})
        self.assertTrue(all(row['confidence'] == 'ambiguous' for row in constructors),
                        'an unresolved custom SAM must not invent an exact JDK overload')
        self.assertEqual({row['name'] for row in self.callers('Item')}, {'reference'})


if __name__ == '__main__':
    unittest.main()
