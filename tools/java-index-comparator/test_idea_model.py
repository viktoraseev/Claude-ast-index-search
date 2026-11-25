import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from common import StreamableHttpMcpClient, ToolError
from idea_model import IdeaModelClient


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

    def test_text_search_keeps_source_project_and_relative_filters(self):
        self.add_module('module')
        arguments = {'project_path': str(self.root), 'paths': ['module/Example.java']}
        reply = {'items': [{'file': 'module/Example.java'}], 'nextCursor': 'opaque'}
        with patch.object(StreamableHttpMcpClient, 'call', return_value=reply) as request:
            result = self.client().call('ide_search_text', arguments)
        request.assert_called_once_with('ide_search_text', arguments)
        self.assertEqual(result, reply)
