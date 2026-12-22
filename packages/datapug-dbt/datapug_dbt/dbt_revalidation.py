"""Offline inspection, local log reading, and explicit revalidation of historical dbt runs."""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
import os
from pathlib import Path
import re
import stat

from datapug_dbt.dbt import DbtError, _artifact_directory, _linked, _safe_root
from datapug_dbt.dbt_files import DbtFiles
from datapug_dbt.dbt_investigation import failure_evidence
from datapug_dbt.dbt_profiles import DbtTargetSettings, diagnose_postgres_route, route_fingerprint
from datapug_dbt.dbt_run import (
    _ARTIFACTS,
    DbtNodeResult,
    DbtRun,
    _read_current,
    find_dbt_runtime,
)
from datapug_dbt.run_history import RunRecord

_ANSI_ESCAPE = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\-_])")
_MAX_LOG_TAIL_BYTES = 64 * 1024


@dataclass(frozen=True)
class HistoricalRunInspection:
    """Offline diff + artifact/route revalidation report for a saved dbt run."""

    record: RunRecord
    file_changes: tuple[tuple[str, str], ...] = ()
    artifact_dir: Path | None = None
    log_file: Path | None = None
    artifact_status: str = ""
    route_status: str = ""
    revalidated_run: DbtRun | None = None
    revalidated_evidence: dict[str, DbtNodeResult] = field(default_factory=dict)

    def preferred_node_id(self, requested: str = "") -> str:
        if requested and requested in self.revalidated_evidence:
            return requested
        if requested and requested.startswith(("test.", "unit_test.")):
            # Never silently substitute a different test when the user highlighted a specific unavailable test.
            return ""
        return next(iter(self.revalidated_evidence), "")


def _safe_project_subpath(root: Path, relative: str) -> Path | None:
    if not relative:
        return None
    parts = [p for p in relative.replace("\\", "/").split("/") if p]
    if not parts or any(p in {".", ".."} for p in parts):
        return None
    candidate = root
    for part in parts:
        candidate = candidate / part
        if _linked(candidate):
            return None
    try:
        resolved = candidate.resolve()
        if not resolved.is_relative_to(root.resolve()):
            return None
    except OSError:
        return None
    return candidate


def _find_local_log(root: Path, record: RunRecord, project: DbtFiles | None) -> Path | None:
    candidates: list[str] = []
    if record.log_dir:
        candidates.append(record.log_dir)
    if project is not None and isinstance(project.config.get("log-path"), str):
        candidates.append(project.config["log-path"])
    candidates.append("logs")
    for rel in dict.fromkeys(candidates):
        folder = _safe_project_subpath(root, rel)
        if folder is None or not folder.is_dir():
            continue
        log_path = folder / "dbt.log"
        try:
            if not _linked(log_path) and log_path.is_file():
                return log_path
        except OSError:
            continue
    return None


def read_local_dbt_log(log_file: Path, *, max_bytes: int = _MAX_LOG_TAIL_BYTES) -> str:
    """Read a bounded, ANSI-sanitized tail of a local dbt.log file without following symlinks."""
    if _linked(log_file):
        raise DbtError("Refusing to read a symlinked log file.")
    try:
        info = log_file.lstat()
        if not stat.S_ISREG(info.st_mode):
            raise DbtError("Log target is not a regular file.")
        with log_file.open("rb") as handle:
            truncated = info.st_size > max_bytes
            if truncated:
                handle.seek(info.st_size - max_bytes)
            raw = handle.read(max_bytes + 1)
    except OSError as exc:
        raise DbtError(f"Could not read local dbt log: {exc.strerror or exc}") from None
    text = raw.decode("utf-8", errors="replace")
    if truncated:
        first_nl = text.find("\n")
        if first_nl >= 0:
            text = text[first_nl + 1:]
        text = f"… (showing last {max_bytes // 1024} KiB of {log_file.name})\n" + text
    cleaned = _ANSI_ESCAPE.sub("", text)
    return "".join(ch if (ch in "\r\n\t" or (ch.isprintable() and ord(ch) >= 32)) else " " for ch in cleaned)


def inspect_historical_run(
    record: RunRecord,
    *,
    target_settings: DbtTargetSettings,
    runtime_path: str = "",
    source=None,
    env: Mapping[str, str] | None = None,
) -> HistoricalRunInspection:
    """Compare a historical dbt run against current files, artifacts, and target without running SQL or dbt."""
    active_env = os.environ if env is None else env
    try:
        root = _safe_root(record.project)
        project = DbtFiles(root)
    except (DbtError, OSError) as exc:
        return HistoricalRunInspection(
            record=record,
            artifact_status=f"Project unavailable: {exc}",
            route_status="Cannot verify target without an accessible dbt project.",
        )

    # 1. Report what changed on disk for every recorded node file since the run.
    changes: list[tuple[str, str]] = []
    seen_paths: set[str] = set()
    for node in record.nodes.values():
        if not node.path or node.path in seen_paths:
            continue
        seen_paths.add(node.path)
        try:
            current_file = project.read(node.path, missing=True)
            if not current_file.revision:
                state = "missing on disk"
            elif node.revision and current_file.revision != node.revision:
                state = "modified since run"
            else:
                state = "unchanged"
        except (DbtError, OSError):
            state = "unreadable"
        changes.append((node.path, state))

    log_file = _find_local_log(root, record, project)

    # 2. Resolve current target and check PostgreSQL route diagnosis.
    try:
        target = target_settings.resolve(project.root, project.config)
    except (DbtError, OSError) as exc:
        target = None
        route_status = f"Target unavailable: {exc}"
    else:
        if target is None:
            route_status = "No workspace dbt target is currently configured."
        elif target.adapter == "postgres":
            diag = diagnose_postgres_route(target, active_env, source=source)
            if diag.route is not None and diag.matches_native is True:
                route_status = (
                    f"Verified PostgreSQL route ({target.profile}/{target.name} → "
                    f"{diag.route.host}:{diag.route.port}/{diag.route.database}.{diag.route.schema}) matches native connection."
                )
            elif diag.route is not None and diag.matches_native is False:
                route_status = (
                    f"PostgreSQL route verified ({diag.route.host}:{diag.route.port}/{diag.route.database}.{diag.route.schema}), "
                    f"but {diag.native_mismatch}"
                )
            elif diag.route is not None:
                route_status = (
                    f"Verified PostgreSQL route ({target.profile}/{target.name} → "
                    f"{diag.route.host}:{diag.route.port}/{diag.route.database}.{diag.route.schema})."
                )
            else:
                route_status = f"Route unverified: {diag.reason}"
        else:
            route_status = f"Target {target.profile}/{target.name} uses adapter {target.adapter!r} (row investigation requires PostgreSQL)."

    # 3. Locate artifact directory and check whether manifest.json + run_results.json still match.
    art_dir: Path | None = None
    if record.artifact_dir:
        art_dir = _safe_project_subpath(root, record.artifact_dir)
    if art_dir is None and target is not None:
        try:
            art_dir = _safe_project_subpath(root, _artifact_directory(project.config, target).as_posix())
        except DbtError:
            art_dir = None

    if art_dir is None or not art_dir.is_dir():
        return HistoricalRunInspection(
            record=record,
            file_changes=tuple(changes),
            artifact_dir=art_dir,
            log_file=log_file,
            artifact_status="Local dbt artifact directory was not found.",
            route_status=route_status,
        )

    manifest_path = art_dir / "manifest.json"
    results_path = art_dir / "run_results.json"
    if not manifest_path.is_file() or not results_path.is_file():
        return HistoricalRunInspection(
            record=record,
            file_changes=tuple(changes),
            artifact_dir=art_dir,
            log_file=log_file,
            artifact_status=f"Missing manifest.json or run_results.json in {art_dir.relative_to(root).as_posix()}.",
            route_status=route_status,
        )

    try:
        stamps = []
        loaded: dict[str, dict] = {}
        for filename in _ARTIFACTS:
            art_file = art_dir / filename
            parsed = _read_current(art_file, parse=True)
            if parsed is None:
                raise DbtError(f"Could not safely read {filename}.")
            stamp, payload = parsed
            if not isinstance(payload, dict):
                raise DbtError(f"{filename} did not contain a JSON object.")
            loaded[filename] = payload
            stamps.append(stamp)
        manifest = loaded["manifest.json"]
        results = loaded["run_results.json"]
    except (DbtError, OSError, ValueError) as exc:
        return HistoricalRunInspection(
            record=record,
            file_changes=tuple(changes),
            artifact_dir=art_dir,
            log_file=log_file,
            artifact_status=f"Could not read local artifacts: {exc}",
            route_status=route_status,
        )

    raw_m_meta = manifest.get("metadata")
    m_meta: dict = raw_m_meta if isinstance(raw_m_meta, dict) else {}
    raw_r_meta = results.get("metadata")
    r_meta: dict = raw_r_meta if isinstance(raw_r_meta, dict) else {}
    raw_r_args = results.get("args")
    r_args: dict = raw_r_args if isinstance(raw_r_args, dict) else {}
    art_inv = str(m_meta.get("invocation_id") or "")
    res_inv = str(r_meta.get("invocation_id") or "")
    if not art_inv or art_inv != res_inv:
        return HistoricalRunInspection(
            record=record,
            file_changes=tuple(changes),
            artifact_dir=art_dir,
            log_file=log_file,
            artifact_status="manifest.json and run_results.json belong to different invocations.",
            route_status=route_status,
        )
    if not record.invocation_id:
        return HistoricalRunInspection(
            record=record,
            file_changes=tuple(changes),
            artifact_dir=art_dir,
            log_file=log_file,
            artifact_status=(
                "This legacy run record has no saved invocation ID, so local artifacts cannot be safely matched "
                "to it. File drift and local logs remain viewable."
            ),
            route_status=route_status,
        )
    if art_inv != record.invocation_id:
        return HistoricalRunInspection(
            record=record,
            file_changes=tuple(changes),
            artifact_dir=art_dir,
            log_file=log_file,
            artifact_status=(
                f"Artifacts in {art_dir.relative_to(root).as_posix()} now belong to a newer invocation "
                f"({art_inv[:8]}… != {record.invocation_id[:8]}…); rerun dbt to investigate current failures."
            ),
            route_status=route_status,
        )
    if target is None or r_args.get("profile") != target.profile or r_args.get("target") != target.name:
        return HistoricalRunInspection(
            record=record,
            file_changes=tuple(changes),
            artifact_dir=art_dir,
            log_file=log_file,
            artifact_status=(
                f"Artifacts target ({r_args.get('profile', '?')}/{r_args.get('target', '?')}) "
                f"does not match current workspace target ({target.profile + '/' + target.name if target else 'none'})."
            ),
            route_status=route_status,
        )
    if record.target and record.target != f"{target.profile} / {target.name}":
        return HistoricalRunInspection(
            record=record,
            file_changes=tuple(changes),
            artifact_dir=art_dir,
            log_file=log_file,
            artifact_status=(
                f"Historical run target ({record.target}) differs from current workspace target "
                f"({target.profile} / {target.name})."
            ),
            route_status=route_status,
        )

    # 4. Prove original PostgreSQL destination continuity before authorizing any DB investigation.
    if target.adapter != "postgres":
        return HistoricalRunInspection(
            record=record,
            file_changes=tuple(changes),
            artifact_dir=art_dir,
            log_file=log_file,
            artifact_status=(
                f"Matched local artifacts in {art_dir.relative_to(root).as_posix()} (invocation {art_inv[:8]}…), "
                f"but row investigation requires a verified PostgreSQL target."
            ),
            route_status=route_status,
        )
    route = diagnose_postgres_route(target, active_env, source=source).route
    if not record.route_digest:
        return HistoricalRunInspection(
            record=record,
            file_changes=tuple(changes),
            artifact_dir=art_dir,
            log_file=log_file,
            artifact_status=(
                f"Matched local artifacts in {art_dir.relative_to(root).as_posix()} (invocation {art_inv[:8]}…), "
                "but the original run did not record a verified destination fingerprint. Rerun dbt to investigate."
            ),
            route_status=route_status,
        )
    if route is None:
        return HistoricalRunInspection(
            record=record,
            file_changes=tuple(changes),
            artifact_dir=art_dir,
            log_file=log_file,
            artifact_status=(
                f"Matched local artifacts in {art_dir.relative_to(root).as_posix()} (invocation {art_inv[:8]}…), "
                "but the current PostgreSQL route could not be verified."
            ),
            route_status=route_status,
        )
    if route_fingerprint(target, route) != record.route_digest:
        mismatch_note = (
            "Destination changed since this run: the current PostgreSQL route for this profile/target "
            "does not match the original run's verified destination fingerprint. Revalidation refused."
        )
        return HistoricalRunInspection(
            record=record,
            file_changes=tuple(changes),
            artifact_dir=art_dir,
            log_file=log_file,
            artifact_status=(
                f"Local artifacts match invocation {art_inv[:8]}…, but destination continuity could not be proved."
            ),
            route_status=f"{mismatch_note} ({route_status})",
        )
    try:
        runtime = find_dbt_runtime(project.root, runtime_path, target=target)
    except (DbtError, OSError):
        runtime = find_dbt_runtime(project.root, "", target=target)

    model_rev = ""
    if record.file:
        try:
            model_rev = project.read(record.file).revision
        except (DbtError, OSError):
            model_rev = ""

    revalidated_run = DbtRun(
        root=project.root,
        verb=str(r_args.get("which") or "build"),
        selector="",
        target=target,
        artifact_dir=art_dir,
        log_dir=log_file.parent if log_file is not None else (project.root / "logs"),
        runtime=runtime,
        model_path=record.file if model_rev else "",
        source_revision=model_rev,
        project_revision=project.config_revision,
        package=project.name,
    )

    raw_nodes = manifest.get("nodes")
    nodes_map: dict = raw_nodes if isinstance(raw_nodes, dict) else {}
    raw_rows = results.get("results")
    rows_list: list = raw_rows if isinstance(raw_rows, list) else []
    rows_by_id = {
        row["unique_id"]: row
        for row in rows_list
        if isinstance(row, dict) and isinstance(row.get("unique_id"), str)
    }

    def matching_sql_revision(rel: str, raw_code: object) -> str:
        if not isinstance(raw_code, str):
            return ""
        try:
            disk = project.read(rel)
        except (DbtError, OSError):
            return ""
        return disk.revision if disk.text == raw_code else ""

    store_flag = bool(r_args.get("store_failures"))
    traced_models: dict = {}
    evidence_map: dict[str, DbtNodeResult] = {}
    stamp_tuple = tuple(stamps)
    for idx, row in enumerate(rows_list):
        if not isinstance(row, dict):
            continue
        uid = row.get("unique_id")
        if not isinstance(uid, str) or uid not in record.nodes:
            continue
        node_dict = nodes_map.get(uid)
        if not isinstance(node_dict, dict):
            continue
        rec_node = record.nodes[uid]
        path = rec_node.path or str(node_dict.get("original_file_path") or "").replace("\\", "/")
        if not path:
            continue
        try:
            disk_rev = project.read(path).revision
        except (DbtError, OSError):
            continue
        if rec_node.revision and disk_rev != rec_node.revision:
            continue  # Modified test file since run: do not authorize stale reads.
        ev = failure_evidence(
            project, manifest, rows_by_id, node_dict, row, path,
            stamp_tuple, store_flag, traced_models, disk_rev,
            matching_sql_revision, idx, route,
        )
        if ev is not None:
            evidence_map[uid] = DbtNodeResult(
                unique_id=uid,
                status=rec_node.status,
                reason=rec_node.reason,
                path=path,
                row=rec_node.row,
                evidence=ev,
                test_revision=disk_rev,
                source_revision=disk_rev,
                rows_affected=rec_node.rows_affected,
                execution_time=rec_node.execution_time,
            )

    art_rel = art_dir.relative_to(root).as_posix()
    art_msg = (
        f"Verified matching local artifacts in {art_rel} (invocation {art_inv[:8]}…). "
        + (
            f"{len(evidence_map)} failed test(s) ready for explicit investigation."
            if evidence_map
            else "No unchanged failed tests available for row investigation."
        )
    )
    return HistoricalRunInspection(
        record=record,
        file_changes=tuple(changes),
        artifact_dir=art_dir,
        log_file=log_file,
        artifact_status=art_msg,
        route_status=route_status,
        revalidated_run=revalidated_run if evidence_map else None,
        revalidated_evidence=evidence_map,
    )
