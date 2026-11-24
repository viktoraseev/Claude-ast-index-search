"""A proved constructor-reference adapter repair must retain archived truth."""
import json
from pathlib import Path
import unittest
from unittest.mock import patch

from common import canonical_json, connect, file_sha256, source_snapshot
from replay import replay
import call_hierarchy_contracts as callers
import test_java_constructor_reference_oracle as references


class ReplayConstructorReferenceTruthTests(unittest.TestCase):
    setUp = references.ConstructorReferenceOracleTests.setUp
    source = references.ConstructorReferenceOracleTests.source
    response = references.ConstructorReferenceOracleTests.response
    plan = references.ConstructorReferenceOracleTests.plan
    check_name = references.ConstructorReferenceOracleTests.check_name

    def capture(self):
        # First exercise the existing positive CLI and disabled-native control.
        references.ConstructorReferenceOracleTests.test_qualified_constructor_reference_keeps_its_owner_and_type_only_guard(self)
        check = self.state.execute('SELECT * FROM checks WHERE feature=? AND verdict=?',
                                   (callers.FEATURE, 'fail')).fetchone()
        self.assertIsNotNone(check)
        check = self.check_name(check['subject'])
        self.assertEqual(check['verdict'], 'pass')
        # The old projection omitted the qualified-reference owner. Keep the
        # complete original MCP pages and the independently exercised native
        # result, changing only this synthetic archived projection.
        recorded = dict(json.loads(check['expected_json']), items=[])
        self.assertEqual(recorded['items'], [])
        actual = json.loads(check['actual_json'])
        self.assertEqual(len(actual['items']), 1)
        with self.state:
            self.state.execute("UPDATE checks SET expected_json=?,verdict='fail' WHERE id=?",
                               (canonical_json(recorded), check['id']))
            self.state.executemany('INSERT OR REPLACE INTO metadata VALUES (?,?)', {
                'project_root': str(self.root),
                'snapshot_sha256': source_snapshot(self.root)[0],
                'binary_sha256': 'older-production-binary',
            }.items())
        evidence = self.directory / 'recorded-reference.sqlite'
        destination = connect(evidence)
        self.state.backup(destination)
        destination.close()
        return evidence, check['id'], recorded, actual

    def test_original_raw_reference_proves_a_stronger_projection_without_erasing_old_truth(self):
        evidence, identity, recorded, actual = self.capture()
        original_sha = file_sha256(evidence)
        output = self.directory / 'reference-repair'
        result = replay(evidence, self.root, self.fixture.binary, output)
        self.assertTrue(result['verified'], result['counts'])
        self.assertEqual(result['counts'], {'pass': 1})
        self.assertEqual(result['oracle_expectation_corrections'], 1)
        self.assertEqual(result['oracle_expectation_conflicts'], 0)
        self.assertEqual(file_sha256(evidence), original_sha)
        state = connect(Path(result['verification']), read_only=True)
        try:
            row = state.execute('SELECT * FROM checks WHERE id=?', (identity,)).fetchone()
            self.assertEqual(json.loads(row['expected_json'])['items'], actual['items'])
            self.assertEqual(json.loads(row['actual_json']), actual)
            correction = state.execute('SELECT * FROM replay_expectation_corrections WHERE check_id=?',
                                       (identity,)).fetchone()
            self.assertEqual(json.loads(correction['original_expected_json']), recorded)
            self.assertEqual(json.loads(correction['expected_json']), json.loads(row['expected_json']))
            proof = json.loads(correction['proof_json'])
            self.assertEqual(proof['source'], 'original-mcp-constructor-reference+jdk-owner')
            self.assertEqual(proof['added_items'], actual['items'])
            self.assertTrue(proof['original_pages_sha256'])
        finally:
            state.close()
        self.assertEqual(replay(evidence, self.root, self.fixture.binary, output), result)

    def test_proved_reference_does_not_authorize_metadata_changes(self):
        evidence, identity, recorded, _ = self.capture()
        changed = dict(recorded, queries=recorded['queries'] + 1)
        state = connect(evidence)
        with state:
            state.execute('UPDATE checks SET expected_json=? WHERE id=?',
                          (canonical_json(changed), identity))
        state.close()
        result = replay(evidence, self.root, self.fixture.binary, self.directory / 'metadata-negative')
        self.assertFalse(result['verified'])
        self.assertEqual(result['oracle_expectation_conflicts'], 1)
        self.assertEqual(result['oracle_expectation_corrections'], 0)

    def test_proved_reference_cannot_hide_a_missing_or_spurious_native_caller(self):
        evidence, _, _, actual = self.capture()
        variants = [set(), set(map(tuple, actual['items'])) | {('Probe.java', 999, 'spurious')}]
        for index, native in enumerate(variants):
            with self.subTest(native=index), patch.object(callers, 'native_callers', return_value=native):
                result = replay(evidence, self.root, self.fixture.binary,
                                self.directory / f'native-negative-{index}')
            self.assertFalse(result['verified'])
            self.assertEqual(result['counts'], {'fail': 1})

    def test_wrong_position_or_incomplete_original_reference_cannot_authorize_a_correction(self):
        evidence, identity, _, _ = self.capture()
        state = connect(evidence)
        page = state.execute('SELECT r.id,r.response_json FROM oracle_responses r '
                             'JOIN oracle_pages p ON p.response_id=r.id '
                             'WHERE p.check_id=? AND r.tool=? ORDER BY p.page LIMIT 1',
                             (identity, 'ide_find_references')).fetchone()
        self.assertIsNotNone(page)
        for index in range(3):
            changed = json.loads(page['response_json'])
            if index == 0:
                changed['usages'][0]['column'] += 1
            elif index == 1:
                changed['totalIsExact'] = False
            else:
                changed['resolvedSymbol']['kind'] = 'method'
            with state:
                state.execute('UPDATE oracle_responses SET response_json=? WHERE id=?',
                              (canonical_json(changed), page['id']))
            with self.subTest(oracle=index):
                result = replay(evidence, self.root, self.fixture.binary,
                                self.directory / f'raw-negative-{index}')
                self.assertFalse(result['verified'])
                self.assertEqual(result['oracle_expectation_corrections'], 0)
        state.close()


if __name__ == '__main__':
    unittest.main()
