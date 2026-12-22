import asyncio
import json
import os

import httpx
import pytest
from textual.widgets import Static

from benchmarks.dream_triage import fixture, score
from datapug_dbt import dbt_run
from datapug.ai import client
from datapug_dbt.dbt_profiles import postgres_profile_output, postgres_route
from datapug.dreams import DreamStore, RETENTION_US
from datapug.tui.app import DataPugApp
from datapug.tui.dreams import DreamScreen
from datapug.tui.session import Session
from tests.test_ai_client import completed, stream_response
from tests.test_dbt_run import _artifacts, _event, _plan, project as generated_project
from tests.test_native_tui import async_test


SCOPE = ("private-workspace", "private-project-dir", "private-target")
TEST = "test.private.accepted_values_PRIVATE_LITERAL"
REV = "private-test-revision"


@pytest.fixture
def clock():
    return [1_800_000_000_000_000]


def test_future_only_distinct_executed_tests_and_receipt_privacy(tmp_path, clock):
    inbox = DreamStore(tmp_path, now=lambda: clock[0])
    old = inbox.capture(SCOPE)
    assert old is None and not list(tmp_path.iterdir())
    inbox.enable(SCOPE)
    inbox.tests(old, "private-old", [(TEST, "fail", REV)])
    first = inbox.capture(SCOPE)
    inbox.tests(first, "private-first", [(TEST, "fail", REV), ("model.private.run", "error", REV)])
    clock[0] += 1
    second = inbox.capture(SCOPE)
    inbox.tests(second, "private-first", [(TEST, "fail", REV)])
    inbox.tests(second, "private-skip", [(TEST, "skipped", REV)])
    inbox.tests(second, "", [(TEST, "fail", REV)])
    inbox.tests(second, "private-missing-revision", [(TEST, "fail", "")])
    inbox.tests(second, "private-unselected", [])
    assert inbox.view(SCOPE).receipt_count == 1 and not inbox.view(SCOPE).cards
    inbox.tests(second, "private-second", [(TEST, "error", REV)])
    card, = inbox.view(SCOPE).cards
    assert [r.outcome for r in card.receipts] == ["fail", "error"]
    assert len({r.invocation for r in card.receipts}) == 2 and len({r.revision for r in card.receipts}) == 1
    payload = json.loads(card.reviewed_evidence())
    assert payload["same_test_revision"] and payload["outcomes"] == ["fail", "error"]
    assert card.subject not in card.reviewed_evidence()
    disk = (tmp_path / "dreams.json").read_text()
    assert all(private not in disk for private in (*SCOPE, TEST, REV, "private-first", "private-second"))
    clock[0] += 1
    inbox.tests(inbox.capture(SCOPE), "pass", [(TEST, "pass", "new-revision")])
    clock[0] += 1
    inbox.tests(inbox.capture(SCOPE), "again", [(TEST, "fail", "new-revision")])
    assert not inbox.view(SCOPE).cards


def test_rank_normalized_client_shapes_and_ignore_one_off_and_small_share(tmp_path, clock):
    inbox = DreamStore(tmp_path, now=lambda: clock[0])
    inbox.enable(SCOPE)
    for i in range(2):
        clock[0] += 1
        ticket = inbox.capture(SCOPE)
        statements = [(f"SELECT '{i}private' AS \"privateAlias\" /* privateComment */", "postgres", 70 + i),
                      (f"select {i + 100} from privateRelation", "postgres", 1),
                      ("select $$different private body$$", "postgres", 40)]
        if not i:
            statements.extend([("select 1 union select 2", "postgres", 100), ("select 'broken", "postgres", 9999)])
        inbox.native(ticket, statements)
        inbox.native(ticket, statements)
    view = inbox.view(SCOPE)
    assert view.receipt_count == 7
    assert [c.total_us for c in view.cards] == [141000, 80000]
    assert all(c.workload_us == 323000 and len(c.receipts) == 2 for c in view.cards)
    raw = (tmp_path / "dreams.json").read_text().lower()
    assert all(token not in raw for token in ("select", "private", "different", "alias"))
    assert len({r.invocation for r in view.cards[0].receipts}) == 2
    assert json.loads(view.cards[0].reviewed_evidence())["total_client_ms"] == 141


def test_out_of_order_finish_dismiss_forget_rotation_and_cross_process_optout(tmp_path, clock):
    first = DreamStore(tmp_path, now=lambda: clock[0])
    second = DreamStore(tmp_path, now=lambda: clock[0])
    first.enable(SCOPE)
    old = first.capture(SCOPE)
    clock[0] += 1
    first.tests(first.capture(SCOPE), "1", [(TEST, "fail", REV)])
    clock[0] += 1
    first.tests(first.capture(SCOPE), "2", [(TEST, "fail", REV)])
    first.tests(old, "predates-failures", [(TEST, "pass", REV)])
    card, = second.view(SCOPE).cards
    second.review(SCOPE, card, forget=False)
    assert not first.view(SCOPE).cards and first.view(SCOPE).receipt_count == 3
    clock[0] += 1
    first.tests(first.capture(SCOPE), "3", [(TEST, "fail", REV)])
    newer, = second.view(SCOPE).cards
    with pytest.raises(ValueError, match="Evidence changed"):
        first.review(SCOPE, card, forget=True)
    second.review(SCOPE, newer, forget=True)
    first.tests(old, "late", [(TEST, "fail", REV)])
    assert second.view(SCOPE).enabled and not second.view(SCOPE).receipt_count
    before = first.capture(SCOPE)
    second.disable(SCOPE)
    second.enable(SCOPE)
    first.native(before, [("select 'never recorded'", "postgres", 2)])
    assert not first.view(SCOPE).receipt_count
    second.disable(SCOPE)
    assert json.loads((tmp_path / "dreams.json").read_text()) == {"version": 1, "key": "", "scopes": {}}


def test_every_scope_field_isolated_and_expiry_purges_on_active_access(tmp_path, clock):
    inbox = DreamStore(tmp_path, now=lambda: clock[0])
    inbox.enable(SCOPE)
    early = inbox.capture(SCOPE)
    inbox.tests(early, "1", [(TEST, "fail", REV)])
    clock[0] += 10
    inbox.tests(inbox.capture(SCOPE), "2", [(TEST, "fail", REV)])
    first, = inbox.view(SCOPE).cards
    for index in range(3):
        other = (*SCOPE[:index], "other", *SCOPE[index + 1:])
        assert inbox.capture(other) is None and not inbox.view(other).enabled
        inbox.enable(other)
        inbox.tests(inbox.capture(other), "one", [(TEST, "fail", REV)])
        clock[0] += 1
        inbox.tests(inbox.capture(other), "two", [(TEST, "fail", REV)])
        assert inbox.view(other).cards[0].subject != first.subject
        inbox.disable(other)
    clock[0] = early.started + RETENTION_US
    assert not inbox.view(SCOPE).cards and inbox.view(SCOPE).receipt_count == 1
    assert first.receipts[0].receipt not in (tmp_path / "dreams.json").read_text()
    inbox.tests(early, "expired", [(TEST, "fail", REV)])
    assert inbox.view(SCOPE).receipt_count == 1


def test_unknown_extra_field_or_malformed_state_never_rewritten(tmp_path):
    path = tmp_path / "dreams.json"
    path.write_text('{"version": 1, "key": "", "scopes": {}, "sql": "fixture"}')
    inbox = DreamStore(tmp_path)
    before = path.read_bytes()
    for action in (inbox.view, inbox.enable, inbox.disable, inbox.capture):
        with pytest.raises(ValueError):
            action(SCOPE)
        assert path.read_bytes() == before


@pytest.mark.parametrize("variant,expected", [("recurring", True), ("interrupted", False)])
def test_reproducible_triage_task_and_verified_repair_metric(tmp_path, variant, expected):
    view, report = fixture(tmp_path, variant)
    assert report == "Invocation 3: test.triage.order_total: fail · revision r1"
    assert any(not card.statement for card in view.cards) == expected
    incorrect = score(variant, "unknown", "missing index", "id-only", 2, 1, 1, None)
    assert incorrect["seconds_to_verified_repair"] is None and incorrect["unsupported_or_wrong_claims"] == 2
    correct = score(variant, "yes" if expected else "no", "tenant key omitted", "composite", 2, 0, 0, 0.0)
    assert correct["seconds_to_verified_repair"] == 2 and correct["recurrence_correct"] and correct["root_cause_correct"]


@async_test
async def test_native_user_run_only_reviewed_provider_request_and_purge(tmp_path, parquet_source, monkeypatch):
    session = Session({parquet_source.id: parquet_source}, data_dir=tmp_path / "local")
    session.save_ai_provider("fixture", client.AIConfig("https://fixture.invalid/v1", "offline", "fixture-key"), remember=False)
    requests = []

    def respond(request):
        requests.append(json.loads(request.content))
        return stream_response(completed("This observed client shape recurred."))

    monkeypatch.setattr(client, "create_client", lambda config: httpx.AsyncClient(transport=httpx.MockTransport(respond)))
    app = DataPugApp(session)
    async with app.run_test(size=(110, 40)) as pilot:
        async def run(sql):
            app.editor.load_text(sql)
            app.editor.focus()
            await pilot.press("f5")
            await app.workers.wait_for_complete()
            await pilot.pause()

        async def open_inbox():
            app.dreams.open()
            await pilot.pause()
            screen = app.screen
            assert isinstance(screen, DreamScreen)
            status = screen.query_one("#dream-status", Static)
            async with asyncio.timeout(5):
                while not status.content:
                    await pilot.pause(.02)
            await pilot.pause()  # Loading receipts changes the dialog layout after its first frame.
            return screen

        await run("select 'before-consent'")
        assert not (tmp_path / "local/dreams.json").exists()
        await open_inbox()
        assert await pilot.click("#dream-toggle")
        await pilot.press("escape")
        await run("select 'private-row-marker' as marker; select * from unavailable_fixture_table")
        await run("select 'other-private-marker' as marker")
        screen = await open_inbox()
        assert screen.view.receipt_count == 2 and len(screen.view.cards) == 1
        assert not requests and await pilot.click("#dream-explain")
        expected = screen.card.reviewed_evidence()
        assert expected in str(screen.query_one("#dream-message", Static).content) and not requests
        assert await pilot.click("#dream-send")
        await app.workers.wait_for_complete()
        assert len(requests) == 1 and requests[0]["messages"][-1] == {"role": "user", "content": expected}
        assert not requests[0].get("tools") and "private-row-marker" not in json.dumps(requests)
        assert "observed client shape recurred" in str(screen.query_one("#dream-message", Static).content)
        assert "observed client shape recurred" not in (tmp_path / "local/dreams.json").read_text()
        assert await pilot.click("#dream-forget")
        assert not screen.view.receipt_count and not screen.view.cards
        assert await pilot.click("#dream-toggle")
        assert not screen.view.enabled and len(requests) == 1


@async_test
async def test_late_provider_reply_after_regrant_is_discarded(tmp_path, parquet_source, monkeypatch):
    session = Session({parquet_source.id: parquet_source}, data_dir=tmp_path)
    session.save_ai_provider("fixture", client.AIConfig("https://fixture.invalid/v1", "offline"), remember=False)
    app = DataPugApp(session)
    started, finish = asyncio.Event(), asyncio.Event()
    request_task = None

    async def reply(request):
        nonlocal request_task
        request_task = asyncio.current_task()
        started.set()
        try:
            await finish.wait()
        except asyncio.CancelledError:
            pass  # Deliberately uncooperative provider.
        return stream_response(completed("obsolete answer"))

    monkeypatch.setattr(client, "create_client", lambda config: httpx.AsyncClient(transport=httpx.MockTransport(reply)))
    async with app.run_test(size=(110, 40)) as pilot:
        scope = app.dreams.identity()
        store = app.dreams.store
        store.enable(scope)
        for i in range(2):
            store.native(store.capture(scope), [("select 1", "duckdb", 25)])
        app.dreams.open()
        await pilot.pause()
        screen = app.screen
        assert await pilot.click("#dream-explain") and await pilot.click("#dream-send")
        await asyncio.wait_for(started.wait(), 2)
        store.disable(scope)
        store.enable(scope)
        finish.set()
        assert request_task is not None
        done, _ = await asyncio.wait({request_task}, timeout=2)
        assert request_task in done
        if not request_task.cancelled():
            request_task.result()
        await pilot.pause()
        assert "obsolete answer" not in str(screen.query_one("#dream-message", Static).content)
        assert "obsolete answer" not in (tmp_path / "dreams.json").read_text()
        assert not screen.view.cards


@async_test
async def test_verified_artifacts_and_wizard_route_isolation(generated_project, monkeypatch):
    home = generated_project
    profiles = home / "profiles.yml"
    output = postgres_profile_output("demo")
    profiles.write_text(json.dumps({"demo": {"target": "dev", "outputs": {"dev": output}}}), encoding="utf-8")
    for field, value in {"HOST": "fixture.invalid", "PORT": "5432", "USER": "fixture_user", "DATABASE": "fixture_one",
                         "SCHEMA": "fixture_schema", "SSLMODE": "require"}.items():
        monkeypatch.setenv("DBT_PG_" + field, value)
    for name in ("PGHOSTADDR", "PGOPTIONS", "PGSERVICE"):
        monkeypatch.delenv(name, raising=False)
    app = DataPugApp(Session(data_dir=home / "local", dbt_root=home))
    run = _plan(home, "build")
    uid = "test.demo.accepted_values_private_fixture.b12d"
    node = {"unique_id": uid, "resource_type": "test", "package_name": "demo",
            "test_metadata": {"name": "accepted_values", "kwargs": {"values": ["private-fixture"]}}}

    def result(seq, status, *, mismatch=False):
        invocation = f"00000000-0000-0000-0000-{seq:012x}"
        before = dbt_run._before_run(run)
        _artifacts(run, invocation=invocation, extra=[(node, {"status": status})])
        events = dbt_run._Events("build", 1, None)
        events.route = postgres_route(run.target, os.environ)
        _event(events, "MainReportVersion", "A001", invocation=("f" + invocation[1:] if mismatch else invocation))
        return dbt_run._run_result(run, before, int(status == "fail"), events)

    async with app.run_test(size=(100, 35)) as pilot:
        await app.workers.wait_for_complete()
        await pilot.pause()
        inbox = app.dreams
        scope = inbox.identity()
        assert scope and app._destination_target == run.target
        old = inbox.capture()
        inbox.store.enable(scope)
        inbox.dbt(old, run, result(1, "fail"))
        for seq, status in [(2, "fail"), (3, "skipped"), (4, "fail")]:
            inbox.dbt(inbox.capture(), run, result(seq, status))
        inbox.dbt(inbox.capture(), run, result(5, "pass", mismatch=True))
        view = inbox.store.view(scope)
        assert view.receipt_count == 2 and len(view.cards) == 1
        app.session.save_ai_provider("fixture", client.AIConfig("https://fixture.invalid/v1", "offline"), remember=False)
        inbox.open()
        await pilot.pause()
        screen = app.screen
        assert await pilot.click("#dream-explain")
        reviewed = screen.review
        assert reviewed is not None
        before = inbox.capture()
        monkeypatch.setenv("DBT_PG_DATABASE", "fixture_two")
        assert inbox.identity() != scope and inbox.capture() is None
        assert not inbox.store.view(inbox.identity()).enabled and not screen._valid_review(reviewed)
        foreign = result(51, "pass")
        monkeypatch.setenv("DBT_PG_DATABASE", "fixture_one")
        inbox.dbt(before, run, foreign)
        assert inbox.store.view(scope) == view  # Route was different at launch, even though restored before publication.
        await pilot.press("escape")
        monkeypatch.setenv("PGSERVICE", "unsupported-route")
        assert not inbox.identity() and inbox.capture() is None
        monkeypatch.delenv("PGSERVICE")
        late = inbox.capture()
        passed = result(6, "pass")
        original = profiles.read_bytes()
        profiles.write_bytes(original + b"\n# synthetic revision\n")
        inbox.dbt(late, run, passed)
        assert inbox.store.view(scope) == view
        profiles.write_bytes(original)
        inbox.revoke()
        inbox.dbt(late, run, passed)
        assert inbox.store.view(scope) == view
        inbox.dbt(inbox.capture(), run, result(7, "pass"))
        assert not inbox.store.view(scope).cards
        persisted = (home / "local/dreams.json").read_text()
        assert all(private not in persisted for private in (uid, "fixture.invalid", "fixture_schema", "fixture_one", "fixture_two"))
        output["host"] = "{{ env_var('ARBITRARY_HOST') }}"
        profiles.write_text(json.dumps({"demo": {"target": "dev", "outputs": {"dev": output}}}), encoding="utf-8")
        app._destination_target = _plan(home, "build").target
        assert not inbox.identity() and inbox.capture() is None
