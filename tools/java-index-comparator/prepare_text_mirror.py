#!/usr/bin/env python3
"""Stage Java source copies for Index MCP text searches."""

import argparse
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory

from common import ToolError, source_snapshot
from idea_model import model_fingerprint, verify_text_mirror


def prepare(root: Path, model: Path) -> tuple[Path, int]:
    root, model = root.resolve(strict=True), model.resolve(strict=True)
    if not root.is_dir() or model.is_relative_to(root) or root.is_relative_to(model):
        raise ToolError('Java source and IntelliJ model must be separate directories')
    model_fingerprint(model)
    mirror = model / 'audit-text-mirror'
    if mirror.exists() or mirror.is_symlink():
        raise ToolError('IntelliJ text mirror already exists')

    snapshot, files = source_snapshot(root)
    if not files:
        raise ToolError('target has no Java source files')
    with TemporaryDirectory(prefix='.audit-text-stage-', dir=model) as temporary:
        staged = Path(temporary) / 'sources'
        staged.mkdir()
        for entry in files:
            relative = entry['path']
            destination = staged / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(root / relative, destination)
        verify_text_mirror(staged, files)
        if source_snapshot(root)[0] != snapshot:
            raise ToolError('Java sources changed while staging the IntelliJ text mirror')
        staged.rename(mirror)
    return mirror, len(files)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--project-root', type=Path, required=True)
    parser.add_argument('--mcp-idea-model', type=Path, required=True)
    arguments = parser.parse_args()
    try:
        mirror, files = prepare(arguments.project_root, arguments.mcp_idea_model)
    except (OSError, ToolError) as error:
        parser.exit(1, f'{error}\n')
    print(f'Staged {files} Java files in {mirror}')


if __name__ == '__main__':
    main()
