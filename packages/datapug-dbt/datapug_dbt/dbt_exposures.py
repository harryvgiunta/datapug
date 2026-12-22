"""First-class dbt exposure validation, filtering, reviewed YAML lifecycle, and upstream selection."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re
from typing import Literal

import yaml

from datapug_dbt.dbt import DbtError, _SAFE_LOADER, _yaml
from datapug_dbt.dbt_edits import DbtDraft, save_dbt_drafts
from datapug_dbt.dbt_files import DbtFile, DbtFiles
from datapug.git import file_diff
from datapug_dbt.dbt_index import (
    EXPOSURE_MATURITIES,
    EXPOSURE_TYPES,
    DbtExposure,
    DbtExposureOwner,
    DbtIndex,
    DbtResource,
    _exposure_dep_call,
    _resource_name,
)

_DEP_KINDS = frozenset({"model", "source", "seed", "snapshot", "metric"})
_EXPOSURE_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
_URL_SCHEME_RE = re.compile(r"^https?://\S+$", re.IGNORECASE)
_FORM_OWNED_KEYS = frozenset({
    "name", "label", "type", "maturity", "url", "description", "depends_on", "owner", "tags",
})


@dataclass(frozen=True, slots=True)
class ExposureSpec:
    name: str
    type: str
    owner_name: str = ""
    owner_email: str = ""
    label: str = ""
    description: str = ""
    url: str = ""
    maturity: str = ""
    depends_on: tuple[str, ...] = ()
    tags: tuple[str, ...] = ()

    @classmethod
    def from_exposure(cls, exposure: DbtExposure) -> ExposureSpec:
        return cls(
            name=exposure.name,
            type=exposure.type,
            owner_name=exposure.owner.name,
            owner_email=exposure.owner.email,
            label=exposure.label,
            description=exposure.description,
            url=exposure.url,
            maturity=exposure.maturity,
            depends_on=exposure.depends_on,
            tags=exposure.tags,
        )


@dataclass(frozen=True, slots=True)
class ExposureIssue:
    field: str
    severity: Literal["error", "warning"]
    message: str


@dataclass(frozen=True, slots=True)
class ExposurePlan:
    action: Literal["create", "edit", "rename", "delete"]
    path: str
    before: DbtFile
    after_text: str
    exposure_name: str
    old_name: str = ""
    issues: tuple[ExposureIssue, ...] = ()
    impact_notes: tuple[str, ...] = ()

    @property
    def has_errors(self) -> bool:
        return any(issue.severity == "error" for issue in self.issues)

    def diff(self) -> str:
        return file_diff(self.before.text, self.after_text, f"before/{self.path}", f"after/{self.path}")


def dependency_expression(resource: DbtResource, project_package: str = "") -> str:
    """Render an exact canonical dbt depends_on entry for a resource."""
    if resource.kind == "source":
        return f"source({resource.source!r}, {resource.name!r})"
    if resource.kind == "metric":
        if resource.package and project_package and resource.package != project_package:
            return f"metric({resource.package!r}, {resource.name!r})"
        return f"metric({resource.name!r})"
    if resource.package and project_package and resource.package != project_package:
        args = f"{resource.package!r}, {resource.name!r}"
    else:
        args = repr(resource.name)
    if resource.version:
        args += f", version={resource.version!r}"
    return f"ref({args})"


def available_exposure_dependencies(index: DbtIndex) -> tuple[tuple[str, str, DbtResource], ...]:
    """Return sorted (display_label, canonical_depends_on, resource) tuples for the dependency picker."""
    items: list[tuple[str, str, DbtResource]] = []
    seen: set[str] = set()
    for resource in index.resources.values():
        if resource.kind not in _DEP_KINDS:
            continue
        expr = dependency_expression(resource, index.package)
        if expr in seen:
            continue
        seen.add(expr)
        label = f"{resource.label}  ->  {expr}"
        items.append((label, expr, resource))
    items.sort(key=lambda row: (row[2].kind, row[2].name.casefold(), row[1].casefold()))
    return tuple(items)


def validate_exposure(
    subject: ExposureSpec | DbtExposure,
    index: DbtIndex | None,
    *,
    existing_key: str = "",
) -> tuple[ExposureIssue, ...]:
    """Validate required metadata, enums, name uniqueness, and depends_on resolution."""
    spec = ExposureSpec.from_exposure(subject) if isinstance(subject, DbtExposure) else subject
    issues: list[ExposureIssue] = []

    name = spec.name.strip()
    if not name:
        issues.append(ExposureIssue("name", "error", "Exposure name is required."))
    elif not _EXPOSURE_NAME_RE.fullmatch(name):
        issues.append(ExposureIssue("name", "error", "Exposure name must use letters, digits, and underscores."))
    elif index is not None:
        for key, other in index.exposures.items():
            if key != existing_key and other.name.casefold() == name.casefold():
                issues.append(ExposureIssue("name", "error", f"An exposure named {name!r} already exists in {other.path or 'manifest'}."))
                break

    exp_type = spec.type.strip().lower()
    if not exp_type:
        issues.append(ExposureIssue("type", "error", "Exposure type is required (dashboard, notebook, analysis, ml, application)."))
    elif exp_type not in EXPOSURE_TYPES:
        issues.append(ExposureIssue("type", "error", f"Invalid exposure type {spec.type!r}; expected one of {', '.join(sorted(EXPOSURE_TYPES))}."))

    if not spec.owner_name.strip() and not spec.owner_email.strip():
        issues.append(ExposureIssue("owner", "error", "Exposure owner requires at least owner.name or owner.email."))

    maturity = spec.maturity.strip().lower()
    if maturity and maturity not in EXPOSURE_MATURITIES:
        issues.append(ExposureIssue("maturity", "error", f"Invalid maturity {spec.maturity!r}; expected high, medium, or low."))

    url = spec.url.strip()
    if url and not _URL_SCHEME_RE.fullmatch(url):
        issues.append(ExposureIssue("url", "warning", "Exposure URL should start with http:// or https://."))

    if not spec.depends_on:
        issues.append(ExposureIssue("depends_on", "warning", "Exposure declares no depends_on upstream dependencies."))
    elif index is not None:
        for dep in spec.depends_on:
            parsed = _exposure_dep_call(dep)
            if parsed is None:
                issues.append(ExposureIssue("depends_on", "error", f"Unparseable dependency expression: {dep!r}"))
                continue
            kind, args, kwargs = parsed
            if index.resolve(kind, args, kwargs, package=index.package) is None:
                issues.append(ExposureIssue("depends_on", "error", f"Unresolved dependency: {dep!r}"))

    return tuple(issues)


def validate_index_exposures(index: DbtIndex) -> dict[str, tuple[ExposureIssue, ...]]:
    """Validate every exposure in a DbtIndex."""
    return {
        key: validate_exposure(exp, index, existing_key=key)
        for key, exp in index.exposures.items()
    }


def filter_exposures(
    index: DbtIndex,
    *,
    owner: str = "",
    maturity: str = "",
    tag: str = "",
    upstream_key: str = "",
    query: str = "",
) -> tuple[DbtExposure, ...]:
    """Filter indexed exposures by owner, maturity, tag, upstream ancestor, or text query."""
    owner_q = owner.strip().casefold()
    maturity_q = maturity.strip().casefold()
    tag_q = tag.strip().casefold()
    text_q = query.strip().casefold()
    up_key = upstream_key.strip()

    matched: list[DbtExposure] = []
    for key, exp in index.exposures.items():
        if owner_q:
            hay = f"{exp.owner.name} {exp.owner.email}".casefold()
            if owner_q not in hay:
                continue
        if maturity_q and exp.maturity.casefold() != maturity_q:
            continue
        if tag_q and not any(tag_q in t.casefold() for t in exp.tags):
            continue
        if up_key:
            ancestors = {dep.key for dep in index.dependencies(key, direction="upstream", transitive=True)}
            if up_key not in ancestors:
                continue
        if text_q:
            hay = f"{exp.name} {exp.label} {exp.description} {exp.type}".casefold()
            if text_q not in hay:
                continue
        matched.append(exp)
    matched.sort(key=lambda e: (e.name.casefold(), e.path.casefold()))
    return tuple(matched)


def exposure_upstream_selector(exposure: DbtExposure, index: DbtIndex) -> tuple[str, tuple[str, ...]]:
    """Return ('+exposure:<name>', upstream_file_paths) for one-click build/test of upstream ancestors."""
    if not _resource_name(exposure.name):
        raise DbtError(f"Invalid exposure name for dbt selection: {exposure.name!r}")
    ancestors = index.dependencies(exposure.key, direction="upstream", transitive=True)
    paths = tuple(sorted({dep.path for dep in ancestors if dep.path}))
    return f"+exposure:{exposure.name}", paths


def _selector_references(project: DbtFiles, exposure_name: str) -> tuple[str, ...]:
    doc = project.read("selectors.yml", missing=True)
    if not doc.revision or not doc.text:
        return ()
    pattern = re.compile(rf"(?<![A-Za-z0-9_])exposure:{re.escape(exposure_name)}(?![A-Za-z0-9_])")
    try:
        root = yaml.compose(doc.text, Loader=_SAFE_LOADER)
    except yaml.YAMLError:
        hits = [
            f"selectors.yml:{lineno}"
            for lineno, line in enumerate(doc.text.splitlines(), 1)
            if pattern.search(line)
        ]
        return tuple(hits)

    lines: set[int] = set()

    def _walk(node: yaml.Node | None) -> None:
        if isinstance(node, yaml.MappingNode):
            method_val: str | None = None
            value_node: yaml.ScalarNode | None = None
            for k_node, v_node in node.value:
                if isinstance(k_node, yaml.ScalarNode):
                    key = str(k_node.value).strip()
                    if key == "method" and isinstance(v_node, yaml.ScalarNode):
                        method_val = str(v_node.value).strip().lower()
                    elif key == "value" and isinstance(v_node, yaml.ScalarNode):
                        value_node = v_node
                _walk(v_node)
            if method_val == "exposure" and value_node is not None and str(value_node.value).strip() == exposure_name:
                lines.add(value_node.start_mark.line + 1)
        elif isinstance(node, yaml.SequenceNode):
            for item in node.value:
                _walk(item)
        elif isinstance(node, yaml.ScalarNode):
            if pattern.search(str(node.value)):
                lines.add(node.start_mark.line + 1)

    _walk(root)
    return tuple(f"selectors.yml:{lineno}" for lineno in sorted(lines))


def _exposure_dict(spec: ExposureSpec) -> dict:
    entry: dict = {"name": spec.name.strip()}
    if spec.label.strip():
        entry["label"] = spec.label.strip()
    entry["type"] = spec.type.strip().lower()
    if spec.maturity.strip():
        entry["maturity"] = spec.maturity.strip().lower()
    if spec.url.strip():
        entry["url"] = spec.url.strip()
    if spec.description.strip():
        entry["description"] = spec.description.strip()
    if spec.depends_on:
        entry["depends_on"] = list(spec.depends_on)
    owner: dict[str, str] = {}
    if spec.owner_name.strip():
        owner["name"] = spec.owner_name.strip()
    if spec.owner_email.strip():
        owner["email"] = spec.owner_email.strip()
    if owner:
        entry["owner"] = owner
    clean_tags = [t.strip() for t in spec.tags if t.strip()]
    if clean_tags:
        entry["tags"] = clean_tags
    return entry


def _render_exposure_yaml_item(spec: ExposureSpec, indent: int = 2, newline: str = "\n") -> str:
    dumped = yaml.safe_dump([_exposure_dict(spec)], sort_keys=False, allow_unicode=True)
    prefix = " " * indent
    lines = [prefix + line if line else "" for line in dumped.splitlines()]
    return newline.join(lines) + newline


def _line_starts(text: str) -> list[int]:
    starts = [0]
    for match in re.finditer(r"\r\n?|\n", text):
        starts.append(match.end())
    return starts


def _find_exposure_node(root: yaml.Node | None, name: str) -> tuple[yaml.SequenceNode | None, int, yaml.Node | None]:
    if not isinstance(root, yaml.MappingNode):
        return None, -1, None
    for key_node, val_node in root.value:
        if isinstance(key_node, yaml.ScalarNode) and key_node.value == "exposures" and isinstance(val_node, yaml.SequenceNode):
            for idx, item in enumerate(val_node.value):
                if isinstance(item, yaml.MappingNode):
                    for k, v in item.value:
                        if isinstance(k, yaml.ScalarNode) and k.value == "name" and isinstance(v, yaml.ScalarNode) and v.value == name:
                            return val_node, idx, item
            return val_node, -1, None
    return None, -1, None


def _entry_span(text: str, seq: yaml.SequenceNode, idx: int) -> tuple[int, int, int]:
    """Compute exact (start_offset, end_offset, dash_indent) of sequence item idx in block YAML."""
    starts = _line_starts(text)
    item = seq.value[idx]
    start_line = item.start_mark.line
    # Walk back onto the line containing the leading `- ` dash if the mapping started on the next line.
    line_start = starts[start_line]
    # Find the `-` belonging to this sequence entry on or immediately before start_line.
    scan_line = start_line
    while scan_line > 0 and not text[starts[scan_line]:item.start_mark.index].lstrip().startswith("-"):
        scan_line -= 1
    entry_start = starts[scan_line]
    dash_col = text.find("-", entry_start) - entry_start
    indent = max(0, dash_col)

    if idx + 1 < len(seq.value):
        next_item = seq.value[idx + 1]
        next_line = next_item.start_mark.line
        while next_line > scan_line and not text[starts[next_line]:next_item.start_mark.index].lstrip().startswith("-"):
            next_line -= 1
        # Keep any blank lines or comment lines immediately preceding the next sibling item!
        end_line = next_line
        while end_line > scan_line + 1:
            prev_start = starts[end_line - 1]
            prev_end = starts[end_line]
            stripped = text[prev_start:prev_end].strip()
            if not stripped or stripped.startswith("#"):
                end_line -= 1
            else:
                break
        entry_end = starts[end_line]
    else:
        # PyYAML sets end_mark to column 0 of the *next* line (e.g. a following `models:`
        # top-level section) once a block mapping ends; never consume that following line.
        if item.end_mark.column == 0:
            end_line = item.end_mark.line
        else:
            end_line = item.end_mark.line + 1
        while end_line > scan_line + 1 and end_line < len(starts):
            prev_start = starts[end_line - 1]
            prev_end = starts[end_line]
            stripped = text[prev_start:prev_end].strip()
            if not stripped or stripped.startswith("#"):
                end_line -= 1
            else:
                break
        if end_line < len(starts):
            entry_end = starts[end_line]
        else:
            entry_end = len(text)
    return entry_start, entry_end, indent


def _patch_exposure_entry(
    text: str,
    item_node: yaml.MappingNode,
    entry_start: int,
    entry_end: int,
    indent: int,
    spec: ExposureSpec,
    newline: str,
) -> str:
    """Surgical field-level YAML patch preserving human comments, blank lines, and custom key ordering."""
    desired = _exposure_dict(spec)
    starts = _line_starts(text)
    key_indent = indent + 2
    if item_node.value:
        first_k = item_node.value[0][0]
        if first_k.start_mark.column > indent:
            key_indent = first_k.start_mark.column

    # Map existing top-level keys of this exposure to their exact (key_start, line_start, span_end, parsed_val).
    existing_keys: list[tuple[str, int, int, int, object, yaml.Node]] = []
    loader = _SAFE_LOADER(text)
    try:
        pairs = list(item_node.value)
        for i, (k_node, v_node) in enumerate(pairs):
            if not isinstance(k_node, yaml.ScalarNode):
                continue
            k_name = str(k_node.value)
            k_line = k_node.start_mark.line
            # For the first key, starts on the `- name:` line; keep `- ` prefix intact when patching.
            if i + 1 < len(pairs):
                next_k_line = pairs[i + 1][0].start_mark.line
                # Walk backwards past blank/comment lines belonging to the NEXT key!
                end_ln = next_k_line
                while end_ln > k_line + 1:
                    s = text[starts[end_ln - 1]:starts[end_ln]].strip()
                    if not s or s.startswith("#"):
                        end_ln -= 1
                    else:
                        break
                span_end = starts[end_ln]
            else:
                span_end = entry_end
            val = loader.construct_object(v_node, deep=True)
            existing_keys.append((k_name, k_node.start_mark.index, starts[k_line], span_end, val, v_node))
    finally:
        loader.dispose()

    # Preserve custom subkeys under owner: (e.g. slack/team) if the existing mapping had any.
    for k_name, _, _, _, old_val, _ in existing_keys:
        if k_name == "owner" and isinstance(old_val, dict):
            extra_owner = {ek: ev for ek, ev in old_val.items() if ek not in {"name", "email"}}
            if extra_owner:
                merged_owner = dict(desired.get("owner", {}))
                merged_owner.update(extra_owner)
                desired["owner"] = merged_owner
            break

    def _render_field(k: str, v: object, *, first_on_dash_line: bool) -> str:
        dumped = yaml.safe_dump({k: v}, sort_keys=False, allow_unicode=True).rstrip("\r\n")
        dlines = dumped.splitlines()
        prefix = " " * key_indent
        if first_on_dash_line:
            out_lines = [dlines[0], *(prefix + ln for ln in dlines[1:])]
        else:
            out_lines = [prefix + ln for ln in dlines]
        return newline.join(out_lines) + newline

    # Collect surgical edits inside [entry_start, entry_end] (applied right-to-left).
    # Never delete keys outside _FORM_OWNED_KEYS (preserves meta, config, access, etc. and comments).
    edits: list[tuple[int, int, str]] = []
    present_names: set[str] = {k_name for k_name, *_ in existing_keys}
    handled_indices: set[int] = set()

    for idx_k, (k_name, k_idx, line_start, span_end, old_val, _v_node) in enumerate(existing_keys):
        if idx_k in handled_indices:
            continue
        if k_name not in _FORM_OWNED_KEYS:
            continue
        is_first = idx_k == 0
        if k_name not in desired:
            if not is_first:
                edits.append((line_start, span_end, ""))
            else:
                # Never delete the `- ` dash line or drop non-form keys/comments when the first key is cleared.
                # Look for the first surviving key to promote onto the `- ` line if no comments intervene.
                first_survivor = next(
                    (j for j in range(1, len(existing_keys))
                     if existing_keys[j][0] not in _FORM_OWNED_KEYS or existing_keys[j][0] in desired),
                    None,
                )
                if first_survivor is not None:
                    # Check whether any comment/non-empty lines sit between keys 0..first_survivor.
                    surv_name, surv_k_idx, surv_line_start, surv_span_end, surv_old_val, _ = existing_keys[first_survivor]
                    has_intervening_comment = any(
                        text[existing_keys[m][3]:existing_keys[m + 1][2]].strip()
                        for m in range(first_survivor)
                    )
                    if not has_intervening_comment:
                        for m in range(1, first_survivor):
                            handled_indices.add(m)
                        handled_indices.add(first_survivor)
                        if surv_name in _FORM_OWNED_KEYS and surv_old_val != desired[surv_name]:
                            edits.append((k_idx, surv_span_end, _render_field(surv_name, desired[surv_name], first_on_dash_line=True)))
                        else:
                            edits.append((k_idx, surv_k_idx, ""))
                    else:
                        # Preserve intervening comment lines by keeping the bare `-` dash line.
                        edits.append((k_idx, span_end, newline))
                else:
                    edits.append((k_idx, span_end, newline))
        elif old_val != desired[k_name]:
            if is_first:
                edits.append((k_idx, span_end, _render_field(k_name, desired[k_name], first_on_dash_line=True)))
            else:
                edits.append((line_start, span_end, _render_field(k_name, desired[k_name], first_on_dash_line=False)))

    # Append newly added keys cleanly at the end of the mapping (preserving all existing key order & comments).
    added_chunks = [
        _render_field(k, v, first_on_dash_line=False)
        for k, v in desired.items()
        if k not in present_names
    ]

    patched = text[entry_start:entry_end]
    for abs_start, abs_end, repl in sorted(edits, key=lambda e: e[0], reverse=True):
        rel_start = abs_start - entry_start
        rel_end = abs_end - entry_start
        patched = patched[:rel_start] + repl + patched[rel_end:]
    if added_chunks:
        if patched and not patched.endswith(("\n", "\r")):
            patched += newline
        patched += "".join(added_chunks)
    return patched


def _normalize_target_path(project: DbtFiles, path: str) -> str:
    clean = path.strip() or "models/exposures.yml"
    if Path(clean).suffix.lower() not in {".yml", ".yaml"}:
        raise DbtError("Exposures must be stored in a .yml or .yaml file inside the dbt project.")
    resolved = project.editable_path(clean)
    rel = resolved.relative_to(project.root).as_posix()
    if not project.is_ai_readable(rel):
        raise DbtError("Exposures cannot be placed in companion/CI configuration directories.")
    return rel


def plan_create_or_edit_exposure(
    project: DbtFiles,
    index: DbtIndex | None,
    spec: ExposureSpec,
    *,
    path: str = "models/exposures.yml",
    existing: DbtExposure | None = None,
) -> ExposurePlan:
    """Build a reviewed YAML creation, update, or rename plan for one exposure."""
    target_path = _normalize_target_path(project, existing.path if existing and existing.path else path)
    issues = validate_exposure(spec, index, existing_key=existing.key if existing else "")
    before = project.read(target_path, missing=True)
    newline = "\r\n" if "\r\n" in before.text else "\n"
    impact_notes: list[str] = []

    is_rename = existing is not None and existing.name != spec.name.strip()
    action: Literal["create", "edit", "rename"] = (
        "create" if existing is None else ("rename" if is_rename else "edit")
    )

    if not before.revision or not before.text.strip():
        rendered = _render_exposure_yaml_item(spec, indent=2, newline=newline)
        after_text = f"version: 2{newline}{newline}exposures:{newline}{rendered}"
    else:
        data = _yaml(before.text, project.root / target_path)
        root = yaml.compose(before.text, Loader=_SAFE_LOADER)
        seq, idx, _ = _find_exposure_node(root, existing.name if existing is not None else spec.name.strip())
        if existing is not None and idx < 0:
            raise DbtError(f"Exposure {existing.name!r} was not found in {target_path}. Refresh and try again.")
        if existing is None and idx >= 0:
            raise DbtError(f"Exposure {spec.name.strip()!r} already exists in {target_path}.")

        if seq is not None and idx >= 0:
            start, end, indent = _entry_span(before.text, seq, idx)
            item_node = seq.value[idx]
            if isinstance(item_node, yaml.MappingNode):
                rendered = _patch_exposure_entry(before.text, item_node, start, end, indent, spec, newline)
            else:
                rendered = _render_exposure_yaml_item(spec, indent=indent, newline=newline)
            after_text = before.text[:start] + rendered + before.text[end:]
        elif seq is not None:
            # Append to existing exposures: sequence preserving all existing entries & comments.
            indent = 2
            if seq.value:
                _, insert_at, indent = _entry_span(before.text, seq, len(seq.value) - 1)
            else:
                insert_at = len(before.text)
            sep = "" if (insert_at == 0 or before.text[insert_at - 1] in "\r\n") else newline
            rendered = _render_exposure_yaml_item(spec, indent=indent, newline=newline)
            after_text = before.text[:insert_at] + sep + rendered + before.text[insert_at:]
        else:
            # File exists without an exposures: section; append cleanly at end.
            sep = "" if before.text.endswith(("\n", "\r")) else newline
            rendered = _render_exposure_yaml_item(spec, indent=2, newline=newline)
            after_text = before.text + sep + newline + f"exposures:{newline}" + rendered

        # Verify structural validity of resulting YAML.
        parsed_after = _yaml(after_text, project.root / target_path)
        if not isinstance(parsed_after.get("exposures"), list):
            raise DbtError("Generated exposures YAML did not validate cleanly.")
        if isinstance(data, dict) and "exposures" in data and existing is None:
            if len(parsed_after["exposures"]) != len(data["exposures"]) + 1:
                raise DbtError("Exposure YAML insertion changed an unexpected number of entries.")

    if is_rename and existing is not None:
        sel_refs = _selector_references(project, existing.name)
        if sel_refs:
            impact_notes.append(
                f"selectors.yml references exposure:{existing.name} at {', '.join(sel_refs)} — update selectors after rename."
            )
        else:
            impact_notes.append(f"No selectors.yml references found for exposure:{existing.name}.")

    return ExposurePlan(
        action=action,
        path=target_path,
        before=before,
        after_text=after_text,
        exposure_name=spec.name.strip(),
        old_name=existing.name if existing is not None else "",
        issues=issues,
        impact_notes=tuple(impact_notes),
    )


def plan_delete_exposure(
    project: DbtFiles,
    index: DbtIndex | None,
    exposure: DbtExposure,
) -> ExposurePlan:
    """Plan a reviewed YAML deletion of one exposure with selector & dependency impact notes."""
    if not exposure.path:
        raise DbtError(f"Exposure {exposure.name!r} comes from a manifest/package and has no local YAML file.")
    target_path = _normalize_target_path(project, exposure.path)
    before = project.read(target_path)
    data = _yaml(before.text, project.root / target_path)
    root = yaml.compose(before.text, Loader=yaml.SafeLoader)
    seq, idx, _ = _find_exposure_node(root, exposure.name)
    if seq is None or idx < 0:
        raise DbtError(f"Exposure {exposure.name!r} was not found in {target_path}. Refresh and try again.")

    start, end, _ = _entry_span(before.text, seq, idx)
    if len(seq.value) == 1 and isinstance(root, yaml.MappingNode):
        # Remove the now-empty exposures: key block cleanly (leave remaining keys intact).
        exp_key_line = None
        for key_node, val_node in root.value:
            if val_node is seq:
                exp_key_line = key_node.start_mark.line
                break
        starts = _line_starts(before.text)
        block_start = starts[exp_key_line] if exp_key_line is not None else start
        after_text = before.text[:block_start] + before.text[end:]
        if not after_text.strip():
            after_text = "version: 2\n"
    else:
        after_text = before.text[:start] + before.text[end:]

    parsed_after = _yaml(after_text, project.root / target_path)
    old_count = len(data.get("exposures", [])) if isinstance(data, dict) else 0
    new_count = len(parsed_after.get("exposures", [])) if isinstance(parsed_after, dict) else 0
    if new_count != max(0, old_count - 1):
        raise DbtError("Exposure deletion did not cleanly remove exactly one entry.")

    impact_notes: list[str] = []
    if exposure.depends_on:
        impact_notes.append(f"Removes exposure tracking over {len(exposure.depends_on)} upstream dependenc{'y' if len(exposure.depends_on) == 1 else 'ies'}.")
    sel_refs = _selector_references(project, exposure.name)
    if sel_refs:
        impact_notes.append(f"WARNING: selectors.yml references exposure:{exposure.name} at {', '.join(sel_refs)}.")
    if index is not None:
        downstream = index.downstream.get(exposure.key, ())
        if downstream:
            impact_notes.append(f"WARNING: {len(downstream)} downstream node(s) reference this exposure.")

    return ExposurePlan(
        action="delete",
        path=target_path,
        before=before,
        after_text=after_text,
        exposure_name=exposure.name,
        old_name=exposure.name,
        impact_notes=tuple(impact_notes),
    )


def apply_exposure_plan(project: DbtFiles, plan: ExposurePlan) -> dict[str, DbtFile]:
    """Write a reviewed exposure YAML plan with revision/conflict verification."""
    if plan.has_errors:
        first_err = next(issue.message for issue in plan.issues if issue.severity == "error")
        raise DbtError(f"Cannot apply exposure with validation errors: {first_err}")
    return save_dbt_drafts(project, (DbtDraft(plan.path, plan.before, plan.after_text),))
