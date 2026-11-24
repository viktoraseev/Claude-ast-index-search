"""Archived scope diagnostics must remain errors, never empty oracle truth."""
import json
import unittest
from pathlib import Path
from unittest.mock import Mock

from audit import InvocationOracle
from common import McpRemoteError, ToolError, canonical_json, connect, source_snapshot
from oracle_store import OracleStore
from replay import ArchiveOracle, StoredOracle, replay
import test_java_constructor_caller_scope as caller_scope


class ReplayOracleDiagnosticsTests(unittest.TestCase):
    setUp = caller_scope.ConstructorCallerScopeTests.setUp
    source = caller_scope.ConstructorCallerScopeTests.source
    response = caller_scope.ConstructorCallerScopeTests.response
    plan = caller_scope.ConstructorCallerScopeTests.plan
    check_name = caller_scope.ConstructorCallerScopeTests.check_name
    prepare = caller_scope.ConstructorCallerScopeTests.prepare

    def capture_failure(self, request, *, tool='ide_find_definition', kind='tool'):
        error = McpRemoteError('archived scope lookup failed', kind,
                               {'private': 'SYNTHETIC_PRIVATE_DIAGNOSTIC'})
        with self.state:
            OracleStore(self.state).capture_failure(tool, request, error)
        return error

    def test_offline_replay_preserves_native_mismatch_truth_and_failed_scope(self):
        self.prepare()
        self.fixture.client = InvocationOracle(self.oracle, self.state)
        before = self.check_name('Item')
        self.assertEqual(before['verdict'], 'fail')
        self.assertEqual(json.loads(before['diff_json'])['unexpected'], [['Hidden.java', 4, 'create']])
        with self.state:
            self.state.executemany('INSERT OR REPLACE INTO metadata VALUES (?,?)', {
                'project_root': str(self.root), 'snapshot_sha256': source_snapshot(self.root)[0],
                'audit_scope': 'java',
            }.items())
        evidence = Path(self.state.execute('PRAGMA database_list').fetchone()[2])
        for iteration in range(2):
            result = replay(evidence, self.root, self.fixture.binary, self.directory / f'replay-{iteration}')
            self.assertEqual(result['counts'], {'fail': 1})
            self.assertFalse(result['verified'])
            evidence = Path(result['verification'])
            current = connect(evidence, read_only=True)
            try:
                after = current.execute('SELECT * FROM checks WHERE id=?', (before['id'],)).fetchone()
                for field in ('id', 'feature', 'subject', 'expected_json', 'actual_json', 'diff_json'):
                    self.assertEqual(after[field], before[field], field)
                self.assertIsNone(after['error'])
                self.assertEqual(current.execute('SELECT status FROM call_hierarchy_source_scopes').fetchone()[0],
                                 'unresolved')
                self.assertEqual(current.execute('SELECT count(*) FROM oracle_failures').fetchone()[0], 1)
                self.assertEqual(current.execute("SELECT count(*) FROM pages WHERE tool='ide_find_definition'").fetchone()[0], 0)
            finally:
                current.close()

    def test_failed_probe_does_not_consume_or_bypass_successful_pages(self):
        request = {'project_path': str(self.root), 'language': 'Java', 'symbol': 'fixture.Hidden'}
        self.capture_failure(request)
        with self.state:
            self.state.execute("INSERT INTO checks(id,feature,subject) VALUES ('archive','class','Probe')")
            self.state.execute('INSERT INTO pages VALUES (?,?,?,?,?)',
                               ('archive', 0, canonical_json({'query': 'Probe'}),
                                canonical_json({'classes': []}), 'ide_find_class'))
        oracle = StoredOracle(self.state, 'archive')
        with self.assertRaises(McpRemoteError) as raised:
            oracle.call('ide_find_definition', request)
        self.assertNotIn('SYNTHETIC_PRIVATE_DIAGNOSTIC', str(raised.exception))
        self.assertNotIn('SYNTHETIC_PRIVATE_DIAGNOSTIC', repr(raised.exception))
        with self.assertRaisesRegex(ToolError, 'not all replayed'):
            oracle.assert_consumed()
        self.assertEqual(oracle.call('ide_find_class', {'query': 'Probe'}), {'classes': []})
        oracle.assert_consumed()
        for tool, changed in [('ide_find_references', request),
                              ('ide_find_definition', dict(request, symbol='fixture.Other')),
                              ('ide_find_definition', dict(request, project_path='/different'))]:
            with self.subTest(tool=tool, changed=changed):
                with self.assertRaises(ToolError) as mismatch:
                    oracle.call(tool, changed)
                self.assertNotIsInstance(mismatch.exception, McpRemoteError)

    def test_supplemental_diagnostic_remains_an_exception_and_live_can_refresh(self):
        request = {'project_path': str(self.root), 'language': 'Java', 'symbol': 'fixture.Hidden'}
        error = self.capture_failure(request)
        with self.assertRaises(McpRemoteError) as raised:
            ArchiveOracle(self.state, 'case').call('ide_find_definition', request)
        self.assertEqual(raised.exception.response, error.response)
        self.assertNotIn('SYNTHETIC_PRIVATE_DIAGNOSTIC', str(raised.exception))
        live = Mock()
        live.call.return_value = {'file': 'Hidden.java', 'line': 2, 'symbolName': 'Hidden'}
        result = ArchiveOracle(self.state, 'case', live).call('ide_find_definition', request)
        self.assertEqual(result, live.call.return_value)
        live.call.assert_called_once_with('ide_find_definition', request)
        self.assertEqual(self.state.execute("SELECT count(*) FROM oracle_responses WHERE tool='ide_find_definition'").fetchone()[0], 0)

    def test_conflicting_diagnostics_need_live_refresh_and_success_has_priority(self):
        request = {'project_path': str(self.root), 'language': 'Java', 'symbol': 'fixture.Hidden'}
        self.capture_failure(request)
        self.capture_failure(request, kind='rpc')
        with self.assertRaisesRegex(ToolError, 'diagnostics are ambiguous') as raised:
            ArchiveOracle(self.state, 'case').call('ide_find_definition', request)
        self.assertNotIsInstance(raised.exception, McpRemoteError)
        with self.state:
            self.state.execute("INSERT INTO checks(id,feature,subject) VALUES ('archive','class','Probe')")
            self.state.execute('INSERT INTO pages VALUES (?,?,?,?,?)',
                               ('archive', 0, canonical_json(request), canonical_json({'file': 'Hidden.java'}),
                                'ide_find_definition'))
        for oracle in (StoredOracle(self.state, 'archive'), ArchiveOracle(self.state, 'archive')):
            self.assertEqual(oracle.call('ide_find_definition', request), {'file': 'Hidden.java'})


if __name__ == '__main__':
    unittest.main()
