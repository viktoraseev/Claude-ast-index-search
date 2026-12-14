"""Independent Java syntax oracle; all generated files stay in private artifacts."""
import atexit
from base64 import b64encode
from contextlib import suppress
import fcntl
from functools import lru_cache
import os
import json
from pathlib import Path
import subprocess
import selectors
import shutil
import tempfile
import zlib
from collections import OrderedDict

from common import ToolError, canonical_json, file_sha256, stable_id


def lombok_snapshot(argument):
    if argument is None:
        return None
    jar = Path(argument).expanduser().resolve()
    if not jar.is_file() or jar.suffix.lower() != '.jar':
        raise ToolError('Lombok processor must be an existing JAR file')
    return str(jar), file_sha256(jar)


def java_classpath_snapshot(arguments):
    jars = tuple(Path(argument).expanduser().resolve() for argument in arguments)
    if len(jars) != len(set(jars)):
        raise ToolError('Java classpath JARs must be distinct')
    if any(not jar.is_file() or jar.suffix.lower() != '.jar' or os.pathsep in str(jar) for jar in jars):
        raise ToolError('Java classpath entries must be existing JAR files')
    return tuple((str(jar), file_sha256(jar)) for jar in jars)


@lru_cache(maxsize=1)
def jdk_fingerprint() -> str:
    tools = {}
    for tool in ('java', 'javac'):
        executable = shutil.which(tool)
        if executable is None:
            raise ToolError('JDK 17+ is required for independent Java structure checks')
        try:
            version = subprocess.run([executable, '-version'], capture_output=True, timeout=15, check=True)
        except (OSError, subprocess.SubprocessError) as error:
            raise ToolError(f'Could not identify Java tool {tool}') from error
        tools[tool] = (str(Path(executable).resolve()), (version.stdout + version.stderr).decode(errors='replace'))
    return stable_id(tools)


def encode_structure(entries) -> bytes:
    return zlib.compress(canonical_json(entries).encode(), level=1)


def structure_json(payload: str | bytes, *, limit: int | None = None) -> bytes:
    """Read plain JSON from older captures and compressed rows from new ones."""
    if isinstance(payload, str):
        data = payload.encode()
    elif isinstance(payload, bytes):
        stream = zlib.decompressobj()
        try:
            data = stream.decompress(payload, 0 if limit is None else limit + 1)
        except zlib.error as error:
            raise ValueError('invalid compressed Java structure') from error
        if not stream.eof or stream.unused_data:
            raise ValueError('invalid or oversized compressed Java structure')
    else:
        raise TypeError('invalid Java structure payload')
    if limit is not None and len(data) > limit:
        raise ValueError('oversized Java structure')
    return data


class JavaStructure:
    def __init__(self, directory: Path):
        try:
            self.source_worker_heap_mib = int(os.environ.get('AST_INDEX_AUDIT_JAVAC_HEAP_MIB', '512'))
        except ValueError as error:
            raise ToolError('AST_INDEX_AUDIT_JAVAC_HEAP_MIB must be a positive integer') from error
        if self.source_worker_heap_mib <= 0:
            raise ToolError('AST_INDEX_AUDIT_JAVAC_HEAP_MIB must be a positive integer')
        source = Path(__file__).with_name('JavaStructure.java')
        base = directory / 'java-structure'
        base.mkdir(parents=True, exist_ok=True)
        classes = base / stable_id((file_sha256(source), jdk_fingerprint()))[:20]
        with (base / 'compile.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if not classes.is_dir():
                with tempfile.TemporaryDirectory(dir=base) as staging:
                    result = subprocess.run(['javac', '-d', staging, str(source)], capture_output=True, timeout=60)
                    if result.returncode:
                        raise ToolError('JDK 17+ is required for independent Java structure checks')
                    os.replace(staging, classes)
        self.classes = classes
        self.source_worker = None
        self.worker_requests = 0
        self.process = subprocess.Popen(['java', '-cp', str(classes), 'JavaStructure'],
                                        stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=subprocess.DEVNULL, text=True)
        atexit.register(self.close)

    def read(self, path: Path, *, document=False):
        if '\n' in str(path):
            raise ToolError('Java structure path contains a newline')
        self.process.stdin.write(str(path) + '\n')
        self.process.stdin.flush()
        with selectors.DefaultSelector() as ready:
            ready.register(self.process.stdout, selectors.EVENT_READ)
            if not ready.select(timeout=60):
                self.process.kill()
                raise ToolError('Java structure oracle timed out')
        response = self.process.stdout.readline()
        if not response:
            raise ToolError('Java structure oracle terminated')
        value = json.loads(response)
        if 'error' in value:
            raise ToolError(value['error'])
        return value if document else value['entries']

    def jdk_invocation(self, path: Path, line: int, column: int):
        command = ['java', '-cp', str(self.classes), 'JavaStructure', '--jdk-invocation',
                   str(path), str(line), str(column)]
        try:
            result = subprocess.run(command, capture_output=True, text=True, timeout=30)
        except subprocess.TimeoutExpired:
            return None
        if result.returncode:
            return None
        value = json.loads(result.stdout)
        return value if isinstance(value, dict) else None

    def this_constructor(self, path: Path, line: int, column: int, source_roots, *, classpath=()):
        command = ['java', '-cp', str(self.classes), 'JavaStructure', '--this-constructor',
                   str(path), str(line), str(column), os.pathsep.join(map(str, source_roots)),
                   os.pathsep.join(map(str, classpath))]
        try:
            result = subprocess.run(command, capture_output=True, text=True, timeout=30)
        except subprocess.TimeoutExpired:
            return None
        if result.returncode:
            return None
        value = json.loads(result.stdout)
        return value if isinstance(value, dict) else None

    def source_methods(self, path: Path, positions, source_roots, *, lombok=None, processor_sources=(), classpath=()):
        return self._source_calls('--source-methods', path, positions, source_roots,
                                  lombok=lombok, processor_sources=processor_sources, classpath=classpath)

    def method_identities(self, path, name):
        command = ['java', '-cp', str(self.classes), 'JavaStructure', '--method-identity', str(path), name]
        try:
            result = subprocess.run(command, capture_output=True, timeout=15)
        except subprocess.TimeoutExpired:
            return []
        if result.returncode:
            return []
        return [entry for entry in json.loads(result.stdout).get('entries', [])
                if 'method_identity' in entry]

    def delombok_source_methods(self, caller, positions, source_roots, sources, *, lombok, classpath):
        names = {entry['name'] for entry in self.read(caller)
                 if entry.get('usage_kind') in {'call', 'method_reference'}
                 and (entry['line'], entry['column']) in positions}
        bindings = {}
        for source in sources:
            if source.stat().st_size > 1024 * 1024:
                continue
            declarations = {name: self.method_identities(source, name) for name in names}
            if not any(declarations.values()):
                continue
            package = self.read(source, document=True)['package']
            with tempfile.TemporaryDirectory(prefix='delombok-', dir=self.classes.parent) as directory:
                root = Path(directory)
                generated = root.joinpath(*package.split('.'), source.name)
                generated.parent.mkdir(parents=True, exist_ok=True)
                command = ['java', '-jar', lombok, 'delombok', '--print', '--sourcepath',
                           os.pathsep.join(map(str, source_roots)), '--classpath',
                           os.pathsep.join((lombok, *map(str, classpath))), str(source)]
                with generated.open('wb') as stdout:
                    try:
                        result = subprocess.run(command, stdout=stdout, stderr=subprocess.DEVNULL, timeout=20)
                    except subprocess.TimeoutExpired:
                        continue
                if result.returncode or generated.stat().st_size > 4 * 1024 * 1024:
                    continue
                for binding in self.source_methods(caller, positions, [root, *source_roots],
                                                   classpath=(lombok, *classpath)) or []:
                    if binding.get('file') != generated.as_uri() or binding['name'] not in declarations:
                        continue
                    name = binding['name']
                    first, last = tuple(binding['first']), tuple(binding['last'])
                    match = [entry for entry in self.method_identities(generated, name)
                             if first <= (entry['line'], entry['column']) <= last]
                    if len(match) != 1:
                        continue
                    selected = match[0]
                    original = [entry for entry in declarations[name]
                                if (entry.get('qualified_name'), entry['method_identity'])
                                == (selected.get('qualified_name'), selected['method_identity'])]
                    if len(original) != 1:
                        continue
                    entry = original[0]
                    anchor = [entry['line'], entry['column']]
                    remapped = dict(binding, file=source.as_uri(), first=anchor, last=anchor,
                                    delombok_source_sha256=file_sha256(source))
                    bindings.setdefault((binding['line'], binding['column']), []).append(remapped)
        return [matches[0] for matches in bindings.values() if len(matches) == 1]

    def source_constructors(self, path: Path, positions, source_roots, *, lombok=None, processor_sources=(), classpath=()):
        return self._source_calls('--source-constructors', path, positions, source_roots,
                                  lombok=lombok, processor_sources=processor_sources, classpath=classpath)

    def _source_calls(self, mode, path: Path, positions, source_roots, *, lombok=None, processor_sources=(), classpath=()):
        anchors = ','.join(f'{line}:{column}' for line, column in sorted(set(positions)))
        roots = os.pathsep.join(map(str, source_roots))
        jars = os.pathsep.join(map(str, classpath))
        # Annotation processors can retain state across compiler tasks.
        if lombok is None and not processor_sources:
            response = self._worker_source_calls(mode, str(path), anchors, roots, jars)
            if response:
                value = json.loads(response)
                return value if isinstance(value, list) else None
        command = ['java', '-cp', str(self.classes), 'JavaStructure', mode,
                   str(path), anchors, roots]
        if classpath:
            command.extend([str(lombok or ''), os.pathsep.join(map(str, processor_sources)),
                            jars])
        elif lombok is not None:
            command.append(str(lombok))
            if processor_sources:
                command.append(os.pathsep.join(map(str, processor_sources)))
        try:
            result = subprocess.run(command, capture_output=True, text=True, timeout=30)
        except subprocess.TimeoutExpired:
            return None
        if result.returncode:
            return None
        value = json.loads(result.stdout)
        return value if isinstance(value, list) else None

    def _worker_source_calls(self, *arguments):
        if self.worker_requests >= 128:
            self._close_source_worker()
        if self.source_worker is None:
            self.source_worker = subprocess.Popen(
                ['java', f'-Xmx{self.source_worker_heap_mib}m', '-cp', str(self.classes),
                 'JavaStructure', '--source-worker'],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            )
        worker = self.source_worker
        try:
            request = b'\t'.join(b64encode(value.encode('utf-8')) for value in arguments)
            worker.stdin.write(request + b'\n')
            worker.stdin.flush()
            with selectors.DefaultSelector() as ready:
                ready.register(worker.stdout, selectors.EVENT_READ)
                response = worker.stdout.readline() if ready.select(timeout=30) else b''
            if response:
                self.worker_requests += 1
                return response
        except OSError:
            pass
        self._close_source_worker()
        return None

    def _close_source_worker(self):
        worker = self.source_worker
        if worker is not None:
            if worker.poll() is None:
                worker.kill()
            worker.wait()
            with suppress(BrokenPipeError):
                worker.stdin.close()
            worker.stdout.close()
            self.source_worker = None
            self.worker_requests = 0

    def close(self):
        atexit.unregister(self.close)
        self._close_source_worker()
        if self.process.poll() is None:
            self.process.stdin.close()
            try:
                self.process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()
        self.process.stdout.close()


_SERVERS = OrderedDict()


def structure_server(directory: Path):
    directory = directory.resolve()
    if directory not in _SERVERS:
        if len(_SERVERS) >= 2:
            _SERVERS.popitem(last=False)[1].close()
        _SERVERS[directory] = JavaStructure(directory)
    _SERVERS.move_to_end(directory)
    return _SERVERS[directory]
