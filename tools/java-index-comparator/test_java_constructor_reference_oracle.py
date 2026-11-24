"""MCP constructor references can anchor the qualifier of a nested type."""
import json
import unittest
from unittest.mock import patch

import call_hierarchy_contracts as contracts
import test_call_hierarchy_java_owners as owners


class ConstructorReferenceOracleTests(unittest.TestCase):
    setUp = owners.JavaCallerOwnerTests.setUp
    source = owners.JavaCallerOwnerTests.source
    response = owners.JavaCallerOwnerTests.response
    plan = owners.JavaCallerOwnerTests.plan
    check_name = owners.JavaCallerOwnerTests.check_name

    def test_qualified_constructor_reference_keeps_its_owner_and_type_only_guard(self):
        source = '''import java.util.function.LongFunction;
class Outer {
 static class Item { Item(long value) {} }
}
class Probe {
 LongFunction<Outer.Item> factory = Outer.Item::new;
 Outer.Item typeOnly;
}
'''
        (self.root / 'Probe.java').write_text(source)
        self.fixture.cli('rebuild', '--force')
        self.plan()
        def response(tool, request):
            if tool == 'ide_call_hierarchy':
                return {'element': {'file': 'Probe.java', 'line': 3}, 'calls': []}
            self.assertEqual(tool, 'ide_find_references')
            return {'resolvedSymbol': {'kind': 'constructor', 'name': 'Item',
                                      'file': 'Probe.java', 'line': 3},
                    'usages': [
                        {'file': 'Probe.java', 'line': 6, 'column': source.splitlines()[5].rindex('Outer') + 1,
                         'type': 'REFERENCE'},
                        {'file': 'Probe.java', 'line': 7, 'column': 2, 'type': 'REFERENCE'}],
                    'totalIsExact': True, 'hasMore': False}
        self.oracle.call.side_effect = response
        result = self.check_name('Item')
        self.assertEqual(result['verdict'], 'pass', result['error'])
        self.assertEqual(json.loads(result['expected_json'])['items'], [['Probe.java', 6, 'factory']])
        with patch.object(contracts, 'native_callers', return_value=set()):
            self.assertEqual(self.check_name('Item')['verdict'], 'fail')


if __name__ == '__main__':
    unittest.main()
