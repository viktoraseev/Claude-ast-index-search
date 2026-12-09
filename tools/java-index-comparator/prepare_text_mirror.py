#!/usr/bin/env python3
"""Stage Java source copies for Index MCP text searches."""

import argparse
import re
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory
from xml.etree import ElementTree as XML

from common import ToolError, java_code_without_literals, java_files, source_snapshot
from idea_model import model_fingerprint, verify_text_mirror


def create_model(root: Path, model: Path) -> None:
    root = root.resolve(strict=True)
    if model.exists() or model.is_symlink():
        raise ToolError('IntelliJ model already exists')
    model = model.resolve()
    if not root.is_dir() or model.is_relative_to(root) or root.is_relative_to(model):
        raise ToolError('Java source and IntelliJ model must be separate directories')
    roots = {}
    for source in java_files(root):
        code = java_code_without_literals(source.read_text(encoding='utf-8'))
        match = re.search(r'\bpackage\s+([\w.$]+)\s*;', code)
        package = match[1].split('.') if match else []
        directory = source.parent
        while package and directory != root and directory.name == package[-1]:
            package.pop()
            directory = directory.parent
        prefix = '.'.join(package)
        if roots.setdefault(directory, prefix) != prefix:
            raise ToolError('Conflicting Java package prefixes for a source directory')
    if not roots:
        raise ToolError('target has no Java source files')

    project = XML.Element('project', version='4')
    component = XML.SubElement(project, 'component', name='ProjectModuleManager')
    modules = XML.SubElement(component, 'modules')
    XML.SubElement(modules, 'module', fileurl='file://$PROJECT_DIR$/sources.iml',
                   filepath='$PROJECT_DIR$/sources.iml')

    module = XML.Element('module', type='JAVA_MODULE', version='4')
    component = XML.SubElement(module, 'component', name='NewModuleRootManager', inheritCompilerOutput='true')
    content_roots = {}
    for directory, prefix in sorted(roots.items()):
        content = next((element for parent, element in content_roots.items()
                        if directory.is_relative_to(parent)), None)
        if content is None:
            content = XML.SubElement(component, 'content', url=directory.as_uri())
            content_roots[directory] = content
        folder = XML.SubElement(content, 'sourceFolder', url=directory.as_uri(), isTestSource='false')
        if prefix:
            folder.set('packagePrefix', prefix)
    XML.SubElement(component, 'orderEntry', type='inheritedJdk')
    XML.SubElement(component, 'orderEntry', type='sourceFolder', forTests='false')

    model.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix='.audit-model-stage-', dir=model.parent) as temporary:
        staged = Path(temporary) / 'model'
        idea = staged / '.idea'
        idea.mkdir(parents=True)
        XML.ElementTree(project).write(idea / 'modules.xml', encoding='utf-8', xml_declaration=True)
        XML.ElementTree(module).write(staged / 'sources.iml', encoding='utf-8', xml_declaration=True)
        staged.rename(model)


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
    parser.add_argument('--create-model', action='store_true', help='Create a minimal IntelliJ model in a new directory')
    arguments = parser.parse_args()
    try:
        if arguments.create_model:
            create_model(arguments.project_root, arguments.mcp_idea_model)
        mirror, files = prepare(arguments.project_root, arguments.mcp_idea_model)
    except (OSError, ToolError) as error:
        parser.exit(1, f'{error}\n')
    print(f'Staged {files} Java files in {mirror}')


if __name__ == '__main__':
    main()
