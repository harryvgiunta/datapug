"""Review only the pinned value consumers, never a cursor or a model fan-out."""
from __future__ import annotations

import asyncio

from textual.widgets import Button, Input, OptionList, Static, TextArea

from datapug import dbt_run
from datapug.dbt_lineage import LineageGraph
from datapug.tui.app import DataPugApp
from datapug.tui.lineage_workspace import GraphExecutionScopeScreen
from datapug.tui.session import Session
from tests.test_dbt_analysis import feedback_ready
from tests.test_dbt_exchange import project, put
from tests.test_dbt_lineage import analyzed, indexed, key
from tests.test_dbt_workspace import open_home
from tests.test_lineage_canvas import CanvasApp, async_test, cached_graph, choose_view


def payments(tmp_path):
    root = project(tmp_path, extra={'profile': 'demo'})
    put(root, 'profiles.yml', 'demo:\n  target: dev\n  outputs:\n    dev: {type: postgres, dbname: analytics, schema: marts}\n')
    put(root, 'models/base.sql', 'select 123 as cents, 1 as id')
    put(root, 'models/stg_payments.sql', "select cents / 100 as amount, id from {{ ref('base') }}")
    put(root, 'models/refunds.sql', "select amount as original, amount * 2 as doubled from {{ ref('stg_payments') }}")
    put(root, 'models/fct_daily.sql', "select sum(amount) as revenue from {{ ref('stg_payments') }}")
    put(root, 'models/rows_only.sql', "select count(*) as rows_total from {{ ref('stg_payments') }}")
    put(root, 'models/filtered.sql', "select id from {{ ref('stg_payments') }} where amount > 0")
    put(root, 'tests/check_refunds.sql', "select * from {{ ref('refunds') }} where original < 0")
    return root


async def trace_amount(app, pilot, root):
    app.open_dbt_file(str(root), 'models/stg_payments.sql')
    await pilot.press('alt+l')
    await feedback_ready(app, pilot)
    canvas = app.lineage.canvas
    await pilot.press('c', 't')
    assert 'stg_payments.amount' in str(canvas.query_one('#lineage-trace-label', Static).content)
    assert '2 known consumers' in str(canvas.query_one('#lineage-trace-label', Static).content)
    assert str(canvas.query_one('#lineage-review', Button).label) == 'Review 3 models…'
    return canvas


@async_test
async def test_pin_survives_empty_view_zoom_hop_and_branch_navigation(tmp_path):
    graph = cached_graph(tmp_path)
    app = CanvasApp(graph)
    async with app.run_test(size=(72, 27)) as pilot:
        canvas = app.canvas
        origin = key(graph.index, 'int_orders')
        canvas.focus_node(origin)
        await pilot.press('c', 't', 'right', 'space')
        child = key(graph.index, 'fct_orders')
        assert (canvas.focused_key, canvas.selected_column) == (child, 'order_id')
        assert str(canvas.query_one('#lineage-scope', Button).label) == 'Scope (1)'
        await pilot.press('left', 'z')
        assert canvas.visible_keys == {origin}
        assert '1 hidden' in str(canvas.query_one('#lineage-status', Static).content)
        await pilot.press('d')
        assert canvas.visible_keys == {origin, child}
        await pilot.press('z', 'w')
        menu = app.screen.query_one('#lineage-view-options', OptionList)
        menu.highlighted = menu.get_option_index('filter-failed')
        await pilot.press('enter')
        assert 'Failed' in str(canvas.query_one('#lineage-active-view', Static).content)
        assert 'No matches' in str(canvas.query_one('#lineage-status', Static).content)
        assert not canvas.visible_keys and canvas.query_one('#lineage-review').is_on_screen
        assert 'int_orders.id · 1 known consumer' in str(canvas.query_one('#lineage-trace-label', Static).content)
        assert '2 hidden in proposal' in str(canvas.query_one('#lineage-status', Static).content)
        await choose_view(app, pilot, 'filter-clear')
        assert canvas.visible_keys == graph.select('All') and canvas.focused_key == origin
        await choose_view(app, pilot, 'zoom-in')
        assert canvas.view.zoom > 1
        await pilot.press('0')
        assert canvas.view.zoom == 1 and canvas.multi_selected == {child}
        assert canvas.trace == graph.trace(origin, 'id')
        assert app.trace_events == [(origin, 'id')]
        await pilot.press('t')
        assert not canvas.query_one('#lineage-review').is_on_screen and canvas.multi_selected == {child}


@async_test
async def test_partial_evidence_does_not_turn_an_unanalyzed_branch_into_a_pick(tmp_path):
    index = indexed(tmp_path, {
        'origin': 'select 1 as x',
        'known': "select x from {{ ref('origin') }}",
        'unresolved': "select x from {{ ref('origin') }}",
    })
    analyses = analyzed(index)
    del analyses[key(index, 'unresolved')]
    graph = LineageGraph(index, analyses, (key(index, 'origin'),))
    app = CanvasApp(graph)
    async with app.run_test(size=(82, 26)) as pilot:
        await pilot.press('c', 't')
        text = str(app.canvas.query_one('#lineage-trace-label', Static).content)
        assert '1 known consumer' in text and 'partial evidence' in text
        assert 'Downstream +' in str(app.canvas.query_one('#lineage-status', Static).content)
        assert str(app.canvas.query_one('#lineage-review', Button).label) == 'Review 2 models…'
        assert not app.canvas.multi_selected and not app.action_events
        await pilot.press('right')
        assert graph.node(app.canvas.focused_key).display_name == 'known'
        assert app.canvas.trace == graph.trace(key(index, 'origin'), 'x')


@async_test
async def test_source_with_no_value_consumers_never_falls_back_to_focus(tmp_path):
    index = indexed(tmp_path, {'row_count': "select count(*) as n from {{ source('raw', 'payments') }}"},
                    properties='sources: [{name: raw, tables: [{name: payments, columns: [{name: amount}]}]}]')
    graph = LineageGraph(index, analyzed(index))
    app = CanvasApp(graph)
    async with app.run_test(size=(88, 28)) as pilot:
        assert app.canvas.apply_selector('raw.payments')
        await pilot.press('c', 't', 'r')
        assert '0 known consumers' in str(app.canvas.query_one('#lineage-trace-label', Static).content)
        assert app.canvas.query_one('#lineage-review', Button).disabled
        assert not app.action_events and not app.canvas.multi_selected


@async_test
async def test_trace_picks_keep_merge_replace_include_hidden_and_refuse_a_late_choice(tmp_path, d1_source, d1_harness, monkeypatch):
    root = payments(tmp_path)
    app = DataPugApp(Session({d1_source.id: d1_source}, data_dir=tmp_path / 'workspace'))
    commands = []

    async def record(run, args, events):
        commands.append(events.verb)
        return 1

    monkeypatch.setattr(dbt_run, '_execute', record)
    async with app.run_test(size=(160, 55)) as pilot:
        await open_home(app, pilot, root)
        requests = list(d1_harness.requests)
        canvas = await trace_amount(app, pilot, root)
        origin, child, other, base = (key(canvas.graph.index, n) for n in ('stg_payments', 'refunds', 'fct_daily', 'base'))
        await pilot.press('space', 'left', 'space')
        assert canvas.multi_selected == {origin, base}
        field = canvas.query_one('#lineage-selector', Input)
        field.focus()
        field.value = 'refunds'
        await pilot.press('enter')
        assert canvas.focused_key == child and canvas.visible_keys == {child}
        assert '2 hidden' in str(canvas.query_one('#lineage-status', Static).content)

        async def choices():
            assert await pilot.click('#lineage-review')
            menu = app.screen.query_one('#lineage-trace-picks', OptionList)
            assert '2 hidden' in str(menu.get_option('keep').prompt)
            assert '4 · 3 hidden' in str(menu.get_option('merge').prompt)
            assert '3 · 2 hidden' in str(menu.get_option('replace').prompt)
            return menu

        await choices()
        await pilot.press('escape')
        assert canvas.multi_selected == {origin, base} and not app._modal_open()
        await choices()
        await pilot.press('enter')  # Keep
        assert canvas.multi_selected == {origin, base} and not app._modal_open()
        menu = await choices()
        menu.highlighted = menu.get_option_index('merge')
        await pilot.press('enter')
        assert isinstance(app.screen, GraphExecutionScopeScreen)
        assert '4 · 3 hidden' in str(app.screen.query_one('#scope-summary', Static).content)
        assert canvas.multi_selected == {origin, child, other, base}
        await pilot.press('escape', 'r')
        menu = app.screen.query_one('#lineage-trace-picks', OptionList)
        menu.highlighted = menu.get_option_index('replace')
        await pilot.press('enter')
        assert isinstance(app.screen, GraphExecutionScopeScreen)
        assert canvas.multi_selected == {origin, child, other}
        assert '3 · 2 hidden' in str(app.screen.query_one('#scope-summary', Static).content)
        await pilot.press('escape', 'r')
        menu = app.screen.query_one('#lineage-trace-picks', OptionList)
        menu.highlighted = menu.get_option_index('replace')
        canvas.toggle_multi_select(base)  # an earlier modal cannot overwrite a newer selection
        await pilot.press('enter')
        assert not app._modal_open() and canvas.multi_selected == {origin, child, other, base}
        assert canvas.execution_scope is None and not commands and not app.session.history
        assert d1_harness.requests == requests


@async_test
async def test_trace_to_explicit_dbt_ls_highlight_and_revoke_stale_scope(tmp_path, monkeypatch):
    root = payments(tmp_path)
    monkeypatch.setenv('DBT_PROFILES_DIR', str(root))
    app = DataPugApp(Session(dbt_root=root, data_dir=tmp_path / 'workspace'))
    calls = []
    started, release = asyncio.Event(), asyncio.Event()

    async def execute(run, args, events):
        calls.append((events.verb, run.selector))
        if len(calls) == 1:
            started.set()
            await release.wait()
        events.invocation = 'trace-list'
        ids = ['model.demo.stg_payments', 'model.demo.refunds']
        if not run.exclude:
            ids.append('model.demo.fct_daily')
        if run.indirect_selection != 'empty':
            ids.append('test.demo.check_refunds')
        events.listed.extend(ids)
        events.list_count = len(ids)
        return 0

    monkeypatch.setattr(dbt_run, '_execute', execute)
    async with app.run_test(size=(165, 55)) as pilot:
        canvas = await trace_amount(app, pilot, root)
        # Follow an upstream hop. The workspace must not expand the proposal to base or its other outputs.
        origin = key(canvas.graph.index, 'stg_payments')
        base = key(canvas.graph.index, 'base')
        canvas.hops.position = next(i for i, e in enumerate(canvas.trace.edges) if e.source_model == base)
        canvas.hops.focus()
        await pilot.press('shift+enter')
        assert canvas.focused_key == base and app.lineage.selected == (origin, 'amount')
        assert not canvas.multi_selected
        await pilot.press('r')
        assert isinstance(app.screen, GraphExecutionScopeScreen)
        assert {canvas.graph.node(k).display_name for k in app.screen.selected_keys} == {'stg_payments', 'fct_daily', 'refunds'}
        assert not calls and app.screen.query_one('#scope-run', Button).disabled
        assert await pilot.click('#scope-resolve')
        await asyncio.wait_for(started.wait(), timeout=5)
        canvas.toggle_multi_select(base)
        canvas.toggle_multi_select(base)  # changing back must not revive the pending result
        release.set()
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert app.screen.query_one('#scope-highlight', Button).disabled
        assert app.screen.query_one('#scope-run', Button).disabled and canvas.execution_scope is None
        assert 'Reopen Scope' in str(app.screen.query_one('#scope-message', Static).content)
        await pilot.press('escape')
        assert await pilot.click('#lineage-scope')
        app.screen.query_one('#scope-exclude', Input).value = 'fct_daily'
        await pilot.pause()
        assert await pilot.click('#scope-resolve')
        await app.workers.wait_for_complete()
        await pilot.pause()
        preview = app.screen.query_one('#scope-preview', TextArea).text
        assert 'Target: demo / dev' in preview and '2 direct / 3 total' in preview
        assert '~ test.demo.check_refunds' in preview and '- model.demo.fct_daily' in preview
        assert await pilot.click('#scope-highlight')
        await pilot.pause()
        assert 'dbt ls (build): 3 selected' in str(canvas.query_one('#lineage-status', Static).content)
        assert canvas.trace and canvas.execution_scope and canvas.execution_scope.indirect_test_keys <= canvas.visible_keys
        await pilot.press('space')
        assert canvas.execution_scope is None and 'No scope resolved' in str(canvas.query_one('#lineage-status', Static).content)
        assert not canvas.visible_keys.intersection(canvas.graph.test_nodes)
        expected = {'path:models/stg_payments.sql', 'path:models/refunds.sql', 'path:models/fct_daily.sql'}
        assert calls and all(verb == 'list' and set(selector.split()) == expected for verb, selector in calls)
        assert not app.runs.records and not app.session.history
