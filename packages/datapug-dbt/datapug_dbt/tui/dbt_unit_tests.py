"""Manual given/expect fixture authoring and reviewed, single-entry dbt test runs."""
from __future__ import annotations

import asyncio
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

import yaml
from textual import on
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.widgets import Button, Input, Static

from datapug_dbt.dbt import DbtError
from datapug_dbt.dbt_files import DbtFiles, DbtModel
from datapug_dbt.dbt_index import DbtIndex, _yaml_document, template_calls
from datapug_dbt.dbt_run import DbtRun, prepare_dbt_run
from datapug_dbt.dbt_unit_tests import (
    UnitEntry, fixture_yaml, render_unit_test, unit_test_anchor, unit_test_at_cursor, unit_test_path, unit_test_selector,
)
from .dbt import DbtDialog
from datapug.tui.editing import DraftTextArea

if TYPE_CHECKING:
    from datapug.tui.app import DataPugApp


def _input_rows(text: str) -> str:
    inputs = dict.fromkeys(text[c.start:c.end] for c in template_calls(text) if not c.dynamic)
    return yaml.safe_dump([{'input': name, 'rows': []} for name in inputs], sort_keys=False)


class UnitTestEditor(DbtDialog):
    def __init__(self, ide: DataPugApp, home: str, model: DbtModel, text: str, *,
                 require_active_editor: bool = True) -> None:
        super().__init__()
        self.ide, self.home, self.model, self.text = ide, home, model, text
        self._require_active_editor = require_active_editor
        self.source = ide.session.source
        self.workspace = ide._workspace_key

    def compose(self) -> ComposeResult:
        with VerticalScroll(classes='dbt-dialog'):
            yield Static(f'Create unit test for {self.model.name} · {self.model.path}', markup=False)
            yield Input(placeholder='Unit test name', id='unit-name', max_length=128)
            yield Static('Given · input fixtures (YAML list)')
            yield DraftTextArea(_input_rows(self.text), show_line_numbers=True, id='unit-given')
            yield Static('Expect · output rows (YAML mapping)')
            yield DraftTextArea('rows: []\n', show_line_numbers=True, id='unit-expect')
            yield Static('', id='dbt-message', markup=False)
            with Horizontal(classes='dbt-buttons'):
                yield Button('Create YAML', id='unit-create', variant='primary', compact=True)
                yield Button('Cancel', id='dbt-close', compact=True)

    @on(Button.Pressed, '#unit-create')
    def _create(self) -> None:
        try:
            ide, model = self.ide, self.model
            link = ide._dbt_file
            active_ok = (not self._require_active_editor) or bool(
                link and (link['project_dir'], link['path']) == (self.home, model.path)
            )
            if (ide._closing or not ide.session.dbt_enabled or ide.session.source is not self.source or
                    self.workspace != ide._workspace_key or ide.session.dbt_project_dir != self.home or not active_ok):
                raise DbtError('The selected model or workspace changed. Reopen the unit test editor.')
            project = DbtFiles(self.home)
            drafts = ide._dbt_project_drafts(self.home)
            if (project.model(model.path, drafts) != model or
                    (drafts[model.path] if model.path in drafts else project.read(model.path).text) != self.text):
                raise DbtError('The model changed. Reopen the unit test editor and review its inputs.')
            name = self.query_one('#unit-name', Input).value.strip()
            path = unit_test_path(model.path, name)
            given = fixture_yaml(self.query_one('#unit-given', DraftTextArea).text, 'Given')
            expect = fixture_yaml(self.query_one('#unit-expect', DraftTextArea).text, 'Expect')
            version = None
            if model.version:
                # Preserve dbt's declared YAML type: integer 1 and string '1' are distinct versions.
                props = drafts[model.properties] if model.properties in drafts else project.read(model.properties).text
                data, _ = _yaml_document(props, model.properties)
                versions = [v.get('v') for owner in data.get('models', ()) if isinstance(owner, dict)
                            and owner.get('name') == model.name for v in owner.get('versions', ())
                            if isinstance(v, dict) and str(v.get('v')) == model.version]
                if len(versions) != 1:
                    raise DbtError('The model version is ambiguous. Review its YAML properties.')
                version = versions[0]
            body = render_unit_test(model.name, name, cast(Any, given), cast(Any, expect), version=version)
            _, doc = _yaml_document(body, path)
            row = unit_test_anchor(doc, model.name, name)
            ide.create_dbt_file(self.home, path, body, model=False, folder=None, reviewed_path=path)
        except (DbtError, OSError) as exc:
            self._message(str(exc))
        else:
            self.dismiss((path, row))


def create_for_model(ide: DataPugApp, path: str | None = None) -> None:
    if not ide._dbt_action_allowed('Create dbt unit test') or not ide._finish_yaml_edit():
        return
    home, source, workspace = ide.session.dbt_project_dir, ide.session.source, ide._workspace_key
    try:
        explicit = bool(path)
        if explicit:
            target_path = path or ''
            if not home or not target_path.lower().endswith('.sql'):
                raise DbtError('Select a SQL model from this dbt project first.')
        else:
            link = ide._dbt_file
            if not home or not link or link['project_dir'] != home or not link['path'].lower().endswith('.sql'):
                raise DbtError('Open a SQL model from this dbt project first.')
            target_path = link['path']
        project = DbtFiles(home)
        drafts = ide._dbt_project_drafts(home)
        model = project.model(target_path, drafts)
        if model is None:
            raise DbtError('Open a SQL model from this dbt project first.')
        text = drafts[model.path] if model.path in drafts else project.read(model.path).text
    except (DbtError, OSError) as exc:
        ide._set_status(str(exc))
        return

    def created(result: tuple[str, int] | None) -> None:
        if (result and not ide._closing and ide.session.dbt_enabled and home == ide.session.dbt_project_dir
                and workspace == ide._workspace_key and source is ide.session.source):
            ide.open_dbt_file(home, result[0], row=result[1])

    ide.palette.close()
    ide.push_screen(UnitTestEditor(ide, home, model, text, require_active_editor=not explicit), created)


class UnitTestReview(DbtDialog):
    AUTO_FOCUS = '#unit-preview'
    DEFAULT_CSS = """
    UnitTestReview .dbt-dialog { height: 16; }
    UnitTestReview #unit-details { height: 1fr; }
    UnitTestReview .dbt-buttons { height: 1; }
    UnitTestReview .dbt-buttons Button { width: 1fr; min-width: 0; }
    """

    def __init__(self, entry: UnitEntry, prepare, guard) -> None:
        super().__init__()
        self.entry, self.prepare, self.guard = entry, prepare, guard
        self.reviewed: tuple[DbtRun, frozenset[str]] | None = None

    def compose(self) -> ComposeResult:
        with Vertical(classes='dbt-dialog'):
            yield Static(f'Review unit test · {self.entry.model}.{self.entry.name}', markup=False)
            with VerticalScroll(id='unit-details'):
                yield Static('Preview uses dbt ls on the saved project.', id='dbt-message', markup=False)
            with Horizontal(classes='dbt-buttons'):
                yield Button('Preview test', id='unit-preview', compact=True)
                yield Button('Run this test', id='unit-run', variant='primary', disabled=True, compact=True)
                yield Button('Cancel', id='dbt-close', compact=True)

    @on(Button.Pressed, '#unit-preview')
    def _preview(self) -> None:
        self.reviewed = None
        self.query_one('#unit-run', Button).disabled = True
        self.query_one('#unit-preview', Button).disabled = True
        self._message('Listing saved unit tests…')
        self.run_worker(self._list, exit_on_error=False)

    async def _list(self) -> None:
        try:
            run, ids = await asyncio.to_thread(self.prepare)
            self.guard(run)
            nodes, count = await run.list_nodes()
            self.guard(run)
            if count != 1 or len(nodes) != 1 or nodes[0] not in ids:
                raise DbtError('dbt did not list exactly this unit test. Inspect the saved YAML and model versions.')
            self.reviewed = run, ids
            self._message(f'{nodes[0]}\nTarget: {run.target.destination}\n{run.selection_command()}\n'
                          'Running executes this unit test and project hooks on the reviewed dbt target.')
            button = self.query_one('#unit-run', Button)
            button.disabled = False
            button.focus()
        except (DbtError, OSError) as exc:
            self._message(str(exc) if isinstance(exc, DbtError) else 'Cannot inspect the saved dbt project.')
        finally:
            if self.is_mounted:
                self.query_one('#unit-preview', Button).disabled = False

    @on(Button.Pressed, '#unit-run')
    def _run(self) -> None:
        if self.reviewed is not None:
            self.dismiss(self.reviewed)


def review_at_cursor(ide: DataPugApp) -> None:
    if not ide._dbt_action_allowed('Run unit test') or not (saved := ide._dbt_model_input()):
        return
    home, path, revision, text = saved
    try:
        if Path(path).suffix.lower() not in {'.yml', '.yaml'}:
            raise DbtError('Open the saved unit test YAML and place the cursor inside the test.')
        entry = unit_test_at_cursor(text, path, ide.editor.cursor_location[0])
        package = DbtFiles(home).name
        selector = unit_test_selector(package, path, entry)
    except (DbtError, OSError) as exc:
        ide._set_status(str(exc))
        return
    session, workspace, source = ide.session, ide._workspace_key, ide.session.source
    settings, runtime = session.dbt_target_settings(home), session.dbt_runtime_path

    def prepare() -> tuple[DbtRun, frozenset[str]]:
        project = DbtFiles(home)
        if project.read(path).revision != revision:
            raise DbtError('The unit test YAML changed. Reopen the test and review the selection again.')
        index = DbtIndex(project, {}, include_artifact=False, dialect=source.dialect)
        base = f'unit_test.{package}.{entry.model}.{entry.name}'
        ids = frozenset(base + (f'_v{item.version}' if item.version else '') for item in index.resources.values()
                        if item.kind == 'model' and item.package == package and item.name == entry.model)
        if not ids:
            raise DbtError('No matching local model for this unit test. Review its model name and project.')
        return prepare_dbt_run(home, '', '', settings, 'test', runtime_path=runtime, select=selector), ids

    def guard(run: DbtRun) -> None:
        if (ide._closing or not session.dbt_enabled or session.source is not source or ide._workspace_key != workspace
                or session.dbt_project_dir != home or (session.dbt_target_settings(home), session.dbt_runtime_path)
                != (settings, runtime)):
            raise DbtError('The dbt workspace or target changed. Review the unit test again.')
        session.check_dbt_dispatch(run.target)

    def approved(reviewed: tuple[DbtRun, frozenset[str]] | None) -> None:
        if reviewed is None:
            return
        try:
            guard(reviewed[0])
        except DbtError as exc:
            ide._set_status(str(exc))
            return

        def checked(_: str) -> DbtRun:
            if prepare() != reviewed:
                raise DbtError('The dbt target or project changed. Review this unit test again.')
            return reviewed[0]

        ide._launch_dbt(checked, label='Run unit test', expected=reviewed[0])

    ide.palette.close()
    ide.push_screen(UnitTestReview(entry, prepare, guard), approved)


def review_unit_test_node(ide: DataPugApp, home: str, path: str, row: int) -> None:
    """Open the reviewed single-entry UnitTestReview dialog for one unit test node in YAML."""
    if not ide._dbt_action_allowed('Run unit test'):
        return
    if not home or Path(path).suffix.lower() not in {'.yml', '.yaml'}:
        ide._set_status('This unit test has no editable YAML file in the active project.')
        return
    if any(link['path'] == path and draft.dirty for _, link, draft in ide._dbt_page_drafts(home)):
        ide._set_status(f'Save your unsaved edits in {path} before running this unit test.')
        return
    try:
        project = DbtFiles(home)
        disk = project.read(path)
        entry = unit_test_at_cursor(disk.text, path, row)
        package = project.name
        selector = unit_test_selector(package, path, entry)
    except (DbtError, OSError) as exc:
        ide._set_status(str(exc))
        return
    revision = disk.revision
    session, workspace, source = ide.session, ide._workspace_key, ide.session.source
    settings, runtime = session.dbt_target_settings(home), session.dbt_runtime_path

    def prepare() -> tuple[DbtRun, frozenset[str]]:
        proj = DbtFiles(home)
        if proj.read(path).revision != revision:
            raise DbtError('The unit test YAML changed. Review the selection again.')
        index = DbtIndex(proj, {}, include_artifact=False, dialect=source.dialect)
        base = f'unit_test.{package}.{entry.model}.{entry.name}'
        ids = frozenset(base + (f'_v{item.version}' if item.version else '') for item in index.resources.values()
                        if item.kind == 'model' and item.package == package and item.name == entry.model)
        if not ids:
            raise DbtError('No matching local model for this unit test. Review its model name and project.')
        return prepare_dbt_run(home, '', '', settings, 'test', runtime_path=runtime, select=selector), ids

    def guard(run: DbtRun) -> None:
        if (ide._closing or not session.dbt_enabled or session.source is not source or ide._workspace_key != workspace
                or session.dbt_project_dir != home or (session.dbt_target_settings(home), session.dbt_runtime_path)
                != (settings, runtime)):
            raise DbtError('The dbt workspace or target changed. Review the unit test again.')
        session.check_dbt_dispatch(run.target)

    def approved(reviewed: tuple[DbtRun, frozenset[str]] | None) -> None:
        if reviewed is None:
            return
        try:
            guard(reviewed[0])
        except DbtError as exc:
            ide._set_status(str(exc))
            return

        def checked(_: str) -> DbtRun:
            if prepare() != reviewed:
                raise DbtError('The dbt target or project changed. Review the unit test again.')
            return reviewed[0]

        ide._launch_dbt(checked, label='Run unit test', expected=reviewed[0])

    ide.palette.close()
    ide.push_screen(UnitTestReview(entry, prepare, guard), approved)
