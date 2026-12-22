"""Deterministic dbt artifact attachment and reference validation helpers."""
from __future__ import annotations

from dataclasses import dataclass

from datapug_dbt.dbt import DbtError
from datapug_dbt.dbt_files import file_revision
from datapug_dbt.dbt_index import DbtIndex, template_calls


@dataclass(frozen=True)
class ArtifactAttachment:
    unique_id: str
    call: str
    columns: tuple[tuple[str, str], ...]
    revisions: tuple[str, ...]


def artifact_attachment(index: DbtIndex, key: str, *, share_columns: bool) -> ArtifactAttachment | None:
    if not key:
        return None
    item = index.resources.get(key)
    if item is None or item.kind not in {"model", "source"}:
        raise DbtError("The selected model or source changed. Choose it again.")
    if item.kind == "source":
        args, kwargs = (item.source, item.name), {}
        kind = "source"
        identity = f"source.{item.package}.{item.source}.{item.name}"
    else:
        args, kwargs = (item.package, item.name), {"version": item.version} if item.version else {}
        kind = "ref"
        identity = f"model.{item.package}.{item.name}" + (f".v{item.version}" if item.version else "")
    if index.resolve(kind, args, kwargs) != item:
        raise DbtError("The selected resource is ambiguous in this project.")
    arguments = [repr(arg) for arg in args] + [f"{name}={value!r}" for name, value in kwargs.items()]
    revisions = tuple(
        file_revision(index.read(path))
        for path in dict.fromkeys((item.path, item.properties_path))
        if path
    )
    columns = tuple((col.name, col.type) for col in item.columns[:128]) if share_columns else ()
    return ArtifactAttachment(identity, f"{kind}({', '.join(arguments)})", columns, revisions)


def check_artifact_references(index: DbtIndex, sql: str, key: str) -> None:
    attached = False
    for call in template_calls(sql, strict=True):
        if call.dynamic:
            continue
        target = index.resolve(call.kind, call.args, call.kwargs)
        if target is None:
            row = sql.count("\n", 0, call.start) + 1
            raise DbtError(
                f"Line {row}: missing or ambiguous literal {call.kind}({', '.join(map(repr, call.args))})."
            )
        attached |= target.key == key
    if key and not attached:
        raise DbtError("The draft does not reference the selected model or source.")
