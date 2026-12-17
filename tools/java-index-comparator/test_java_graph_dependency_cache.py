import json
from pathlib import Path
import subprocess
import tempfile
import unittest
import zipfile

from root_contracts import Runner


class JavaGraphDependencyCache(unittest.TestCase):
    def test_refresh_tracks_changed_generic_return_type_in_the_same_jar(self):
        repository = Path(__file__).resolve().parents[2]
        artifacts = repository / '.artifacts/tests'
        artifacts.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=artifacts) as temporary:
            base = Path(temporary)
            runner = Runner(repository / 'target/release/ast-index', base)
            (runner.root / 'p').mkdir(parents=True)
            (runner.root / '.git').mkdir()
            library = base / 'Base.java'
            archive = base / 'dependency.jar'

            def compile_library(result_type):
                library.write_text('package dep; public class Base<T, U> { '
                                   f'public {result_type} provide() {{ return null; }} }}')
                subprocess.run(['javac', '-proc:none', '-d', str(base), str(library)],
                               check=True, capture_output=True, timeout=30)
                with zipfile.ZipFile(archive, 'w') as jar:
                    jar.write(base / 'dep/Base.class', 'dep/Base.class')

            compile_library('T')
            for name in ('A', 'B'):
                (runner.root / 'p' / (name + '.java')).write_text(
                    f'package p; class {name} {{ void target() {{}} }}')
            (runner.root / 'p/Use.java').write_text(
                'package p; import dep.Base; class Use extends Base<A, B> { '
                'void invoke() { provide().target(); } }')
            model = base / 'model.json'
            model.write_text(json.dumps({'classpath': [str(archive)],
                                         'source_roots': [str(runner.root)]}))
            runner.environment['AST_INDEX_JAVA_MODEL'] = str(model)
            runner.command('rebuild', '--force')

            def dependents(target):
                return runner.json('graph', 'dependents', target)['items']

            runner.command('graph', 'build')
            self.assertEqual(len(dependents('A#target')), 1)
            self.assertEqual(dependents('B#target'), [])
            compile_library('U')
            runner.command('graph', 'build')
            self.assertEqual(dependents('A#target'), [])
            self.assertEqual(len(dependents('B#target')), 1)

            # Only dependency bytes change: source/index/model paths stay fixed.
            compile_library('T')
            runner.command('graph', 'dependents', 'A#target', '--refresh')
            self.assertEqual(len(dependents('A#target')), 1,
                             'changed dependency bytes must invalidate the existing graph')
            self.assertEqual(dependents('B#target'), [])
