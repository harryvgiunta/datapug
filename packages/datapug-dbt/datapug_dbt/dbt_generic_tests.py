"""Offline generic-test signatures for the YAML editors, not executable test nodes."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from itertools import islice
from pathlib import Path

from jinja2 import TemplateSyntaxError, nodes

from datapug_dbt.dbt import DbtError, _linked, _literal, _relative, _yaml
from datapug_dbt.dbt_analysis import _DbtParser, _JINJA
from datapug_dbt.dbt_files import DbtFiles, _FILE_LIMIT, _TREE_LIMIT
from datapug_dbt.dbt_ignore import DbtIgnore
from datapug_dbt.dbt_index import _IDENTIFIER, _MAX_PROJECT_TEXT, _MAX_RESOURCES, _declarations, _tags


@dataclass(frozen=True, slots=True)
class GenericTest:
    name: str  # The actual YAML key, including the package namespace when installed.
    column: bool | None  # An optional column_name supports either target.
    required: tuple[str, ...]
    optional: tuple[str, ...]

    def applies_to(self, column: bool) -> bool:
        return self.column is None or self.column == column

    @property
    def hint(self) -> str:
        required = '; '.join(f'arguments.{key}=…' for key in self.required)
        optional = '; '.join(f'arguments.{key}=…' for key in self.optional)
        return ' · '.join(filter(None, (required, f'Optional: {optional}' if optional else '')))


def _signatures(text: str, namespace: str) -> Iterator[GenericTest]:
    # The index lexer skips Jinja comments, raw blocks and strings. Its tolerant
    # declarations also include *unfinished* drafts; require the real closing tag.
    tags = tuple(_tags(text))
    ends = {tag.start for tag in tags if tag.closed and not tag.broken and tag.kind == '%'
            and len(tag.tokens) == 1 and tag.tokens[0].text == 'endtest'}
    for decl in _declarations(tags):
        if decl.kind != 'test' or decl.body_end not in ends or decl.end - decl.start > 8192:
            continue
        try:
            # Parse only the signature, never compile/render the body or defaults.
            block = _DbtParser(_JINJA, text[decl.start:decl.end] + '{% endtest %}').parse().body[0]
        except (TemplateSyntaxError, ValueError, OverflowError, RecursionError):
            continue
        if not isinstance(block, nodes.Macro) or len(block.args) > 128:
            continue
        names = tuple(arg.name for arg in block.args)
        if ('model' not in names or len(set(names)) != len(names)
                or not all(_IDENTIFIER.fullmatch(arg) for arg in names)):
            continue
        split = len(names) - len(block.defaults)
        column = None if 'column_name' in names[split:] else 'column_name' in names
        implicit = {'model', 'column_name'}
        yield GenericTest(namespace + decl.name, column,
                          tuple(key for key in names[:split] if key not in implicit),
                          tuple(key for key in names[split:] if key not in implicit))


def _packages(project: DbtFiles, config: dict) -> Iterator[DbtFiles]:
    # Package trees are deliberately NOT made visible/editable in the parent
    # project. Treat each immediate installed project as a separate read boundary.
    try:
        value = config.get('packages-install-path', 'dbt_packages')
        if not _literal(value):
            return
        relative = _relative(value)
        forbidden = {Path('logs'), Path('target')}
        for key in ('log-path', 'target-path'):
            if key in config:
                forbidden.add(_relative(config[key]))
        if (not relative.parts or any(part.startswith('.') for part in relative.parts)
                or any(relative.is_relative_to(path) for path in forbidden)):
            return
        root = project._path(value)
        for child in islice(root.iterdir(), 128):
            if child.name.startswith('.') or _linked(child) or not child.is_dir():
                continue
            try:
                package = DbtFiles(child)
            except (DbtError, OSError):
                continue
            if (isinstance(package.name, str) and _IDENTIFIER.fullmatch(package.name)
                    and package.name != config.get('name')):
                yield package
    except (DbtError, OSError):
        return  # Missing, dynamic and unconfined install directories are not dependencies.


def _files(project: DbtFiles, config: dict, drafts: Mapping[str, str]) -> Iterator[str]:
    roots: set[Path] = set()
    for key, default in (('test-paths', 'tests'), ('macro-paths', 'macros')):
        paths = config.get(key, [default])
        if not isinstance(paths, list):
            continue
        for value in paths[:128]:
            if not _literal(value):
                continue
            try:
                root = _relative(value)
            except DbtError:
                continue
            roots.add(root / 'generic' if key == 'test-paths' else root)
    if not roots:
        return
    ancestors = {parent for root in roots for parent in root.parents}
    ignored = DbtIgnore(project, drafts)

    def skip(directory: str) -> bool:
        path = Path(directory)
        if path not in ancestors and not any(parent in roots for parent in (path, *path.parents)):
            return True
        return ignored.git_ignored(directory)

    paths = set(project.ai_paths(ignore_directory=skip))
    paths.update(p for p in drafts if project.is_ai_readable(p))
    nested = {Path(p).parent for p in paths if p.endswith('/dbt_project.yml')}
    for path in sorted(paths):
        if not path.lower().endswith('.sql'):
            continue
        parents = Path(path).parents
        if (any(parent in roots for parent in parents) and not any(parent in nested for parent in parents)
                and not ignored.match_file(path)):
            yield path


def discover_generic_tests(home: str | Path, drafts: Mapping[str, str]) -> dict[str, GenericTest]:
    """Read a bounded snapshot, prioritizing authored local definitions over packages."""
    try:
        project = DbtFiles(home)
        config = (_yaml(drafts['dbt_project.yml'], project.root / 'dbt_project.yml')
                  if 'dbt_project.yml' in drafts else project.config)
    except (OSError, DbtError):
        return {}
    if 'dbt_project.yml' in drafts:
        for key in ('log-path', 'target-path', 'packages-install-path'):
            if key in config:
                try:
                    project.excluded.add(_relative(config[key]))
                except DbtError:
                    continue  # As in DbtFiles, an invalid path doesn't hide unrelated files.
    found: dict[str, GenericTest] = {}
    ambiguous: set[str] = set()
    remaining, entries = _MAX_PROJECT_TEXT, _TREE_LIMIT

    def collect(owner: DbtFiles, settings: dict, changes: Mapping[str, str], namespace: str) -> None:
        nonlocal remaining, entries
        try:
            for path in _files(owner, settings, changes):
                entries -= 1
                if entries < 0 or remaining <= 0 or len(found) >= _MAX_RESOURCES:
                    break
                try:
                    text = changes[path] if path in changes else owner.read(path).text
                except (DbtError, OSError):
                    continue
                remaining -= len(text)
                if len(text) > _FILE_LIMIT or remaining < 0 or 'test' not in text:
                    continue
                for test in _signatures(text, namespace):
                    if len(found) >= _MAX_RESOURCES:
                        break
                    if test.name in found and test != found[test.name]:
                        ambiguous.add(test.name)
                    found[test.name] = test
        except (DbtError, OSError):
            return  # Skip an inaccessible tree without losing the other projects.

    collect(project, config, drafts, '')
    for package in _packages(project, config):
        if remaining <= 0 or entries <= 0 or len(found) >= _MAX_RESOURCES:
            break
        collect(package, package.config, {}, package.name + '.')
    return {key: found[key] for key in sorted(found, key=lambda key: ('.' in key, key.casefold(), key))
            if key not in ambiguous}
