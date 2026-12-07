"""Run diagnostics must describe the submitted text, not a similar statement or expansion."""
from __future__ import annotations

import pytest

from datapug.tui.session import RunDiagnostic, Session
from tests.test_native_engine import postgres_source


def session_for(source):
    return Session({source.id: source})


@pytest.mark.parametrize(("broken", "delimiter"), [
    ("select 'private literal", "'"),
    ('select "private identifier', '"'),
    ("/* private comment", "/*"),
    ("select $tag$private body", "$tag$"),
])
def test_unclosed_delimiter_stops_before_execution(parquet_source, broken, delimiter):
    session = session_for(parquet_source)
    prefix = " ; -- ; ignored\r\n; select 'a;界'; select 'a;界';\r\n  "
    doc = prefix + broken
    (failure,) = session.run_all(doc)
    at = len(prefix) + broken.index(delimiter)
    assert failure.diagnostic == RunDiagnostic(3, at, at + len(delimiter), True)
    assert f"submitted SQL line 3, column {3 + broken.index(delimiter)}" in failure.error
    assert "private" not in failure.status and not session.history


@pytest.mark.parametrize(("called", "marker", "occurrence"), [
    ("echo()", "echo", 0),
    ("echo(1,,2)", ",", 1),
    ("echo(ARRAY[1,2))", ")", 0),
    ("echo((select * from echo()))", "echo", 1),
    ("echo(1", "", 0),
])
def test_saved_call_errors_keep_original_offsets(parquet_source, called, marker, occurrence):
    session = session_for(parquet_source)
    session.save_fn("echo", "x", "select @x", "")
    prefix = "select 1;\r\n  select * from "
    doc = prefix + called
    (failure,) = session.run_all(doc)
    if marker:
        start = len(prefix) + (called.rindex(marker) if occurrence else called.index(marker))
    else:
        start = len(doc)
    assert failure.diagnostic == RunDiagnostic(2, start, start + len(marker), True)
    assert not session.history


def test_positionless_d1_error_locates_second_identical_statement(d1_source):
    session = session_for(d1_source)
    insert = "/* same ; statement */ INSERT INTO records(id, label) VALUES (9, 'never show me')"
    prefix = f"\r\n{insert};\r\n -- ignored ;\r\n ;  "
    doc = f"{prefix}{insert}  ; SELECT 1"
    first, failure = session.run_all(doc)
    assert first.ok and first.diagnostic is None
    assert [entry.doc for entry in session.history] == [insert]
    assert failure.diagnostic == RunDiagnostic(2, len(prefix), len(prefix) + len(insert), False)
    assert "statement 2" in failure.status and "no usable SQL position" in failure.status
    assert "never show me" not in failure.status


def test_native_position_uses_character_offsets_in_the_submission(postgres_source):
    session = session_for(postgres_source)
    prefix = " ; select 'duplicate'; select 'duplicate';\r\n   -- same name: missing_token\r\n  "
    sql = "select '界😀', missing_token"
    doc = prefix + sql + "; select 4"
    first, second, failure = session.run_all(doc, paged_read=False)
    at = len(prefix) + sql.index("missing_token")
    assert first.ok and second.ok
    assert failure.diagnostic == RunDiagnostic(3, at, at + len("missing_token"), True)
    assert f"submitted SQL line 3, column {3 + sql.index('missing_token')}" in failure.error
    assert "missing_token" not in failure.status and "界" not in failure.status


def test_native_eof_is_a_point_not_the_following_separator(postgres_source):
    session = session_for(postgres_source)
    doc = "select 1; select 2 +   ; select 3"
    _, failure = session.run_all(doc, paged_read=False)
    point = doc.index("+") + 1
    assert failure.diagnostic == RunDiagnostic(2, point, point, True)


def test_saved_expansion_reports_only_expanded_position(postgres_source):
    session = session_for(postgres_source)
    session.save_fn("badrows", "", "select\n missing_column", "")
    prefix = "select 1;\r\n  "
    called = "select * from badrows()"
    _, failure = session.run_all(prefix + called + ";", paged_read=False)
    assert failure.diagnostic == RunDiagnostic(2, len(prefix), len(prefix) + len(called), False, 2, 2)
    assert "expanded SQL line 2, column 2" in failure.error
    assert "saved functions expanded" in failure.error and "submitted SQL line" not in failure.error
    assert "missing_column" not in failure.status


def enable_dbt(session, tmp_path):
    (tmp_path / "dbt_project.yml").write_text("name: demo\nversion: '1.0'\n", encoding="utf-8")
    state = session.workspace["source_workspaces"][session.source_key()]
    state.update(dbt_project_dir=str(tmp_path), dbt_enabled=True)


def test_literal_dbt_render_keeps_the_original_sql_location(postgres_source, tmp_path):
    session = session_for(postgres_source)
    enable_dbt(session, tmp_path)
    doc = "{{ config(materialized='table') }}\r\n  select missing_column"
    (failure,) = session.run_all(doc, paged_read=False)
    at = doc.index("missing_column")
    assert failure.diagnostic == RunDiagnostic(1, at, at + len("missing_column"), True)
    assert "submitted SQL line 2, column 10" in failure.error
    assert "missing_column" not in failure.status and "materialized" not in failure.status


@pytest.mark.parametrize(("tag", "hint"), [
    ("{{ source('private-account-token') }}", "source()"),
    ("{{ ref('private-account-token') }}", "Unresolved dbt ref()"),
])
def test_dbt_render_failure_does_not_echo_template_arguments(parquet_source, tmp_path, tag, hint):
    session = session_for(parquet_source)
    enable_dbt(session, tmp_path)
    prefix = "select '界' from "
    (failure,) = session.run_all(prefix + tag)
    assert failure.diagnostic == RunDiagnostic(1, len(prefix), len(prefix) + len(tag), True)
    assert hint in failure.error
    assert "private-account-token" not in failure.status and not session.history


def test_duckdb_parser_position_after_multibyte_literal(parquet_source):
    session = session_for(parquet_source)
    doc = "select 1;\r\n  select '界😀', )"
    _, failure = session.run_all(doc)
    point = doc.index(")")
    assert failure.diagnostic == RunDiagnostic(2, point, point + 1, True)
    assert "submitted SQL line 2, column 16" in failure.error and "界" not in failure.status


def test_error_inside_saved_definition_marks_only_the_invoking_statement(parquet_source):
    session = session_for(parquet_source)
    session.save_fn("leaf_fn", "x", "select @x as n", "")
    session.save_fn("outer_fn", "", "select * from leaf_fn(1)", "")
    session.save_fn("leaf_fn", "x, y", "select @x + @y as n", "")
    prefix = "select 1;  "
    sql = "select * from outer_fn()"
    (failure,) = session.run_all(prefix + sql + "; select 3")
    assert failure.diagnostic == RunDiagnostic(2, len(prefix), len(prefix) + len(sql), False)
    assert "saved function definition" in failure.error and not session.history


@pytest.mark.parametrize("broken", ["select '界😀', ) from goodrows()", "select '界😀' from goodrows() where )"])
def test_copied_parser_position_before_and_after_saved_call(parquet_source, broken):
    session = session_for(parquet_source)
    session.save_fn("goodrows", "", "select 23 as n", "")
    prefix = "select * from goodrows();\r\n -- 界; prior call changes length\r\n   "
    doc = prefix + broken + "; select 3"
    first, failure = session.run_all(doc)
    at = len(prefix) + (broken.index(")") if broken.startswith("select '界😀',") else broken.rindex(")"))
    assert first.ok
    assert failure.diagnostic == RunDiagnostic(2, at, at + 1, True)


def test_composes_literal_dbt_edit_with_local_saved_call(postgres_source, tmp_path):
    session = session_for(postgres_source)
    enable_dbt(session, tmp_path)
    session.save_fn("goodrows", "", "select 23 as n", "")
    doc = "{{ config(alias='界😀') }}\r\n  select '界😀' from goodrows() where missing_column"
    (failure,) = session.run_all(doc, paged_read=False)
    at = doc.index("missing_column")
    assert failure.diagnostic == RunDiagnostic(1, at, at + len("missing_column"), True)
    assert "submitted SQL line 2" in failure.error and "界" not in failure.status


def test_generated_dbt_relation_has_only_an_expanded_location(postgres_source, tmp_path):
    session = session_for(postgres_source)
    enable_dbt(session, tmp_path)
    models = tmp_path / "models"
    models.mkdir()
    (models / "sources.yml").write_text(
        "sources: [{name: raw, schema: public, tables: [{name: rows, identifier: datapug_absent_diag_relation}]}]\n",
        encoding="utf-8",
    )
    doc = "select * from {{ source('raw', 'rows') }}"
    (failure,) = session.run_all(doc, paged_read=False)
    assert failure.diagnostic == RunDiagnostic(1, 0, len(doc), False, 1, 15)
    assert "expanded SQL line 1, column 15" in failure.error and "submitted SQL line" not in failure.error


def test_advanced_template_does_not_claim_coincident_text(postgres_source, tmp_path):
    session = session_for(postgres_source)
    enable_dbt(session, tmp_path)
    doc = "{% set n = 1 %}\nselect missing_column"
    (failure,) = session.run_all(doc, paged_read=False)
    assert failure.diagnostic == RunDiagnostic(1, 0, len(doc), False, 1, 8)
    assert "expanded SQL line 1, column 8" in failure.error and "submitted SQL line" not in failure.error


def test_duckdb_cr_line_comment_does_not_hide_native_statement(parquet_source):
    session = session_for(parquet_source)
    doc = 'select 1; -- prior comment\rselect 2; select 3 +'
    first, second, failure = session.run_all(doc)
    assert first.rows == [[1]] and second.rows == [[2]]
    assert failure.diagnostic == RunDiagnostic(3, len(doc), len(doc), True)


@pytest.mark.parametrize('doc', ["select 1; select '{{private", "-- {{private\nselect 1; select 'broken"])
def test_lexical_error_does_not_send_opaque_markers_to_dbt(parquet_source, doc):
    session = session_for(parquet_source)
    failure, = session.run_all(doc)
    at = doc.index("'")
    assert failure.diagnostic == RunDiagnostic(2, at, at + 1, True)
    assert 'Unterminated string' in failure.error and 'private' not in failure.status
    assert not session.history


@pytest.mark.parametrize('advanced', [False, True])
def test_rendered_lexical_error_only_highlights_a_copied_delimiter(parquet_source, tmp_path, advanced):
    session = session_for(parquet_source)
    enable_dbt(session, tmp_path)
    tag = '{% set private = 1 %}' if advanced else "{{ config(alias='private') }}"
    doc = tag + "\r\nselect 'unclosed-private"
    failure, = session.run_all(doc)
    at = doc.index("'unclosed")
    assert failure.diagnostic == (RunDiagnostic(1, 0, len(doc), False, 2, 8) if advanced else
                                  RunDiagnostic(1, at, at + 1, True))
    assert 'Unterminated string' in failure.error and 'private' not in failure.status


def test_template_errors_are_private_in_compile_and_explain(parquet_source, tmp_path):
    from threading import Event
    from datapug.engine import EngineError

    session = session_for(parquet_source)
    enable_dbt(session, tmp_path)
    doc = "select * from {{ ref('private-argument') }}"
    compiled = session.compile(doc)
    with pytest.raises(EngineError) as caught:
        session.explain_query(parquet_source, doc, cancel_event=Event())
    assert 'Unresolved dbt ref()' in compiled.status and 'Unresolved dbt ref()' in str(caught.value)
    assert 'private-argument' not in compiled.status + str(caught.value)


@pytest.mark.parametrize('exact', [True, False])
def test_run_and_preview_malformed_jinja_share_authored_range(parquet_source, tmp_path, exact):
    session = session_for(parquet_source)
    enable_dbt(session, tmp_path)
    prefix = "select '界'\r\n"
    tag = "{{ private § 2 }}" if exact else "{% set private other = 1 %}"
    doc = prefix + tag + '\r\n'
    point = doc.find('§') if exact else len(prefix)
    expected = RunDiagnostic(1, point, point + (1 if exact else len(tag)), exact, line_only=not exact)
    for result in (session.compile(doc), session.run(doc)):
        assert result.diagnostic == expected
        assert 'private' not in result.status
        assert ('column' in result.error) == exact


def test_explain_restores_qualified_position_in_selected_render(postgres_source, tmp_path):
    from threading import Event
    from datapug.tui.session import ExplainQueryError

    session = session_for(postgres_source)
    enable_dbt(session, tmp_path)
    doc = "{{ config(alias='private') }}\r\nSELECT '界',\r\n    absent_field"
    with pytest.raises(ExplainQueryError) as caught:
        session.explain_query(postgres_source, doc, cancel_event=Event())
    at = doc.index('absent_field')
    assert caught.value.outcome.diagnostic == RunDiagnostic(1, at, at + len('absent_field'), True)
    assert 'submitted SQL line 3, column 5' in str(caught.value)
    assert 'private' not in str(caught.value) and 'absent_field' not in str(caught.value)


def test_compiled_artifact_keeps_generated_position_despite_coincident_authored_text(parquet_source, tmp_path):
    from tests.test_dbt_exchange import manifest, node, put

    session = session_for(parquet_source)
    enable_dbt(session, tmp_path)
    path = 'models/report.sql'
    doc = "select 'private'\r\n-- absent_field\r\nfrom {{ custom_macro() }}"
    compiled = "select '界',\r\n   absent_field from data"
    put(tmp_path, path, doc)
    manifest(tmp_path, {'model.demo.report': node('report', raw_code=doc, compiled_code=compiled)})
    result, = session.run_all(doc, dbt_path=path)
    assert result.diagnostic == RunDiagnostic(1, 0, len(doc), False, 2, 4)
    assert 'expanded SQL line 2, column 4' in result.error and 'submitted SQL line' not in result.error
    assert 'private' not in result.error and 'absent_field' not in result.error


def test_bad_project_yaml_never_claims_an_sql_position(parquet_source, tmp_path):
    session = session_for(parquet_source)
    enable_dbt(session, tmp_path)
    (tmp_path / 'dbt_project.yml').write_text('name: demo\nvars: [private', encoding='utf-8')
    result = session.run('select {{ var("private") }}')
    assert result.diagnostic is None
    assert 'project YAML at line 2' in result.error and 'private' not in result.error


def test_dbt_cte_runs_only_rendered_dependencies_at_draft_comma(parquet_source, tmp_path):
    session = session_for(parquet_source)
    enable_dbt(session, tmp_path)
    (tmp_path / 'dbt_project.yml').write_text('name: demo\nvars: {input: seed, n: 40}\n', encoding='utf-8')
    doc = ("{% set input = var('input') %}\nWITH unused AS (SELECT * FROM missing_relation),\n"
           "seed AS (SELECT {{ var('n') }} AS n),\npicked AS (SELECT n + 2 FROM {{ input }}),")
    result, = session.run_all(doc, cte_name='picked', paged_read=False)
    assert result.ok and result.rows == [[42]] and result.page is not None
    assert result.doc == doc and 'unused' not in result.sql
    history, = session.history
    assert session.run(history.doc, record=False).rows == [[42]]


def test_dbt_cte_renders_model_jinja_even_inside_sql_literal(parquet_source, tmp_path):
    session = session_for(parquet_source)
    enable_dbt(session, tmp_path)
    doc = "WITH picked AS (SELECT '{{ 6 * 7 }}' AS label) SELECT 'wrong'"
    result, = session.run_all(doc, cte_name='picked')
    assert result.rows == [['42']]
    assert session.run(doc.replace("SELECT 'wrong'", 'SELECT * FROM picked')).rows == [['{{ 6 * 7 }}']]


@pytest.mark.parametrize('doc', [
    "WITH picked AS (SELECT {{ run_query('private-marker') }}) SELECT 99",
    "WITH seed AS (SELECT 1){% if false %}, picked AS (SELECT 2){% endif %} SELECT 99",
    "WITH picked AS ({{ var('body', 'DELETE FROM data RETURNING id') }}) SELECT 99",
    "WITH picked AS (SELECT 1) SELECT 99{{ var('tail', '; SELECT 2') }}",
])
def test_dbt_cte_refuses_unavailable_or_unsafe_target(parquet_source, tmp_path, doc):
    from threading import Event
    from datapug.tui.session import ExplainQueryError

    session = session_for(parquet_source)
    enable_dbt(session, tmp_path)
    result, = session.run_all(doc, cte_name='picked', paged_read=False)
    assert not result.ok and result.error and not result.rows and not session.history
    assert 'private-marker' not in result.status
    with pytest.raises(ExplainQueryError) as caught:
        session.explain_query(parquet_source, doc, cte_name='picked', cancel_event=Event())
    assert caught.value.outcome.error == result.error


def test_dbt_cte_requires_current_full_model_for_compiled_macro(parquet_source, tmp_path):
    from tests.test_dbt_exchange import manifest, node, put

    session = session_for(parquet_source)
    enable_dbt(session, tmp_path)
    path = 'models/report.sql'
    doc = 'WITH picked AS (SELECT {{ private_macro() }}) SELECT 99'
    put(tmp_path, path, doc)
    manifest(tmp_path, {'model.demo.report': node('report', raw_code=doc, compiled_code=doc.replace('{{ private_macro() }}', '42'))})
    assert session.run_all(doc, cte_name='picked', dbt_path=path)[0].rows == [[42]]
    edited = doc.replace('SELECT 99', 'SELECT 77')
    result, = session.run_all(edited, cte_name='picked', dbt_path=path)
    assert not result.ok and 'compiled SQL' in result.error and 'private_macro' not in result.error
    assert not session.run_all(doc, cte_name='picked')[0].ok
    assert len(session.history) == 1


@pytest.mark.parametrize('generated', [False, True])
def test_dbt_cte_run_and_explain_error_origins(postgres_source, tmp_path, generated):
    from threading import Event
    from datapug.tui.session import ExplainQueryError

    session = session_for(postgres_source)
    enable_dbt(session, tmp_path)
    field = "{{ var('field', 'absent_field') }}" if generated else 'absent_field'
    doc = ("{{ config(materialized='table') }}\nWITH discarded AS (SELECT 1),\n"
           f'picked AS (SELECT {field}) SELECT 99')
    result, = session.run_all(doc, cte_name='picked')
    with pytest.raises(ExplainQueryError) as caught:
        session.explain_query(postgres_source, doc, cte_name='picked', cancel_event=Event())
    at = doc.index('absent_field')
    for failure in (result, caught.value.outcome):
        assert 'absent_field' not in failure.error
        if generated:
            assert not failure.diagnostic.exact and failure.diagnostic.expanded_line is not None
            assert 'submitted SQL line' not in failure.error
        else:
            assert failure.diagnostic == RunDiagnostic(1, at, at + len('absent_field'), True)
            assert 'submitted SQL line 3' in failure.error
