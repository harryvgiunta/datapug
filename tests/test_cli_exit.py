"""CLI startup, argument errors, and informational exits under isolated local state."""
import asyncio
import os
from importlib.metadata import version
from pathlib import Path

import pytest
from textual.widgets import TabbedContent, Tree

from datapug.cli import main
from datapug.tui.app import DataPugApp
from tests.test_dbt_exchange import project, put
from tests.test_dbt_workspace import tree_node


@pytest.mark.parametrize(('argv', 'code', 'message'), [
    (['--version'], 0, f"DataPug {version('datapug')}"),
    (['--apply'], 2, 'require --migrate-from-pgtui'),
    (['--connections-only'], 2, 'require --migrate-from-pgtui'),
    (['--migrate-from-pgtui', 'legacy', 'project'], 2, 'cannot be combined'),
    (['--unknown-option'], 2, 'unrecognized arguments: --unknown-option'),
    (['one', 'surplus-project'], 2, 'unrecognized arguments: surplus-project'),
    (['upgrade', 'project'], 2, 'unrecognized arguments: project'),
    (['upgrade', '--setup'], 2, 'unrecognized arguments: --setup'),
])
def test_noninteractive_exit_preserves_state(argv, code, message, capsys, monkeypatch):
    monkeypatch.setattr(DataPugApp, 'run', lambda app: pytest.fail('an informational or invalid invocation opened the UI'))
    home = Path(os.environ['DATAPUG_DATA_DIR'])
    with pytest.raises(SystemExit) as exit_info:
        main(argv)
    assert exit_info.value.code == code
    streams = capsys.readouterr()
    if code:
        assert message in streams.err and not streams.out
    else:
        assert streams.out.strip() == message and not streams.err
    assert not home.exists()


@pytest.mark.parametrize('flag', ['-h', '--help'])
def test_help_describes_launch_modes_without_creating_state(flag, capsys, monkeypatch):
    monkeypatch.setattr(DataPugApp, 'run', lambda app: pytest.fail('help opened the UI'))
    with pytest.raises(SystemExit) as exit_info:
        main([flag])
    assert exit_info.value.code == 0
    output = capsys.readouterr()
    assert not output.err and output.out.startswith('usage: datapug ')
    for option in ('-h, --help', '--version', '--setup', '--migrate-from-pgtui', '--apply', '--connections-only', '[project]', 'datapug upgrade'):
        assert option in output.out
    assert not Path(os.environ['DATAPUG_DATA_DIR']).exists()


@pytest.mark.parametrize('existing', [False, True], ids=['missing-directory', 'no-project'])
def test_project_discovery_errors_do_not_start_or_create_workspace(existing, tmp_path, capsys, monkeypatch):
    directory = tmp_path / 'not-a-project'
    if existing:
        directory.mkdir()
    monkeypatch.setattr(DataPugApp, 'run', lambda app: pytest.fail('an invalid project opened the UI'))
    with pytest.raises(SystemExit) as exit_info:
        main([str(directory)])
    assert exit_info.value.code == 2
    output = capsys.readouterr()
    expected = 'at or below a local dbt_project.yml' if existing else f'Project directory does not exist: {directory}'
    assert expected in output.err and not output.out
    assert not Path(os.environ['DATAPUG_DATA_DIR']).exists()
    assert directory.exists() == existing
    if existing:
        assert not list(directory.iterdir())


@pytest.mark.parametrize('subdir', ['', 'models/staging'], ids=['project-root', 'nested-directory'])
def test_project_argument_opens_nearest_project_and_reads_its_model(tmp_path, monkeypatch, subdir):
    root = project(tmp_path)
    relative = 'models/staging/from_cli.sql'
    sql = "select 'opened from the requested project' as origin\n"
    model = put(root, relative, sql)
    monkeypatch.chdir(tmp_path)

    async def drive(app):
        async with app.run_test(size=(150, 46)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert Path(app.session.dbt_project_dir) == root
            assert app.query_one('#explorer-tabs', TabbedContent).active == 'tab-dbt'
            tree = app.query_one('#dbt-tree', Tree)
            node = tree_node(tree.root, ('file', relative))
            assert node is not None
            parent = node.parent
            while parent is not None:
                parent.expand()
                parent = parent.parent
            await pilot.pause()
            tree.focus()
            tree.move_cursor(node)
            await pilot.press('enter')
            assert app.editor.has_focus and app.editor.text == sql
            assert not app.session.source_connected() and not app.session.history

    monkeypatch.setattr(DataPugApp, 'run', lambda app: asyncio.run(drive(app)))
    main([str((root / subdir).relative_to(tmp_path))])
    assert model.read_text(encoding='utf-8') == sql and not (root / 'target').exists()


@pytest.mark.parametrize('argv', [['./upgrade'], ['--', 'upgrade']])
def test_project_named_upgrade_opens_by_path(argv, tmp_path, monkeypatch):
    root = project(tmp_path).rename(tmp_path / 'upgrade')
    monkeypatch.chdir(tmp_path)
    opened = []
    monkeypatch.setattr(DataPugApp, 'run', lambda app: opened.append(Path(app.session.dbt_project_dir)))
    main(argv)
    assert opened == [root]
