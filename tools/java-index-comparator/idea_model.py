"""Translate Index MCP paths for an IntelliJ model outside the source tree."""

from functools import lru_cache
from pathlib import Path
from urllib.parse import unquote
from xml.etree import ElementTree

from common import StreamableHttpMcpClient, ToolError, file_sha256, is_archive_member_path, stable_id


def resolve_text_mirror(model, value):
    mirror = Path(value).expanduser().resolve()
    if mirror == model or not mirror.is_relative_to(model) or not mirror.is_dir():
        raise ToolError('IntelliJ text mirror must be a directory inside the model')
    return mirror


def configured_text_mirror(model, value=None):
    if value is None:
        value = model / 'audit-text-mirror'
        if not value.exists() and not value.is_symlink():
            return None
    return resolve_text_mirror(model, value)


def verify_text_mirror(mirror, source_files):
    expected = {entry['path']: entry['sha256'] for entry in source_files}
    for path in mirror.rglob('*'):
        if not path.is_symlink() and path.is_dir():
            continue
        relative = path.relative_to(mirror).as_posix()
        checksum = expected.pop(relative, None)
        if (checksum is None or path.is_symlink() or not path.is_file()
                or file_sha256(path) != checksum):
            raise ToolError('IntelliJ text mirror differs from the Java source snapshot')
    if expected:
        raise ToolError('IntelliJ text mirror is missing Java source files')


def model_fingerprint(model, text_mirror=None):
    idea = model / '.idea'
    modules = idea / 'modules.xml'
    if not modules.is_file():
        raise ToolError('IntelliJ model is missing modules.xml')
    files = [modules, *sorted(model.rglob('*.iml'))]
    files.extend(path for name in ('misc.xml', 'compiler.xml')
                 if (path := idea / name).is_file())
    files.extend(sorted((idea / 'libraries').glob('*.xml')))
    fingerprint = stable_id({str(file.relative_to(model)): file_sha256(file) for file in files})
    if text_mirror is None:
        return fingerprint
    return stable_id([fingerprint, text_mirror.relative_to(model).as_posix()])


def compiler_scopes(model, root, classpath):
    """Translate the configured IDEA compile order without discovering dependencies."""
    def file_path(url, directory):
        path = Path(unquote(url).replace('$MODULE_DIR$', str(directory))
                    .replace('$PROJECT_DIR$', str(model)))
        return (directory / path).resolve()

    libraries = {}
    allowed = set(map(Path, classpath))
    for file in (model / '.idea/libraries').glob('*.xml'):
        library = ElementTree.parse(file).find('.//library')
        paths = []
        for node in library.findall('CLASSES/root'):
            url = node.get('url', '')
            if url.startswith('jar://') and url.endswith('!/'):
                path = file_path(url[6:-2], file.parent)
                if path in allowed:
                    paths.append(str(path))
        libraries[library.get('name')] = paths
    modules = {}
    for module in ElementTree.parse(model / '.idea/modules.xml').iter('module'):
        location = module.get('filepath') or (module.get('fileurl') or '').removeprefix('file://')
        file = file_path(location, model) if location else None
        if file is None or not file.is_relative_to(model) or file.suffix != '.iml':
            raise ToolError('Java compile scope references an unavailable module descriptor')
        doc = ElementTree.parse(file)
        roots = {False: [], True: []}
        for node in doc.iter('sourceFolder'):
            url = node.get('url', '')
            if node.get('type') or node.get('packagePrefix') or not url.startswith('file://'):
                continue
            path = file_path(url[7:], file.parent)
            if path.is_relative_to(root):
                roots[node.get('isTestSource') == 'true'].append(str(path))
        modules[file.stem] = roots, list(doc.iter('orderEntry'))

    def search_path(name, tests):
        paths, visited = {}, set()

        def append_module(module, include_tests, direct):
            if (module, include_tests) in visited:
                return
            visited.add((module, include_tests))
            roots, entries = modules[module]
            for entry in entries:
                kind = entry.get('type')
                if kind == 'sourceFolder':
                    if include_tests:
                        paths.update(dict.fromkeys(roots[True]))
                    paths.update(dict.fromkeys(roots[False]))
                    continue
                if not direct and 'exported' not in entry.attrib:
                    continue
                if entry.get('scope') == 'RUNTIME' or entry.get('scope') == 'TEST' and not include_tests:
                    continue
                if kind == 'library':
                    paths.update(dict.fromkeys(libraries.get(entry.get('name'), ())))
                elif kind == 'module' and (other := entry.get('module-name')) in modules:
                    append_module(other, 'production-on-test' in entry.attrib, False)

        append_module(name, tests, True)
        return list(paths)

    return [{'roots': roots, 'search_path': search_path(name, tests)}
            for name, (groups, _) in modules.items() for tests, roots in groups.items() if roots]


class IdeaModelClient(StreamableHttpMcpClient):
    def __init__(self, url, timeout, *, model, root, metrics, text_mirror=None):
        super().__init__(url, timeout, metrics=metrics)
        self.model = model
        self.root = root
        self.text_mirror = configured_text_mirror(model, text_mirror)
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
                    if node.tag == 'sourceFolder' and self.text_mirror is not None and (
                            path.is_relative_to(self.text_mirror) or self.text_mirror.is_relative_to(path)):
                        raise ToolError('IntelliJ text mirror overlaps a module source folder')
                    if path.is_relative_to(root):
                        self.roots.add(path)
                        if node.tag == 'sourceFolder' and not node.get('packagePrefix'):
                            self.java_source_roots.add(path)
        except ElementTree.ParseError as error:
            raise ToolError('invalid IntelliJ module XML') from error
        self.fingerprint = self.model_fingerprint()

    def model_fingerprint(self):
        return model_fingerprint(self.model, self.text_mirror)

    def verify_text_mirror(self, source_files):
        if self.text_mirror is not None:
            verify_text_mirror(self.text_mirror, source_files)

    def mirrored_text_search(self, arguments):
        prefix = self.text_mirror.relative_to(self.model)
        request = {**arguments, 'project_path': str(self.model)}
        if 'cursor' not in request:
            paths = [Path(path) for path in (request.get('paths') or ['**'])]
            if any(path.is_absolute() or '..' in path.parts for path in paths):
                raise ToolError('IntelliJ text mirror paths must be project-relative')
            request['paths'] = [(prefix / path).as_posix() for path in paths]
        reply = super().call('ide_search_text', request)
        matches = reply.get('matches', [])
        if not isinstance(matches, list):
            raise ToolError('Invalid IntelliJ text search matches')
        for item in matches:
            if not isinstance(item, dict) or not item.get('file') or not isinstance(item['file'], str):
                raise ToolError('Invalid IntelliJ text search result path')
            path = Path(item['file'])
            if not path.is_absolute():
                path = self.model / path
            if not path.is_relative_to(self.text_mirror) or '..' in path.parts:
                raise ToolError('IntelliJ text result escaped the configured mirror')
            item['file'] = path.relative_to(self.text_mirror).as_posix()
        return reply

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
            if self.text_mirror is not None:
                return self.mirrored_text_search(arguments)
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
