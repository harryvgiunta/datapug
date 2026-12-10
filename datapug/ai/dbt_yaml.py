"""Request-local dbt YAML tools. Only the IDE's reviewed Apply writes files."""
from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from pathlib import Path

from ruamel.yaml import YAML
from ruamel.yaml.error import YAMLError

from datapug._dbt_doc_discovery import model_output_patterns
from datapug._dbt_properties import nested_owner
from datapug.ai.context import _tool
from datapug.ai.dbt_create import fence_echo
from datapug.ai.dbt_model_sources import ModelInputs
from datapug.dbt import DbtError
from datapug.dbt_create import project_file_destination
from datapug.dbt_edits import DbtDraft
from datapug.dbt_files import DbtFile, DbtFiles
from datapug.dbt_index import DbtIndex
from datapug.dbt_source_edits import MissingSource, plan_model_sources, plan_source_table, validate_source_bindings
from datapug.dbt_ignore import DbtIgnore
from datapug.dbt_profiles import DbtTargetSettings

_SUFFIXES = {".yml", ".yaml"}
_WINDOW = 12_000
_MAX_FILE = 512 * 1024
_MAX_CAPTURE = 2 * 1024 * 1024
_TEXT = {"type": "string"}
_OFFSET = {"type": "integer", "minimum": 0, "maximum": 2**31 - 1}
DraftReader = Callable[[DbtFiles, str], DbtFile]

YAML_TOOLS = (
    _tool("stage_dbt_source", "Register a physical schema and table for review; reuse existing source names, "
          "table identifiers and declarations. Returns the exact source() expression for the model. Call once "
          "per requested physical relation; omit path unless the user specified a properties file or the "
          "destination is ambiguous. Does not save or execute anything.",
          {"schema": _TEXT, "table": _TEXT, "path": _TEXT}, ("schema", "table")),
    _tool("list_dbt_yaml", "List editable YAML paths in this project, optionally filtered by path substring. "
          "Continue with next_offset.", {"query": _TEXT, "offset": _OFFSET}),
    _tool("read_dbt_yaml", "Read a project-relative YAML file, including earlier staged edits in this turn. "
          "Continue with next_offset. A missing file returns exists=false and empty text.",
          {"path": _TEXT, "offset": _OFFSET}, ("path",)),
    _tool("edit_dbt_yaml", "After read_dbt_yaml, stage an exact text replacement for manual Apply. Supply a "
          "unique old_text including its indentation. For a missing or empty file use old_text=''. The result "
          "must be valid YAML. Do not use this tool to register a source; use stage_dbt_source for that.",
          {"path": _TEXT, "old_text": _TEXT, "new_text": _TEXT}, ("path", "old_text", "new_text")),
)
YAML_TOOL_NAMES = frozenset(tool["function"]["name"] for tool in YAML_TOOLS)


def _validated_yaml(text: str):
    try:
        # BaseLoader checks syntax and duplicate keys without executing tags or expanding merge keys.
        document = YAML(typ="base").load(text)
    except (YAMLError, RecursionError, TypeError, ValueError) as exc:
        raise DbtError("The edit must leave one valid YAML document without duplicate keys.") from exc
    if document is None:
        raise DbtError("The replacement would leave an empty YAML document.")
    return document


def _property_names(models) -> set[str]:
    if not isinstance(models, list):
        raise DbtError("Model companion YAML needs a models list containing literal model names.")
    names = set()
    for item in models:
        name = item.get("name") if isinstance(item, dict) else None
        if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]{0,127}", name) or name in names:
            raise DbtError("Model companion YAML needs distinct literal model names.")
        names.add(name)
    return names


def companion_model_names(text: str) -> set[str]:
    if len(text) > 64_000 or any(ord(c) < 32 and c not in "\r\n\t" for c in text):
        raise DbtError("Use at most 64,000 characters of YAML without control characters.")
    data = _validated_yaml(text)
    if not isinstance(data, dict):
        raise DbtError("Model companion YAML must be a properties mapping.")
    return _property_names(data["models"]) if "models" in data else set()


class DbtYamlTools:
    def __init__(self, home: str, read_file: DraftReader, draft_paths: Iterable[str],
                 review_files: Callable[[], tuple[DraftReader, Iterable[str]]] | None) -> None:
        self.home = home
        self._read_file = read_file
        self._draft_paths = tuple(draft_paths)
        self._review_files = review_files
        self._bindings: dict[tuple[str, str], tuple[str, str, str]] = {}
        self._before: dict[str, DbtFile] = {}
        self.drafts: dict[str, DbtDraft] = {}
        self.used_edit = False  # Even an already-declared source can accompany a dbt SQL conversion.
        self.source_default = ''
        self.target_settings: DbtTargetSettings | None = None
        self._model_review: tuple[str, dict[MissingSource, tuple[str, str]], dict[str, str]] | None = None

    @staticmethod
    def _path(project: DbtFiles, path: str) -> str:
        if len(path) > 1024 or Path(path).suffix.lower() not in _SUFFIXES:
            raise DbtError("Choose a project-relative .yml or .yaml file.")
        canonical = project.editable_path(path).resolve().relative_to(project.root).as_posix()
        if not project.is_ai_readable(canonical):
            raise DbtError("Companion configuration and workflow files are not accessible to AI YAML tools.")
        return canonical

    def _view(self, project: DbtFiles, path: str) -> DbtFile:
        if draft := self.drafts.get(path):
            return DbtFile(draft.text, draft.before.revision, draft.before.bom)
        if path in self._before:
            return self._before[path]
        return self._read_file(project, path)

    def _pin(self, path: str, before: DbtFile) -> DbtFile:
        if path not in self._before:
            if (len(before.text) > _MAX_FILE or len(self._before) >= 32
                    or sum(len(file.text) for file in self._before.values()) + len(before.text) > _MAX_CAPTURE):
                raise DbtError("The YAML request exceeds its file or text budget. Request a smaller edit.")
            self._before[path] = before
        return self._before[path]

    def _stage(self, path: str, before: DbtFile, text: str) -> dict:
        original = self._pin(path, before)
        if len(text) > _MAX_FILE:
            raise DbtError("The edited YAML exceeds the 512 Ki-character limit.")
        if text == original.text:
            self.drafts.pop(path, None)
        else:
            self.drafts[path] = DbtDraft(path, original, text)
        self.used_edit = True
        return {"path": path, "changed": text != before.text, "pending_apply": path in self.drafts, "saved": False}

    def added_model_names(self) -> set[str]:
        """When naming is delegated, only new declarations count, not unrelated existing models."""
        names = set()
        for draft in self.drafts.values():
            if draft.path == "dbt_project.yml":
                continue  # Project configuration, not a properties file.
            after = _validated_yaml(draft.text)
            if not isinstance(after, dict) or "models" not in after:
                continue
            before = _validated_yaml(draft.before.text) if draft.before.text.strip() else None
            existing = _property_names(before["models"]) if isinstance(before, dict) and "models" in before else set()
            names.update(_property_names(after["models"]) - existing)
        return names

    def echo(self, text: str) -> DbtDraft | None:
        matches = [d for d in self.drafts.values() if fence_echo(d.text, text)]
        if len(matches) > 1:
            raise DbtError("Multiple staged YAML files match this fence; specify its path or omit the echo.")
        return matches[0] if matches else None

    def companion(self, project: DbtFiles, model: str, path: str | None, text: str,
                  occupied: tuple[str, ...]) -> DbtDraft:
        """Accept an exact tool echo or create a new companion. Never replace pre-existing YAML from a fence."""
        if path is None:
            if match := self.echo(text):
                return match
            if self.drafts:
                # A non-identical fence covering a staged YAML section could be an attempted revision
                # of that file, not an additional companion. Require an explicit destination.
                sections = _validated_yaml(text).keys() - {"version"}
                for draft in self.drafts.values():
                    staged = _validated_yaml(draft.text)
                    if isinstance(staged, dict) and sections.intersection(staged):
                        raise DbtError("The YAML fence overlaps a staged file. Supply yaml_path or use the YAML edit tool.")
            path = Path(model).with_suffix(".yml").as_posix()
        key = self._path(project, path)
        if staged := self.drafts.get(key):
            if fence_echo(staged.text, text):
                return staged
            raise DbtError("The YAML fence conflicts with the tool-staged edit.")
        key = project_file_destination(project, path, model=False, occupied=occupied)
        return DbtDraft(key, DbtFile("", ""), text)

    def _model_index(self, project: DbtFiles, reader: DraftReader, open_paths: Iterable[str],
                     drafts: dict[str, DbtDraft], dialect: str) -> DbtIndex:
        # Only editable, project-confined pages can contribute to the source/model inventory.
        overlay = {}
        ignored = DbtIgnore(project)
        for path in open_paths:
            try:
                if self._path(project, path) != path or ignored.match_file(path) or nested_owner(project, path):
                    continue
            except DbtError:
                continue
            overlay[path] = reader(project, path).text
        overlay.update((p, d.text) for p, d in drafts.items() if not d.new_model)
        return DbtIndex(project, overlay, dialect=dialect, target_settings=self.target_settings)

    def _source_plan(self, index, effective, requests, paths):
        if not requests:
            return {}, []
        need_outputs = any(r.physical or index.resolve('source', (r.group, r.table), {}) is None for r in requests)
        outputs = model_output_patterns(index, index.artifact_target) if need_outputs else set()
        return plan_model_sources(index, effective, requests, paths, self.source_default, outputs)

    def model_sources(self, project: DbtFiles, model: DbtDraft, drafts: dict[str, DbtDraft],
                      request: str, dialect: str, *, reference_sql: str = '') -> str:
        inputs = ModelInputs.parse(model.text, request, dialect, reference_sql=reference_sql)
        if not inputs.sites:
            return model.text
        index = self._model_index(project, self._read_file, self._draft_paths, drafts, dialect)
        resolved = inputs.resolve(index, Path(model.path).stem)
        requests = dict.fromkeys(r for r in resolved.values() if isinstance(r, MissingSource))

        def effective(path: str) -> DbtFile:
            if draft := drafts.get(path):
                return DbtFile(draft.text, draft.before.revision, draft.before.bom)
            return self._view(project, path)

        names, sources = self._source_plan(index, effective, requests.keys(), (*self._draft_paths, *drafts))
        sql = inputs.rewrite(resolved, names)
        for source in sources:
            before = drafts[source.path].before if source.path in drafts else source.before
            self._pin(source.path, before)
            if source.text != before.text:
                drafts[source.path] = DbtDraft(source.path, before, source.text)
        refs = {s.parts[0]: ref.key for s, value in resolved.items() if isinstance(value, str)
                and (ref := index.resolve('ref', s.parts, {}))}
        if names or refs:
            self.used_edit = True
            self._model_review = dialect, names, refs
        return sql

    @property
    def has_bindings(self) -> bool:
        return bool(self._bindings or self._model_review)

    def record_publication(self, path: str, written: DbtFile) -> None:
        if path in self._before:
            self._before[path] = written

    def reviewed_revisions(self, project: DbtFiles, drafts: tuple[DbtDraft, ...]) -> dict[str, str]:
        # Tool calls use the turn's snapshot. Approval uses live editor baselines and fresh disk paths.
        reader, open_paths = self._review_files() if self._review_files else (self._read_file, self._draft_paths)
        ignored = DbtIgnore(project)
        for path, before in self._before.items():
            if ignored.match_file(path) or reader(project, path) != before:
                raise DbtError(f'{path} changed or is now ignored; request a new draft.')
        if self._review_files:
            for draft in drafts:
                if draft.path not in self._before and reader(project, draft.path) != draft.before:
                    raise DbtError(f'{draft.path} changed in the editor; request a new draft.')
        if self.has_bindings:
            yaml_drafts = {d.path: d for d in drafts if Path(d.path).suffix.lower() in _SUFFIXES}
            proposed = {p: DbtFile(d.text, d.before.revision, d.before.bom) for p, d in yaml_drafts.items()}

            def effective(path: str) -> DbtFile:
                return proposed[path] if path in proposed else reader(project, path)

            paths = set(open_paths).union(proposed)
            if self._bindings:
                validate_source_bindings(project, effective, paths, self._bindings)
            if self._model_review:
                dialect, expected, refs = self._model_review
                index = self._model_index(project, reader, paths - proposed.keys(), yaml_drafts, dialect)
                if any(not (ref := index.resolve('ref', (name,), {})) or ref.key != key for name, key in refs.items()):
                    raise DbtError('A referenced model changed; request a new draft.')
                names, sources = self._source_plan(index, effective, expected.keys(), paths)
                if names != expected or any(d.text != d.before.text for d in sources):
                    raise DbtError('A model source binding changed; request a new draft.')
        return {path: before.revision for path, before in self._before.items()}

    def call(self, name: str, args: dict) -> dict:
        try:
            project = DbtFiles(self.home)
        except (DbtError, OSError):
            raise DbtError("Cannot open the configured dbt project. Check its Project Home in Settings.") from None
        if name in {"stage_dbt_source", "list_dbt_yaml"}:
            extra_paths = set(self.drafts)
            for path in self._draft_paths:
                try:
                    extra_paths.add(self._path(project, path))
                except DbtError:
                    continue  # A restored page does not grant project file access.
            if name == "stage_dbt_source":
                path = self._path(project, args["path"]) if "path" in args else None
                draft, source_name, table_name = plan_source_table(
                    project, lambda key: self._view(project, key), args["schema"], args["table"],
                    path=path, draft_paths=extra_paths, default=self.source_default,
                )
                receipt = self._stage(draft.path, draft.before, draft.text)
                self._bindings[args['schema'], args['table']] = (draft.path, source_name, table_name)
                return {**receipt, "source_expression": "{{ source(" + repr(source_name) + ", " + repr(table_name) + ") }}"}
            query = args.get("query", "").casefold()
            ignored = DbtIgnore(project)
            visible = set(project.ai_paths(ignore_directory=ignored.git_ignored)) | extra_paths
            paths = sorted((path for path in visible if Path(path).suffix.lower() in _SUFFIXES
                            and len(path) <= 1024 and query in path.casefold() and not ignored.match_file(path)),
                           key=str.casefold)
            offset = args.get("offset", 0)
            end = offset + 40
            return {"paths": paths[offset:end], "next_offset": end if end < len(paths) else None}

        path = self._path(project, args["path"])
        if DbtIgnore(project).match_file(path):
            raise DbtError("This YAML path is ignored by the dbt project.")
        if name == "edit_dbt_yaml" and path not in self._before:
            raise DbtError("Read this YAML path with read_dbt_yaml before editing it.")
        before = self._view(project, path)
        if name == "read_dbt_yaml":
            self._pin(path, before)
            offset = args.get("offset", 0)
            end = offset + _WINDOW
            return {"path": path, "exists": bool(before.revision or before.text), "offset": offset,
                    "text": before.text[offset:end], "next_offset": end if end < len(before.text) else None}

        old, new = args["old_text"], args["new_text"]
        if len(old) + len(new) > 64_000 or any(ord(c) < 32 and c not in "\r\n\t" for c in new):
            raise DbtError("Use at most 64,000 characters of text without control characters.")
        eol = "\r\n" if "\r\n" in before.text else "\r" if "\r" in before.text else "\n"
        old, new = (part.replace("\r\n", "\n").replace("\r", "\n").replace("\n", eol) for part in (old, new))
        start = before.text.find(old)
        if start < 0 or (not old and before.text) or (old and before.text.find(old, start + 1) != -1):
            raise DbtError("old_text must match exactly once in the current draft. Read it and include more context.")
        text = before.text[:start] + new + before.text[start + len(old):]
        if len(text) > _MAX_FILE:
            raise DbtError("The edited YAML exceeds the 512 Ki-character limit.")
        _validated_yaml(text)
        return self._stage(path, before, text)
