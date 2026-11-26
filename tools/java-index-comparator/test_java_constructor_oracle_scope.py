"""Empty constructor searches need an independently searchable declaring type."""
import json
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

import call_hierarchy_contracts as contracts
from common import McpRemoteError, canonical_json, connect, source_snapshot
from replay import replay
import test_call_hierarchy_java_owners as owners


class ConstructorOracleScopeTests(unittest.TestCase):
    setUp = owners.JavaCallerOwnerTests.setUp
    source = owners.JavaCallerOwnerTests.source
    response = owners.JavaCallerOwnerTests.response
    plan = owners.JavaCallerOwnerTests.plan
    check_name = owners.JavaCallerOwnerTests.check_name

    def prepare(self, *, called=False):
        (self.root / 'Probe.java').write_text('''package fixture;
record Item(int value) {
 Item { if (value < 0) throw new IllegalArgumentException(); }
}
class Probe {
 static Object use() { return %s; }
}
''' % ('new Item(1)' if called else 'null'))
        compiled = subprocess.run(['javac', '-d', str(self.directory / 'compiled'),
                                   str(self.root / 'Probe.java')], capture_output=True, timeout=30)
        self.assertEqual(compiled.returncode, 0, 'authored compact constructor fixture must compile')
        self.fixture.cli('rebuild', '--force')
        self.plan()

    def configure_oracle(self, definition, *, record_usages=False):
        def response(tool, request):
            if tool == 'ide_call_hierarchy':
                return {'element': {'file': 'Probe.java', 'line': 3}, 'calls': []}
            if tool == 'ide_find_references':
                if request['line'] == 2:
                    usages = [{'file': 'Probe.java', 'line': entry['line'], 'column': entry['column'],
                               'type': 'REFERENCE'} for entry in self.fixture.structure('Probe.java')
                              if entry.get('usage_kind') in {'constructor_call', 'constructor_reference', 'value'}
                              and entry['name'] == 'Item'] \
                        if record_usages else []
                    return {'resolvedSymbol': {'kind': 'record', 'name': 'Item', 'file': 'Probe.java', 'line': 2},
                            'usages': usages, 'totalIsExact': True}
                return {'resolvedSymbol': {'kind': 'constructor', 'name': 'Item',
                                          'file': 'Probe.java', 'line': 3},
                        'usages': [], 'totalIsExact': True, 'hasMore': False}
            self.assertEqual(tool, 'ide_find_definition')
            self.assertEqual(request, {'project_path': str(self.root),
                                      'language': 'Java', 'symbol': 'fixture.Item'})
            if isinstance(definition, Exception):
                raise definition
            return definition
        self.fixture.client.call.side_effect = response

    def test_record_type_references_recover_an_explicit_canonical_constructor(self):
        self.prepare(called=True)
        self.configure_oracle({'file': 'Probe.java', 'line': 2, 'symbolName': 'Item'}, record_usages=True)
        result = self.check_name('Item')
        self.assertEqual(result['verdict'], 'pass', (result['error'], result['diff_json']))
        self.assertEqual(json.loads(result['expected_json'])['items'], [['Probe.java', 6, 'use']])

    def test_replay_requires_exact_type_reference_proof_for_each_added_creation(self):
        self.prepare(called=True)
        source = self.root / 'Probe.java'
        source.write_text(source.read_text() + '''class Factories {
 java.util.function.IntFunction<Item> create = Item::new;
 Item declaration;
}
''')
        self.fixture.cli('rebuild', '--force')
        self.plan()
        self.configure_oracle({'file': 'Probe.java', 'line': 2, 'symbolName': 'Item'}, record_usages=True)
        result = self.check_name('Item')
        self.assertEqual(result['verdict'], 'pass', result['error'])
        current = json.loads(result['expected_json'])
        original = dict(current, items=[], source=current['source'].removesuffix(
            '; ' + contracts.TYPE_REFERENCE_SOURCE))
        with self.state:
            self.state.executemany('INSERT OR REPLACE INTO metadata VALUES (?,?)', {
                'project_root': str(self.root), 'snapshot_sha256': source_snapshot(self.root)[0],
                'audit_scope': 'java',
            }.items())
            self.state.execute("UPDATE checks SET verdict='fail',expected_json=?,diff_json=? WHERE id=?",
                               (canonical_json(original), canonical_json({
                                   'missing': [], 'unexpected': current['items'],
                               }), result['id']))
        evidence = self.directory / 'evidence.sqlite'
        verified = replay(evidence, self.root, self.fixture.binary, self.directory / 'verified')
        self.assertTrue(verified['verified'], verified['counts'])
        self.assertEqual(verified['oracle_expectation_corrections'], 1)
        with connect(Path(verified['verification']), read_only=True) as state:
            proof = json.loads(state.execute('SELECT proof_json FROM replay_expectation_corrections').fetchone()[0])
        self.assertEqual([binding['item'] for binding in proof['bindings']], current['items'])
        self.assertEqual({binding['syntax']: binding['arguments'] for binding in proof['bindings']},
                         {'constructor_call': 1, 'constructor_reference': None})

        with self.state:
            self.state.execute("UPDATE checks SET diff_json=? WHERE id=?",
                               (canonical_json({'missing': [], 'unexpected': []}), result['id']))
        unverified = replay(evidence, self.root, self.fixture.binary, self.directory / 'unverified')
        self.assertFalse(unverified['verified'])
        self.assertEqual(unverified['oracle_expectation_conflicts'], 1)

    def test_implicit_canonical_constructor_is_outside_the_explicit_overload_query(self):
        (self.root / 'Probe.java').write_text('''package fixture;
class Probe {
 void local() {
  record Item(int value) {
   Item(int first, int second) { this(first + second); }
  }
 }
}
''')
        self.fixture.cli('rebuild', '--force')
        self.plan()
        record = next(entry for entry in self.fixture.structure('Probe.java')
                      if entry.get('type_kind') == 'RECORD')
        definition = {'file': 'Probe.java', 'line': record['line'], 'column': record['column'],
                      'symbolName': 'Item'}
        self.assertIsNone(record.get('qualified_name'))

        def response(tool, request):
            if tool == 'ide_find_definition' and request.get('file') == 'Probe.java':
                return definition
            if tool == 'ide_call_hierarchy':
                return {'element': {'file': 'Probe.java', 'line': 5}, 'calls': []}
            self.assertEqual(tool, 'ide_find_references')
            return {'resolvedSymbol': {'kind': 'constructor', 'name': 'Item',
                                       'file': 'Probe.java', 'line': 5},
                    'usages': [], 'totalIsExact': True}

        self.fixture.client.call.side_effect = response
        result = self.check_name('Item')
        self.assertEqual(result['verdict'], 'pass', (result['error'], result['diff_json']))
        self.assertEqual(json.loads(result['expected_json'])['items'], [])

    def test_unsearchable_constructor_cannot_pass_when_native_is_also_empty(self):
        self.prepare()
        self.configure_oracle({'file': 'Probe.java', 'line': 5, 'symbolName': 'Probe'})
        result = self.check_name('Item')
        self.assertEqual(result['verdict'], 'unsupported')
        self.assertIn('source scope', result['error'])

    def test_exact_full_name_scope_binding_allows_a_true_empty_result(self):
        self.prepare()
        self.configure_oracle({'file': str(self.root / 'Probe.java'), 'line': 2, 'symbolName': 'Item'})
        result = self.check_name('Item')
        self.assertEqual(result['verdict'], 'pass', result['error'])
        self.assertEqual(json.loads(result['expected_json'])['items'], [])
        self.assertEqual(json.loads(result['expected_json'])['queries'], 2,
                         'scope probes must preserve archived caller-truth metadata')
        self.assertEqual(self.state.execute(
            "SELECT count(*) FROM pages WHERE tool='ide_find_definition'").fetchone()[0], 1)

    def test_definition_identity_staleness_and_remote_errors_cannot_confirm_absence(self):
        self.prepare()
        definition = {'file': 'Probe.java', 'line': 2, 'symbolName': 'Item'}
        for response in [dict(definition, file='Different.java'), dict(definition, line=3),
                         dict(definition, symbolName='Different'), dict(definition, stale=True),
                         McpRemoteError('synthetic remote diagnostic', 'not_found', {'private': 'detail'})]:
            with self.subTest(response_type=type(response).__name__):
                self.configure_oracle(response)
                result = self.check_name('Item')
                self.assertEqual(result['verdict'], 'unsupported')
                self.assertNotIn('synthetic remote diagnostic', result['error'])

    def test_unresolved_scope_preserves_the_existing_mismatch_and_case_id(self):
        self.prepare(called=True)
        self.configure_oracle({'file': 'Probe.java', 'line': 5, 'symbolName': 'Probe'})
        result = self.check_name('Item')
        self.assertEqual(result['verdict'], 'fail')
        self.assertEqual(json.loads(result['expected_json'])['items'], [])
        self.assertEqual(json.loads(result['diff_json'])['unexpected'], [['Probe.java', 6, 'use']])
        self.assertEqual(self.state.execute(
            'SELECT status FROM call_hierarchy_source_scopes WHERE check_id=?',
            (result['id'],)).fetchone()[0], 'unresolved')
        # Losing the native caller cannot turn this same unresolved Java case green.
        with patch.object(contracts, 'native_callers', return_value=set()):
            replayed = self.check_name('Item')
        self.assertEqual(replayed['id'], result['id'])
        self.assertEqual(replayed['verdict'], 'unsupported')

    def test_resolved_same_name_branch_cannot_hide_an_unresolved_empty_branch(self):
        self.prepare()
        (self.root / 'Peer.java').write_text('''package other;
class Item { Item() {} }
class Peer { Object make() { return new Item(); } }
''')
        self.fixture.cli('rebuild', '--force')
        self.plan()
        self.configure_oracle({'file': 'Probe.java', 'line': 5, 'symbolName': 'Probe'})
        incomplete = self.fixture.client.call.side_effect
        def response(tool, request):
            if request.get('file') != 'Peer.java':
                return incomplete(tool, request)
            if tool == 'ide_call_hierarchy':
                return {'element': {'file': 'Peer.java', 'line': 2},
                        'calls': [{'file': 'Peer.java', 'line': 3, 'children': []}]}
            self.assertEqual(tool, 'ide_find_references')
            return {'resolvedSymbol': {'kind': 'constructor', 'name': 'Item',
                                      'file': 'Peer.java', 'line': 2},
                    'usages': [{'file': 'Peer.java', 'line': 3, 'type': 'METHOD_CALL'}],
                    'totalIsExact': True, 'hasMore': False}
        self.fixture.client.call.side_effect = response
        result = self.check_name('Item')
        self.assertEqual(result['verdict'], 'unsupported')
        self.assertEqual([row['name'] for row in self.fixture.cli(
            'call-tree', 'Item', '--depth', '1', '--in-file', '.java')['items']], ['make'])


if __name__ == '__main__':
    unittest.main()
