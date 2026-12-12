"""Isolated native rebuild with durable logs and no project payload on stdout."""
from contextlib import closing
import hashlib
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile

from common import ToolError, connect, file_sha256, source_snapshot, stable_id


def native_file_size_limit():
    return os.environ.get('AST_INDEX_MAX_FILE_SIZE')


def java_dependency_snapshots(root: Path, paths) -> list[tuple[str, str]]:
    dependencies = [Path(path).expanduser().resolve(strict=True) for path in paths]
    if any(not path.is_dir() or path.is_relative_to(root) or root.is_relative_to(path)
           for path in dependencies):
        raise ToolError('Java dependency roots must be separate source directories')
    if len(dependencies) != len(set(dependencies)):
        raise ToolError('Java dependency directories must be distinct')
    return [(str(path), source_snapshot(path)[0]) for path in dependencies]


def prepare_java_dependency_graph(binary: Path, root: Path, baseline: Path, snapshot: str,
                                  dependencies: list[tuple[str, str]]) -> Path | None:
    if not dependencies:
        return None
    database = baseline.parent / 'dependency-graph' / 'index.sqlite'
    build_java_dependency_index(str(binary), root, baseline, database,
                                stable_id([snapshot, dependencies]), [Path(path) for path, _ in dependencies])
    return database


def capture_binary(binary: Path, directory: Path) -> tuple[Path, str]:
    """Copy and fingerprint one opened executable before selecting an epoch."""
    directory.mkdir(parents=True, exist_ok=True)
    descriptor, name = tempfile.mkstemp(prefix=".binary-", dir=directory)
    temporary = Path(name)
    try:
        with os.fdopen(descriptor, "wb") as output, binary.open("rb") as source:
            stamp = os.fstat(source.fileno())
            digest = hashlib.sha256()
            while chunk := source.read(1024 * 1024):
                digest.update(chunk)
                output.write(chunk)
            output.flush()
            os.fsync(output.fileno())
            # Atomic build replacements leave this descriptor usable. An
            # in-place write must fail, including one restoring size/mtime.
            source.seek(0)
            verification = hashlib.sha256()
            while chunk := source.read(1024 * 1024):
                verification.update(chunk)
            current = os.fstat(source.fileno())
            if (stamp.st_size, stamp.st_mtime_ns) != (current.st_size, current.st_mtime_ns) or \
                    digest.digest() != verification.digest():
                raise ToolError("binary changed in place while creating its snapshot")
        fingerprint = digest.hexdigest()
        target = directory / fingerprint
        temporary.chmod(0o755)
        try:
            # Publish without overwriting a snapshot another reader is using.
            os.link(temporary, target)
        except FileExistsError:
            if file_sha256(target) != fingerprint:
                raise ToolError("pinned binary differs from its content fingerprint")
        return target, fingerprint
    finally:
        temporary.unlink(missing_ok=True)


def freeze_binary(binary: Path, directory: Path, expected_hash: str) -> Path:
    """Pin an executable so concurrent Cargo builds cannot change an audit."""
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / "ast-index"
    if target.resolve() == binary.resolve():
        raise ToolError("binary snapshot must be separate from the build output")
    if target.exists():
        if file_sha256(target) != expected_hash:
            raise ToolError("pinned binary differs from the audit epoch")
        return target
    descriptor, name = tempfile.mkstemp(prefix=".binary-", dir=directory)
    temporary = Path(name)
    try:
        with os.fdopen(descriptor, "wb") as output, binary.open("rb") as source:
            while chunk := source.read(1024 * 1024):
                output.write(chunk)
            output.flush()
            os.fsync(output.fileno())
        if file_sha256(temporary) != expected_hash:
            raise ToolError("binary changed while creating its snapshot")
        temporary.chmod(0o755)
        os.replace(temporary, target)
        return target
    finally:
        temporary.unlink(missing_ok=True)


def build_ast_index(binary: str, root: Path, database: Path, snapshot: str,
                    threads: int = 4, rebuild: bool = False) -> None:
    if database.exists() and not rebuild:
        state = connect(database)
        try:
            row = state.execute("SELECT value FROM metadata WHERE key='audit_source_snapshot'").fetchone()
            if row and row[0] == snapshot:
                return
        except sqlite3.Error:
            pass
        finally:
            state.close()
    database.parent.mkdir(parents=True, exist_ok=True)
    environment = {**os.environ, "AST_INDEX_DB_PATH": str(database), "AST_INDEX_ROOT": str(root),
                   "AST_INDEX_CACHE_DIR": str(database.parent / "cache"), "NO_COLOR": "1"}
    command = [binary, "rebuild", "--force", "--max-files", "0", "--threads", str(threads)]
    with database.with_suffix(".build.stdout.log").open("ab") as stdout, database.with_suffix(".build.stderr.log").open("ab") as stderr:
        result = subprocess.run(command, cwd=root, env=environment, stdout=stdout, stderr=stderr)
    if result.returncode:
        raise ToolError(f"native rebuild failed ({result.returncode}); see artifact build logs")
    state = connect(database)
    try:
        with state:
            state.execute("INSERT OR REPLACE INTO metadata VALUES ('audit_source_snapshot',?)", (snapshot,))
    finally:
        state.close()


def copy_native_index(baseline: Path, database: Path) -> None:
    """Atomically publish a private SQLite copy of an existing native index."""
    database.parent.mkdir(parents=True, exist_ok=True)
    descriptor, name = tempfile.mkstemp(prefix='.native-index-', dir=database.parent)
    os.close(descriptor)
    temporary = Path(name)
    try:
        with closing(connect(baseline, read_only=True)) as source, \
                closing(sqlite3.connect(temporary)) as destination:
            source.backup(destination)
        os.replace(temporary, database)
    finally:
        temporary.unlink(missing_ok=True)


def build_java_dependency_index(binary: str, root: Path, baseline: Path, database: Path,
                                snapshot: str, dependencies: list[Path]) -> None:
    """Attach Java source roots to an isolated graph index."""
    if not database.exists():
        copy_native_index(baseline, database)

    wanted = {f'java-dependency-{index}': str(path)
              for index, path in enumerate(dependencies, 1)}
    with closing(connect(database, read_only=True)) as state:
        attached = dict(state.execute('SELECT name,canonical_path FROM subtrees'))
        stamp = state.execute(
            "SELECT value FROM metadata WHERE key='audit_source_snapshot'").fetchone()
    if any(wanted.get(name) != path for name, path in attached.items()):
        raise ToolError('dependency graph index contains an unrelated source root')
    if attached == wanted and stamp and stamp[0] == snapshot:
        return

    environment = {**os.environ, "AST_INDEX_DB_PATH": str(database), "AST_INDEX_ROOT": str(root),
                   "AST_INDEX_CACHE_DIR": str(database.parent / "cache"), "NO_COLOR": "1"}
    for name, path in wanted.items():
        if name in attached:
            continue
        command = [binary, 'subtree', 'add', name, path]
        with database.with_suffix('.attach.log').open('ab') as log:
            result = subprocess.run(command, cwd=root, env=environment, stdout=log, stderr=log)
        if result.returncode:
            raise ToolError('native dependency attachment failed. See private index logs')
    with closing(connect(database, read_only=True)) as state:
        if dict(state.execute('SELECT name,canonical_path FROM subtrees')) != wanted:
            raise ToolError('native graph index did not register the requested source roots')
    build_ast_index(binary, root, database, snapshot, rebuild=True)
