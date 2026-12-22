"""Offline model test inventory and human-readable formatting for dbt models."""
from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from datapug_dbt.dbt import DbtError
from datapug_dbt.dbt_index import DbtIndex, DbtResource, DbtTest
from datapug_dbt.dbt_run_status import is_failed_node_status
from datapug_dbt.run_history import RunNode, RunRecord

_MAX_SQL_PREVIEW = 8192
_MAX_VALUES_SHOWN = 6
_CONFIG_KEYS = frozenset({
    "severity", "where", "store_failures", "store_failures_as",
    "error_if", "warn_if", "limit", "fail_calc", "tags", "alias",
    "schema", "database", "enabled",
})
_META_KEYS = frozenset({"name", "description", "arguments", "config", "meta"})
_CATEGORY_ORDER = {"column": 0, "model": 1, "singular": 2, "unit": 3}


@dataclass(frozen=True, slots=True)
class ModelTestDetail:
    key: str
    name: str
    test_type: str
    category: str  # "column" | "model" | "singular" | "unit"
    column: str = ""
    summary: str = ""
    severity: str = "error"
    where: str = ""
    tags: tuple[str, ...] = ()
    description: str = ""
    arguments: tuple[tuple[str, str], ...] = ()
    config_items: tuple[tuple[str, str], ...] = ()
    unit_inputs: tuple[str, ...] = ()
    unit_expect: str = ""
    sql_preview: str = ""
    path: str = ""
    row: int = 0
    owner_key: str = ""
    owner_version: str = ""
    status: str = ""  # "pass" | "fail" | "warn" | "error" | "stale" | ""
    status_detail: str = ""
    run_id: str = ""
    run_node_id: str = ""
    can_investigate: bool = False


@dataclass(frozen=True, slots=True)
class ModelTestInventory:
    model_path: str
    model_name: str
    model_keys: tuple[str, ...]
    tests: tuple[ModelTestDetail, ...]
    columns: tuple[str, ...] = ()
    untested_columns: tuple[str, ...] = ()


def _node_to_python(node: yaml.Node | None, *, depth: int = 0) -> Any:
    if node is None or depth > 12:
        return None
    if isinstance(node, yaml.ScalarNode):
        return node.value
    if isinstance(node, yaml.SequenceNode):
        return [_node_to_python(child, depth=depth + 1) for child in node.value[:64]]
    if isinstance(node, yaml.MappingNode):
        out: dict[str, Any] = {}
        for k_node, v_node in node.value[:64]:
            if isinstance(k_node, yaml.ScalarNode):
                out[k_node.value] = _node_to_python(v_node, depth=depth + 1)
        return out
    return None


def _find_yaml_sequence_item_at_row(root: yaml.Node | None, row: int) -> yaml.Node | None:
    """Locate the narrowest YAML sequence item starting at ``row`` (0-based)."""
    best: yaml.Node | None = None

    def walk(node: yaml.Node, depth: int = 0) -> None:
        nonlocal best
        if depth > 24:
            return
        if isinstance(node, yaml.SequenceNode):
            for child in node.value:
                if child.start_mark.line == row:
                    if best is None or (child.end_mark.index - child.start_mark.index) < (
                        best.end_mark.index - best.start_mark.index
                    ):
                        best = child
                if child.start_mark.line <= row <= child.end_mark.line:
                    walk(child, depth + 1)
        elif isinstance(node, yaml.MappingNode):
            for _, value in node.value:
                if value.start_mark.line <= row <= value.end_mark.line:
                    walk(value, depth + 1)

    if root is not None:
        walk(root)
    return best


def _format_value(val: Any) -> str:
    if val is None:
        return "null"
    if isinstance(val, list):
        shown = [_format_value(item) for item in val[:_MAX_VALUES_SHOWN]]
        extra = f" (+{len(val) - _MAX_VALUES_SHOWN} more)" if len(val) > _MAX_VALUES_SHOWN else ""
        return ", ".join(shown) + extra
    if isinstance(val, dict):
        pairs = [f"{k}={_format_value(v)}" for k, v in list(val.items())[:6]]
        extra = ", …" if len(val) > 6 else ""
        return "{" + ", ".join(pairs) + extra + "}"
    return " ".join(str(val).split())


def _generic_summary(test_type: str, args: dict[str, Any], where: str) -> str:
    short = test_type.rsplit(".", 1)[-1].casefold()
    if short == "not_null":
        base = "Must not be NULL"
    elif short == "unique":
        base = "Values must be unique"
    elif short == "accepted_values":
        values = args.get("values")
        if isinstance(values, list) and values:
            shown = [repr(str(v)) for v in values[:_MAX_VALUES_SHOWN]]
            extra = f" (+{len(values) - _MAX_VALUES_SHOWN} more)" if len(values) > _MAX_VALUES_SHOWN else ""
            base = "Allowed: " + ", ".join(shown) + extra
        else:
            base = "Values must match allowed list"
    elif short == "relationships":
        to = str(args.get("to") or "").strip()
        field = str(args.get("field") or "").strip()
        if to and field:
            base = f"References {to}.{field}"
        elif to:
            base = f"References {to}"
        else:
            base = "Foreign-key relationship check"
    elif args:
        pairs = [f"{k}: {_format_value(v)}" for k, v in list(args.items())[:3]]
        base = " · ".join(pairs)
    else:
        base = "Custom generic test"
    if where:
        short_where = " ".join(where.split())
        if len(short_where) > 48:
            short_where = short_where[:47] + "…"
        base += f" (where {short_where})"
    return base[:140]


def _extract_generic_details(
    test: DbtTest,
    resource: DbtResource | None,
    yaml_tree: yaml.Node | None,
) -> dict[str, Any]:
    item = _find_yaml_sequence_item_at_row(yaml_tree, test.row) if yaml_tree is not None else None
    parsed = _node_to_python(item) if item is not None else None
    options: dict[str, Any] = {}
    if isinstance(parsed, dict) and len(parsed) == 1:
        _, raw_opts = next(iter(parsed.items()))
        if isinstance(raw_opts, dict):
            options = raw_opts

    raw_config_val = options.get("config")
    raw_config: dict[str, Any] = raw_config_val if isinstance(raw_config_val, dict) else {}
    raw_args_val = options.get("arguments")
    raw_args: dict[str, Any] = raw_args_val if isinstance(raw_args_val, dict) else {}

    config: dict[str, Any] = {}
    for k in _CONFIG_KEYS:
        if k in raw_config:
            config[k] = raw_config[k]
        elif k in options:
            config[k] = options[k]

    args: dict[str, Any] = dict(raw_args)
    for k, v in options.items():
        if k not in _CONFIG_KEYS and k not in _META_KEYS and k not in args:
            args[k] = v

    custom_name = str(options.get("name") or "").strip()
    description = str(options.get("description") or "").strip()
    severity = str(config.get("severity") or "error").strip() or "error"
    where = str(config.get("where") or "").strip()
    raw_tags = config.get("tags")
    tags = (
        tuple(str(t) for t in raw_tags if str(t).strip())
        if isinstance(raw_tags, list)
        else ((str(raw_tags),) if isinstance(raw_tags, str) and raw_tags.strip() else ())
    )
    arg_pairs = tuple((str(k), _format_value(v)) for k, v in args.items())
    cfg_pairs = tuple((str(k), _format_value(v)) for k, v in config.items() if k != "enabled")
    display_name = custom_name or test.type
    summary = _generic_summary(test.type, args, where)
    if not summary and resource is not None:
        summary = resource.name
    return {
        "name": display_name,
        "summary": summary,
        "severity": severity,
        "where": where,
        "tags": tags,
        "description": description,
        "arguments": arg_pairs,
        "config_items": cfg_pairs,
    }


def _extract_unit_details(
    test: DbtTest,
    resource: DbtResource | None,
    yaml_tree: yaml.Node | None,
) -> dict[str, Any]:
    item = _find_yaml_sequence_item_at_row(yaml_tree, test.row) if yaml_tree is not None else None
    parsed = _node_to_python(item) if item is not None else None
    data = parsed if isinstance(parsed, dict) else {}
    name = str(data.get("name") or (resource.name if resource is not None else test.key)).strip()
    description = str(data.get("description") or "").strip()

    inputs: list[str] = []
    raw_given = data.get("given")
    if isinstance(raw_given, list):
        for entry in raw_given:
            if not isinstance(entry, dict):
                continue
            inp = str(entry.get("input") or "input").strip()
            fmt = str(entry.get("format") or "dict").strip()
            rows = entry.get("rows")
            if isinstance(rows, list):
                inputs.append(f"{inp}: {len(rows)} row{'s' if len(rows) != 1 else ''}")
            elif isinstance(rows, str) and rows.strip():
                inputs.append(f"{inp}: {fmt} fixture")
            else:
                inputs.append(f"{inp} ({fmt})")

    expect_summary = ""
    expect_count = ""
    raw_expect = data.get("expect")
    if isinstance(raw_expect, dict):
        fmt = str(raw_expect.get("format") or "dict").strip()
        rows = raw_expect.get("rows")
        if isinstance(rows, list):
            expect_count = f"{len(rows)} expected row{'s' if len(rows) != 1 else ''}"
            lines = [f"Format: {fmt} ({expect_count})"]
            for idx, row_item in enumerate(rows[:6], 1):
                lines.append(f"  Row {idx}: {_format_value(row_item)}")
            if len(rows) > 6:
                lines.append(f"  … (+{len(rows) - 6} more rows)")
            expect_summary = "\n".join(lines)
        elif isinstance(rows, str) and rows.strip():
            expect_count = f"{fmt} fixture"
            preview = rows.strip()
            if len(preview) > 1200:
                preview = preview[:1199] + "…"
            expect_summary = f"Format: {fmt}\n{preview}"
        else:
            expect_summary = f"Format: {fmt}"

    config_items: list[tuple[str, str]] = []
    if isinstance(data.get("overrides"), dict):
        config_items.append(("overrides", _format_value(data["overrides"])))
    if isinstance(data.get("config"), dict):
        for k, v in data["config"].items():
            config_items.append((str(k), _format_value(v)))

    if description:
        summary = " ".join(description.split())[:120]
    else:
        in_part = f"{len(inputs)} input{'s' if len(inputs) != 1 else ''}" if inputs else "No inputs"
        summary = f"{in_part} → {expect_count}" if expect_count else in_part

    return {
        "name": name,
        "summary": summary,
        "description": description,
        "unit_inputs": tuple(inputs),
        "unit_expect": expect_summary,
        "config_items": tuple(config_items),
    }


def _extract_singular_details(
    index: DbtIndex,
    test: DbtTest,
    resource: DbtResource | None,
) -> dict[str, Any]:
    name = resource.name if resource is not None else (Path(test.path).stem if test.path else test.key)
    sql_preview = ""
    if test.path:
        try:
            text = index.read(test.path)
            sql_preview = text[:_MAX_SQL_PREVIEW]
            if len(text) > _MAX_SQL_PREVIEW:
                sql_preview += "\n-- (preview truncated)"
        except (DbtError, OSError):
            sql_preview = ""
    first_line = ""
    for line in sql_preview.splitlines():
        stripped = line.strip()
        if stripped and not stripped.startswith("--"):
            first_line = stripped
            break
    summary = (first_line[:110] + ("…" if len(first_line) > 110 else "")) if first_line else "Singular SQL test"
    return {
        "name": name,
        "summary": summary,
        "sql_preview": sql_preview,
    }


def _parse_run_uid(unique_id: str) -> tuple[str, str]:
    kind, _, rest = unique_id.partition(".")
    name = rest.partition(".")[2] or unique_id
    if kind == "test":
        base, _, suffix = name.rpartition(".")
        if base and len(suffix) == 10 and all(ch in "0123456789abcdef" for ch in suffix):
            return kind, base
    return kind, name


def _match_run_node(
    test: DbtTest,
    category: str,
    display_name: str,
    model_name: str,
    runs: tuple[RunRecord, ...],
) -> tuple[RunRecord, RunNode] | None:
    norm_path = test.path.replace("\\", "/").lstrip("./")
    model_fold = model_name.casefold()
    col_fold = test.column.casefold()
    type_short = test.type.rsplit(".", 1)[-1].casefold()
    type_flat = test.type.replace(".", "_").casefold()
    name_fold = display_name.casefold()

    for record in runs:
        if record.kind != "dbt" or record.status == "running":
            continue
        for node in record.nodes.values():
            r_kind, r_name = _parse_run_uid(node.unique_id)
            r_name_fold = r_name.casefold()
            rn_path = node.path.replace("\\", "/").lstrip("./")
            if category == "unit":
                if r_kind != "unit_test":
                    continue
                if (
                    r_name_fold == name_fold
                    or r_name_fold == f"{model_fold}.{name_fold}"
                    or (norm_path and rn_path == norm_path and node.row == test.row)
                ):
                    return record, node
            elif category == "singular":
                if r_kind != "test":
                    continue
                if (norm_path and rn_path == norm_path) or r_name_fold == name_fold:
                    return record, node
            else:
                if r_kind != "test":
                    continue
                if norm_path and rn_path == norm_path and node.row is not None and node.row == test.row:
                    return record, node
                if name_fold and name_fold != test.type.casefold() and r_name_fold == name_fold:
                    return record, node
                if model_fold and (r_name_fold.startswith(f"{type_short}_{model_fold}_")
                                   or r_name_fold.startswith(f"{type_flat}_{model_fold}_")
                                   or r_name_fold == f"{type_short}_{model_fold}"
                                   or r_name_fold == f"{type_flat}_{model_fold}"):
                    if not col_fold:
                        return record, node
                    after_model = r_name_fold.split(f"_{model_fold}_", 1)[-1]
                    if after_model == col_fold or after_model.startswith(f"{col_fold}__"):
                        return record, node
    return None


def _normalize_status(node_status: str, *, stale: bool) -> str:
    word = node_status.casefold()
    if word in {"pass", "passed", "success", "succeeded"}:
        return "stale" if stale else "pass"
    if word in {"warn", "warning"}:
        return "warn"
    if is_failed_node_status(word):
        return "error" if "error" in word else "fail"
    return ""


def collect_model_tests(
    index: DbtIndex,
    model_path: str,
    *,
    analyzed_columns: Iterable[str] = (),
    runs: Iterable[RunRecord] = (),
    can_investigate: Callable[[str, str], bool] | None = None,
    dirty_paths: frozenset[str] = frozenset(),
) -> ModelTestInventory:
    """Collect and enrich all tests attached to a dbt model file offline."""
    norm_model = model_path.replace("\\", "/").lstrip("./")
    resources = tuple(r for r in index.for_path(norm_model) if r.kind == "model")
    model_name = resources[0].name if resources else Path(norm_model).stem
    model_keys = tuple(r.key for r in resources)
    run_list = tuple(runs)

    yaml_cache: dict[str, yaml.Node | None] = {}

    def yaml_tree_for(path: str) -> yaml.Node | None:
        if not path or Path(path).suffix.lower() not in {".yml", ".yaml"}:
            return None
        if path not in yaml_cache:
            try:
                text = index.read(path)
                yaml_cache[path] = yaml.compose(text, Loader=getattr(yaml, "CBaseLoader", yaml.BaseLoader))
            except (DbtError, OSError, yaml.YAMLError, RecursionError):
                yaml_cache[path] = None
        return yaml_cache[path]

    details: list[ModelTestDetail] = []
    seen_keys: set[tuple[str, str]] = set()
    for owner in resources:
        version_label = f"v{owner.version}" if owner.version else ""
        for test in index.tests.get(owner.key, ()):
            dedup = (owner.key, test.key)
            if dedup in seen_keys:
                continue
            seen_keys.add(dedup)
            res = index.resources.get(test.key)
            if test.type == "unit":
                category = "unit"
                extra = _extract_unit_details(test, res, yaml_tree_for(test.path))
            elif test.type == "singular":
                category = "singular"
                extra = _extract_singular_details(index, test, res)
            elif test.column:
                category = "column"
                extra = _extract_generic_details(test, res, yaml_tree_for(test.path))
            else:
                category = "model"
                extra = _extract_generic_details(test, res, yaml_tree_for(test.path))

            matched = _match_run_node(test, category, extra["name"], owner.name, run_list)
            status = ""
            status_detail = ""
            run_id = ""
            run_node_id = ""
            investigable = False
            if matched is not None:
                record, rn = matched
                stale = norm_model in dirty_paths or (bool(test.path) and test.path in dirty_paths)
                status = _normalize_status(rn.status, stale=stale)
                run_id = record.id
                run_node_id = rn.unique_id
                investigable = bool(can_investigate is not None and can_investigate(record.id, rn.unique_id))
                if status == "stale":
                    status_detail = "Passed earlier, but model or test draft changed since the run."
                elif rn.reason:
                    status_detail = rn.reason
                else:
                    status_detail = f"Last run: {rn.status}"

            details.append(
                ModelTestDetail(
                    key=test.key,
                    name=extra["name"],
                    test_type=test.type,
                    category=category,
                    column=test.column,
                    summary=extra.get("summary", ""),
                    severity=extra.get("severity", "error"),
                    where=extra.get("where", ""),
                    tags=extra.get("tags", ()),
                    description=extra.get("description", ""),
                    arguments=extra.get("arguments", ()),
                    config_items=extra.get("config_items", ()),
                    unit_inputs=extra.get("unit_inputs", ()),
                    unit_expect=extra.get("unit_expect", ""),
                    sql_preview=extra.get("sql_preview", ""),
                    path=test.path,
                    row=test.row,
                    owner_key=owner.key,
                    owner_version=version_label,
                    status=status,
                    status_detail=status_detail,
                    run_id=run_id,
                    run_node_id=run_node_id,
                    can_investigate=investigable,
                )
            )

    details.sort(key=lambda item: (
        _CATEGORY_ORDER.get(item.category, 9),
        item.column.casefold(),
        item.name.casefold(),
        item.owner_version,
        item.path,
        item.row,
    ))

    # Build known column list (declared in YAML + analyzed SQL output + any tested column).
    col_map: dict[str, str] = {}
    for owner in resources:
        for col in owner.columns:
            col_map.setdefault(col.name.casefold(), col.name)
    for col_name in analyzed_columns:
        if col_name:
            col_map.setdefault(col_name.casefold(), col_name)
    tested_cols: set[str] = set()
    for item in details:
        if item.column:
            tested_cols.add(item.column.casefold())
            col_map.setdefault(item.column.casefold(), item.column)

    columns = tuple(col_map.values())
    untested = tuple(col for key, col in col_map.items() if key not in tested_cols)
    return ModelTestInventory(
        model_path=norm_model,
        model_name=model_name,
        model_keys=model_keys,
        tests=tuple(details),
        columns=columns,
        untested_columns=untested,
    )


def format_test_detail(test: ModelTestDetail) -> str:
    """Format a test into clean, human-readable lines (no raw YAML)."""
    category_label = {
        "column": f"Column test on '{test.column}'",
        "model": "Model-level data test",
        "singular": "Singular SQL test",
        "unit": "Unit test",
    }.get(test.category, test.category)
    lines = [
        f"Test:     {test.name}",
        f"Kind:     {category_label}" + (f" ({test.owner_version})" if test.owner_version else ""),
    ]
    if test.test_type not in {"singular", "unit"} and test.name != test.test_type:
        lines.append(f"Type:     {test.test_type}")
    if test.summary:
        lines.append(f"Checks:   {test.summary}")
    if test.severity and test.category in {"column", "model"}:
        lines.append(f"Severity: {test.severity}")
    if test.status:
        status_label = {
            "pass": "PASS",
            "fail": "FAIL",
            "warn": "WARN",
            "error": "ERROR",
            "stale": "STALE",
        }.get(test.status, test.status.upper())
        lines.append(f"Status:   {status_label}" + (f" — {test.status_detail}" if test.status_detail else ""))
    else:
        lines.append("Status:   Not run yet")
    location = f"{test.path}:{test.row + 1}" if test.path else "(external package / manifest)"
    lines.append(f"Defined:  {location}")

    if test.description:
        lines.extend(["", "Description:", f"  {test.description}"])
    if test.arguments:
        lines.extend(["", "Parameters:"])
        for k, v in test.arguments:
            lines.append(f"  • {k}: {v}")
    if test.config_items:
        lines.extend(["", "Configuration:"])
        for k, v in test.config_items:
            lines.append(f"  • {k}: {v}")
    if test.unit_inputs:
        lines.extend(["", "Mocked inputs:"])
        for inp in test.unit_inputs:
            lines.append(f"  • {inp}")
    if test.unit_expect:
        lines.extend(["", "Expected output:"])
        for line in test.unit_expect.splitlines():
            lines.append(f"  {line}")
    if test.sql_preview:
        lines.extend(["", "SQL:"])
        lines.append(test.sql_preview)
    return "\n".join(lines)
