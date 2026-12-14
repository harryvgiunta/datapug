"""Provider form Save persists public configuration independently of key storage."""
from __future__ import annotations

import asyncio
from dataclasses import replace
from functools import wraps
import json

import httpx
import pytest
from textual import events
from textual.widgets import Button, Checkbox, Input, Link, OptionList, Select, Static, TextArea

from datapug import credentials
from datapug.ai import client
from datapug.ai.client import AIConfig
from datapug.credentials import CredentialError
from datapug.tui.app import DataPugApp
from datapug.tui.session import Session
from datapug.tui.settings import AIProviderScreen, SettingsScreen, YoloAccountScreen
from tests.test_ai_client import completed, stream_response


def async_test(function):
    @wraps(function)
    def run(*args, **kwargs):
        return asyncio.run(function(*args, **kwargs))
    return run


async def save_form(app, pilot):
    app.screen.query_one("#ai-settings-save", Button).focus()
    await pilot.pause()
    await pilot.press("enter")
    await pilot.pause()
    assert not isinstance(app.screen, AIProviderScreen)


@async_test
async def test_chat_history_toggle_never_includes_history_in_inline_requests(parquet_source, monkeypatch):
    requests = []

    def respond(request):
        requests.append(json.loads(request.content))
        return stream_response(completed('{"suggestions":[]}'))

    monkeypatch.setattr(client, "create_client", lambda config: httpx.AsyncClient(transport=httpx.MockTransport(respond)))
    session = Session({parquet_source.id: parquet_source})
    session.update_settings(ai=AIConfig("https://provider.invalid/v1", "test", "test-only-key"), remember_ai_key=False)
    assert session.run("SELECT 'private_inline_history_marker'").ok
    app = DataPugApp(session)
    async with app.run_test(size=(120, 45)) as pilot:
        app.push_screen(SettingsScreen(app, menu="ai_permissions"))
        await pilot.pause()
        screen = app.screen
        position = next(i for i, row in enumerate(screen.rows) if row.action == "ai-query-history")
        assert screen.rows[position].detail.startswith("off")
        menu = screen.query_one("#settings-menu", OptionList)
        menu.focus()
        menu.highlighted = position
        await pilot.press("enter")
        assert screen.rows[position].detail.startswith("on")
        assert not session.ai_allow_sample_data and not requests
        app.pop_screen()
        await pilot.pause()
        app.editor.load_text("SELECT la FROM data")
        app.editor.move_cursor((0, 9))
        app.editor.focus()
        await pilot.press("f4")
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert len(requests) == 1 and "tools" not in requests[0]
        assert "private_inline_history_marker" not in json.dumps(requests[0])


@pytest.mark.parametrize("remember", [True, False])
@async_test
async def test_provider_form_saves_every_option_and_remember_choice(remember, credential_backend):
    config = AIConfig("https://provider.invalid/v1", "chosen-model", "synthetic-provider-key",
                      max_attempts=4, timeout=75,
                      headers="X-Device: synthetic-device-token", effort="high", request_usage=True)
    session = Session()
    app = DataPugApp(session)
    async with app.run_test(size=(120, 45)) as pilot:
        app.push_screen(AIProviderScreen(app))
        await pilot.pause()
        for field, value in {"ai-base-url": config.base_url, "ai-model": config.model, "ai-api-key": config.api_key,
                             "ai-attempts": "4", "ai-timeout": "75"}.items():
            app.screen.query_one("#" + field, Input).value = value
        app.screen.query_one("#ai-headers", TextArea).load_text(config.headers)
        app.screen.query_one("#ai-effort", Select).value = config.effort
        app.screen.query_one("#ai-request-usage", Checkbox).value = config.request_usage
        app.screen.query_one("#ai-remember-credentials", Checkbox).value = remember
        await save_form(app, pilot)
        assert session.ai_config == config
        app.push_screen(AIProviderScreen(app, focus_field="ai-timeout"))
        await pilot.pause()
        assert app.screen.query_one("#ai-remember-credentials", Checkbox).value is remember
        assert app.screen.query_one("#ai-effort", Select).value == config.effort
        assert app.screen.query_one("#ai-request-usage", Checkbox).value is True
        app.screen.query_one("#ai-timeout", Input).value = "90"
        await save_form(app, pilot)
        session.update_settings(ai_completion=True, ai_test_queries=True, default_rows=23)
        session.save_fn("one", "", "SELECT 1", "")
    restored = Session()
    assert restored.ai_config == replace(config, timeout=90.0, api_key=config.api_key if remember else "",
                                         headers=config.headers if remember else "")
    assert restored.ai_remember_key is remember
    assert restored.ai_completion and restored.ai_test_queries
    assert config.api_key not in session.settings_path.read_text(encoding="utf-8")
    assert "synthetic-device-token" not in session.settings_path.read_text(encoding="utf-8")
    assert bool(credential_backend.values) is remember


@async_test
async def test_post_hooks_keyboard_order_deselect_clear_and_cancel(no_provider_calls):
    session = Session()
    app = DataPugApp(session)
    async with app.run_test(size=(100, 36)) as pilot:
        settings = SettingsScreen(app, menu="ai_permissions")
        app.push_screen(settings)
        await pilot.pause()
        index = next(i for i, row in enumerate(settings.rows) if row.action == "ai-post-hooks")
        menu = settings.query_one("#settings-menu", OptionList)

        async def open_hooks():
            menu.focus()
            menu.highlighted = index
            await pilot.press("enter")
            choices = app.screen.query_one("#post-hooks-list", OptionList)
            assert choices.has_focus
            return choices

        async def button(name):
            app.screen.query_one(f"#post-hooks-{name}", Button).focus()
            await pilot.press("enter")
            await pilot.pause()

        assert settings.rows[index].detail == "Save files only"
        choices = await open_hooks()
        assert [choices.get_option_at_index(i).id for i in range(choices.option_count)] == [
            "list", "compile", "run", "build", "test"]
        for hook in ("build", "test", "list", "run"):
            choices.highlighted = choices.get_option_index(hook)
            await pilot.press("enter")
        await pilot.press("enter")  # Deselect run, keeping the other hooks in order.
        choices.highlighted = choices.get_option_index("test")
        await pilot.press("shift+up")
        assert session.ai_post_hooks == ()
        await button("save")
        assert settings.rows[index].detail.startswith("test → build → list")
        assert Session().ai_post_hooks == ("test", "build", "list")

        await open_hooks()
        before = session.settings_path.read_bytes()
        await button("clear")
        await pilot.press("escape")
        assert settings.rows[index].detail.startswith("test → build → list") and session.settings_path.read_bytes() == before
        await open_hooks()
        await button("clear")
        await button("save")
        assert settings.rows[index].detail == "Save files only" and Session().ai_post_hooks == ()


@async_test
async def test_output_tokens_settings_row_accepts_shortcuts_and_restores_auto(no_provider_calls):
    session = Session()
    app = DataPugApp(session)
    async with app.run_test(size=(100, 32)) as pilot:
        settings = SettingsScreen(app, menu="ai_providers")
        app.push_screen(settings)
        await pilot.pause()
        index = next(i for i, row in enumerate(settings.rows) if row.label == "Max output tokens")
        assert settings.rows[index].detail == "Auto"
        menu = settings.query_one("#settings-menu", OptionList)
        for entry, expected in (("50K", 50_000), ("100k", 100_000), ("500k", 500_000), ("1m", 1_000_000),
                                ("aUtO", None), ("32101", 32_101), ("", None)):
            menu.focus()
            menu.highlighted = index
            await pilot.press("enter")
            field = app.screen.query_one("#ai-max-output-tokens", Input)
            assert field.has_focus
            assert (field.value or field.placeholder) == settings.rows[index].detail
            field.value = ""
            if entry:
                await pilot.press(*entry)
            await save_form(app, pilot)
            assert session.ai_config.max_output_tokens == expected
            assert settings.rows[index].detail == (str(expected) if expected is not None else "Auto")
        assert Session().ai_config.max_output_tokens is None


@async_test
async def test_invalid_output_tokens_and_cancel_preserve_saved_profile(no_provider_calls):
    session = Session()
    saved = AIConfig("https://provider.invalid/v1", "chosen-model", max_output_tokens=9876)
    session.save_ai_provider("Team", saved, remember=False)
    disk = session.settings_path.read_bytes()
    app = DataPugApp(session)
    async with app.run_test(size=(100, 32)) as pilot:
        form = AIProviderScreen(app, focus_field="ai-max-output-tokens")
        app.push_screen(form)
        await pilot.pause()
        field = form.query_one("#ai-max-output-tokens", Input)
        save = form.query_one("#ai-settings-save", Button)
        for invalid in ("unlimited", "0", "-1", "1.5K", "2148m"):
            field.value = invalid
            save.focus()
            await pilot.press("enter")
            await pilot.pause(save.active_effect_duration)
            assert app.screen is form
            assert "Max output tokens" in str(form.query_one("#ai-settings-error", Static).content)
            assert session.ai_config == saved
        field.value = "100k"
        await pilot.press("escape")
        assert app.screen is not form
        assert session.ai_config == saved and session.settings_path.read_bytes() == disk


@async_test
async def test_limits_save_before_provider_is_configured():
    session = Session()
    app = DataPugApp(session)
    async with app.run_test(size=(120, 45)) as pilot:
        app.push_screen(AIProviderScreen(app, focus_field="ai-timeout"))
        await pilot.pause()
        app.screen.query_one("#ai-timeout", Input).value = "95"
        await save_form(app, pilot)
    restored = Session()
    assert restored.ai_config.timeout == 95.0
    assert restored.ai_config.base_url == restored.ai_config.model == restored.ai_config.api_key == ""


@async_test
async def test_locked_keyring_keeps_reference_but_saves_provider_options(monkeypatch):
    configured = Session()
    config = AIConfig("https://provider.invalid/v1", "chosen-model", "synthetic-vault-key")
    configured.update_settings(ai=config)
    reference = json.loads(configured.settings_path.read_text())["ai_providers"][0]["config"]["api_key_ref"]

    def locked():
        raise CredentialError("Secure system keyring unavailable or locked.")

    with monkeypatch.context() as context:
        context.setattr(credentials, "_secure_backend", locked)
        session = Session()
        assert session.ai_credentials_missing
        app = DataPugApp(session)
        async with app.run_test(size=(120, 45)) as pilot:
            app.push_screen(AIProviderScreen(app, focus_field="ai-timeout"))
            await pilot.pause()
            app.screen.query_one("#ai-timeout", Input).value = "85"
            await save_form(app, pilot)
            assert session.ai_credentials_missing
            with pytest.raises(CredentialError):
                session.ai_config.validate()
        saved = json.loads(session.settings_path.read_text())
        assert saved["ai_providers"][0]["config"]["api_key_ref"] == reference
        assert saved["ai_providers"][0]["config"]["timeout"] == 85.0
    restored = Session()
    assert restored.ai_config == replace(config, timeout=85.0)
    assert not restored.ai_credentials_missing


@async_test
async def test_session_key_saves_provider_without_accessing_unavailable_vault(monkeypatch):
    def locked():
        raise CredentialError("Secure system keyring unavailable or locked.")

    monkeypatch.setattr(credentials, "_secure_backend", locked)
    app = DataPugApp(Session())
    async with app.run_test(size=(120, 45)) as pilot:
        app.push_screen(AIProviderScreen(app))
        await pilot.pause()
        app.screen.query_one("#ai-base-url", Input).value = "https://provider.invalid/v1"
        app.screen.query_one("#ai-model", Input).value = "session-model"
        app.screen.query_one("#ai-api-key", Input).value = "synthetic-session-key"
        app.screen.query_one("#ai-remember-credentials", Checkbox).value = False
        await save_form(app, pilot)
    restored = Session()
    assert restored.ai_config.base_url == "https://provider.invalid/v1"
    assert restored.ai_config.model == "session-model"
    assert restored.ai_config.api_key == ""
    assert not restored.ai_remember_key


def test_new_provider_never_inherits_old_key_when_remember_is_off(credential_backend):
    session = Session()
    session.update_settings(ai=AIConfig("https://old.invalid/v1", "old-model", "synthetic-old-key"))
    new = AIConfig("https://new.invalid/v1", "new-model", "synthetic-new-key")
    session.update_settings(ai=new, remember_ai_key=False)
    session.update_settings(default_rows=29)
    assert Session().ai_config == replace(new, api_key="")
    assert not credential_backend.values
    assert "synthetic-" not in session.settings_path.read_text(encoding="utf-8")


@async_test
async def test_populate_models_pasted_key_matches_explicit_bearer_without_extra_headers(parquet_source, monkeypatch):
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(200, json={"data": [{"id": "team-model"}]})

    monkeypatch.setattr(client, "create_client", lambda config: httpx.AsyncClient(transport=httpx.MockTransport(respond)))
    token = "synthetic-" + "h3Y.A8R+/1_=" * 35
    app = DataPugApp(Session({parquet_source.id: parquet_source}))
    async with app.run_test(size=(120, 45)) as pilot:
        form = AIProviderScreen(app)
        app.push_screen(form)
        await pilot.pause()
        form.query_one("#ai-base-url", Input).value = "https://gateway.invalid/v1"
        key = form.query_one("#ai-api-key", Input)
        headers = form.query_one("#ai-headers", TextArea)
        for field, value in ((key, token), (headers, f"authorization: Bearer {token}")):
            key.value = ""
            field.focus()
            await pilot.pause()
            app.post_message(events.Paste(value))
            await pilot.pause()
            form.query_one("#ai-models-populate", Button).focus()
            await pilot.press("enter")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert not form.query_one("#ai-settings-error", Static).content

        generated, manual = requests
        assert generated.headers.get_list("authorization") == [f"Bearer {token}"]
        assert generated.headers.raw == manual.headers.raw


@async_test
async def test_model_discovery_selection_and_profiles_keep_secrets_isolated(parquet_source, monkeypatch):
    requests = []

    def respond(request):
        requests.append(request)
        assert request.method == "GET"
        assert str(request.url) == "https://gateway.invalid/api/v1/models"
        assert not request.content
        assert request.headers["Authorization"] == "Bearer synthetic-api-key"
        assert request.headers["x-ntnx-harness-device-id"] == "synthetic-device-key"
        return httpx.Response(200, json={"data": [{"id": "internal-model", "context_length": 75_000}, {"id": "second-model"}]})

    monkeypatch.setattr(client, "create_client", lambda config: httpx.AsyncClient(transport=httpx.MockTransport(respond)))
    session = Session({parquet_source.id: parquet_source})
    app = DataPugApp(session)
    async with app.run_test(size=(120, 45)) as pilot:
        app.push_screen(AIProviderScreen(app))
        await pilot.pause()
        screen = app.screen
        for field, value in {"ai-provider-name": "Internal", "ai-base-url": "https://gateway.invalid/api/v1/chat/completions/",
                             "ai-api-key": "synthetic-api-key"}.items():
            screen.query_one("#" + field, Input).value = value
        screen.query_one("#ai-headers", TextArea).load_text("x-ntnx-harness-device-id: synthetic-device-key")
        screen.query_one("#ai-remember-credentials", Checkbox).value = False
        await pilot.pause()
        assert requests == []
        screen.query_one("#ai-models-populate", Button).focus()
        await pilot.press("enter")
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert len(requests) == 1
        assert screen.query_one("#ai-model", Input).value == ""
        choices = screen.query_one("#ai-model-list", Select)
        choices.focus()
        await pilot.press("enter")
        assert any("75,000" in str(option.prompt) for option in choices.query_one(OptionList).options)
        await pilot.press("down", "enter")
        await pilot.pause()
        assert screen.query_one("#ai-model", Input).value == "internal-model"
        await save_form(app, pilot)
        first_id = session.active_ai_provider
        first_config = session.ai_config
        assert first_config.max_output_tokens is None
        app.push_screen(AIProviderScreen(app))
        await pilot.pause()
        app.screen.query_one("#ai-provider-new", Button).focus()
        await pilot.press("enter")
        await pilot.pause()
        assert app.screen.query_one("#ai-api-key", Input).value == ""
        assert app.screen.query_one("#ai-headers", TextArea).text == ""
        for field, value in {"ai-provider-name": "Local", "ai-base-url": "http://localhost:8000/v1",
                             "ai-model": "manual-model", "ai-max-output-tokens": "50K"}.items():
            app.screen.query_one("#" + field, Input).value = value
        await save_form(app, pilot)
        second_id = session.active_ai_provider
        assert second_id != first_id
        app.push_screen(AIProviderScreen(app, focus_field="ai-provider"))
        await pilot.pause()
        assert app.screen.query_one("#ai-max-output-tokens", Input).value == "50000"
        app.screen.query_one("#ai-provider", Select).value = first_id
        await pilot.pause()
        assert session.active_ai_provider == second_id
        assert app.screen.query_one("#ai-api-key", Input).value == first_config.api_key
        assert app.screen.query_one("#ai-max-output-tokens", Input).value == ""
        await save_form(app, pilot)
        assert session.active_ai_provider == first_id
        assert session.ai_config == first_config
        assert len(requests) == 1
    restored = Session()
    assert [profile["name"] for profile in restored.ai_providers] == ["Internal", "Local"]
    assert restored.active_ai_provider == first_id
    assert restored.ai_config.model == "internal-model"
    assert restored.ai_config.api_key == restored.ai_config.headers == ""
    assert restored.ai_config.max_output_tokens is None
    assert restored.ai_provider_config(second_id).max_output_tokens == 50_000
    assert "synthetic-" not in session.settings_path.read_text()


@pytest.mark.parametrize("change", ["headers", "url", "provider", "cancel", "close"])
@async_test
async def test_discovery_discards_late_results_after_retarget_or_cancel(monkeypatch, change):
    started, release, completed = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def discover(config):
        started.set()
        deadline = asyncio.get_running_loop().time() + 10
        while not release.is_set():
            try:
                await asyncio.wait_for(release.wait(), max(0, deadline - asyncio.get_running_loop().time()))
            except asyncio.CancelledError:
                pass
        completed.set()
        return {"obsolete-model": client.ModelLimits()}

    monkeypatch.setattr(client, "discover_models", discover)
    session = Session()
    first = session.save_ai_provider("First", AIConfig("https://first.invalid/v1", "keep-model"), remember=False)
    second = session.save_ai_provider("Second", AIConfig("https://second.invalid/v1", "keep-model"), remember=False)
    session.select_ai_provider(first)
    app = DataPugApp(session)
    async with app.run_test(size=(120, 45)) as pilot:
        app.push_screen(AIProviderScreen(app))
        await pilot.pause()
        screen = app.screen
        screen.query_one("#ai-models-populate", Button).focus()
        await pilot.press("enter")
        await asyncio.wait_for(started.wait(), 2)
        if change == "headers":
            screen.query_one("#ai-headers", TextArea).load_text("X-Device: changed")
        elif change == "url":
            screen.query_one("#ai-base-url", Input).value = "https://new.invalid/v1"
        elif change == "provider":
            screen.query_one("#ai-provider", Select).value = second
        elif change == "cancel":
            screen.query_one("#ai-models-cancel", Button).focus()
            await pilot.press("enter")
        else:
            await pilot.press("escape")
        await pilot.pause()
        release.set()
        await asyncio.wait_for(completed.wait(), 2)
        await pilot.pause()
        if change == "close":
            app.push_screen(AIProviderScreen(app))
            await pilot.pause()
            screen = app.screen
        screen.query_one("#ai-model-list", Select).focus()
        await pilot.press("enter", "down", "enter")
        await pilot.pause()
        assert screen.query_one("#ai-model", Input).value == "keep-model"
        assert session.active_ai_provider == first
        assert session.ai_config.headers == ""


@async_test
async def test_discovery_requires_missing_header_reentry(monkeypatch):
    session = Session()
    session.save_ai_provider("Internal", AIConfig("https://gateway.invalid/v1", "chosen", "synthetic-api-key",
                                                headers="X-Device: synthetic-device-key"))

    def locked():
        raise CredentialError("Secure system keyring unavailable or locked.")

    monkeypatch.setattr(credentials, "_secure_backend", locked)
    calls = []

    async def discover(config):
        calls.append(config)
        return {"available": client.ModelLimits()}

    monkeypatch.setattr(client, "discover_models", discover)
    app = DataPugApp(Session())
    async with app.run_test(size=(120, 45)) as pilot:
        app.push_screen(AIProviderScreen(app))
        await pilot.pause()
        app.screen.query_one("#ai-api-key", Input).value = "synthetic-reentered-key"
        await pilot.pause()
        app.screen.query_one("#ai-models-populate", Button).focus()
        await pilot.press("enter")
        await pilot.pause()
        assert calls == []
        assert "unavailable" in str(app.screen.query_one("#ai-settings-error", Static).content)
        app.screen.query_one("#ai-headers", TextArea).load_text("X-Device: synthetic-reentered-device")
        await pilot.pause()
        app.screen.query_one("#ai-models-populate", Button).focus()
        await pilot.press("enter")
        await app.workers.wait_for_complete()
        assert len(calls) == 1
        assert app.session.ai_credentials_missing


@async_test
async def test_provider_delete_requires_confirmation_and_cancel_never_commits_drafts():
    session = Session()
    first = session.save_ai_provider("First", AIConfig("https://first.invalid/v1", "first"), remember=False)
    second = session.save_ai_provider("Second", AIConfig("https://second.invalid/v1", "second"), remember=False)
    app = DataPugApp(session)
    async with app.run_test(size=(120, 45)) as pilot:
        app.push_screen(AIProviderScreen(app))
        await pilot.pause()
        app.screen.query_one("#ai-provider-name", Input).value = "Unsaved rename"
        await pilot.press("escape")
        await pilot.pause()
        assert [profile["name"] for profile in session.ai_providers] == ["First", "Second"]
        app.push_screen(AIProviderScreen(app))
        await pilot.pause()
        app.screen.query_one("#ai-provider-delete", Button).focus()
        await pilot.press("enter")
        await pilot.pause()
        assert session.active_ai_provider == second
        await pilot.pause(app.screen.query_one("#ai-provider-delete", Button).active_effect_duration)
        await pilot.press("enter")
        await pilot.pause()
        assert session.active_ai_provider == first
        assert [profile["id"] for profile in Session().ai_providers] == [first]


@pytest.fixture
def no_provider_calls(monkeypatch):
    calls = []

    def unexpected(*args, **kwargs):
        calls.append(True)
        pytest.fail("Setup must not import keys or contact an AI provider automatically")

    monkeypatch.setattr(client, "create_client", unexpected)
    monkeypatch.setattr(client, "discover_models", unexpected)
    monkeypatch.setattr("datapug.tui.settings.import_yolo_config", unexpected)
    yield
    assert not calls


@pytest.mark.parametrize("dismiss_key", ["enter", "escape"])
@async_test
async def test_project_setup_skip_and_escape_preserve_active_provider(dismiss_key, no_provider_calls, monkeypatch):
    session = Session()
    old = AIConfig("https://old.invalid/v1", "old-model", "synthetic-old-key", headers="X-Device: synthetic-old")
    old_id = session.save_ai_provider("Team gateway", old, remember=False)
    app = DataPugApp(session)
    async with app.run_test(size=(40, 16)) as pilot:
        workspace = app.screen
        disk = session.settings_path.read_bytes()
        monkeypatch.setattr(credentials, "_secure_backend", lambda: pytest.fail("Setup accessed the vault"))
        app.push_screen(AIProviderScreen(app, project_setup=True))
        await pilot.pause()
        screen = app.screen
        skip = screen.query_one("#ai-setup-skip", Button)
        assert screen.focused is skip and screen.region.contains_region(skip.region)
        assert screen.query_one("#ai-base-url", Input).value == "https://yolo-auto.com/v1"
        assert screen.query_one("#ai-model", Input).value == "yolo"
        assert screen.query_one("#ai-api-key", Input).value == screen.query_one("#ai-headers", TextArea).text == ""
        assert not screen.query_one("#ai-remember-credentials", Checkbox).value
        if dismiss_key == "escape":
            screen.query_one("#ai-api-key", Input).focus()
            await pilot.press("x")
        await pilot.press(dismiss_key)
        await pilot.pause()
        assert app.screen is workspace
        assert session.active_ai_provider == old_id and session.ai_config == old
        assert session.settings_path.read_bytes() == disk


@pytest.mark.parametrize("recommended", [True, False], ids=["recommended", "custom"])
@async_test
async def test_project_setup_save_creates_isolated_provider(recommended, no_provider_calls, credential_backend):
    session = Session()
    old = AIConfig("https://team.invalid/v1", "team", "synthetic-old-key", headers="X-Device: synthetic-old")
    old_id = session.save_ai_provider("yolo-auto", old)
    session.update_settings(ai_allow_sample_data=False, ai_test_queries=False)
    app = DataPugApp(session)
    async with app.run_test(size=(80, 26)) as pilot:
        workspace = app.screen
        app.push_screen(AIProviderScreen(app, project_setup=True))
        await pilot.pause()
        screen = app.screen
        key = screen.query_one("#ai-api-key", Input)
        headers = screen.query_one("#ai-headers", TextArea)
        key.value = "synthetic-discarded-key"
        headers.load_text("X-Discard: synthetic-discarded")
        cap = screen.query_one("#ai-max-output-tokens", Input)
        cap.value = "500k"
        screen.query_one("#ai-setup-yolo" if recommended else "#ai-provider-new", Button).focus()
        await pilot.press("enter")
        await pilot.pause()
        if recommended:
            assert isinstance(app.screen, YoloAccountScreen)
            await pilot.press("down", "down", "down", "enter")
            assert app.screen is screen and key.has_focus
        assert session.active_ai_provider == old_id
        assert key.value == headers.text == ""
        assert cap.value == ""
        url, model = screen.query_one("#ai-base-url", Input), screen.query_one("#ai-model", Input)
        if recommended:
            assert (url.value, model.value) == ("https://yolo-auto.com/v1", "yolo")
        else:
            assert url.value == model.value == ""
            url.value, model.value = "https://internal.invalid/openai/v1", "my/manual-model"
            screen.query_one("#ai-provider-name", Input).value = "Internal"
        key.value = "synthetic-new-key"
        headers.load_text("X-Device: synthetic-new")
        cap.focus()
        await pilot.press("1", "m")
        expected = AIConfig(url.value, model.value, key.value, headers=headers.text, max_output_tokens=1_000_000)
        await save_form(app, pilot)
        assert app.screen is workspace

    restored = Session()
    assert len(restored.ai_providers) == 2 and restored.active_ai_provider != old_id
    assert restored.ai_provider_config(old_id) == old and restored.ai_config == expected
    assert not restored.ai_allow_sample_data and not restored.ai_test_queries
    assert "synthetic-" not in session.settings_path.read_text(encoding="utf-8")
    assert expected.api_key in credential_backend.values.values()
    assert "synthetic-discarded-key" not in credential_backend.values.values()


@async_test
async def test_project_setup_explicit_yolo_import_only_edits_the_draft(monkeypatch):
    monkeypatch.setenv("YOLO_AUTO_API_KEY", "synthetic-yolo-key")
    app = DataPugApp(Session())
    async with app.run_test(size=(80, 26)) as pilot:
        workspace = app.screen
        app.push_screen(AIProviderScreen(app, project_setup=True))
        await pilot.pause()
        screen = app.screen
        key = screen.query_one("#ai-api-key", Input)
        assert not key.value
        cap = screen.query_one("#ai-max-output-tokens", Input)
        cap.value = "50K"
        screen.query_one("#ai-settings-import", Button).focus()
        await pilot.press("enter")
        await pilot.pause()
        assert key.value == "synthetic-yolo-key"
        assert cap.value == ""
        assert screen.query_one("#ai-base-url", Input).value == "https://yolo-auto.com/v1"
        assert screen.query_one("#ai-model", Input).value == "yolo"
        await pilot.press("escape")
        await pilot.pause()
        assert app.screen is workspace and not app.session.ai_providers


@async_test
async def test_project_setup_can_use_an_existing_endpoint_without_reentering_credentials(no_provider_calls):
    session = Session()
    first = AIConfig("https://team.invalid/v1", "team", "synthetic-team-key")
    first_id = session.save_ai_provider("Team", first, remember=False)
    second_id = session.save_ai_provider("Local", AIConfig("http://localhost:8080/v1", "local"), remember=False)
    app = DataPugApp(session)
    async with app.run_test(size=(80, 26)) as pilot:
        workspace = app.screen
        app.push_screen(AIProviderScreen(app, project_setup=True))
        await pilot.pause()
        app.screen.query_one("#ai-provider", Select).value = first_id
        await pilot.pause()
        assert session.active_ai_provider == second_id
        assert app.screen.query_one("#ai-base-url", Input).value == first.base_url
        await save_form(app, pilot)
        assert app.screen is workspace and session.active_ai_provider == first_id
        assert session.ai_config == first and len(session.ai_providers) == 2


@pytest.mark.parametrize("project_setup", [True, False], ids=["onboarding", "settings"])
@async_test
async def test_yolo_account_links_and_back_preserve_provider_draft(project_setup, no_provider_calls, monkeypatch):
    session = Session()
    previous = AIConfig("https://team.invalid/v1", "team-model", "synthetic-existing-key")
    provider_id = session.save_ai_provider("Team", previous, remember=False)
    app = DataPugApp(session)
    opened = []
    monkeypatch.setattr(app, "open_url", opened.append)
    async with app.run_test(size=(40, 16)) as pilot:
        form = AIProviderScreen(app, project_setup=project_setup)
        app.push_screen(form)
        await pilot.pause()
        form.query_one("#ai-base-url", Input).value = "https://custom.invalid/v1"
        form.query_one("#ai-api-key", Input).value = "synthetic-unsaved-key"
        form.query_one("#ai-headers", TextArea).load_text("X-Team: synthetic-unsaved-header")
        form.query_one("#ai-setup-yolo", Button).focus()
        await pilot.press("enter")
        handoff = app.screen
        assert isinstance(handoff, YoloAccountScreen) and not opened
        dashboard = handoff.query_one("#yolo-dashboard", Link)
        assert dashboard.has_focus and app.get_widget_at(*dashboard.content_region.center)[0] is dashboard
        await pilot.press("enter", "tab", "enter")
        assert await pilot.click("#yolo-plans")
        assert opened == ["https://yolo-auto.com/app", "https://yolo-auto.com/signup", "https://yolo-auto.com/pricing"]
        assert app.screen is handoff
        await pilot.press("escape")
        assert app.screen is form and form.query_one("#ai-setup-yolo").has_focus
        assert form.query_one("#ai-base-url", Input).value == "https://custom.invalid/v1"
        assert form.query_one("#ai-api-key", Input).value == "synthetic-unsaved-key"
        assert form.query_one("#ai-headers", TextArea).text == "X-Team: synthetic-unsaved-header"
        await pilot.press("escape")
        assert session.active_ai_provider == provider_id and session.ai_config == previous
