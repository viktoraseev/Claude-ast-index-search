"""Compare the CLI's explicit PEERDIR projection of local ya.make files."""

from pathlib import Path
import hashlib
import re
import shutil
import subprocess

from common import ToolError, stable_id

FEATURE = 'module:arc-explicit-graph'
SUBJECT = 'explicit-peerdir'
REASON = ('independent ya.make inventory and literal PEERDIR declarations; '
          'CLI module listing and forward/reverse edges')
DESCRIPTORS = "path='ya.make' OR path LIKE '%/ya.make'"
TOKEN = re.compile(r"""#[^\n]*|"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|[()]|[^()\s#'"]+""")


def descriptor_rows(state):
    return state.execute(f'SELECT * FROM file_inventory WHERE {DESCRIPTORS} ORDER BY path')


def applicable(state):
    return state.execute(f'SELECT 1 FROM file_inventory WHERE ({DESCRIPTORS}) LIMIT 1').fetchone() is not None


def plan(state):
    if applicable(state):
        with state:
            state.execute('INSERT OR REPLACE INTO coverage VALUES (?,?,?)',
                          (FEATURE, 'implemented', REASON))
            state.execute('INSERT OR IGNORE INTO checks(id,feature,subject) VALUES (?,?,?)',
                          (stable_id({'feature': FEATURE, 'subject': SUBJECT}), FEATURE, SUBJECT))


def literal_peers(source):
    depth = 0
    collecting = pending = False
    for match in TOKEN.finditer(source):
        token = match[0]
        if token.startswith('#'):
            continue
        if token == '(':
            collecting = pending and depth == 0
            depth += 1
        elif token == ')':
            depth -= 1
            collecting = False
        elif collecting and depth == 1:
            yield token.rstrip(',').strip("'\"")
        pending = depth == 0 and token == 'PEERDIR'


def repository_prefix(root):
    arc = shutil.which('arc')
    if arc:
        result = subprocess.run([arc, 'root'], cwd=root, capture_output=True, text=True, timeout=10)
        if result.returncode == 0:
            repository = Path(result.stdout.strip())
            if not repository.is_absolute() or not root.is_relative_to(repository.resolve()):
                raise ToolError('Arc did not identify a parent of the exact target')
            return root.relative_to(repository.resolve())
    return Path('.')


def verify(fixture):
    from audit import Unsupported, complete_items
    from module_contracts import MAX_BYTES, MAX_MODULES

    root = fixture.root
    prefix = repository_prefix(root)
    modules, declared = {}, {}
    for row in descriptor_rows(fixture.state):
        if row['kind'] != 'file' or row['size'] > MAX_BYTES or len(modules) >= MAX_MODULES:
            raise Unsupported('ya.make inventory exceeds the explicit graph scope')
        relative = Path(row['path'])
        module = (prefix / relative.parent).as_posix()
        if module == '.':
            continue
        path = root / relative
        if path.is_symlink():
            raise ToolError('ya.make changed after inventory')
        with path.open('rb') as source:
            data = source.read(MAX_BYTES + 1)
        if len(data) > MAX_BYTES or hashlib.sha256(data).hexdigest() != row['sha256']:
            raise ToolError('ya.make changed while reading PEERDIR')
        modules[module] = relative.parent.as_posix()
        try:
            declared[module] = set(literal_peers(data.decode('utf-8')))
        except UnicodeDecodeError as error:
            raise Unsupported('ya.make descriptor is not UTF-8') from error

    listing = fixture.cli('module', '', '--limit', str(MAX_MODULES + 1))
    items = complete_items(listing, 'items')
    actual_modules = {item['name']: (item['path'] or '.') for item in items}
    if actual_modules != modules or len(items) != len(modules):
        raise Unsupported('literal ya.make module inventory differs from CLI selection')

    edges = {(origin, target) for origin, targets in declared.items() for target in targets
             if target in modules}
    expected = {('deps', a, b, 'peerdir') for a, b in edges}
    expected.update(('dependents', b, a, 'peerdir') for a, b in edges)
    actual = set()
    for name in sorted(modules):
        for command in ('deps', 'dependents'):
            output = fixture.cli(command, name)
            items = complete_items(output, 'items')
            if output.get('empty_reason') in {'no_index', 'not_indexed', 'missing_module'}:
                raise Unsupported('CLI dependency graph does not cover the selected ya.make module')
            keys = {(command, name, item['name'], item['kind']) for item in items}
            if len(keys) != len(items) or any(item['path'] and item['name'] in modules
                                             and item['path'] != modules[item['name']] for item in items):
                raise Unsupported('invalid CLI dependency identities for literal ya.make graph')
            actual.update(keys)
    return {'source': REASON, 'edges': sorted(expected)}, {'edges': sorted(actual)}, expected, actual
