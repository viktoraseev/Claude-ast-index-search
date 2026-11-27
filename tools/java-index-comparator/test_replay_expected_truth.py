"""Production Java replay must enforce the recorded failed-case expectation."""
import json
from pathlib import Path
import unittest

from common import canonical_json, connect, file_sha256, source_snapshot
from replay import additional_caller_queries_proof, noncallable_hierarchy_owner_proof, replay
import test_call_hierarchy_java_owners as owners
import test_call_tree_mcp_contracts as trees


class ReplayExpectedTruthTests(unittest.TestCase):
    setUp = owners.JavaCallerOwnerTests.setUp
    source = owners.JavaCallerOwnerTests.source
    plan = owners.JavaCallerOwnerTests.plan
    response = owners.JavaCallerOwnerTests.response
    check_name = owners.JavaCallerOwnerTests.check_name

    def capture(self):
        (self.root / 'Probe.java').write_text('''class Probe {
 static int leaf() { return 1; }
 static int entry() { return leaf(); }
 int value = leaf();
}
''')
        self.fixture.cli('rebuild', '--force')
        self.plan()

        def response(tool, request):
            if tool == 'ide_call_hierarchy':
                return {'element': {'file': 'Probe.java', 'line': 2},
                        'calls': [{'file': 'Probe.java', 'line': 3, 'children': []}]}
            self.assertEqual(tool, 'ide_find_references')
            return {'resolvedSymbol': {'kind': 'method', 'name': 'leaf',
                                      'file': 'Probe.java', 'line': 2},
                    'usages': [{'file': 'Probe.java', 'line': line, 'type': 'METHOD_CALL'}
                               for line in (3, 4)],
                    'totalIsExact': True, 'hasMore': False}

        self.oracle.call.side_effect = response
        check = self.check_name('leaf')
        self.assertEqual(check['verdict'], 'pass', check['error'])
        expected = json.loads(check['expected_json'])
        self.assertEqual(expected['items'], [['Probe.java', 3, 'entry'], ['Probe.java', 4, 'value']])
        with self.state:
            self.state.executemany('INSERT OR REPLACE INTO metadata VALUES (?,?)', {
                'project_root': str(self.root), 'snapshot_sha256': source_snapshot(self.root)[0],
                'audit_scope': 'java',
            }.items())
        evidence = self.directory / 'captured.sqlite'
        destination = connect(evidence)
        self.state.backup(destination)
        destination.close()
        return evidence, check['id'], expected

    def test_recomputed_items_or_metadata_cannot_turn_a_changed_expectation_green(self):
        evidence, identity, current = self.capture()
        # Model the recorded batch: an older normalization retained one owner,
        # while replay now reconstructs two from the same captured operations.
        variants = [dict(current, items=current['items'][:1]),
                    dict(current, queries=current['queries'] + 1),
                    dict(current, source=current['source'] + '; recorded scope')]
        for index, recorded in enumerate(variants):
            with self.subTest(change=index):
                state = connect(evidence)
                with state:
                    state.execute("UPDATE checks SET verdict='fail',expected_json=? WHERE id=?",
                                  (canonical_json(recorded), identity))
                state.close()
                before = file_sha256(evidence)
                result = replay(evidence, self.root, self.fixture.binary,
                                self.directory / f'replay-{index}')
                self.assertFalse(result['verified'], 'matching newly reconstructed truth is not archived equivalence')
                self.assertEqual(result['counts'], {'fail': 1})
                self.assertEqual(result['oracle_expectation_conflicts'], 1)
                self.assertEqual(file_sha256(evidence), before)
                state = connect(Path(result['verification']), read_only=True)
                try:
                    actual = state.execute('SELECT * FROM checks WHERE id=?', (identity,)).fetchone()
                    self.assertEqual(json.loads(actual['expected_json']), recorded)
                    self.assertEqual(json.loads(actual['actual_json'])['items'], current['items'])
                    conflict = state.execute('SELECT * FROM replay_expectation_conflicts WHERE check_id=?',
                                             (identity,)).fetchone()
                    self.assertEqual(json.loads(conflict['expected_json']), current)
                    self.assertEqual(conflict['verdict'], 'pass')
                finally:
                    state.close()
                resumed = replay(evidence, self.root, self.fixture.binary,
                                 self.directory / f'replay-{index}')
                self.assertEqual(resumed, result, 'a checkpoint must retain the failed truth guard')

    def test_unchanged_recorded_expectation_allows_a_production_repair_to_pass(self):
        evidence, identity, expected = self.capture()
        state = connect(evidence)
        with state:
            state.execute("UPDATE checks SET verdict='fail' WHERE id=?", (identity,))
        state.close()
        result = replay(evidence, self.root, self.fixture.binary, self.directory / 'replay')
        self.assertTrue(result['verified'], result['counts'])
        self.assertEqual(result['counts'], {'pass': 1})

    def test_extra_query_count_requires_all_original_responses(self):
        evidence, identity, expected = self.capture()
        archive = connect(evidence, read_only=True)
        self.addCleanup(archive.close)
        original = archive.execute('SELECT * FROM checks WHERE id=?', (identity,)).fetchone()
        with self.state:
            self.state.execute('''INSERT INTO oracle_pages
                SELECT check_id, (SELECT max(page)+1 FROM oracle_pages WHERE check_id=?), response_id
                FROM oracle_pages WHERE check_id=? AND page=0''', (identity, identity))
            self.state.execute('UPDATE checks SET expected_json=? WHERE id=?',
                               (canonical_json(dict(expected, queries=expected['queries'] + 1)), identity))
        current = self.state.execute('SELECT * FROM checks WHERE id=?', (identity,)).fetchone()
        proof = additional_caller_queries_proof(archive, self.state, original, current)
        self.assertEqual(proof['additional_queries'], 1)
        with self.state:
            self.state.execute('''UPDATE oracle_pages SET response_id=(
                SELECT response_id FROM oracle_pages WHERE check_id=? AND page=0)
                WHERE check_id=? AND page=1''', (identity, identity))
        self.assertIsNone(additional_caller_queries_proof(archive, self.state, original, current))

    def test_removed_hierarchy_owner_requires_exact_references_and_no_call_syntax(self):
        source = self.root / 'Probe.java'
        source.write_text('class Probe {\n static int leaf() { return 1; }\n'
                          ' static int entry() { return leaf(); }\n'
                          ' static int unrelated() { return 0; }\n}\n')
        self.fixture.cli('rebuild', '--force')
        self.plan()

        def response(tool, request):
            if tool == 'ide_call_hierarchy':
                return {'element': {'name': 'Probe.leaf()', 'file': 'Probe.java', 'line': 2},
                        'calls': [{'file': 'Probe.java', 'line': line, 'children': []} for line in (3, 4)]}
            self.assertEqual(tool, 'ide_find_references')
            return {'resolvedSymbol': {'kind': 'method', 'name': 'leaf', 'file': 'Probe.java', 'line': 2},
                    'usages': [{'file': 'Probe.java', 'line': 3, 'type': 'METHOD_CALL'}],
                    'totalIsExact': True}

        self.oracle.call.side_effect = response
        current = self.check_name('leaf')
        self.assertEqual(current['verdict'], 'pass', current['error'])
        with self.state:
            self.state.execute("INSERT OR REPLACE INTO metadata VALUES ('project_root',?)", (str(self.root),))
        archive = connect(self.directory / 'original.sqlite')
        self.addCleanup(archive.close)
        self.state.backup(archive)
        with archive:
            archive.execute('DELETE FROM oracle_pages WHERE check_id=? AND page>0', (current['id'],))
        expected = json.loads(current['expected_json'])
        original = dict(current, verdict='fail', expected_json=canonical_json(dict(
            expected, queries=1, items=expected['items'] + [['Probe.java', 4, 'unrelated']])))
        proof = noncallable_hierarchy_owner_proof(archive, self.state, original, current)
        self.assertEqual([row['item'] for row in proof['bindings']], [['Probe.java', 4, 'unrelated']])
        source.write_text(source.read_text().replace('return 0', 'return leaf()'))
        self.fixture.structure('Probe.java')
        self.assertIsNone(noncallable_hierarchy_owner_proof(archive, self.state, original, current))


class ReplayBranchTruthTests(unittest.TestCase):
    setUp = trees.CallTreeMcpTests.setUp
    evaluate = trees.CallTreeMcpTests.evaluate

    def test_repeated_java_branches_keep_their_recorded_truth(self):
        check = self.evaluate()
        self.assertEqual(check['verdict'], 'pass', check['error'])
        current = json.loads(check['expected_json'])
        self.assertEqual(len(current['branches']), 4)
        recorded = dict(current, branches=current['branches'][:-1])
        with self.state:
            self.state.executemany('INSERT OR REPLACE INTO metadata VALUES (?,?)', {
                'project_root': str(self.root), 'snapshot_sha256': source_snapshot(self.root)[0],
                'audit_scope': 'java',
            }.items())
            self.state.execute("UPDATE checks SET verdict='fail',expected_json=? WHERE id=?",
                               (canonical_json(recorded), check['id']))
        evidence = self.directory / 'captured.sqlite'
        destination = connect(evidence)
        self.state.backup(destination)
        destination.close()
        result = replay(evidence, self.root, self.binary, self.directory / 'replay')
        self.assertFalse(result['verified'])
        self.assertEqual(result['counts'], {'fail': 1})
        state = connect(Path(result['verification']), read_only=True)
        try:
            row = state.execute('SELECT * FROM checks WHERE id=?', (check['id'],)).fetchone()
            self.assertEqual(json.loads(row['expected_json']), recorded)
            self.assertEqual(json.loads(row['actual_json'])['branches'], current['branches'])
        finally:
            state.close()


if __name__ == '__main__':
    unittest.main()
