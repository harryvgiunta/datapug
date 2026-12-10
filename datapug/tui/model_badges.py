"""Cached workspace model/file status badges for Schema Explorer, dbt Explorer, and Lineage views.

Computes four independent, non-blocking status signals purely from cached in-memory state
(never spawns Git or queries a database per keystroke):
  1. Last-run failure (`[FAIL]`) from WorkspaceRuns history
  2. Pending AI review edits (`[AI]`) from pre-Apply proposals and post-Apply AI_REVIEW locks
  3. Local / custom-baseline Git diff changes (`[GIT+]` / `[GIT~]` / `[GIT-]` / `[GIT!]`)
  4. Branch / tree compare diff changes (`[BR+]` / `[BR~]` / `[BR-]` / `[BR!]`)
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from rich.text import Text

from datapug.ai.dbt_run_fix import FAILED_NODE_STATUSES, is_failed_node_status
from datapug.diff_state import DiffMode
from datapug.lineage_diff import NodeDiffStatus
from datapug.sql import relation_parts

if TYPE_CHECKING:
    from datapug.dbt_index import DbtIndex, DbtResource
    from .app import DataPugApp

_PASSED_NODE_STATUSES = frozenset({"success", "pass", "warn", "partial success"})
_MODEL_RESOURCE_KINDS = frozenset({"model", "seed", "snapshot"})
_SCHEMA_RESOURCE_KINDS = frozenset({"model", "seed", "snapshot", "source"})
_MODEL_FILE_SUFFIXES = frozenset({".sql", ".py", ".csv"})

_STATUS_SYMBOLS = {
    "added": "+",
    "modified": "~",
    "renamed": "~",
    "deleted": "-",
    "impacted": "!",
}

_GIT_BADGE_STYLES = {
    "added": "bold green",
    "modified": "bold yellow",
    "renamed": "bold yellow",
    "deleted": "bold red",
    "impacted": "bold magenta",
}

_BRANCH_BADGE_STYLES = {
    "added": "bold bright_green",
    "modified": "bold bright_cyan",
    "renamed": "bold bright_cyan",
    "deleted": "bold bright_red",
    "impacted": "bold bright_magenta",
}


def _norm_path(path: str) -> str:
    return path.replace("\\", "/").lstrip("./").strip()


def _resolved_str(path: str) -> str:
    if not path:
        return ""
    try:
        return str(Path(path).expanduser().resolve()).casefold()
    except OSError:
        return path.replace("\\", "/").casefold()


def parse_dbt_unique_id(unique_id: str) -> tuple[str, str, str, str]:
    """Parse dbt ``unique_id`` into ``(kind, package, name, version)``."""
    parts = unique_id.split(".")
    if len(parts) < 3:
        return "", "", unique_id, ""
    kind, package = parts[0], parts[1]
    rest = parts[2:]
    version = ""
    if kind == "model" and len(rest) >= 2 and rest[-1].startswith("v") and rest[-1][1:].isdigit():
        version = rest[-1][1:]
        name = ".".join(rest[:-1])
    elif kind == "test" and len(rest) >= 2 and len(rest[-1]) == 10 and all(ch in "0123456789abcdef" for ch in rest[-1]):
        name = ".".join(rest[:-1])
    else:
        name = ".".join(rest)
    return kind, package, name, version


def _impact_status_str(status: NodeDiffStatus) -> str:
    return {
        NodeDiffStatus.ADDED: "added",
        NodeDiffStatus.MODIFIED: "modified",
        NodeDiffStatus.DELETED: "deleted",
        NodeDiffStatus.DOWNSTREAM_IMPACTED: "impacted",
    }.get(status, "")


def _git_xy_status(xy: str) -> str:
    if xy == "??" or "A" in xy:
        return "added"
    if "D" in xy:
        return "deleted"
    if "R" in xy:
        return "renamed"
    return "modified"


@dataclass(frozen=True)
class ModelBadges:
    """Resolved status badges for one model, file, or schema dataset."""

    failed: bool = False
    fail_reason: str = ""
    ai_pending: bool = False
    git_status: str = ""
    git_baseline: str = ""
    branch_status: str = ""
    branch_label: str = ""

    @property
    def any(self) -> bool:
        return bool(self.failed or self.ai_pending or self.git_status or self.branch_status)

    def git_token(self) -> str:
        sym = _STATUS_SYMBOLS.get(self.git_status, "")
        return f"[GIT{sym}]" if sym else ""

    def branch_token(self) -> str:
        sym = _STATUS_SYMBOLS.get(self.branch_status, "")
        return f"[BR{sym}]" if sym else ""

    def plain_tokens(self) -> tuple[str, ...]:
        tokens: list[str] = []
        if self.failed:
            tokens.append("[FAIL]")
        if self.ai_pending:
            tokens.append("[AI]")
        if tok := self.git_token():
            tokens.append(tok)
        if tok := self.branch_token():
            tokens.append(tok)
        return tuple(tokens)

    def rich_text(self) -> Text:
        out = Text()
        first = True

        def add(token: str, style: str) -> None:
            nonlocal first
            if not first:
                out.append(" ")
            out.append(token, style=style)
            first = False

        if self.failed:
            add("[FAIL]", "bold red")
        if self.ai_pending:
            add("[AI]", "bold cyan")
        if tok := self.git_token():
            add(tok, _GIT_BADGE_STYLES.get(self.git_status, "bold yellow"))
        if tok := self.branch_token():
            add(tok, _BRANCH_BADGE_STYLES.get(self.branch_status, "bold bright_cyan"))
        return out

    def tooltip_lines(self) -> tuple[str, ...]:
        lines: list[str] = []
        if self.failed:
            line = "Last run: FAILED"
            if self.fail_reason:
                line += f" · {self.fail_reason}"
            lines.append(line)
        if self.ai_pending:
            lines.append("Pending AI review edits")
        if self.git_status:
            base = self.git_baseline or "HEAD"
            lines.append(f"Git diff ({base}): {self.git_status}")
        if self.branch_status:
            label = self.branch_label or "branch compare"
            lines.append(f"Branch compare ({label}): {self.branch_status}")
        return tuple(lines)


EMPTY_BADGES = ModelBadges()


@dataclass(frozen=True)
class WorkspaceModelBadges:
    """Immutable snapshot of all model/file/dataset badges for the active dbt workspace."""

    enabled: bool = False
    dialect: str = "postgres"
    index: DbtIndex | None = None
    failed_paths: dict[str, str] = field(default_factory=dict)
    failed_model_paths: dict[str, str] = field(default_factory=dict)
    failed_test_paths: dict[str, str] = field(default_factory=dict)
    failed_resources: dict[tuple[str, str, str, str], str] = field(default_factory=dict)
    failed_resources_any_pkg: dict[tuple[str, str, str], str] = field(default_factory=dict)
    failed_model_names: dict[str, str] = field(default_factory=dict)
    ai_paths: frozenset[str] = frozenset()
    ai_node_keys: frozenset[str] = frozenset()
    git_path_status: dict[str, str] = field(default_factory=dict)
    git_node_status: dict[str, str] = field(default_factory=dict)
    git_deleted_model_names: frozenset[str] = frozenset()
    git_baseline: str = ""
    branch_path_status: dict[str, str] = field(default_factory=dict)
    branch_node_status: dict[str, str] = field(default_factory=dict)
    branch_deleted_model_names: frozenset[str] = frozenset()
    branch_label: str = ""
    model_paths_by_stem: dict[str, tuple[str, ...]] = field(default_factory=dict)
    _resource_by_path: dict[str, tuple[DbtResource, ...]] = field(default_factory=dict)

    @classmethod
    def empty(cls) -> WorkspaceModelBadges:
        return cls(enabled=False)

    def signature(self) -> tuple:
        """Compact comparable fingerprint for avoiding redundant widget repaints."""
        if not self.enabled:
            return (False,)
        return (
            True,
            id(self.index),
            tuple(sorted(self.failed_paths.items())),
            tuple(sorted(self.failed_resources.items())),
            tuple(sorted(self.ai_paths)),
            tuple(sorted(self.ai_node_keys)),
            tuple(sorted(self.git_path_status.items())),
            tuple(sorted(self.git_node_status.items())),
            tuple(sorted(self.git_deleted_model_names)),
            self.git_baseline,
            tuple(sorted(self.branch_path_status.items())),
            tuple(sorted(self.branch_node_status.items())),
            tuple(sorted(self.branch_deleted_model_names)),
            self.branch_label,
        )

    def _fail_reason_for_resource(
        self,
        *,
        kind: str,
        package: str,
        name: str,
        version: str,
        node_path: str,
    ) -> tuple[bool, str]:
        k = kind.casefold()
        pkg = package.casefold()
        n = name.casefold()
        if (k, pkg, n, version) in self.failed_resources:
            return True, self.failed_resources[(k, pkg, n, version)]
        if (k, pkg, n, "") in self.failed_resources:
            return True, self.failed_resources[(k, pkg, n, "")]
        if (k, n, version) in self.failed_resources_any_pkg:
            return True, self.failed_resources_any_pkg[(k, n, version)]
        if (k, n, "") in self.failed_resources_any_pkg:
            return True, self.failed_resources_any_pkg[(k, n, "")]
        norm = _norm_path(node_path) if node_path else ""
        if norm:
            if k in _MODEL_RESOURCE_KINDS and norm in self.failed_model_paths:
                return True, self.failed_model_paths[norm]
            if k in {"test", "unit_test"} and norm in self.failed_test_paths and Path(norm).suffix.lower() == ".sql":
                return True, self.failed_test_paths[norm]
        return False, ""

    def for_file(self, path: str) -> ModelBadges:
        if not self.enabled or not path:
            return EMPTY_BADGES
        rel = _norm_path(path)
        failed = rel in self.failed_paths
        fail_reason = self.failed_paths.get(rel, "")
        ai_pending = rel in self.ai_paths
        git_status = self.git_path_status.get(rel, "")
        branch_status = self.branch_path_status.get(rel, "")
        resources = self._resource_by_path.get(rel, ())
        for res in resources:
            if not failed and res.path and _norm_path(res.path) == rel:
                res_failed, res_reason = self._fail_reason_for_resource(
                    kind=res.kind, package=res.package, name=res.name, version=res.version, node_path=res.path
                )
                if res_failed:
                    failed, fail_reason = True, res_reason
            if not ai_pending and res.key in self.ai_node_keys:
                ai_pending = True
            if not git_status and res.key in self.git_node_status:
                git_status = self.git_node_status[res.key]
            if not branch_status and res.key in self.branch_node_status:
                branch_status = self.branch_node_status[res.key]
        if not (failed or ai_pending or git_status or branch_status):
            return EMPTY_BADGES
        return ModelBadges(
            failed=failed,
            fail_reason=fail_reason,
            ai_pending=ai_pending,
            git_status=git_status,
            git_baseline=self.git_baseline if git_status else "",
            branch_status=branch_status,
            branch_label=self.branch_label if branch_status else "",
        )

    def for_node(
        self,
        key: str,
        *,
        node_path: str = "",
        kind: str = "",
        package: str = "",
        name: str = "",
        version: str = "",
    ) -> ModelBadges:
        if not self.enabled:
            return EMPTY_BADGES
        res = self.index.resources.get(key) if self.index is not None else None
        if res is not None:
            node_path = node_path or res.path
            kind = kind or res.kind
            package = package or res.package
            name = name or res.name
            version = version or res.version
        norm = _norm_path(node_path) if node_path else ""
        failed, fail_reason = self._fail_reason_for_resource(
            kind=kind, package=package, name=name, version=version, node_path=norm
        )
        ai_pending = key in self.ai_node_keys or (bool(norm) and norm in self.ai_paths)
        git_status = self.git_node_status.get(key, "") or (self.git_path_status.get(norm, "") if norm else "")
        branch_status = self.branch_node_status.get(key, "") or (self.branch_path_status.get(norm, "") if norm else "")
        if not (failed or ai_pending or git_status or branch_status):
            return EMPTY_BADGES
        return ModelBadges(
            failed=failed,
            fail_reason=fail_reason,
            ai_pending=ai_pending,
            git_status=git_status,
            git_baseline=self.git_baseline if git_status else "",
            branch_status=branch_status,
            branch_label=self.branch_label if branch_status else "",
        )

    def _match_index_resource(self, dataset: str) -> DbtResource | None:
        if self.index is None or not dataset:
            return None
        parts = relation_parts(dataset, dialect=self.dialect) or (dataset,)
        folded_parts = tuple(part.casefold() for part in parts)
        table_name = folded_parts[-1]
        schema_name = folded_parts[-2] if len(folded_parts) >= 2 else ""
        best: tuple[int, str, DbtResource] | None = None
        for res in self.index.resources.values():
            if res.kind not in _SCHEMA_RESOURCE_KINDS:
                continue
            score: int | None = None
            if res.relation:
                res_parts = tuple(
                    p.casefold() for p in (relation_parts(res.relation, dialect=self.dialect) or (res.relation,))
                )
                if res_parts == folded_parts:
                    score = 0
                elif len(res_parts) >= 2 and len(folded_parts) >= 2 and res_parts[-2:] == folded_parts[-2:]:
                    score = 1
                elif res_parts and res_parts[-1] == table_name and (
                    not schema_name or not res.schema or res.schema.casefold() == schema_name
                ):
                    score = 2
            if score is None:
                res_schema = (res.schema or (res.source if res.kind == "source" else "")).casefold()
                res_name = res.name.casefold()
                if schema_name and res_schema == schema_name and res_name == table_name:
                    score = 1
                elif res_name == table_name:
                    score = 2 if (not schema_name or not res_schema or res_schema == schema_name) else 3
                elif res.kind == "source" and res.source and f"{res.source}.{res.name}".casefold() == ".".join(folded_parts):
                    score = 1
            if score is not None:
                candidate = (score, res.key, res)
                if best is None or candidate[:2] < best[:2]:
                    best = candidate
        return best[2] if best is not None else None

    def for_dataset(self, dataset: str) -> ModelBadges:
        if not self.enabled or not dataset:
            return EMPTY_BADGES
        res = self._match_index_resource(dataset)
        if res is not None:
            return self.for_node(res.key)
        parts = relation_parts(dataset, dialect=self.dialect) or (dataset,)
        table_name = parts[-1].casefold()
        failed = table_name in self.failed_model_names
        fail_reason = self.failed_model_names.get(table_name, "")
        ai_pending = False
        git_status = "deleted" if table_name in self.git_deleted_model_names else ""
        branch_status = "deleted" if table_name in self.branch_deleted_model_names else ""
        for path in self.model_paths_by_stem.get(table_name, ()):
            if not failed and path in self.failed_model_paths:
                failed = True
                fail_reason = self.failed_model_paths[path]
            if path in self.ai_paths:
                ai_pending = True
            if not git_status and path in self.git_path_status:
                git_status = self.git_path_status[path]
            if not branch_status and path in self.branch_path_status:
                branch_status = self.branch_path_status[path]
        if not (failed or ai_pending or git_status or branch_status):
            return EMPTY_BADGES
        return ModelBadges(
            failed=failed,
            fail_reason=fail_reason,
            ai_pending=ai_pending,
            git_status=git_status,
            git_baseline=self.git_baseline if git_status else "",
            branch_status=branch_status,
            branch_label=self.branch_label if branch_status else "",
        )


def collect_workspace_badges(ide: DataPugApp) -> WorkspaceModelBadges:
    """Collect all four cached badge signals for the active dbt workspace (zero I/O)."""
    if not ide.session.dbt_enabled:
        return WorkspaceModelBadges.empty()
    home = ide._dbt_home
    if not home:
        return WorkspaceModelBadges.empty()
    workspace_key = ide._workspace_key
    resolved_home = _resolved_str(home)
    dialect = ide.session.dialect
    graph = ide.lineage.graph
    index = graph.index if graph is not None else ide.dbt_authoring._index

    # 1. Last-run failure status per node from WorkspaceRuns (newest finished run wins per node).
    latest_terminal: dict[str, tuple[bool, object]] = {}
    for record in ide.runs.records:
        if record.status == "running":
            continue
        for uid, rnode in record.nodes.items():
            if uid in latest_terminal:
                continue
            status = (rnode.status or "").casefold()
            if is_failed_node_status(status):
                latest_terminal[uid] = (True, rnode)
            elif status in _PASSED_NODE_STATUSES:
                latest_terminal[uid] = (False, rnode)

    failed_paths: dict[str, str] = {}
    failed_model_paths: dict[str, str] = {}
    failed_test_paths: dict[str, str] = {}
    failed_resources: dict[tuple[str, str, str, str], str] = {}
    failed_resources_any_pkg: dict[tuple[str, str, str], str] = {}
    failed_model_names: dict[str, str] = {}
    for uid, (is_failed, rnode) in latest_terminal.items():
        if not is_failed:
            continue
        reason = getattr(rnode, "reason", "") or ""
        kind, pkg, name, version = parse_dbt_unique_id(uid)
        norm = _norm_path(getattr(rnode, "path", "") or "")
        if norm:
            failed_paths.setdefault(norm, reason)
            if kind in _MODEL_RESOURCE_KINDS:
                failed_model_paths.setdefault(norm, reason)
            elif kind in {"test", "unit_test"}:
                failed_test_paths.setdefault(norm, reason)
        if kind and name:
            failed_resources.setdefault((kind.casefold(), pkg.casefold(), name.casefold(), version), reason)
            failed_resources_any_pkg.setdefault((kind.casefold(), name.casefold(), version), reason)
        if kind in _MODEL_RESOURCE_KINDS and name:
            failed_model_names.setdefault(name.casefold(), reason)
            if version:
                failed_model_names.setdefault(f"{name}_v{version}".casefold(), reason)

    # 2. Pending AI review edits: pre-Apply chat proposals + post-Apply shadow-git AI_REVIEW locks.
    ai_paths: set[str] = set()
    ai_node_keys: set[str] = set()
    for chat in ide.ai_chats.chats.values():
        if (
            chat.closed
            or chat.source_key != workspace_key
            or chat.worker is not None
            or chat.proposal is None
            or chat.validation_error
        ):
            continue
        proposal = chat.proposal
        chat_home = ""
        if chat.target is not None and chat.target.dbt_home:
            chat_home = chat.target.dbt_home
        elif chat.context is not None and hasattr(chat.context, "yaml") and getattr(chat.context.yaml, "home", None):
            chat_home = str(chat.context.yaml.home)
        if not chat_home or _resolved_str(chat_home) != resolved_home:
            continue
        for draft in proposal.dbt_drafts:
            if draft.path:
                ai_paths.add(_norm_path(draft.path))
        if proposal.dbt_move is not None:
            for edit in proposal.dbt_move.edits:
                if edit.path:
                    ai_paths.add(_norm_path(edit.path))
        if chat.target is not None and chat.target.dbt_file and (proposal.dbt_document is not None or proposal.queries):
            link_home, link_path, _ = chat.target.dbt_file
            if _resolved_str(link_home) == resolved_home and link_path:
                ai_paths.add(_norm_path(link_path))

    mgr = ide.diff_controller.cached_manager(home)
    report = ide.diff_controller.impact_report
    if mgr is not None:
        for locked in mgr.locked_ai_paths():
            ai_paths.add(_norm_path(locked))
    if mgr is not None and mgr.mode == DiffMode.AI_REVIEW and report is not None and report.mode == DiffMode.AI_REVIEW:
        for key, impact in report.node_impacts.items():
            if impact.status in {NodeDiffStatus.ADDED, NodeDiffStatus.MODIFIED, NodeDiffStatus.DELETED}:
                ai_node_keys.add(key)
                if impact.path:
                    ai_paths.add(_norm_path(impact.path))

    # 3. Local / custom-baseline Git diff changes.
    git_path_status: dict[str, str] = {}
    git_node_status: dict[str, str] = {}
    git_deleted_model_names: set[str] = set()
    git_baseline = ""
    git_diff_wanted = ide.diff_controller.is_git_diff_wanted(home)

    if git_diff_wanted:
        if mgr is not None and mgr.mode == DiffMode.GIT_DIFF:
            git_baseline = mgr.base_ref if mgr.is_real_git else "shadow-base"
            for path, fdiff in mgr.all_diffs().items():
                git_path_status[_norm_path(path)] = fdiff.status
            if report is not None and report.mode == DiffMode.GIT_DIFF:
                for key, impact in report.node_impacts.items():
                    st = _impact_status_str(impact.status)
                    if st:
                        git_node_status[key] = st
                        if impact.path and impact.status != NodeDiffStatus.DOWNSTREAM_IMPACTED:
                            git_path_status.setdefault(_norm_path(impact.path), st)
                for deleted in report.deleted_nodes:
                    if deleted.path:
                        git_path_status.setdefault(_norm_path(deleted.path), "deleted")
                    if deleted.name and deleted.kind in _MODEL_RESOURCE_KINDS:
                        git_deleted_model_names.add(deleted.name.casefold())

        # Supplement from cached background GitStatus + dirty editor buffers before DiffStateManager
        # has scanned, or for unrelated local edits during AI_REVIEW (never override a fresh GIT_DIFF scan).
        allow_git_badge_fallback = (
            mgr is None
            or mgr.mode == DiffMode.AI_REVIEW
            or (mgr.mode == DiffMode.GIT_DIFF and mgr._refresh_gen == 0 and mgr.base_ref == "HEAD")
        )
        if allow_git_badge_fallback:
            badge = ide.git_badge
            status = badge._snapshot[0] if badge._target == (home, workspace_key) else None
            if status is not None and status.changes:
                project_root = Path(home)
                for change in status.changes:
                    try:
                        full = Path(status.root) / change.path
                        if full.is_relative_to(project_root):
                            rel = _norm_path(full.relative_to(project_root).as_posix())
                            if mgr is not None and mgr.mode == DiffMode.AI_REVIEW and rel in ai_paths:
                                continue
                            git_path_status.setdefault(rel, _git_xy_status(change.xy))
                    except (OSError, ValueError):
                        continue
                if git_path_status and not git_baseline:
                    git_baseline = "HEAD"
            try:
                for _, link, draft in ide._dbt_page_drafts(home):
                    if draft.dirty and link.get("path"):
                        rel = _norm_path(link["path"])
                        if mgr is not None and mgr.mode == DiffMode.AI_REVIEW and rel in ai_paths:
                            continue
                        git_path_status.setdefault(rel, "modified")
                        if not git_baseline:
                            git_baseline = "HEAD" if (mgr is None or mgr.is_real_git) else "shadow-base"
            except Exception:
                pass

    # 4. Branch / tree compare changes (`DiffMode.BRANCH_COMPARE`).
    branch_path_status: dict[str, str] = {}
    branch_node_status: dict[str, str] = {}
    branch_deleted_model_names: set[str] = set()
    branch_label = ""
    if mgr is not None and mgr.mode == DiffMode.BRANCH_COMPARE and mgr.comparison is not None:
        branch_label = mgr.comparison.label
        for fdiff in mgr.comparison.files:
            branch_path_status[_norm_path(fdiff.path)] = fdiff.status
        if report is not None and report.mode == DiffMode.BRANCH_COMPARE:
            for key, impact in report.node_impacts.items():
                st = _impact_status_str(impact.status)
                if st:
                    branch_node_status[key] = st
                    if impact.path and impact.status != NodeDiffStatus.DOWNSTREAM_IMPACTED:
                        branch_path_status.setdefault(_norm_path(impact.path), st)
            for deleted in report.deleted_nodes:
                if deleted.path:
                    branch_path_status.setdefault(_norm_path(deleted.path), "deleted")
                if deleted.name and deleted.kind in _MODEL_RESOURCE_KINDS:
                    branch_deleted_model_names.add(deleted.name.casefold())

    # Index helper maps for O(1) lookup by file path and fallback model stem matching.
    resource_by_path: dict[str, list[DbtResource]] = {}
    if index is not None:
        for res in index.resources.values():
            if res.path:
                resource_by_path.setdefault(_norm_path(res.path), []).append(res)

    stems: dict[str, list[str]] = {}
    candidate_paths: set[str] = set()
    try:
        from .dbt import DbtExplorer

        explorer = ide.query_one(DbtExplorer)
        if explorer.home == home:
            candidate_paths.update(explorer.model_paths)
    except Exception:
        pass
    for path in (*failed_model_paths, *ai_paths, *git_path_status, *branch_path_status):
        p = Path(path)
        if p.suffix.lower() in _MODEL_FILE_SUFFIXES:
            # Exclude test/macro folders from fallback model-stem matching.
            top = p.parts[0].casefold() if p.parts else ""
            if top not in {"tests", "macros", "analyses"}:
                candidate_paths.add(path)
    for path in sorted(candidate_paths):
        stem = Path(path).stem.casefold()
        if stem:
            stems.setdefault(stem, []).append(path)

    return WorkspaceModelBadges(
        enabled=True,
        dialect=dialect,
        index=index,
        failed_paths=failed_paths,
        failed_model_paths=failed_model_paths,
        failed_test_paths=failed_test_paths,
        failed_resources=failed_resources,
        failed_resources_any_pkg=failed_resources_any_pkg,
        failed_model_names=failed_model_names,
        ai_paths=frozenset(ai_paths),
        ai_node_keys=frozenset(ai_node_keys),
        git_path_status=git_path_status,
        git_node_status=git_node_status,
        git_deleted_model_names=frozenset(git_deleted_model_names),
        git_baseline=git_baseline,
        branch_path_status=branch_path_status,
        branch_node_status=branch_node_status,
        branch_deleted_model_names=frozenset(branch_deleted_model_names),
        branch_label=branch_label,
        model_paths_by_stem={k: tuple(v) for k, v in stems.items()},
        _resource_by_path={k: tuple(v) for k, v in resource_by_path.items()},
    )
