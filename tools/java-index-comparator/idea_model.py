"""Translate Index MCP paths for an IntelliJ model outside the source tree."""

from functools import lru_cache
from pathlib import Path
from urllib.parse import unquote
from xml.etree import ElementTree

from common import StreamableHttpMcpClient, ToolError, file_sha256, is_archive_member_path, stable_id


def model_fingerprint(model):
    idea = model / '.idea'
    modules = idea / 'modules.xml'
    if not modules.is_file():
        raise ToolError('IntelliJ model is missing modules.xml')
    files = [modules, *sorted(model.rglob('*.iml'))]
    files.extend(path for name in ('misc.xml', 'compiler.xml')
                 if (path := idea / name).is_file())
    files.extend(sorted((idea / 'libraries').glob('*.xml')))
    return stable_id({str(file.relative_to(model)): file_sha256(file) for file in files})


class IdeaModelClient(StreamableHttpMcpClient):
    def __init__(self, url, timeout, *, model, root, metrics):
        super().__init__(url, timeout, metrics=metrics)
        self.model = model
        self.root = root
        self.roots = {root}
        self.java_source_roots = set()
        files = sorted(model.rglob('*.iml'))
        modules = model / '.idea' / 'modules.xml'
        if not modules.is_file() or not files:
            raise ToolError('IntelliJ model must contain modules.xml and module files')
        try:
            for file in files:
                for node in ElementTree.parse(file).iter():
                    url = node.get('url', '')
                    if node.tag not in {'content', 'sourceFolder'} or not url.startswith('file://'):
                        continue
                    path = Path(unquote(url[7:]).replace('$MODULE_DIR$', str(file.parent))
                                .replace('$PROJECT_DIR$', str(model))).resolve()
                    if path.is_relative_to(root):
                        self.roots.add(path)
                        if node.tag == 'sourceFolder' and not node.get('packagePrefix'):
                            self.java_source_roots.add(path)
        except ElementTree.ParseError as error:
            raise ToolError('invalid IntelliJ module XML') from error
        self.fingerprint = self.model_fingerprint()

    def model_fingerprint(self):
        return model_fingerprint(self.model)

    @lru_cache(maxsize=4096)
    def source_path(self, value):
        path = Path(value)
        if path.is_absolute() or not path.suffix or is_archive_member_path(value):
            return value
        candidates = set()
        for base in self.roots:
            candidate = base / path
            if candidate.is_file() and (resolved := candidate.resolve()).is_relative_to(self.root):
                candidates.add(resolved)
        if len(candidates) == 1:
            return str(next(iter(candidates)))
        if len(candidates) > 1:
            raise ToolError('ambiguous Index MCP module-relative result path')
        if path.suffix == '.java':
            raise ToolError('Index MCP Java result path is outside the configured source roots')
        return value

    def normalize(self, reply):
        if isinstance(reply, list):
            return [self.normalize(item) for item in reply]
        if not isinstance(reply, dict):
            return reply
        return {
            key: self.source_path(value) if key in {'file', 'path'} and isinstance(value, str)
            else self.normalize(value)
            for key, value in reply.items()
        }

    def call(self, name, arguments):
        if name == 'ide_search_text':
            # Text searches use the original project-relative filesystem
            # scope. IntelliJ rejects these paths outside the model directory.
            return super().call(name, {**arguments, 'project_path': str(self.root)})
        arguments = {**arguments, 'project_path': str(self.model)}
        if 'file' in arguments:
            arguments['file'] = str(self.root / arguments['file'])
        # Reference filters use project-relative globs across content roots.
        if 'paths' in arguments and name != 'ide_find_references':
            arguments['paths'] = [str(self.root / path) for path in arguments['paths']]
        reply = super().call(name, arguments)
        return reply if name == 'ide_project_status' else self.normalize(reply)
