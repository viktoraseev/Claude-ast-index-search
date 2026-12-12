"""Independent source expectations for production filters, bodies and search pages."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from audit import Fixture, SCHEMA, LIVE_FEATURES, plan
from build_index import build_ast_index
from common import connect, source_snapshot


class OptionContracts(unittest.TestCase):
    def test_secondary_search_checks_reuse_only_an_exact_completed_cli_response(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            root = directory / 'project'
            root.mkdir()
            (root / 'Example.java').write_text(
                'class Example { int leaf() { return 1; } int use() { return leaf(); } }\n')
            binary = Path(os.environ.get('AST_INDEX_TEST_BINARY', 'target/release/ast-index')).resolve()
            database = directory / 'index.sqlite'
            build_ast_index(str(binary), root, database, 'search-output')
            state = connect(directory / 'checks.sqlite')
            self.addCleanup(state.close)
            state.executescript(SCHEMA)
            fixture = Fixture(root, binary, database, state, None, reuse_search_output=True)
            captured = fixture.native_search_output('leaf')
            with state:
                state.execute("""INSERT INTO checks(id,feature,subject,status,verdict,actual_json)
                    VALUES ('source','search','leaf','complete','pass',?)""", (json.dumps(captured),))
            with patch.object(fixture, 'cli', wraps=fixture.cli) as native:
                _, actual, expected_keys, actual_keys = fixture.search_aggregation_check({'subject': 'leaf'})
                self.assertEqual(actual, captured)
                self.assertEqual(expected_keys, actual_keys)
                native.assert_not_called()
                fixture.native_search_output('Leaf')
                native.assert_called_once_with('search', 'Leaf', '--limit', '1000000')

    def test_reference_prefixes_preserve_exact_case_counts_and_unicode_lowering(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            database = root / 'index.sqlite'
            native = connect(database)
            state = connect(root / 'checks.sqlite')
            try:
                state.executescript(SCHEMA)
                with native:
                    native.execute('CREATE TABLE refs(name TEXT NOT NULL)')
                    native.executemany('INSERT INTO refs VALUES (?)', (
                        ('Σample',), ('σample',), ('σample',), ('ςample',),
                        ('İtem',), ('i\u0307tem',), ('item',), ('xΣample',),
                    ))
                fixture = Fixture(root, Path('ast-index'), database, state, None)
                with patch.object(fixture, 'cli', return_value={'references': []}):
                    first = fixture.search_aggregation_check({'subject': 'Σ'})[0]
                    second = fixture.search_aggregation_check({'subject': 'İ'})[0]
                self.assertEqual(first, [('σample', 2), ('Σample', 1)])
                self.assertEqual(second, [('i\u0307tem', 1), ('İtem', 1)])
            finally:
                native.close()
                state.close()

    def test_qualified_patterns_and_fuzzy_kind_filters_execute_production(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            root = directory / 'project'
            root.mkdir()
            (root / 'Example.java').write_text('''package example;
class Example {
    int value;
    void run() {} void run(int n) {}
    class Nested { void run() {} }
    void outer() { class Local { void run() {} } }
}
class OtherExample { void useExample() {} }
''')
            binary = Path(os.environ.get('AST_INDEX_TEST_BINARY', 'target/release/ast-index')).resolve()
            database = directory / 'index.sqlite'
            build_ast_index(str(binary), root, database, 'qualified-options')
            state = connect(directory / 'checks.sqlite')
            native = connect(database)
            try:
                state.executescript(SCHEMA)
                plan(state, [{'path': 'Example.java'}], '  class  Find classes', [], root)
                fixture = Fixture(root, binary, database, state, None)
                for feature in ('symbol:qualified-pattern', 'class:qualified-pattern'):
                    with self.subTest(feature=feature):
                        check = state.execute('SELECT * FROM checks WHERE feature=?', (feature,)).fetchone()
                        fixture.evaluate(check)
                        result = state.execute('SELECT verdict,error,diff_json FROM checks WHERE id=?', (check['id'],)).fetchone()
                        self.assertEqual(result[0], 'pass', tuple(result))
                page = fixture.cli('symbol', '--pattern', 'example.Example.*', '--type', 'function',
                                   '--in-file', 'Example.java', '--limit', '1')
                self.assertEqual(len(page['items']), 1)
                self.assertTrue(page['items'][0]['qualified_name'].startswith('example.Example.'))
                self.assertEqual(page['pagination']['total'], 4)
                self.assertTrue(page['pagination']['truncated'])
                with native:
                    native.execute("UPDATE symbols SET qualified_name='wrong.Nested' WHERE name='Nested'")
                check = state.execute("SELECT * FROM checks WHERE feature='class:qualified-pattern'").fetchone()
                fixture.evaluate(check)
                self.assertEqual(state.execute('SELECT verdict FROM checks WHERE id=?', (check['id'],)).fetchone()[0], 'fail')
            finally:
                native.close()
                state.close()

    def test_pending_contracts_execute_production_and_detect_deleted_index_rows(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            root = directory / 'project'
            root.mkdir()
            (root / 'Example.java').write_text("""package example;
class Example {
    int value;
    Example() {}
    void run() { helper(); }
    void helper() {}
}
class ExampleExtra { void run() {} }
""")
            binary = Path(os.environ.get('AST_INDEX_TEST_BINARY', 'target/release/ast-index')).resolve()
            database = directory / 'index.sqlite'
            build_ast_index(str(binary), root, database, 'options')
            state = connect(directory / 'checks.sqlite')
            native = connect(database)
            try:
                state.executescript(SCHEMA)
                plan(state, [{'path': 'Example.java'}], '  class  Find classes', ['Example'], root)
                _, source_files = source_snapshot(root)
                fixture = Fixture(root, binary, database, state, None, source_files=source_files)
                for feature in ('symbol:options', 'class:options', 'search:references', 'search:ranking'):
                    with self.subTest(feature=feature):
                        self.assertIn(feature, LIVE_FEATURES)
                        check = state.execute('SELECT * FROM checks WHERE feature=?', (feature,)).fetchone()
                        with patch('audit.java_files', side_effect=AssertionError('unexpected source walk')):
                            fixture.evaluate(check)
                        result = state.execute('SELECT verdict,error,diff_json FROM checks WHERE id=?', (check['id'],)).fetchone()
                        self.assertEqual(result[0], 'pass', tuple(result))
                with native:
                    native.execute("DELETE FROM symbols WHERE name='value'")
                check = state.execute("SELECT * FROM checks WHERE feature='symbol:options'").fetchone()
                fixture.evaluate(check)
                result = state.execute('SELECT verdict,diff_json FROM checks WHERE id=?', (check['id'],)).fetchone()
                self.assertEqual(result[0], 'fail')
                self.assertTrue(json.loads(result[1])['missing'])
            finally:
                native.close()
                state.close()


if __name__ == '__main__':
    unittest.main()
