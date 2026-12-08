"""End-to-end dbt IntelliSense: edit real model files using only Pilot keys."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass

import pytest
from textual.pilot import Pilot

from datapug.tui.app import DataPugApp
from datapug.tui.session import Session
from tests.test_completion_tui import async_test
from tests.test_dbt_analysis import feedback_ready
from tests.test_dbt_exchange import project, put
from tests.test_dbt_workspace import open_home

pytestmark = pytest.mark.intellisense


@dataclass
class Trace:
    app: DataPugApp
    pilot: Pilot

    async def type(self, text):
        await self.pilot.press(*text)
        await self.pilot.pause(0.04)  # Let the editor's queued completion refresh paint.

    def at(self, marked):
        left, right = marked.split('|')
        editor = self.app.editor
        assert editor.text == left + right
        assert editor.cursor_location == editor.document.get_location_from_index(len(left))

    def labels(self):
        palette = self.app.palette
        assert self.app.editor.has_focus
        assert palette.suggestions_visible, f'No suggestions for {self.app.editor.text!r}'
        return palette.view.labels

    async def choose(self, label):
        labels = self.labels()
        assert label in labels
        palette = self.app.palette
        steps = (labels.index(label) - palette.highlighted) % palette.option_count
        if steps:
            await self.pilot.press(*(['down'] * steps))
        assert self.labels()[palette.highlighted] == label
        await self.pilot.press(self.app.session.completion_keys['completion_accept'])
        await self.pilot.pause(0.04)


@pytest.fixture
def typing_project(tmp_path, d1_source, d1_harness, monkeypatch):
    root = project(tmp_path)
    put(root, 'models/accounts.sql', 'select 1 as account_id')
    put(root, 'models/sales_attainment.sql', 'select 2 as account_id')
    put(root, 'models/quota_attainment.sql', 'select 3 as quota_id')
    put(root, 'models/unmapped_events.sql', 'select * from unavailable')
    put(root, 'models/sources.yml', '''version: 2
sources:
  - name: landing
    tables:
      - name: sales_attainment
        columns: [{name: account_id}, {name: total}]
      - name: quota_attainment
      - name: unmapped_events
  - name: other
    tables: [{name: foreign_attainment}]
''')

    @asynccontextmanager
    async def start(marked):
        left, right = marked.split('|')
        path = 'models/report.sql'
        put(root, path, left + right)
        app = DataPugApp(Session({d1_source.id: d1_source}, data_dir=tmp_path / 'workspace'))
        async with app.run_test(size=(140, 45)) as pilot:
            await open_home(app, pilot, root)
            app.open_dbt_file(str(root), path)
            await feedback_ready(app, pilot)
            app.editor.move_cursor(app.editor.document.get_location_from_index(len(left)))
            app.editor.focus()
            trace = Trace(app, pilot)
            trace.at(marked)
            before = list(d1_harness.requests)
            processes = []

            async def no_process(*command, **kwargs):
                processes.append(command)
                raise AssertionError(f'Typing launched {command!r}')

            with monkeypatch.context() as guard:
                guard.setattr(asyncio, 'create_subprocess_exec', no_process)
                yield trace
                await app.workers.wait_for_complete()
                assert not processes and not app.session.history
                assert d1_harness.requests == before

    return start


@async_test
async def test_source_group_then_table_is_one_final_edit(typing_project):
    head = 'SELECT * FROM '
    async with typing_project(head + '|') as t:
        await t.type("{{ source('la")
        await t.choose('landing')
        t.at(head + "{{ source('landing', |)")  # Group acceptance is not a relation acceptance.
        await t.type("'sales_a")
        typed = head + "{{ source('landing', 'sales_a|)"
        t.at(typed)
        await t.choose('sales_attainment')
        accepted = head + "{{ source('landing', 'sales_attainment') }} AS sa|"
        t.at(accepted)
        await t.pilot.press('ctrl+z')
        t.at(typed)
        await t.pilot.press('ctrl+y')
        t.at(accepted)


@pytest.mark.parametrize('kind', ['ref', 'source'])
@async_test
async def test_casefolded_contains_in_visible_popup(typing_project, kind):
    head = 'SELECT * FROM '
    call = '{{ ref("' if kind == 'ref' else '{{ source("landing", "'
    async with typing_project(head + '|') as t:
        await t.type(call + 'AtTaIn')  # Beginning of second word, not of relation name.
        assert {'sales_attainment', 'quota_attainment'} <= set(t.labels())
        assert 'accounts' not in t.labels() and 'foreign_attainment' not in t.labels()
        await t.pilot.press(*(['backspace'] * 6))
        await t.type('AiNm')  # Strictly inside a word.
        await t.choose('sales_attainment')
        t.at(head + call + 'sales_attainment") }} AS sa|')


@pytest.mark.parametrize(('kind', 'suffix', 'alias'), [
    pytest.param('source', ') }', 'sa2', id='source-partial-brace-collision'),
    pytest.param('ref', "') }} AS chosen", 'chosen', id='ref-preserve-alias'),
    pytest.param('source', "') }} chosen", 'chosen', id='source-preserve-alias'),
    pytest.param('source', "') }} AS [Picked Rows]", '[Picked Rows]', id='source-bracket-alias'),
    pytest.param('ref', "') }} AS 'Picked Rows'", "'Picked Rows'", id='ref-sqlite-string-alias'),
])
@async_test
async def test_relation_acceptance_immediately_offers_known_join(typing_project, kind, suffix, alias):
    head = "SELECT * FROM {{ ref('accounts') }} AS sa LEFT JOIN "
    tail = '\nWHERE sa.account_id > 0'
    call = "{{ ref('" if kind == 'ref' else "{{ source('landing', '"
    async with typing_project(head + '|' + suffix + tail) as t:
        await t.type(call + 'sales_a')
        await t.choose('sales_attainment')
        alias_sql = ' chosen' if suffix.endswith('}} chosen') else ' AS ' + alias
        joined = head + call + "sales_attainment') }}" + alias_sql
        t.at(joined + '|' + tail)
        condition = f'ON sa.account_id = {alias}.account_id'
        await t.choose(condition)  # No space, cursor motion, or manual completion before ON.
        t.at(joined + ' ' + condition + '|' + tail)


@async_test
async def test_group_tab_enters_existing_table_and_preserves_conditional_predicate(typing_project):
    head = "SELECT * FROM {{ ref('accounts') }} sa JOIN "
    tail = ' {% if enabled %} ON sa.account_id > 0 {% endif %}'
    async with typing_project(head + "|', \"obsolete\") }}" + tail) as t:
        await t.type("{{ source('la")
        await t.choose('landing')
        t.at(head + "{{ source('landing', \"|obsolete\") }}" + tail)
        await t.type('attain')
        await t.choose('sales_attainment')
        accepted = head + "{{ source('landing', \"sales_attainment\") }} AS sa2"
        t.at(accepted + '|' + tail)
        palette = t.app.palette
        assert not palette.suggestions_visible or not any(
            label in {'ON', 'USING'} or label.startswith('ON ') for label in palette.view.labels)
        await t.pilot.press('ctrl+z')
        t.at(head + "{{ source('landing', \"attain|obsolete\") }}" + tail)


@pytest.mark.parametrize('kind', ['ref', 'source'])
@async_test
async def test_relation_without_keys_offers_plain_on_then_columns(typing_project, kind):
    head = "SELECT * FROM {{ ref('accounts') }} a JOIN "
    call = "{{ ref('" if kind == 'ref' else "{{ source('landing', '"
    async with typing_project(head + '|') as t:
        await t.type(call + 'unmap')
        await t.choose('unmapped_events')
        joined = head + call + "unmapped_events') }} AS ue"
        t.at(joined + '|')
        assert not any(label.startswith('ON ') for label in t.labels())
        await t.choose('ON')
        on = t.app.editor.text
        assert on.rstrip(' ') == joined + ' ON'
        t.at(on + '|')
        await t.type('a.' if on.endswith(' ') else ' a.')
        await t.choose('a.account_id')
        t.at(joined + ' ON a.account_id|')


@async_test
async def test_current_join_alias_column_and_original_counterpart_are_default_edits(typing_project):
    head = ("SELECT * FROM {{ ref('accounts') }} z_base "
            "LEFT JOIN {{ ref('accounts') }} a_old ON a_old.account_id = z_base.account_id "
            "LEFT JOIN {{ ref('sales_attainment') }} zz_new")
    tail = '\nWHERE z_base.account_id > 0'
    async with typing_project(head + '|' + tail) as t:
        await t.type(' ON ')
        assert t.labels()[0] == 'zz_new'
        accept = t.app.session.completion_keys['completion_accept']
        await t.pilot.press(accept)
        t.at(head + ' ON zz_new.|' + tail)
        await t.type('acc')
        assert t.labels() == ['zz_new.account_id']
        await t.pilot.press(accept)
        assert t.labels()[0] == '= z_base.account_id'
        await t.pilot.press(accept)
        t.at(head + ' ON zz_new.account_id = z_base.account_id|' + tail)


@async_test
async def test_only_predicate_joins_offer_on(typing_project):
    async with typing_project('|') as t:
        for clause in ('FROM', 'FROM records r CROSS JOIN', 'FROM records r NATURAL JOIN'):
            head = 'SELECT * ' + clause + ' '
            await t.type(head + "{{ ref('sales_a")
            await t.choose('sales_attainment')
            t.at(head + "{{ ref('sales_attainment') }} AS sa|")
            palette = t.app.palette
            labels = palette.view.labels if palette.suggestions_visible else []
            assert not any(label == 'ON' or label.startswith('ON ') for label in labels), clause
            await t.pilot.press('shift+home', 'backspace')


@async_test
async def test_muting_and_page_switch_do_not_accept_stale_dbt_item(typing_project):
    head = 'SELECT * FROM '
    async with typing_project(head + '|') as t:
        await t.type("{{ ref('sa")
        assert 'sales_attainment' in t.labels()
        await t.pilot.press('escape', 'l', 'ctrl+space')
        assert not t.app.palette.suggestions_visible
        typed = head + "{{ ref('sal"
        t.at(typed + '|')
        await t.pilot.press('escape')
        assert 'sales_attainment' in t.labels()
        page = t.app._document_identity
        await t.pilot.press('ctrl+n')
        assert t.app._document_identity != page and not t.app.palette.suggestions_visible
        await t.type('SELECT 1')
        t.at('SELECT 1|')
        t.app.open_page(page)
        await t.pilot.pause()
        assert t.app.editor.text == typed and not t.app.palette.suggestions_visible
        await t.type('e')
        await t.choose('sales_attainment')
        t.at(head + "{{ ref('sales_attainment') }} AS sa|")
