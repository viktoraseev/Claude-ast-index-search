"""Source-bound MCP normalization for Java constructor initializer owners."""
import json
import unittest
from unittest.mock import patch

import call_hierarchy_contracts as contracts
import test_call_hierarchy_java_owners as owners


class JavaInitializerOracleTests(unittest.TestCase):
    setUp = owners.JavaCallerOwnerTests.setUp
    source = owners.JavaCallerOwnerTests.source
    plan = owners.JavaCallerOwnerTests.plan
    response = owners.JavaCallerOwnerTests.response
    check_name = owners.JavaCallerOwnerTests.check_name

    def test_initializer_and_implicit_super_references_execute_production(self):
        (self.root / 'Probe.java').write_text('''class Parent { Parent() {} }
class Probe extends Parent {
 static { new Parent(); }
}
''')
        self.fixture.cli('rebuild', '--force')
        self.plan()
        entries = self.fixture.structure('Probe.java')
        child = next(e for e in entries if e['kind'] == 'class' and e['name'] == 'Probe')
        creation = next(e for e in entries if e.get('usage_kind') == 'constructor_call' and e['line'] == 3)
        def response(tool, request):
            if tool == 'ide_call_hierarchy':
                return {'element': {'file': 'Probe.java', 'line': 1}, 'calls': []}
            return {'resolvedSymbol': {'kind': 'constructor', 'name': 'Parent',
                                      'file': 'Probe.java', 'line': 1},
                    'usages': [{'file': 'Probe.java', 'line': e['line'], 'column': e['column'],
                                'type': 'REFERENCE'} for e in (child, creation)],
                    'totalIsExact': True, 'hasMore': False}
        self.oracle.call.side_effect = response
        result = self.check_name('Parent')
        self.assertEqual(result['verdict'], 'pass', result['error'])
        self.assertEqual(json.loads(result['expected_json'])['items'], [['Probe.java', 2, 'Probe']])
        with patch.object(contracts, 'native_callers', return_value=set()):
            self.assertEqual(self.check_name('Parent')['verdict'], 'fail')
        # An explicitly delegating constructor cannot borrow a default super call.
        (self.root / 'Probe.java').write_text('''class Parent { Parent() {} }
class Probe extends Parent {
 static { new Parent(); }
 Probe(int value) { super(); }
}
''')
        self.fixture.cli('rebuild', '--force')
        self.plan()
        self.assertEqual(self.check_name('Parent')['verdict'], 'unsupported')


if __name__ == '__main__':
    unittest.main()
