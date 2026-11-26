from contextlib import closing
from pathlib import Path
import re
import tempfile
import unittest

from audit import SCHEMA
from common import ToolError, connect
from oracle_store import Metrics
from text_snapshot import SnapshotUnavailable, TextSnapshot, copy_snapshot, line_partitions


def python_query(query):
    return re.sub(r'\\x\{([0-9a-f]+)\}', lambda match: re.escape(chr(int(match[1], 16))), query)


class TextSnapshotPartitions(unittest.TestCase):
    def test_partition_keeps_every_nonempty_line_once_below_the_cap(self):
        lines = ['', 'first', 'second', '\ttab', '  alpha', '  beta', '  ',
                 '    delta', '    epsilon', '        zeta', '']
        partitions = line_partitions(lines, 6)
        queries = [python_query(query) for query, _ in partitions]
        matched = [index for query in queries
                   for index, line in enumerate(lines)
                   if re.fullmatch(query, line)]
        self.assertEqual(sorted(matched), [i for i, line in enumerate(lines) if line])
        self.assertTrue(all(sum(bool(re.fullmatch(query, line)) for line in lines) < 6
                            for query in queries))

    def test_small_files_use_the_existing_query(self):
        self.assertEqual(line_partitions(['class A {}', ''], 6), [(r'(?m)^.+$', None)])

    def test_unsplittable_indentation_uses_scalar_fallback(self):
        with self.assertRaises(SnapshotUnavailable):
            line_partitions(['same'] * 6, 6)

    def test_replay_requires_every_partition_and_reconstructs_derived_rows(self):
        workspace = Path(__file__).resolve().parents[2]
        artifacts = workspace / '.artifacts'
        artifacts.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=artifacts) as temporary:
            directory = Path(temporary)
            root = directory / 'project'
            root.mkdir()
            source_file = root / 'Big.java'
            lines = [f'    {letter} sample {n}' for letter in 'abcde' for n in range(1100)]
            source_file.write_text('\n'.join(lines) + '\n')

            class Client:
                def __init__(self):
                    self.pages = {}

                def call(self, tool, request):
                    cursor = request.get('cursor')
                    if cursor is None:
                        pattern = re.compile(python_query(request['query']))
                        rows = [{'file': 'Big.java', 'line': n, 'context': line.strip()}
                                for n, line in enumerate(lines, 1) if pattern.fullmatch(line)]
                    else:
                        rows = self.pages.pop(cursor)
                    page_size = request['pageSize']
                    result = {'matches': rows[:page_size], 'hasMore': len(rows) > page_size}
                    if result['hasMore']:
                        cursor = str(rows[page_size]['line'])
                        self.pages[cursor] = rows[page_size:]
                        result['nextCursor'] = cursor
                    return result

            with closing(connect(directory / 'source.sqlite')) as source, \
                    closing(connect(directory / 'replay.sqlite')) as destination:
                source.executescript(SCHEMA)
                destination.executescript(SCHEMA)
                TextSnapshot(root, source, Client(), Metrics(source)).ensure()
                copy_snapshot(source, destination, root)
                self.assertEqual(destination.execute('SELECT count(*) FROM text_snapshot_lines').fetchone()[0],
                                 len(lines))
                self.assertEqual(source.execute('SELECT count(*) FROM text_snapshot_pages').fetchone()[0], 15)
                source.execute('DELETE FROM text_snapshot_pages WHERE page=(SELECT max(page) FROM text_snapshot_pages)')
                with self.assertRaisesRegex(ToolError, 'pagination proof is incomplete'):
                    copy_snapshot(source, destination, root)
