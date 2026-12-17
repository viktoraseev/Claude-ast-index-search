import json
from contextlib import closing
from pathlib import Path
import subprocess
import tempfile
import unittest
import zipfile

from root_contracts import Runner
from audit import Fixture, SCHEMA
from common import connect
from java_structure import java_classpath_snapshot


class BinaryClasspathCallers(unittest.TestCase):
    def test_module_order_distinguishes_source_and_binary_copies(self):
        repository = Path(__file__).resolve().parents[2]
        artifacts = repository / '.artifacts/tests'
        artifacts.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=artifacts) as temporary:
            base = Path(temporary)
            runner = Runner(repository / 'target/release/ast-index', base)
            provider, first, last = (runner.root / name for name in ('api', 'first', 'last'))
            for path in (provider, first, last):
                (path / 'shared').mkdir(parents=True)
            (runner.root / '.git').mkdir()
            api = provider / 'shared/Item.java'
            api.write_text('package shared; public record Item(int n) { public Item {} }')
            subprocess.run(['javac', '-proc:none', '-d', str(base), str(api)], check=True)
            archive = base / 'api.jar'
            with zipfile.ZipFile(archive, 'w') as jar:
                jar.write(base / 'shared/Item.class', 'shared/Item.class')
            for path, name in [(first, 'FromSource'), (last, 'FromBinary')]:
                (path / 'shared' / (name + '.java')).write_text(
                    f'package shared; class {name} {{ int use() {{ return new Item(1).n(); }} }}')
            model = base / 'model.json'
            model.write_text(json.dumps({'classpath': [str(archive)],
                'source_roots': list(map(str, (provider, first, last))),
                'scopes': [{'roots': [str(owner)], 'search_path': list(map(str, order))}
                           for owner, order in [(provider, [provider]), (first, [first, provider, archive]),
                                                (last, [last, archive, provider])]]}))
            runner.environment['AST_INDEX_JAVA_MODEL'] = str(model)
            runner.command('rebuild', '--force')
            runner.command('graph', 'build')
            for name in ('Item', 'n'):
                callers = runner.json('call-tree', name, '--depth', '1')['items']
                self.assertEqual([(r['path'], r['name']) for r in callers],
                                 [('first/shared/FromSource.java', 'use')])

    def test_generic_library_callback_and_result_keep_the_project_owner(self):
        repository = Path(__file__).resolve().parents[2]
        artifacts = repository / '.artifacts/tests'
        artifacts.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=artifacts) as temporary:
            base = Path(temporary)
            runner = Runner(repository / 'target/release/ast-index', base)
            runner.root.mkdir()
            (runner.root / '.git').mkdir()
            library = base / 'Box.java'
            library.write_text('package library; import java.util.function.Consumer; '
                               'public interface Box<T> { T item(); void consume(Consumer<T> f); '
                               'interface Other { int tag(); } }')
            subprocess.run(['javac', '-proc:none', '-d', str(base), str(library)], check=True)
            archive = base / 'library.jar'
            with zipfile.ZipFile(archive, 'w') as jar:
                jar.write(base / 'library/Box.class', 'library/Box.class')
                jar.write(base / 'library/Box$Other.class', 'library/Box$Other.class')
            (runner.root / 'Probe.java').write_text('''import library.Box;
record Item(int tag) {}
class Probe {
 int direct(Box<Item> b) { return b.item().tag(); }
 void callback(Box<Item> b) { b.consume(item -> item.tag()); }
 int external(Box<Box.Other> b) { return b.item().tag(); }
}
''')
            with closing(connect(base / 'evidence.sqlite')) as state:
                state.executescript(SCHEMA)
                state.execute("INSERT INTO metadata VALUES ('java_model_source_roots',?)",
                              (json.dumps([str(runner.root)]),))
                fixture = Fixture(runner.root, runner.binary, base / 'index.sqlite', state, None,
                                  java_classpath=java_classpath_snapshot([archive]))
                fixture.text_cli('rebuild', '--force')
                fixture.cli('graph', 'build')
                callers = fixture.cli('call-tree', 'tag', '--depth', '1')['items']
            self.assertEqual([(row['name'], row['line']) for row in callers],
                             [('direct', 4), ('callback', 5)])
