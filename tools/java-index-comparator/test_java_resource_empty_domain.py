"""Source resource scope is independent of unresolved linked build metadata."""
import json
import unittest
from unittest.mock import patch

import android_contracts
import mobile_contracts
import resource_acceptance
from common import ToolError
import test_android_contracts as base


class JavaResourceEmptyDomainTests(unittest.TestCase):
    setUp = base.AndroidContractsTests.setUp

    def plan_linked_build(self):
        descriptor = self.directory / 'shared.gradle.kts'
        descriptor.write_text('plugins { id("com.android.library") }\n')
        (self.root / 'build.gradle.kts').symlink_to(descriptor)
        self.state.execute("INSERT INTO metadata VALUES ('audit_scope','java')")
        self.fixture.cli('rebuild', '--force')
        android_contracts.plan_android(self.state, self.root)

    def test_linked_build_does_not_block_an_executed_empty_source_resource_domain(self):
        (self.root / 'Labels.java').write_text(
            'class Labels { String label = "android.example"; } // R.string.comment\n')
        self.plan_linked_build()
        for feature in sorted(android_contracts.FEATURES):
            coverage = self.state.execute('SELECT status,reason FROM coverage WHERE feature=?',
                                          (feature + ':target',)).fetchone()
            self.assertEqual(coverage['status'], 'implemented', coverage['reason'])
            self.assertIn('not framework absence', coverage['reason'])
            check = self.state.execute('SELECT * FROM checks WHERE feature=? AND subject=?',
                                      (feature, 'target-empty-source-domain')).fetchone()
            self.assertIsNotNone(check)
            self.fixture.evaluate(check)
            row = self.state.execute('SELECT * FROM checks WHERE id=?', (check['id'],)).fetchone()
            self.assertEqual(row['verdict'], 'pass', row['error'])
            self.assertIn('not MCP equivalence', json.loads(row['expected_json'])['source'])
        with patch.object(resource_acceptance.engine, 'readiness', return_value={}):
            resource_acceptance.readiness(self.state, {})
            self.state.execute("UPDATE checks SET actual_json='{}' WHERE subject='target-empty-source-domain'")
            with self.assertRaises(resource_acceptance.AcceptancePending):
                resource_acceptance.readiness(self.state, {})
        self.assertEqual(self.state.execute('SELECT count(*) FROM oracle_pages').fetchone()[0], 0)
        for mutation in (
                "DELETE FROM metadata WHERE key='android_empty_source_domain'",
                "UPDATE metadata SET value='{}' WHERE key='android_empty_source_domain'",
                'DELETE FROM android_resource_domain_sources',
                "UPDATE android_resource_domain_sources SET marker=1",
                "UPDATE android_resource_domain_sources SET sha256='changed'"):
            with self.subTest(mutation=mutation):
                self.state.execute('SAVEPOINT corrupt_domain')
                self.state.execute(mutation)
                with self.assertRaises(ToolError):
                    android_contracts.verify_empty_source_domain(self.state)
                self.state.execute('ROLLBACK TO corrupt_domain')
                self.state.execute('RELEASE corrupt_domain')

    def test_resource_inputs_and_missing_inventory_cannot_become_empty_domain(self):
        self.plan_linked_build()
        for path in ('app/res/values/strings.xml', 'app/res/raw/payload.bin',
                     'app/res/layout/view.xml', 'app/AndroidManifest.xml'):
            with self.subTest(path=path):
                source = self.root / path
                source.parent.mkdir(parents=True, exist_ok=True)
                source.write_text('<resources/>')
                mobile_contracts.inventory(self.state, self.root)
                android_contracts.plan_android(self.state, self.root)
                self.assertEqual(self.state.execute("SELECT status FROM coverage WHERE feature='resource-usages:target'").fetchone()[0], 'pending')
                with self.assertRaises(ToolError):
                    android_contracts.verify_empty_source_domain(self.state)
                source.unlink()
        for content in ('class Use { int value = R /* comment */ . string . linked; }',
                        'import/**/fixture . /* comment */ R; class Use {}',
                        'import static fixture.R.string.*; class Use { int value = linked; }'):
            source = self.root / 'Use.java'
            source.write_text(content)
            mobile_contracts.inventory(self.state, self.root)
            android_contracts.plan_android(self.state, self.root)
            self.assertEqual(self.state.execute("SELECT status FROM coverage WHERE feature='resource-usages:target'").fetchone()[0], 'pending')
            with self.assertRaises(ToolError):
                android_contracts.verify_empty_source_domain(self.state)
            source.unlink()
        mobile_contracts.inventory(self.state, self.root)
        android_contracts.plan_android(self.state, self.root)
        self.state.execute("DELETE FROM file_inventory WHERE extension='.java'")
        with self.assertRaises(ToolError):
            android_contracts.verify_empty_source_domain(self.state)

    def test_live_source_change_cannot_reuse_a_recorded_empty_domain(self):
        self.plan_linked_build()
        check = self.state.execute("SELECT * FROM checks WHERE feature='resource-usages' AND subject='target-empty-source-domain'").fetchone()
        self.assertIsNotNone(check)
        source = self.root / 'app/res/values/new.xml'
        source.parent.mkdir(parents=True)
        source.write_text('<resources><string name="new">Value</string></resources>')
        with patch('audit.run_command', side_effect=AssertionError('stale source must not reach native')):
            self.fixture.evaluate(check)
        self.assertEqual(self.state.execute('SELECT verdict FROM checks WHERE id=?', (check['id'],)).fetchone()[0], 'error')

    def test_empty_source_domain_must_execute_cli_and_reject_resource_links(self):
        self.plan_linked_build()
        check = self.state.execute("SELECT * FROM checks WHERE feature='resource-usages' AND subject='target-empty-source-domain'").fetchone()
        self.assertIsNotNone(check)
        with patch('audit.run_command', return_value='Total: 1 usages\n'):
            self.fixture.evaluate(check)
        self.assertEqual(self.state.execute('SELECT verdict FROM checks WHERE id=?', (check['id'],)).fetchone()[0], 'fail')
        source = self.root / 'app/res/values/linked.xml'
        source.parent.mkdir(parents=True)
        source.symlink_to(self.directory / 'unread.xml')
        mobile_contracts.inventory(self.state, self.root)
        android_contracts.plan_android(self.state, self.root)
        self.assertEqual(self.state.execute("SELECT status FROM coverage WHERE feature='resource-usages:target'").fetchone()[0], 'pending')
        with self.assertRaises(ToolError):
            android_contracts.verify_empty_source_domain(self.state)


if __name__ == '__main__':
    unittest.main()
