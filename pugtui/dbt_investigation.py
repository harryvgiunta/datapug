"""Run-bound evidence for local dbt data tests; never launch dbt or create relations."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from hashlib import sha256
import re
from threading import Event
from typing import TYPE_CHECKING
from uuid import UUID

from psycopg import sql as pg
from sqlglot import exp, parse
from sqlglot.errors import SqlglotError
from sqlglot.optimizer.scope import traverse_scope

from pugtui.cte_selection import cte_spans
from pugtui.dbt import DbtError, DbtProject, _yaml
from pugtui.dbt_files import DbtFiles
from pugtui.dbt_profiles import _profile_bytes
from pugtui.engine import DataSource, execute_sql
from pugtui.sql import lex_sql, quote_identifier, relation_name, relation_parts, statement_spans

if TYPE_CHECKING:
    from pugtui.dbt_run import DbtRun

LIMIT = 25
MAX_COLUMNS = 24
MAX_CELL = 256
_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_$]{0,62}")
_RESOURCE = re.compile(r"(?:model|source|seed|snapshot)\.[A-Za-z0-9_.-]{1,240}")
# Restrict compiled project SQL further than the native guarded-read boundary:
# no arbitrary functions, qualified routine calls, casts, locks or write CTEs.
_READ_NODES = frozenset("select from table identifier column alias star literal null boolean where and or not eq neq gt gte lt lte is in exists between paren join subquery with cte tablealias group having count distinct union intersect except order ordered limit offset add sub mul div neg case if coalesce sum min max values tuple".split())


@dataclass(frozen=True)
class TraceModel:
    resource: str
    path: str
    revision: str
    sql: str = field(repr=False)


@dataclass(frozen=True)
class FailureEvidence:
    invocation: str
    stamps: tuple
    result_number: int
    status: str
    path: str
    revision: str
    failures: int | None
    kind: str
    parents: tuple[str, ...]
    relation: tuple[str, ...]
    sql: str = field(repr=False)
    models: tuple[TraceModel, ...] = ()


def compiled_body(node: dict, row: dict) -> str:
    sql = node.get("compiled_code")
    return sql if (node.get("compiled") is True and row.get("compiled") is True
                   and isinstance(sql, str) and 0 < len(sql) <= 64000 and row.get("compiled_code") == sql
                   and all(c.isprintable() or c in "\t\r\n" for c in sql)) else ""


def _stored_relation(node: dict, row: dict, flag: bool) -> tuple[str, ...]:
    config = node.get("config")
    if not isinstance(config, dict) or config.get("store_failures_as") not in (None, "table"):
        return ()  # A stored view would evaluate new data, not stored failure rows.
    if config.get("store_failures") is not True and not (
            config.get("store_failures") is None and (flag or config.get("store_failures_as") == "table")):
        return ()
    raw = node.get("relation_name")
    if not isinstance(raw, str) or len(raw) > 512 or raw != row.get("relation_name"):
        return ()
    parts = relation_parts(raw)
    if (not parts or parts != tuple(node.get(k) for k in ("database", "schema", "alias"))
            or not all(part.isprintable() and len(part.encode()) <= 63 for part in parts)):
        return ()
    return parts


def failure_evidence(project: DbtFiles, manifest: dict, rows: dict, node: dict, row: dict, path: str,
                     stamps: tuple, store_flag: bool, models: dict, revisions: dict, number: int) -> FailureEvidence | None:
    if (not stamps or not path or node.get("resource_type") != "test" or row["status"] not in {"warn", "fail", "error", "runtime error"}
            or node.get("package_name") != project.name or not node["unique_id"].startswith(f"test.{project.name}.")):
        return None
    def revision(file: str) -> str:
        if file not in revisions:
            revisions[file] = project.read(file).revision
        return revisions[file]
    try:
        rev = revision(path)
    except (DbtError, OSError):
        return None
    sql = compiled_body(node, row)
    if path.lower().endswith(".sql") and sql:
        raw = node.get("raw_code")
        if not isinstance(raw, str) or DbtProject._artifact_input(raw) != DbtProject._artifact_input(project.read(path).text):
            sql = ""
    deps = node.get("depends_on")
    deps = deps.get("nodes", []) if isinstance(deps, dict) else []
    deps = deps if isinstance(deps, list) else []
    nodes = manifest["nodes"]
    sources = manifest.get("sources")
    sources = sources if isinstance(sources, dict) else {}
    parents = tuple(dict.fromkeys(k for k in deps if isinstance(k, str) and _RESOURCE.fullmatch(k)
                                  and (k in nodes or k in sources)))
    for key in parents:
        if key in models:
            continue
        models[key] = None
        parent = nodes.get(key)
        if not (isinstance(parent, dict) and parent.get("unique_id") == key and parent.get("resource_type") == "model"
                and parent.get("package_name") == project.name and rows.get(key, {}).get("status") == "success"
                and (body := compiled_body(parent, rows[key]))):
            continue
        file = parent.get("original_file_path")
        raw = parent.get("raw_code")
        if isinstance(raw, str) and isinstance(file, str) and file.lower().endswith(".sql"):
            file = file.replace("\\", "/")
            try:
                doc = project.read(file)
            except (DbtError, OSError):
                continue
            if DbtProject._artifact_input(raw) == DbtProject._artifact_input(doc.text):
                models[key] = TraceModel(key, file, doc.revision, body)
    meta = node.get("test_metadata")
    kind = meta.get("name") if isinstance(meta, dict) else None
    return FailureEvidence(manifest["metadata"]["invocation_id"], stamps, number, row["status"], path, rev, row.get("failures"),
                           kind if kind in ("relationships", "not_null", "unique", "accepted_values") else "data test",
                           parents, _stored_relation(node, row, store_flag) if row["status"] in {"warn", "fail"} else (),
                           sql, tuple(models[key] for key in parents if models[key] is not None))


def guarded_query(body: str, cte: str = "") -> tuple[str, tuple[str, ...]]:
    """Use the AST for validation only; preserve native expressions, literals and comments."""
    error = "No supported read-only compiled SELECT (qualified tables, simple expressions and aggregates only)."
    try:
        lexed = lex_sql(body, dialect="postgres")
        statements = tuple(statement_spans(lexed, dialect="postgres"))
        if len(statements) != 1:
            raise DbtError(error)
        end = statements[0].terminator
        if any(t.text == ";" and i != end for i, t in enumerate(lexed)):
            raise DbtError(error)
        query = body if end is None else body[:lexed[end].start] + body[lexed[end].end:]
        trees = parse(query, read="postgres")
        if len(trees) != 1 or not isinstance(tree := trees[0], (exp.Select, exp.SetOperation)):
            raise DbtError(error)
        if any(n.key not in _READ_NODES for n in tree.walk()):
            raise DbtError(error)
        for scope in traverse_scope(tree):
            if any(isinstance(source, exp.Table) and not source.db for _, source in scope.selected_sources.values()):
                raise DbtError("Unqualified physical tables cannot be verified against the dbt target.")
        ctes = tree.args.get("with_")
        names = ()
        if ctes:
            tokens = tuple(t for t in lexed if t.kind not in {"whitespace", "comment"})
            top = [s for s in cte_spans(tokens) if s.depth == 0]
            native = tuple((relation_parts(tokens[s.name].text) or ("",))[0] for s in top)
            parsed = tuple(c.alias if c.args["alias"].this.quoted else c.alias.lower() for c in ctes.expressions)
            if (native == parsed and len(set(native)) == len(native) and top and tokens[0].text.upper() == "WITH"
                    and top[-1].close + 1 < len(tokens) and tokens[top[-1].close + 1].text.upper() == "SELECT"):
                names = tuple(name for name in native if _NAME.fullmatch(name))
        if cte:
            if cte not in names:
                raise DbtError("Choose an unambiguous top-level CTE from this compiled model.")
            query = body[:tokens[top[-1].close].end] + "\nSELECT * FROM " + quote_identifier(cte)
        return query, names
    except (SqlglotError, ValueError, RecursionError, KeyError) as exc:
        if isinstance(exc, DbtError):
            raise
        raise DbtError(error) from None


def verify_target(run: DbtRun, source: DataSource, connection: object) -> None:
    target = run.target
    error = "Read unavailable: connect the native source as the same literal PostgreSQL host, port, database, user and schema as the dbt target."
    if target is None or target.adapter != "postgres" or source.kind != "postgres-live" or connection is None or source.con is not connection:
        raise DbtError(error)
    path = target.profiles_dir / "profiles.yml"
    data = _profile_bytes(path)
    if sha256(data).digest() != target.profile_revision:
        raise DbtError("The profile changed since this invocation. Run the test again.")
    try:
        out = _yaml(data.decode("utf-8-sig"), path)[target.profile]["outputs"][target.name]
        # Unknown routing options (roles, services, options, proxies, search_path) are not evidence of a match.
        allowed = {"type", "host", "port", "user", "pass", "password", "dbname", "database", "schema", "threads", "sslmode", "connect_timeout", "retries", "keepalives_idle"}
        db = out.get("dbname", out.get("database"))
        host, user, schema = (out[k] for k in ("host", "user", "schema"))
        port = str(out.get("port", 5432))
        info = connection.info
        if (set(out) - allowed or out["type"] != "postgres" or not all(isinstance(v, str) and v and v.isprintable()
                and "{" not in v and "}" not in v for v in (db, host, user, schema))
                or ("database" in out and out["database"] != db) or not port.isdecimal()
                or (host, port, db, user, schema) != (info.host, str(info.port), info.dbname, info.user, source.default_schema)):
            raise DbtError(error)
    except (AttributeError, ValueError, TypeError, KeyError, UnicodeError):
        raise DbtError(error) from None


def verify_inputs(run: DbtRun, evidence: FailureEvidence, model: TraceModel | None = None) -> None:
    from pugtui.dbt_run import _ARTIFACTS, _unchanged
    project = DbtFiles(run.root)
    if (project.config_revision != run.project_revision or project.read(evidence.path).revision != evidence.revision
            or run.model_path and project.read(run.model_path).revision != run.source_revision
            or model and (model not in evidence.models or project.read(model.path).revision != model.revision)
            or len(evidence.stamps) != 2 or not all(_unchanged(run.artifact_dir / file, stamp[:-1])
                for file, stamp in zip(_ARTIFACTS, evidence.stamps, strict=True))):
        raise DbtError("Project files or invocation artifacts changed. Run the test again before reading.")


@dataclass(frozen=True)
class Sample:
    columns: tuple[str, ...]
    rows: tuple[tuple, ...] = field(repr=False)
    more: bool = False
    wide: bool = False

    @property
    def count(self) -> str:
        return f"{len(self.rows)}{'+' if self.more else ''}"


@dataclass(frozen=True)
class DisplayOnly:
    text: str

    def __str__(self) -> str:
        return self.text


def _capture_cell(value):
    if type(value) is str:
        if len(value) <= MAX_CELL and value.isprintable():
            return value
        return DisplayOnly("".join(c if c.isprintable() else " " for c in value[:MAX_CELL]))
    if value is None or type(value) in {bool, int, float, date, datetime, UUID}:
        return value
    if type(value) is Decimal and len(str(value)) <= MAX_CELL:
        return value
    return DisplayOnly("[unsupported or oversized value]")


def _literal(value, connection) -> str:
    if value is not None and (type(value) not in {bool, str, int, Decimal, date, datetime, UUID}
                              or len(str(value)) > MAX_CELL or isinstance(value, str) and '\x00' in value):
        raise DbtError("Choose a short scalar key. Truncated, composite and unsupported values cannot be traced.")
    return pg.Literal(value).as_string(connection)


def read_sample(run: DbtRun, evidence: FailureEvidence, source: DataSource, connection: object,
                stop: Event, mode: str, *, model: TraceModel | None = None, cte: str = "", column: str = "",
                key=None, timeout: float = 10) -> Sample:
    def guard():
        if stop.is_set():
            raise DbtError("Investigation read cancelled.")
        verify_inputs(run, evidence, model)
        verify_target(run, source, connection)
    guard()
    if mode == "stored":
        parts = evidence.relation
        if len(parts) != 3 or parts[0] != run.target.database:
            raise DbtError("No verified stored failure table in the target database.")
        query = "SELECT * FROM " + relation_name(*parts[1:])
    elif mode == "fresh" and evidence.sql:
        query, _ = guarded_query(evidence.sql)
    elif mode == "trace" and model in evidence.models and model is not None and _NAME.fullmatch(column):
        body, _ = guarded_query(model.sql, cte)
        query = (f"SELECT * FROM (\n{body}\n) AS traced WHERE traced.{quote_identifier(column)} "
                 f"IS NOT DISTINCT FROM {_literal(key, connection)}")
    else:
        raise DbtError("No verified query or supported grain column for this read.")
    def read(sql, limit):
        if stop.is_set():
            raise DbtError("Investigation read cancelled.")
        return execute_sql(source, sql, readonly=True, max_rows=limit, timeout=timeout)
    with source._lock:
        guard()
        identity = read("SELECT pg_catalog.current_database(), current_user, pg_catalog.current_schema(), "
                        "pg_catalog.current_schemas(true)", 1)["rows"]
        expected = [source.con.info.dbname, source.con.info.user, source.default_schema]
        if (len(identity) != 1 or identity[0][:3] != expected or
                [s for s in identity[0][3] if not re.fullmatch(r"pg_temp_[0-9]+", s)] != ["pg_catalog", source.default_schema]):
            raise DbtError("The live PostgreSQL database, role or schema search path no longer matches the dbt target.")
        if mode == "stored":
            # dbt configs and artifact names identify a candidate, not proof a table still exists.
            check = ("SELECT c.relkind FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace "
                     f"WHERE n.nspname={pg.Literal(parts[1]).as_string(connection)} AND c.relname={pg.Literal(parts[2]).as_string(connection)}")
            if read(check, 1)["rows"] != [["r"]]:
                raise DbtError("The recorded stored failure table is missing, inaccessible or not an ordinary table.")
        result = read(f"SELECT * FROM (\n{query}\n) AS evidence LIMIT {LIMIT + 1}", LIMIT)
    guard()
    return Sample(tuple(result["columns"][:MAX_COLUMNS]),
                  tuple(tuple(_capture_cell(v) for v in row[:MAX_COLUMNS]) for row in result["rows"]),
                  result["total"] > LIMIT, len(result["columns"]) > MAX_COLUMNS)


@dataclass(frozen=True)
class Capture:
    stage: str
    column: str
    count: int
    more: bool
    null: bool

    def describe(self) -> str:
        count = f"{self.count}{'+' if self.more else ''}"
        duplicates = f"{max(0, self.count - 1)}{'+' if self.more else ''}"
        return f"{self.stage} ({self.column}): {count} matches; {duplicates} extra at grain; {count if self.null else '0'} null-key rows"


def review_summary(run: DbtRun, test_id: str, evidence: FailureEvidence, origin: str, sample: Sample | None,
                   before: Capture | None, after: Capture | None, *, key_column: str = "") -> str:
    # dbt's generated test names can contain accepted values or other macro arguments.
    # A fingerprint locates the exact test in this invocation without reproducing those values.
    fingerprint = sha256(test_id.encode()).hexdigest()[:16]
    target = run.target
    destination = (target.profile + "/" + target.name if target and
                   re.fullmatch(r"[\w.-]{1,128}", target.profile, re.ASCII) else "nonstandard or unresolved target")
    return "\n".join(filter(None, (
        f"dbt {run.verb} | target {destination}",
        f"{evidence.kind} ({evidence.status}) | run_results.json result #{evidence.result_number} | test ID SHA-256 prefix {fingerprint} | invocation {evidence.invocation}",
        "Dependencies: " + (", ".join(evidence.parents) or "not recorded"),
        f"Reported failure metric: {evidence.failures if evidence.failures is not None else 'not reported'}",
        (f"{origin}: {sample.count} rows (capture limit {LIMIT}); not necessarily the dbt failure metric."
         if sample is not None else "No row inspection captured."),
        ("Failure grain column: " + (key_column if _NAME.fullmatch(key_column) else "nonstandard name withheld")) if key_column else "",
        "Before: " + before.describe() if before else "", "After: " + after.describe() if after else "",
        ("Match-count change: " + ("not exact (capture limit reached)" if before.more or after.more
         else f"{after.count - before.count:+d}") if before and after else ""),
        "Reproduce: find this invocation and test ID in run_results.json; inspect the same source and selected grain. "
        "Live reads are independent, not an immutable snapshot. SQL, variables and row values withheld.",
    )))
