"""Public Java API pages use the same lexical path order as their contract."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock

from audit import Fixture, SCHEMA
from common import connect


class ApiPathOrderingTests(unittest.TestCase):
    def test_file_and_directory_prefixes_are_ordered_before_pagination(self):
        artifacts = Path(__file__).resolve().parents[2] / '.artifacts/tests'
        artifacts.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=artifacts) as temporary:
            directory = Path(temporary)
            root = directory / 'project'
            (root / '.git').mkdir(parents=True)
            (root / 'api/Branch').mkdir(parents=True)
            (root / 'api-extra').mkdir()
            (root / 'api-extra/Outside.java').write_text('public class Outside {}\n')
            (root / '.gitignore').write_text('/api/Hidden.java\n')
            (root / 'api/Hidden.java').write_text('public class Hidden {}\n')
            sources = {'api/Branch.java': 'public class Branch {}\n',
                       'api/Branch/Nested.java': 'public class Nested {}\n',
                       'api/BranchExtra.java': 'public class BranchExtra {}\n'}
            for path, body in sources.items():
                (root / path).write_text(body)
            state = connect(directory / 'evidence.sqlite')
            self.addCleanup(state.close)
            state.executescript(SCHEMA)
            binary = Path(os.environ.get('AST_INDEX_TEST_BINARY', 'target/release/ast-index')).resolve()
            fixture = Fixture(root, binary, directory / 'index.sqlite', state, Mock())
            fixture.text_cli('rebuild', '--force')
            expected, actual, want, got = fixture.api_check({'subject': json.dumps({'module': 'api'})})
            self.assertEqual(expected['locations'], [(path, 1) for path in sorted(sources)])
            self.assertEqual(want, got, actual)
            for limit in (0, 1, 3):
                page = fixture.cli('api', 'api', '--limit', str(limit))
                self.assertEqual([(row['path'], row['line']) for row in page['items']],
                                 expected['locations'][:limit])
            (root / 'api/Branch/Unindexed.java').write_text('public class Unindexed {}\n')
            nested = fixture.cli('api', 'api/Branch', '--limit', '10')
            self.assertEqual([row['path'] for row in nested['items']],
                             ['api/Branch/Nested.java', 'api/Branch/Unindexed.java'])


if __name__ == '__main__':
    unittest.main()
