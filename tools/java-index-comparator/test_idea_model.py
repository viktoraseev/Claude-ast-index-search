import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from common import StreamableHttpMcpClient, ToolError, source_snapshot
from audit import relative_path, Unsupported
from call_hierarchy_contracts import UnsupportedHierarchy, relative
from idea_model import IdeaModelClient, compiler_scopes


class IdeaModelClientTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve() / 'sources'
        self.model = self.root.parent / 'model'
        (self.model / '.idea').mkdir(parents=True)
        (self.model / '.idea' / 'modules.xml').write_text('<project/>')

    def add_module(self, name):
        directory = self.root / name
        directory.mkdir(parents=True)
        file = directory / 'Example.java'
        file.touch()
        (self.model / f'{name}.iml').write_text(
            f'<module><content url="{directory.as_uri()}"/></module>'
        )
        return file

    def client(self):
        return IdeaModelClient('http://localhost', 1, model=self.model, root=self.root, metrics=None)

    def test_compiler_preserves_binary_precedence_and_test_only_dependencies(self):
        jars = [self.model / f'{name}.jar' for name in ('api', 'test')]
        directory = self.model / '.idea/libraries'
        directory.mkdir()
        for jar in jars:
            (directory / (jar.stem + '.xml')).write_text(
                f'<component><library name="{jar.stem}"><CLASSES><root url="jar://{jar}!/"/>'
                '</CLASSES></library></component>')
        main, test, api = [self.root / name for name in ('main', 'test', 'api')]
        (self.model / 'consumer.iml').write_text(f'''<module>
          <sourceFolder url="{main.as_uri()}"/><sourceFolder url="{test.as_uri()}" isTestSource="true"/>
          <orderEntry type="sourceFolder"/><orderEntry type="library" name="api"/>
          <orderEntry type="module" module-name="provider"/><orderEntry type="library" name="test" scope="TEST"/>
        </module>''')
        (self.model / 'provider.iml').write_text(f'<module><sourceFolder url="{api.as_uri()}"/>'
                                                 '<orderEntry type="sourceFolder"/></module>')
        (self.model / '.idea/modules.xml').write_text('<project><module filepath="$PROJECT_DIR$/consumer.iml"/>'
                                                      '<module filepath="$PROJECT_DIR$/provider.iml"/></project>')
        (self.model / 'obsolete.iml').write_text('<broken')
        groups = {tuple(group['roots']): group['search_path']
                  for group in compiler_scopes(self.model, self.root, jars)}
        self.assertEqual(groups[(str(main),)], list(map(str, (main, jars[0], api))))
        self.assertEqual(groups[(str(test),)], list(map(str, (test, main, jars[0], api, jars[1]))))

    def test_fingerprint_includes_sdk_compiler_and_project_libraries(self):
        self.add_module('module')
        client = self.client()
        idea = self.model / '.idea'
        (idea / 'workspace.xml').write_text('<project/>')
        self.assertEqual(client.model_fingerprint(), client.fingerprint)
        for name in ('misc.xml', 'compiler.xml', 'libraries/project.xml'):
            with self.subTest(file=name):
                before = client.model_fingerprint()
                path = idea / name
                path.parent.mkdir(exist_ok=True)
                path.write_text('<project/>')
                after = client.model_fingerprint()
                self.assertNotEqual(before, after)
                path.write_text('<project version="4"/>')
                self.assertNotEqual(after, client.model_fingerprint())

    def test_translates_request_and_nested_response(self):
        file = self.add_module('module')
        with patch.object(StreamableHttpMcpClient, 'call', return_value={
            'calls': [{'file': 'Example.java'}], 'nextCursor': 'opaque'
        }) as request:
            result = self.client().call('ide_call_hierarchy', {
                'file': 'module/Example.java', 'project_path': str(self.root)
            })
        request.assert_called_once_with('ide_call_hierarchy', {
            'file': str(file), 'project_path': str(self.model)
        })
        self.assertEqual(result, {'calls': [{'file': str(file)}], 'nextCursor': 'opaque'})

    def test_rejects_ambiguous_java_paths(self):
        self.add_module('first')
        self.add_module('second')
        with self.assertRaisesRegex(ToolError, 'ambiguous'):
            self.client().source_path('Example.java')

    def test_library_archive_definition_keeps_its_location_without_entering_project_scope(self):
        self.add_module('module')
        archive = 'cache/sample-sources.jar!/library/Example.java'
        reply = {'file': archive, 'line': 12, 'column': 7, 'symbolName': 'get'}
        with patch.object(StreamableHttpMcpClient, 'call', return_value=reply):
            result = self.client().call('ide_find_definition', {'file': 'module/Example.java'})
        self.assertEqual(result, reply)
        with self.assertRaisesRegex(Unsupported, 'library archive'):
            relative_path(archive, self.root)
        with self.assertRaisesRegex(UnsupportedHierarchy, 'library archive'):
            relative(archive, self.root)
        with self.assertRaisesRegex(ToolError, 'outside the configured source roots'):
            self.client().source_path('unmapped/Example.java')

    def test_text_search_keeps_source_project_and_relative_filters(self):
        self.add_module('module')
        arguments = {'project_path': str(self.root), 'paths': ['module/Example.java']}
        reply = {'items': [{'file': 'module/Example.java'}], 'nextCursor': 'opaque'}
        with patch.object(StreamableHttpMcpClient, 'call', return_value=reply) as request:
            result = self.client().call('ide_search_text', arguments)
        request.assert_called_once_with('ide_search_text', arguments)
        self.assertEqual(result, reply)

    def test_text_mirror_scopes_first_page_and_normalizes_cursor_results(self):
        source = self.add_module('module')
        mirror = self.model / 'mirror'
        copy = mirror / 'module' / source.name
        copy.parent.mkdir(parents=True)
        copy.write_bytes(source.read_bytes())
        client = IdeaModelClient('http://localhost', 10, model=self.model, root=self.root,
                                 metrics=None, text_mirror=mirror)
        snapshot = source_snapshot(self.root)[1]
        client.verify_text_mirror(snapshot)
        with patch.object(StreamableHttpMcpClient, 'call', side_effect=[
            {'matches': [{'file': 'mirror/module/Example.java'}], 'nextCursor': 'opaque'},
            {'matches': [{'file': str(copy)}]},
            {'matches': [{'file': 'module/Example.java'}]},
        ]) as request:
            page = client.call('ide_search_text', {'query': 'example'})
            request.assert_called_with('ide_search_text', {
                'project_path': str(self.model), 'query': 'example', 'paths': ['mirror/**'],
            })
            self.assertEqual(page['matches'], [{'file': 'module/Example.java'}])
            page = client.call('ide_search_text', {'cursor': page['nextCursor']})
            request.assert_called_with('ide_search_text', {
                'project_path': str(self.model), 'cursor': 'opaque',
            })
            self.assertEqual(page['matches'], [{'file': 'module/Example.java'}])
            with self.assertRaisesRegex(ToolError, 'escaped'):
                client.call('ide_search_text', {'paths': ['module/Example.java']})
            request.assert_called_with('ide_search_text', {
                'project_path': str(self.model), 'paths': ['mirror/module/Example.java'],
            })
        copy.write_text('different bytes')
        with self.assertRaisesRegex(ToolError, 'differs'):
            client.verify_text_mirror(snapshot)

    def test_reference_search_keeps_project_relative_globs(self):
        self.add_module('module')
        client = self.client()
        arguments = {'project_path': str(self.root), 'file': 'module/Example.java',
                     'paths': ['**/Example.java']}
        with patch.object(StreamableHttpMcpClient, 'call', return_value={}) as request:
            client.call('ide_find_references', arguments)
        request.assert_called_once_with('ide_find_references', {
            **arguments, 'project_path': str(client.model), 'file': str(self.root / arguments['file'])})

    def test_prepared_default_text_mirror_routes_external_model_requests(self):
        from prepare_text_mirror import prepare
        source = self.add_module('module')
        source.write_text('@Deprecated class Example {}\n')
        mirror, _ = prepare(self.root, self.model)
        client = self.client()
        client.verify_text_mirror(source_snapshot(self.root)[1])
        relative = 'module/Example.java'
        mirrored = mirror.relative_to(self.model).as_posix() + '/' + relative
        reply = {'matches': [{'file': mirrored, 'line': 1}]}
        with patch.object(StreamableHttpMcpClient, 'call', return_value=reply) as request:
            result = client.call('ide_search_text', {'paths': [relative], 'query': '@Deprecated'})
        request.assert_called_once_with('ide_search_text', {
            'project_path': str(self.model), 'paths': [mirrored], 'query': '@Deprecated'})
        self.assertEqual(result['matches'], [{'file': relative, 'line': 1}])
        source.write_text('class Changed {}\n')
        with self.assertRaisesRegex(ToolError, 'differs'):
            client.verify_text_mirror(source_snapshot(self.root)[1])
        (self.model / 'overlap.iml').write_text(
            '<module><content url="file://$MODULE_DIR$"><sourceFolder url="file://$MODULE_DIR$"/>'
            '</content></module>')
        with self.assertRaisesRegex(ToolError, 'overlaps'):
            self.client()
