"""Project-selected SQL tools: trust, tool-native settings, authored locations and reviewed writes."""
from __future__ import annotations

import asyncio
from dataclasses import replace
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest
from textual.widgets import Button, Input, Select, TextArea

from datapug_dbt import project_tools as tools
from datapug_dbt.dbt import DbtError
from datapug_dbt.dbt_files import DbtFiles
from datapug.tui.app import DataPugApp
from datapug_dbt.tui.project_tools import ProjectToolsScreen
from tests.test_dbt_exchange import project, put
from tests.test_dbt_workspace import open_home, select, workspace
from tests.test_native_tui import async_test
from tests.toolbar_support import choose_action


def test_tool_selection_requires_trust_and_user_chosen_installation(tmp_path):
    with pytest.raises(DbtError, match='Trust'):
        asyncio.run(tools.run_project_tool(str(tmp_path), 'sqlfluff', 'sqlfluff', None,
                                           trusted=False, fixes=True, dialect='postgres'))
    for choice in ('sqlfluff', 'sqlfluff --fix', str(tmp_path / 'repo-script'), str(tmp_path / 'sqlfluff.cmd')):
        with pytest.raises(DbtError):
            tools._executable('sqlfluff', choice, '')


def test_sqlfluff_reports_authored_unicode_crlf_coordinates_or_no_location(tmp_path):
    root = project(tmp_path)
    name = 'models/nested/file.sql'
    put(root, name, "-- \u03bb\r\nselect '\u03bb' as value\r\n")
    entry = tools._prepare(str(root), 'sqlfluff', name, frozenset()).files[0]
    def parse(violations):
        return tools._lint_record(entry, root, json.dumps([{'filepath': name, 'violations': violations}]), 1)
    row = dict(code='CP01', description='Use uppercase keywords.', warning=True, start_line_no=2, start_line_pos=1,
               end_line_no=2, end_line_pos=7, fixes=[{}])
    result, fixable = parse([row])
    assert fixable and result.checked
    finding, = result.findings
    assert (finding.line, finding.column, finding.warning, finding.code) == (2, 1, True, 'CP01')
    assert entry.before.text[finding.start:finding.end] == 'select'
    for change in ({'code': 'PRS'}, {'code': 'TMP', 'description': 'sensitive adapter output'}, {'code': 'LXR'},
                   {'start_line_pos': 300}, {'end_line_no': 200}):
        result, fixable = parse([row, {**row, **change}])
        assert not fixable and result.note and 'sensitive adapter output' not in repr(result.findings)
        if 'code' not in change:
            assert result.findings[-1].start is None and result.findings[-1].line is None
    assert not tools._lint_record(entry, root, '[]', 0)[0].checked
    different_source = json.dumps([{'filepath': name, 'statistics': {'source_chars': 2}, 'violations': [row]}])
    mismatch, fixable = tools._lint_record(entry, root, different_source, 1)
    assert not fixable and mismatch.findings[0].start is None
    with pytest.raises(DbtError):
        tools._lint_record(entry, root, json.dumps([{'filepath': '../generated.sql', 'violations': [row]}]), 1)


def test_review_revalidates_all_inputs_and_preserves_bom(tmp_path):
    root = project(tmp_path)
    path = 'models/nested/test.sql'
    text = 'select 1\r\n'
    file = put(root, path, '\ufeff' + text)
    def review():
        plan = tools._prepare(str(root), 'sqlfluff', path, frozenset())
        return replace(plan, files=(tools._propose(plan.files[0], 'SELECT 1\n'),))
    report = review()
    assert file.read_bytes() == ('\ufeff' + text).encode()
    config = put(root, 'models/.sqlfluff', '[sqlfluff]\nrules=CP01\n')
    with pytest.raises(DbtError, match='settings'):
        tools.apply_report(report)
    report = review()
    file.write_bytes(b'-- externally changed\n')
    with pytest.raises(DbtError, match='changed'):
        tools.apply_report(report)
    assert file.read_bytes() == b'-- externally changed\n'
    file.write_bytes(('\ufeff' + text).encode())
    assert tools.apply_report(review())[path].bom
    assert file.read_bytes() == '\ufeffSELECT 1\r\n'.encode() and config.exists()


def test_changed_files_only_authored_confined_worktree_paths(tmp_path):
    git = shutil.which('git')
    if not git:
        pytest.skip('no local git')
    root = project(tmp_path, extra={'target-path': 'models/build'})
    subprocess.run([git, 'init', '--quiet', str(tmp_path)], check=True)
    put(root, '.dbtignore', 'models/private.sql\n')
    for path in ('models/core.sql', 'models/private.sql', 'models/build/compiled.sql', 'models/a.yaml'):
        put(root, path, 'select 1\n')
    put(tmp_path, 'outside.sql', 'select 2\n')
    report = tools._prepare(str(root), 'sqlfluff', None, frozenset())
    assert [entry.path for entry in report.files] == ['models/core.sql']
    with pytest.raises(DbtError, match='Save or reload'):
        tools._prepare(str(root), 'sqlfluff', None, frozenset({'models/core.sql'}))
    with pytest.raises(DbtError):
        tools._prepare(str(root), 'sqlfluff', 'models/build/compiled.sql', frozenset())


def test_template_and_formatter_scope_boundaries(tmp_path):
    root = project(tmp_path, extra={'macro-paths': ['models/macros']})
    db = DbtFiles(root)
    for path, source, eligible in [
        ('models/q.sql', "{{ config(materialized='view') }}\n-- note\nselect * from {{ ref('q2') }}\n", True),
        ('models/migration.sql', 'create table t(i int);', False),
        ('models/routine.sql', 'select 1; create function f() returns int as $$select 1$$ language sql;', False),
        ('models/macros/nested.sql', 'select 1', False), ('native.sql', 'select 1', False),
        ('models/bad.sql', 'select {{ ref(', False),
    ]:
        put(root, path, source)
        entry = tools.CheckedFile(path, db.read(path))
        assert tools._sqlfmt_scope(db, entry) == eligible
        if eligible:
            assert tools._propose(entry, source.replace("ref('q2')", '123')).draft is None
            assert tools._propose(entry, source.replace('select', 'SELECT')).draft is not None
        if path == 'models/bad.sql':
            assert tools._propose(entry, 'SELECT 1').draft is None


def test_transport_exact_bytes_output_budget_and_cancellation(tmp_path, monkeypatch):
    async def scenario():
        argv = (sys.executable, '-I', '-c')
        payload = b'select 1;\r\n' * 8000
        code, text = await tools._invoke(argv, tmp_path, ('import sys;sys.stdout.buffer.write(sys.stdin.buffer.read())',), payload)
        assert code == 0 and text.encode() == payload
        monkeypatch.setattr(tools, '_OUTPUT', 1024)
        with pytest.raises(DbtError, match='output exceeded'):
            await tools._invoke(argv, tmp_path, ('print("x"*1025)',))
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(.25):
                await tools._invoke(argv, tmp_path, ('import time; time.sleep(10)',))
    asyncio.run(scenario())


def _installed(tool):
    path = os.getenv(f'DATAPUG_TEST_{tool.upper()}') or shutil.which(tool)
    if not path:
        pytest.skip(f'{tool} not selected or installed')
    return str(Path(path).absolute())


def _real(root, tool, executable, path, *, fix=True, perl=''):
    return asyncio.run(tools.run_project_tool(str(root), tool, executable, path, trusted=True, fixes=fix,
                                              dialect='postgres', perl=perl))


def test_installed_sqlfluff_nested_config_ignore_noqa_and_fix(tmp_path, monkeypatch):
    executable = _installed('sqlfluff')
    root = project(tmp_path)
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.setenv('USERPROFILE', str(tmp_path))
    put(root, '.sqlfluff', '[sqlfluff]\ndialect=postgres\ntemplater=raw\nrules=CP01\n')
    put(root, 'models/.sqlfluff', '[sqlfluff:rules:capitalisation.keywords]\ncapitalisation_policy=upper\n')
    path = 'models/authored.sql'
    original = 'select 1\nunion all select 2 -- noqa: CP01\n'
    file = put(root, path, original)
    report = _real(root, 'sqlfluff', executable, path)
    assert file.read_bytes() == original.encode()
    assert report.files[0].findings and {f.line for f in report.files[0].findings} == {1}
    assert {f.code for f in report.files[0].findings} == {'CP01'}
    assert report.drafts[0].text == original.replace('select 1', 'SELECT 1')
    tools.apply_report(report)
    put(root, 'models/.sqlfluffignore', 'authored.sql\n')
    ignored = _real(root, 'sqlfluff', executable, path)
    assert not ignored.files[0].checked and not ignored.drafts


def test_installed_sqlfmt_respects_project_config_and_exclusion(tmp_path):
    executable = _installed('sqlfmt')
    root = project(tmp_path)
    put(root, 'models/pyproject.toml', '[tool.sqlfmt]\nline_length=22\nexclude=["ignored.sql"]\n')
    path = 'models/edit.sql'
    original = 'SELECT alpha, beta, gamma FROM data\n'
    file = put(root, path, original)
    put(root, 'models/ignored.sql', original)
    report = _real(root, 'sqlfmt', executable, path)
    assert file.read_bytes() == original.encode() and report.drafts[0].text.startswith('select')
    assert len(report.drafts[0].text.splitlines()) > 1
    assert not _real(root, 'sqlfmt', executable, 'models/ignored.sql').drafts


def test_installed_pgformatter_stdout_only_even_with_project_output(tmp_path):
    executable = _installed('pg_format')
    perl = os.getenv('DATAPUG_TEST_PERL', '')
    root = project(tmp_path)
    put(root, '.pg_format', 'keyword-case=1\ninplace=1\noutput=should-not-exist.sql\n')
    path = 'ddl/setup.sql'
    original = 'CREATE TABLE t (i int);\n'
    file = put(root, path, original)
    report = _real(root, 'pg_format', executable, path, perl=perl)
    assert file.read_bytes() == original.encode() and not (root / 'should-not-exist.sql').exists()
    assert 'create table' in report.drafts[0].text
    put(root, path, 'select * from {{ ref("x") }}')
    assert not _real(root, 'pg_format', executable, path, perl=perl).drafts


@async_test
async def test_modal_explicit_run_review_and_apply(tmp_path, monkeypatch):
    root = project(tmp_path)
    path = 'models/authored.sql'
    file = put(root, path, 'select 1\n')
    calls = []
    async def invoked(executable, cwd, args, data=b''):
        calls.append((executable, cwd, args, data))
        if args[0] == 'lint':
            assert args[-1] == str(file)
            return 1, json.dumps([{'filepath': str(file), 'violations': [dict(code='CP01', description='Case',
                                 start_line_no=1, start_line_pos=1, fixes=[{}])]}])
        assert args[0] == 'fix' and args[-1] == '-' and data == file.read_bytes()
        return 0, data.decode().upper()
    monkeypatch.setattr(tools, '_invoke', invoked)
    monkeypatch.setattr(tools, '_native_dbt', lambda _: True)
    app = DataPugApp(workspace(tmp_path))
    async with app.run_test(size=(110, 36)) as pilot:
        tree = await open_home(app, pilot, root)
        await select(tree, pilot, ('file', path))
        await choose_action(app, pilot, 'dbt-project-tools')
        form = app.screen
        assert isinstance(form, ProjectToolsScreen)
        assert not calls and not form.query_one('#tool-apply').display
        form.query_one('#tool-executable', Input).value = str(tmp_path / ('sqlfluff.exe' if os.name == 'nt' else 'sqlfluff'))
        form.query_one('#tool-operation', Select).value = 'fix'
        assert await pilot.click('#tool-run')
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert len(calls) == 2 and file.read_bytes() == b'select 1\n'
        assert '+SELECT 1' in form.query_one('#tool-output', TextArea).text
        assert not form.query_one('#tool-apply', Button).disabled and await pilot.click('#tool-apply')
        await pilot.pause()
        assert file.read_bytes() == b'SELECT 1\n' and app.editor.text == 'SELECT 1\n'
