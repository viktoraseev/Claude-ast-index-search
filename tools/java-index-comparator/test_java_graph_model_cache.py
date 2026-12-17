import json
from pathlib import Path
import subprocess
import tempfile
import unittest
import zipfile

from root_contracts import Runner


class JavaGraphModelCache(unittest.TestCase):
    def test_refresh_tracks_enabling_and_disabling_the_java_model(self):
        repository = Path(__file__).resolve().parents[2]
        artifacts = repository / '.artifacts/tests'
        artifacts.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=artifacts) as temporary:
            base = Path(temporary)
            runner = Runner(repository / 'target/release/ast-index', base)
            (runner.root / 'p').mkdir(parents=True)
            (runner.root / '.git').mkdir()
            library = base / 'Base.java'
            library.write_text('package dep; public class Base<T> { '
                               'public T provide() { return null; } }')
            subprocess.run(['javac', '-proc:none', '-d', str(base), str(library)],
                           check=True, capture_output=True, timeout=30)
            archive = base / 'dependency.jar'
            with zipfile.ZipFile(archive, 'w') as jar:
                jar.write(base / 'dep/Base.class', 'dep/Base.class')
            for name in ('A', 'B'):
                (runner.root / 'p' / (name + '.java')).write_text(
                    f'package p; class {name} {{ void target() {{}} }}')
            (runner.root / 'p/Use.java').write_text(
                'package p; import dep.Base; class Use extends Base<A> { '
                'void invoke() { provide().target(); } }')
            model = base / 'model.json'
            model.write_text(json.dumps({'classpath': [str(archive)],
                                         'source_roots': [str(runner.root)]}))

            def callers():
                rows = runner.json('call-tree', 'target', '--depth', '1')['items']
                return [(row['path'], row['name']) for row in rows]

            expected = [('p/Use.java', 'invoke')]
            runner.environment['AST_INDEX_JAVA_MODEL'] = str(model)
            runner.command('rebuild', '--force')
            runner.command('graph', 'build')
            self.assertEqual(callers(), expected)

            del runner.environment['AST_INDEX_JAVA_MODEL']
            runner.command('graph', 'build')
            self.assertEqual(callers(), [])

            runner.environment['AST_INDEX_JAVA_MODEL'] = str(model)
            runner.command('graph', 'dependents', 'target', '--refresh')
            self.assertEqual(callers(), expected,
                             'enabling Java bindings must invalidate the existing graph')

            configured = model.read_text()
            model.write_text(json.dumps({'classpath': [], 'source_roots': [str(runner.root)]}))
            runner.command('graph', 'dependents', 'target', '--refresh')
            self.assertEqual(callers(), [], 'replacing the model in place must refresh bindings')
            model.write_text(configured)
            runner.command('graph', 'dependents', 'target', '--refresh')
            self.assertEqual(callers(), expected)

            del runner.environment['AST_INDEX_JAVA_MODEL']
            runner.command('graph', 'dependents', 'target', '--refresh')
            self.assertEqual(callers(), [],
                             'disabling Java bindings must invalidate the existing graph')
