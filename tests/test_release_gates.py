"""Release gates: only the tested tag may publish; catalog reads use the reader's ACLs."""
from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
from uuid import uuid4

import psycopg
from psycopg import sql
import pytest
import yaml

from datapug.engine import DataSource, EngineError, postgres_definition, refresh_source_schema
from datapug.sql import relation_name


WORKFLOWS = Path(__file__).resolve().parents[1] / ".github" / "workflows"


def workflow(name):
    # GitHub treats `on` as a string, unlike PyYAML's default YAML 1.1 resolver.
    return yaml.load((WORKFLOWS / name).read_text(encoding="utf-8"), Loader=yaml.BaseLoader)


@pytest.mark.skipif(os.name == "nt" or not shutil.which("bash"), reason="release job uses Ubuntu bash")
@pytest.mark.parametrize("annotated", [False, True], ids=["lightweight", "annotated"])
def test_remote_tag_must_still_resolve_to_tested_commit(repo, annotated):
    root, git = repo
    git("commit", "--allow-empty", "-qm", "tested")
    sha = git("rev-parse", "HEAD").decode().strip()
    tag_args = ("-am", "candidate") if annotated else ()
    git("tag", *tag_args, "v1")
    git("remote", "add", "origin", ".")
    script = next(step["run"] for step in workflow("release.yml")["jobs"]["release"]["steps"]
                  if step.get("id") == "verify_tag")
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith(("GIT_", "GH_", "GITHUB_"))}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_ALLOW_PROTOCOL="file",
               GITHUB_REF="refs/tags/v1", TESTED_SHA=sha)

    def verify():
        return subprocess.run(["bash", "-e", "-c", script], cwd=root, env=env, capture_output=True, timeout=5)

    assert verify().returncode == 0
    git("commit", "--allow-empty", "-qm", "not tested")
    git("tag", "-f", *tag_args, "v1")
    assert verify().returncode != 0
    git("tag", "-d", "v1")
    assert verify().returncode != 0


@pytest.mark.postgres
def test_catalog_visibility_with_restricted_effective_role():
    dsn = os.environ.get("DATAPUG_TEST_POSTGRES_DSN")
    if not dsn:
        pytest.skip("Set DATAPUG_TEST_POSTGRES_DSN to an isolated bootstrap database")
    suffix = uuid4().hex
    schema, private, reader = (prefix + suffix for prefix in ("visible_", "private_", "reader_"))
    names = {k: sql.Identifier(v) for k, v in dict(s=schema, p=private, r=reader).items()}
    # The role, schemas, and grants vanish even if a catalog assertion fails.
    with psycopg.connect(dsn, autocommit=True) as con, con.transaction(force_rollback=True):
        con.execute(sql.SQL("""
            CREATE ROLE {r} NOLOGIN;
            CREATE SCHEMA {s};
            CREATE SCHEMA {p};
            CREATE TABLE {s}.allowed (id integer);
            CREATE TABLE {s}.denied (id integer);
            CREATE TABLE {p}.granted_but_unreachable (id integer);
            CREATE FUNCTION {s}.allowed() RETURNS int LANGUAGE sql AS 'SELECT 1';
            CREATE FUNCTION {s}.denied() RETURNS int LANGUAGE sql AS 'SELECT 1';
            REVOKE ALL ON FUNCTION {s}.allowed(), {s}.denied() FROM PUBLIC;
            GRANT USAGE ON SCHEMA {s} TO {r};
            GRANT SELECT ON {s}.allowed, {p}.granted_but_unreachable TO {r};
            GRANT EXECUTE ON FUNCTION {s}.allowed() TO {r};
            SET LOCAL ROLE {r};
        """).format(**names))
        assert con.execute("SELECT rolname, rolsuper FROM pg_roles WHERE rolname = current_user").fetchone() == (
            reader, False)
        source = DataSource("restricted", "PostgreSQL", "", "postgres-live", "postgres", con=con)
        refresh_source_schema(source)
        allowed = relation_name(schema, "allowed")
        denied = relation_name(schema, "denied")
        unreachable = relation_name(private, "granted_but_unreachable")
        assert [c.name for c in source.datasets[allowed]["columns"]] == ["id"]
        assert denied not in source.datasets and unreachable not in source.datasets
        routines = {r.name for r in source.routines}
        assert allowed in routines and denied not in routines
        assert "id integer" in postgres_definition(source, "table", allowed)
        for name in (denied, unreachable):
            with pytest.raises(EngineError, match="no longer visible"):
                postgres_definition(source, "table", name)
        con.execute(sql.SQL("RESET ROLE; REVOKE SELECT ON {s}.allowed FROM {r}; SET LOCAL ROLE {r}").format(**names))
        refresh_source_schema(source)
        assert allowed not in source.datasets
