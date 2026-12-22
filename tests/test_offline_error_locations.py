"""Offline source positions come from parser evidence in the exact authored draft."""
import pytest

from datapug_dbt.dbt_analysis import analyze_file, analyze_native_sql
from datapug.sql import SchemaContext


@pytest.mark.parametrize('dbt', [False, True])
def test_unterminated_string_targets_its_delimiter_not_the_line(dbt):
    config = "{{ config(alias='secret') }}\r\n" if dbt else ''
    text = config + "select '界',\r\n       3, 'secret text"
    analysis = (analyze_file(None, 'model.sql', text, 'postgres', SchemaContext()) if dbt else
                analyze_native_sql(text, 'postgres', SchemaContext()))
    error, = analysis.diagnostics
    at = text.index("'secret text")
    assert (error.start, error.end) == (at, at + 1)
    assert 'secret' not in error.message


@pytest.mark.parametrize('marker', ['§', None])
def test_jinja_parser_line_is_not_an_exact_column(marker):
    prefix = "select '界'\r\n\r\n"
    tag = '{{ private § 2 }}' if marker else '{% set private other = 2 %}'
    text = prefix + tag + '\r\n'
    error, = analyze_file(None, 'model.sql', text, 'postgres', SchemaContext()).diagnostics
    assert error.source == 'Jinja' and error.line_only == (marker is None)
    assert (error.start, error.end) == ((text.index(marker), text.index(marker) + 1) if marker else
                                         (len(prefix), len(prefix) + len(tag)))
    assert 'private' not in error.message and 'other' not in error.message


def test_yaml_eof_is_not_the_previous_character():
    text = 'name: 界\r\nvars: [private\r\n'
    error, = analyze_file(None, 'dbt_project.yml', text, 'postgres', SchemaContext()).diagnostics
    assert (error.start, error.end) == (len(text), len(text))
    assert 'end of YAML' in error.message and 'private' not in error.message


def test_dbt_node_warehouse_error_does_not_navigate_to_compiled_line(tmp_path):
    from datapug_dbt.dbt_files import DbtFiles
    from datapug_dbt.dbt_run import _report
    from tests.test_dbt_exchange import node, project, put

    root = project(tmp_path)
    path = 'models/report.sql'
    put(root, path, "{{ config(materialized='view') }}\nselect 1")
    key = 'model.demo.report'
    manifest = {'nodes': {key: node('report', unique_id=key)}}
    row = {'status': 'error', 'message': 'Database Error: column "private" does not exist\nLINE 1: select private'}
    result, = _report(DbtFiles(root), manifest, {key: row})
    assert result.path == path and result.row is None
    assert 'Column not found' in result.reason and 'private' not in result.reason


def test_parser_without_coordinates_marks_only_the_known_statement():
    from sqlglot import Dialect
    from sqlglot.errors import ParseError
    from datapug_dbt.dbt_analysis import _Shadow, _sql_problems

    text = "SELECT 'private';\r\nSELECT a +"
    parser = Dialect.get_or_raise('postgres')
    tokens = parser.tokenize(text)
    second = [t for t in tokens if t.start > text.index(';')]
    shadow = _Shadow(text)
    shadow.append(0, len(text))
    exc = ParseError('private', errors=[{'description': 'private'}])
    problem, = _sql_problems(text, shadow, second, exc)
    assert problem.line_only and text[problem.start:problem.end] == 'SELECT a +'
    assert 'private' not in problem.message and 'No exact token' in problem.message
