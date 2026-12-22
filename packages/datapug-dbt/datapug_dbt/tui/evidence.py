"""Explicit object previews and human-controlled regression reviews."""
from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from typing import TYPE_CHECKING

from textual import on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, Select, Static, TextArea

from datapug.ai import client
from datapug_dbt.ai.evidence import (Attachment, failure_preview, fixture_models, plan_attachment,
                                propose_regression, resource_preview, verification_outcome)
from datapug_dbt.dbt import DbtError
from datapug_dbt.dbt_files import DbtFiles, file_revision
from datapug_dbt.dbt_index import DbtIndex
from datapug_dbt.dbt_investigation import verify_inputs
from datapug_dbt.dbt_profiles import postgres_route
from datapug_dbt.dbt_run import prepare_dbt_run
from datapug.tui.editing import DraftTextArea

if TYPE_CHECKING:
    from datapug.tui.app import DataPugApp


class _EvidenceScreen(ModalScreen):
    if TYPE_CHECKING:
        @property
        def app(self) -> DataPugApp: ...
    BINDINGS = [Binding('escape', 'close', 'Close')]
    DEFAULT_CSS = '''
    _EvidenceScreen { align: center middle; background: $background 65%; }
    _EvidenceScreen .evidence { width: 96; max-width: 98%; height: 90%; padding: 0 1; border: thick $primary; background: $surface; }
    _EvidenceScreen Static, _EvidenceScreen Horizontal { height: auto; }
    _EvidenceScreen TextArea { height: 12; }
    _EvidenceScreen Button { min-width: 0; margin-right: 1; }
    '''

    def message(self, text):
        self.query_one('#evidence-status', Static).update(text)

    @on(Button.Pressed, '#evidence-close')
    def action_close(self):
        self.dismiss(None)


def _panel(app):
    from datapug.tui.ai import AIPanel
    return next((panel for screen in reversed(app.screen_stack) for panel in screen.query(AIPanel)
                 if panel.is_mounted and panel._ready and not panel.snapshot().unavailable), None)


class AttachmentScreen(_EvidenceScreen):
    def __init__(self, attachment, panel):
        super().__init__()
        self.attachment, self.panel = attachment, panel
        self.target = panel.snapshot().key
        self.provider = panel.session.ai_provider_revision, panel.session.ai_config

    def compose(self) -> ComposeResult:
        with VerticalScroll(classes='evidence'):
            yield Static('Attach ' + self.attachment.label, markup=False)
            yield DraftTextArea(self.attachment.preview, read_only=True)
            yield Static(f'Provider model: {self.provider[1].model}. Only this metadata and your question; no tools or history.',
                         id='evidence-status', markup=False)
            with Horizontal():
                yield Button('Attach to chat', id='evidence-attach', compact=True, variant='primary')
                yield Button('Cancel', id='evidence-close', compact=True)

    @on(Button.Pressed, '#evidence-attach')
    def attach(self):
        try:
            self.attachment.check()
            if not self.panel.is_mounted or self.panel.snapshot().key != self.target:
                raise DbtError('Chat target changed. Reopen the evidence review.')
            session, provider, attachment = self.panel.session, self.provider, self.attachment
            def current():
                return (session.ai_provider_revision, session.ai_config) == provider and attachment.current()
            reviewed = replace(attachment, current=current)
            reviewed.check()
            self.panel.attach_evidence(reviewed)
        except (DbtError, OSError) as exc:
            self.message(str(exc) if isinstance(exc, DbtError) else 'The evidence is no longer available.')
            return
        self.dismiss(True)


def review_attachment(app, attachment, panel=None):
    panel = panel or _panel(app)
    if panel is None:
        app.notify('No available editor chat on this workspace.', severity='warning')
        return
    app.push_screen(AttachmentScreen(attachment, panel))


def review_plan_node(app, *, node_path, node_type, plan_revision, current, metrics):
    try:
        evidence = plan_attachment(node_path, node_type, plan_revision, metrics, current)
    except DbtError as exc:
        app.notify(str(exc), severity='warning')
        return
    review_attachment(app, evidence)


class ResourcePicker(_EvidenceScreen):
    def __init__(self, panel):
        super().__init__()
        self.panel = panel
        self.target = panel.snapshot()
        self.index = None

    def compose(self) -> ComposeResult:
        with VerticalScroll(classes='evidence'):
            yield Static('Select dbt evidence')
            yield Select([], prompt='Model or singular test', id='evidence-resource')
            yield Select([], prompt='Optional column', id='evidence-column')
            yield Static('Indexing local project metadata...', id='evidence-status')
            with Horizontal():
                yield Button('Preview', id='evidence-preview', compact=True, disabled=True)
                yield Button('Close', id='evidence-close', compact=True)

    async def on_mount(self):
        try:
            home = self.target.dbt_home
            drafts = self.app._dbt_project_drafts(home)
            self.index = await asyncio.to_thread(lambda: DbtIndex(DbtFiles(home), drafts, include_artifact=False))
            if self.app.screen is not self or self.panel.snapshot() != self.target:
                return
            resources = self.query_one('#evidence-resource', Select)
            items = [item for item in self.index.resources.values() if item.kind in {'model', 'test'} and item.path]
            resources.set_options([(f'{item.label} - {item.path}', item.key) for item in items])
            selected = next((r for r in items if self.target.dbt_file and r.path == self.target.dbt_file[1]), None)
            if selected:
                resources.value = selected.key
            self.message('Choose a resource to preview.' if items else 'No indexed local models or tests.')
        except (DbtError, OSError):
            self.message('Cannot index this local dbt project.')

    @on(Select.Changed, '#evidence-resource')
    def resource_changed(self, event):
        item = self.index.resources.get(event.value) if self.index else None
        columns = self.query_one('#evidence-column', Select)
        columns.set_options([(c.name, c.name) for c in item.columns] if item else [])
        columns.disabled = not item or not item.columns
        self.query_one('#evidence-preview', Button).disabled = item is None

    @on(Button.Pressed, '#evidence-preview')
    def preview(self):
        if not self.index:
            return
        selected_key = self.query_one('#evidence-resource', Select).value
        item = self.index.resources.get(selected_key) if isinstance(selected_key, str) else None
        if item is None:
            return
        column = self.query_one('#evidence-column', Select).value
        try:
            text = resource_preview(self.index, item, column if isinstance(column, str) else None)
            paths = {p: file_revision(self.index.read(p)) for p in (item.path, item.properties_path) if p}
        except DbtError as exc:
            self.message(str(exc))
            return
        panel, target = self.panel, self.target
        def current():
            if not panel.is_mounted or panel.snapshot().key != target.key or panel.snapshot().dbt_home != target.dbt_home:
                return False
            drafts = panel.app._dbt_project_drafts(target.dbt_home)
            project = DbtFiles(target.dbt_home)
            return all((file_revision(drafts[p]) if p in drafts else project.read(p).revision) == rev for p, rev in paths.items())
        review_attachment(self.app, Attachment('dbt column' if isinstance(column, str) else item.kind, text, current), panel)


class RegressionScreen(_EvidenceScreen):
    def __init__(self, run, node, settings, workspace_current):
        super().__init__()
        self.run_info, self.node, self.settings = run, node, settings
        self.workspace_current = workspace_current
        self.models = ()
        self.base = None
        self.preview = ''
        self.preview_model = None
        self.proposal = self.applied = self.provider = self.worker = None
        self.receipts = {}
        self.watch_paths = {}

    def compose(self) -> ComposeResult:
        with VerticalScroll(classes='evidence'):
            yield Static('Explain failing test and propose regression')
            yield Select([], prompt='Affected model', id='regression-model')
            yield DraftTextArea('', read_only=True, id='regression-evidence')
            with Horizontal():
                yield Button('Send reviewed evidence', id='regression-send', variant='primary', compact=True, disabled=True)
                yield Button('Attach to chat', id='regression-attach', compact=True, disabled=True)
            yield Static('', markup=False, id='regression-explanation')
            yield DraftTextArea('', read_only=True, id='regression-diff')
            yield Static('Loading verified local metadata...', id='evidence-status', markup=False)
            yield Static('Validation: not run', id='regression-receipts', markup=False)
            with Horizontal():
                yield Button('Apply fixture', id='regression-apply', variant='success', compact=True, disabled=True)
                for command in ('test', 'compile', 'build'):
                    yield Button('Plan ' + command, id='regression-' + command, compact=True, disabled=True)
                yield Button('Close', id='evidence-close', compact=True)

    async def on_mount(self):
        try:
            self.base = await asyncio.to_thread(failure_preview, self.run_info, self.node)
            self.models = await asyncio.to_thread(fixture_models, self.run_info, self.node)
        except (DbtError, OSError, ValueError, TypeError, KeyError):
            self.message('Cannot match this selected result to current project files and invocation artifacts.')
            return
        if self.app.screen is not self or not self.workspace_current():
            return
        select = self.query_one('#regression-model', Select)
        select.set_options([(m.model_id, i) for i, m in enumerate(self.models)])
        if self.models:
            select.value = 0
        self._selection()

    @property
    def model(self):
        index = self.query_one('#regression-model', Select).value
        return self.models[index] if type(index) is int and 0 <= index < len(self.models) else None

    @on(Select.Changed, '#regression-model')
    def _selection(self):
        if self.base is None:
            return
        model = self.model
        if self.preview and model is self.preview_model:
            return
        data = dict(self.base)
        if model:
            data['affected_model_and_fixture'] = model.metadata()
        self.preview = json.dumps(data, ensure_ascii=False, indent=2)
        self.query_one('#regression-evidence', TextArea).load_text(self.preview)
        self.preview_model = model
        self.query_one('#regression-attach', Button).disabled = False
        self.query_one('#regression-send', Button).disabled = model is None
        self.message('Only the displayed metadata will be sent.' if model else
                     'No matching local SQL model with supported inputs. Test metadata can still be attached.')
        self.proposal = None
        self.query_one('#regression-apply', Button).disabled = True
        self.query_one('#regression-explanation', Static).update('')
        self.query_one('#regression-diff', TextArea).load_text('')

    def _check_files(self, model, *, artifacts: bool):
        if not self.workspace_current():
            raise DbtError('The workspace or named target changed.')
        run, e = self.run_info, self.node.evidence
        project = DbtFiles(run.root)
        if (project.config_revision != run.project_revision or project.read(e.path).revision != e.revision or
                self.settings.resolve(run.root, project.config) != run.target or
                e.route and postgres_route(run.target, run._env()) != e.route or
                model and any(project.read(p).revision != rev for p, rev in model.revisions().items())):
            raise DbtError('The selected test, model, project or target revision changed.')
        if artifacts:
            verify_inputs(run, e)
        if self.applied and project.read(model.path, missing=True).revision != self.applied:
            raise DbtError('The applied fixture changed.')

    def _check_drafts(self, model):
        dirty = self.app._dbt_project_drafts(self.app.session.dbt_project_dir)
        if any(p in dirty for p in (self.node.path, 'dbt_project.yml', *((*model.revisions(), model.path) if model else ()))):
            raise DbtError('Save or discard changes to the affected resources before using this evidence.')

    @on(Button.Pressed, '#regression-attach')
    def attach(self):
        # Capture model and preview now; neither a later selection nor the modal lifetime owns the attachment.
        model = self.model
        app = self.app
        run, e, settings, workspace_current = self.run_info, self.node.evidence, self.settings, self.workspace_current
        def current():
            if not workspace_current():
                return False
            project = DbtFiles(run.root)
            verify_inputs(run, e)
            dirty = app._dbt_project_drafts(app.session.dbt_project_dir)
            return (e.path not in dirty and settings.resolve(run.root, project.config) == run.target and
                    (not e.route or postgres_route(run.target, run._env()) == e.route) and
                    (not model or all(p not in dirty and project.read(p).revision == rev for p, rev in model.revisions().items())))
        review_attachment(app, Attachment('failed dbt test', self.preview, current))

    @on(Button.Pressed, '#regression-send')
    def send(self):
        model = self.model
        if not model or model is not self.preview_model or self.worker or self.applied:
            return
        session = self.app.session
        preview = self.preview
        config = session.ai_config
        provider = session.ai_provider_revision, config
        try:
            config.validate()
            self._check_drafts(model)
            self._check_files(model, artifacts=True)
        except (DbtError, OSError, ValueError):
            self.message('Cannot send: check provider settings and current evidence revisions.')
            return
        self.provider = provider
        self.proposal = None
        self.query_one('#regression-model', Select).disabled = True
        self.query_one('#regression-apply', Button).disabled = True
        self.query_one('#regression-send', Button).disabled = True
        self.message('Request pending; no project files have changed.')
        def current():
            return (self.is_mounted and self.app.screen is self and self.workspace_current() and
                    provider == (session.ai_provider_revision, session.ai_config))
        async def request():
            try:
                proposal = await propose_regression(config, preview, model, current,
                                                    session.ai_usage_recorder(session.source_key(), 'utility'))
                if current():
                    self._check_files(model, artifacts=True)
                    self._check_drafts(model)
                    self.proposal = proposal
                    self.query_one('#regression-explanation', Static).update(
                        'Assistant observations (not independently verified):\n' + proposal.observations +
                        '\nPossible causes / assumptions:\n' + proposal.hypotheses)
                    self.query_one('#regression-diff', TextArea).load_text(proposal.diff)
                    self.query_one('#regression-apply', Button).disabled = False
                    self.message('Review create-only diff. Apply does not execute dbt.')
            except (client.AIError, DbtError) as exc:
                self.message(str(exc))
            except Exception:
                self.message('Could not produce a complete fixture proposal. Nothing was changed.')
            finally:
                self.worker = None
                if self.is_mounted:
                    self.query_one('#regression-model', Select).disabled = False
                    self.query_one('#regression-send', Button).disabled = False
        self.worker = self.run_worker(request, name='reviewed dbt evidence', exit_on_error=False)

    @on(Button.Pressed, '#regression-apply')
    def apply(self):
        session, p, model = self.app.session, self.proposal, self.model
        if not p or not model or self.applied or self.worker:
            return
        try:
            if self.provider != (session.ai_provider_revision, session.ai_config):
                raise DbtError('The provider changed; generate and review a new proposal.')
            self._check_drafts(model)
            self._check_files(model, artifacts=True)
            self.app.create_dbt_file(session.dbt_project_dir, p.path, p.text, model=False, folder=None, reviewed_path=p.path)
        except (DbtError, OSError) as exc:
            self.message(str(exc) if isinstance(exc, DbtError) else 'Could not create the reviewed fixture.')
            return
        self.applied = file_revision(p.text)
        # Poll file identities only. Do not reparse project files or profiles on a UI timer.
        project = DbtFiles(self.run_info.root)
        tracked = [project.editable_path(p) for p in {*model.revisions(), model.path, self.node.path, 'dbt_project.yml'}]
        tracked.append(self.run_info.target.profiles_dir / 'profiles.yml')
        self.watch_paths = {p: self._stamp(p) for p in tracked}
        session.record_ai_accept(session.source_key(), 'utility')
        self.message(f'Created {p.path}. Revision: {self.applied}. No command executed.')
        for control in ('#regression-model', '#regression-send', '#regression-apply', '#regression-attach'):
            self.query_one(control).disabled = True
        for cmd in ('test', 'compile', 'build'):
            self.query_one('#regression-' + cmd, Button).disabled = False
        self._render_receipts()
        self.set_interval(1, self._watch_revisions)

    def _render_receipts(self, stale=False):
        self.query_one('#regression-receipts', Static).update('\n'.join(
            f'{cmd}: ' + ('stale - reviewed revision changed' if stale else self.receipts.get(cmd, 'not run'))
            for cmd in ('test', 'compile', 'build')))

    @staticmethod
    def _stamp(path):
        try:
            stat = path.stat()
            return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns
        except OSError:
            return None

    def _watch_revisions(self):
        if not self.applied or self.app.screen is not self:
            return
        try:
            self._check_drafts(self.model)
            if not self.workspace_current() or any(self._stamp(p) != stamp for p, stamp in self.watch_paths.items()):
                raise DbtError('A reviewed file changed.')
        except (DbtError, OSError):
            self._render_receipts(stale=True)
            for cmd in ('test', 'compile', 'build'):
                self.query_one('#regression-' + cmd, Button).disabled = True

    @on(Button.Pressed, '#regression-test, #regression-compile, #regression-build')
    def plan(self, event):
        from .dbt import DbtRunScreen
        command = event.button.id.removeprefix('regression-')
        model, session, run, applied = self.model, self.app.session, self.run_info, self.applied
        if not model or not applied or not self.workspace_current():
            return
        home, runtime = session.dbt_project_dir, session.dbt_runtime_path
        try:
            self._check_drafts(model)
            self._check_files(model, artifacts=False)
        except (DbtError, OSError):
            self._render_receipts(stale=True)
            return
        def prepare(overrides):
            self._check_files(model, artifacts=False)
            if overrides != run.vars_override:
                raise DbtError('Validation must use the reviewed invocation variable overrides.')
            planned = prepare_dbt_run(home, model.model_path, model.model_revision, self.settings, command,
                                      vars_override=overrides, runtime_path=runtime)
            if planned.target != run.target:
                raise DbtError('Validation target changed.')
            session.check_dbt_dispatch(planned.target)
            return planned
        def approved_current():
            try:
                self._check_drafts(model)
                return self.workspace_current()
            except DbtError:
                return False
        self.receipts[command] = f'planned - {run.target.profile}/{run.target.name}; awaiting separate approval'
        self._render_receipts()
        def completed(selection):
            try:
                self._check_files(model, artifacts=False)
                if any(self._stamp(p) != stamp for p, stamp in self.watch_paths.items()):
                    raise DbtError('An input changed during validation.')
                self._check_drafts(model)
            except (DbtError, OSError):
                self._render_receipts(stale=True)
                return
            result = selection.result if selection and selection.run and selection.run.target == run.target else None
            status, detail = verification_outcome(command, result, model.unit_id, model.path)
            receipt = f' | invocation {result.invocation_id}' if result and result.invocation_id else ''
            self.receipts[command] = f'{status} - {detail} [{applied[:12]}]{receipt}'
            self._render_receipts()
        self.app.push_screen(DbtRunScreen(prepare, sql_source=session.native_destination(), can_rerun=False,
                                          vars_override=run.vars_override, run_label='Approve ' + command,
                                          model_guard=approved_current), completed)

    def on_unmount(self):
        if self.worker:
            self.worker.cancel()
