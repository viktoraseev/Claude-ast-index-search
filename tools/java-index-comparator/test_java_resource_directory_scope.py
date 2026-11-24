"""Exact-root Java resource evidence must match production's no-follow walk."""
import json
import unittest

import android_contracts
import mobile_contracts
from common import ToolError
import test_android_contracts as base


class JavaResourceDirectoryScopeTests(unittest.TestCase):
    setUp = base.AndroidContractsTests.setUp

    def test_external_directory_resources_are_excluded_with_executed_cli_proof(self):
        external = self.directory / 'external'
        resources = external / 'res/values'
        resources.mkdir(parents=True)
        (resources / 'strings.xml').write_text(
            '<resources><string name="linked">Value</string></resources>')
        (external / 'build.gradle').write_text("plugins { id 'com.android.library' }")
        (external / 'Use.java').write_text('class Use { int value = R.string.linked; }')
        (self.root / 'linked').symlink_to(external, target_is_directory=True)
        self.state.execute("INSERT INTO metadata VALUES ('audit_scope','java')")

        # Real index and resource commands establish the same scope as the
        # independent inventory. No MCP equivalence is claimed by this test.
        self.fixture.cli('rebuild', '--force')
        self.assertEqual(self.fixture.cli('class', 'Use')['items'], [])
        self.assertEqual(android_contracts.observation(
            self.fixture.text_cli('resource-usages', 'linked'))['total'], 0)
        self.assertEqual(android_contracts.observation(
            self.fixture.text_cli('resource-usages', '--unused'))['unused'], [])
        android_contracts.plan_android(self.state, self.root)
        target = self.state.execute(
            "SELECT status,reason FROM coverage WHERE feature='resource-usages:target'").fetchone()
        self.assertEqual(target['status'], 'inapplicable', target['reason'])
        android_contracts.verify_absence_evidence(self.state)
        proof = self.state.execute(
            "SELECT value FROM metadata WHERE key='android_directory_link_scope'").fetchone()
        self.assertIsNotNone(proof, 'excluded links need explicit reproducible scope evidence')
        self.assertEqual(json.loads(proof[0])['excluded_directory_links'], 1)
        for mutation in (
                "DELETE FROM metadata WHERE key='android_directory_link_scope'",
                "UPDATE metadata SET value='{}' WHERE key='android_directory_link_scope'",
                "UPDATE file_inventory SET sha256='changed-target' WHERE kind='link-directory'"):
            with self.subTest(mutation=mutation):
                self.state.execute('SAVEPOINT corrupt_scope')
                self.state.execute(mutation)
                with self.assertRaises(ToolError):
                    android_contracts.verify_absence_evidence(self.state)
                self.state.execute('ROLLBACK TO corrupt_scope')
                self.state.execute('RELEASE corrupt_scope')
        for feature in sorted(android_contracts.FEATURES):
            check = self.state.execute(
                "SELECT * FROM checks WHERE feature=? AND subject='target-absence'", (feature,)).fetchone()
            self.fixture.evaluate(check)
            row = self.state.execute('SELECT verdict,error FROM checks WHERE id=?', (check['id'],)).fetchone()
            self.assertEqual(row['verdict'], 'pass', row['error'])
        self.assertEqual(self.state.execute('SELECT count(*) FROM oracle_pages').fetchone()[0], 0)

        # A newly applicable local source cannot become an absence result.
        (self.root / 'Use.java').write_text('class Use { int value = R.string.linked; }')
        mobile_contracts.inventory(self.state, self.root)
        android_contracts.plan_android(self.state, self.root)
        self.assertEqual(self.state.execute(
            "SELECT status FROM coverage WHERE feature='resource-usages:target'").fetchone()[0], 'pending')
        with self.assertRaises(ToolError):
            android_contracts.verify_absence_evidence(self.state)

    def test_in_root_resource_presence_and_relevant_file_links_remain_pending(self):
        self.state.execute("INSERT INTO metadata VALUES ('audit_scope','java')")
        resources = self.root / 'real/res/values'
        resources.mkdir(parents=True)
        resource = resources / 'strings.xml'
        resource.write_text('<resources><string name="local">Value</string></resources>')
        (self.root / 'alias').symlink_to(self.root / 'real', target_is_directory=True)
        mobile_contracts.inventory(self.state, self.root)
        android_contracts.plan_android(self.state, self.root)
        self.assertEqual(android_contracts.applicability(self.state, self.root)[0], 'pending')
        # File links have different native semantics; the directory rule must
        # not make any claim about these unresolved inputs.
        external = self.directory / 'External.java'
        external.write_text('class External { int value = R.string.local; }')
        (self.root / 'External.java').symlink_to(external)
        resource.unlink()
        mobile_contracts.inventory(self.state, self.root)
        android_contracts.plan_android(self.state, self.root)
        self.assertEqual(android_contracts.applicability(self.state, self.root)[0], 'pending')

    def test_directory_link_at_a_resource_path_cannot_prove_absence(self):
        self.state.execute("INSERT INTO metadata VALUES ('audit_scope','java')")
        external = self.directory / 'external'
        external.mkdir()
        resources = self.root / 'res/raw'
        resources.mkdir(parents=True)
        (resources / 'linked.bin').symlink_to(external, target_is_directory=True)
        # Resource-shaped input remains unresolved even when the current CLI
        # reports no definition. Empty output alone cannot prove absence.
        self.fixture.cli('rebuild', '--force')
        self.assertEqual(android_contracts.observation(
            self.fixture.text_cli('resource-usages', '--unused'))['unused'], [])
        android_contracts.plan_android(self.state, self.root)
        self.assertEqual(self.state.execute(
            "SELECT status FROM coverage WHERE feature='resource-usages:target'").fetchone()[0], 'pending')
        with self.assertRaises(ToolError):
            android_contracts.verify_absence_evidence(self.state)


if __name__ == '__main__':
    unittest.main()
