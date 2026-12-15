"""Tests for bundled skills, TaskEnvelope/turn context, OMP-native commands, proxy pooling, and OmpSessionRuntime."""
from __future__ import annotations

import asyncio
from dataclasses import replace
import json
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
import pytest
import yaml

from datapug.ai.client import AIConfig
from datapug.ai.host_tools import HostToolBroker
from datapug.ai.omp_rpc import NATIVE_OMP_TOOLS, build_omp_command, write_isolated_agent_config
from datapug.ai.proxy import LoopbackProviderProxy
from datapug.ai.runtime import OmpSessionRuntime, RuntimeEvent
from datapug.ai.tasks import (
    BUNDLED_SKILLS,
    TaskEnvelope,
    build_system_prompt,
    build_turn_context,
    list_skills,
    load_skill,
)
from datapug.engine import DataSource
from datapug.sql import ColumnDef, SchemaContext, TableDef
from datapug.tui.session import Session
from tests.omp_test_support import ScriptedOmpTransport


def test_bundled_skills_system_prompt_and_turn_context() -> None:
    skills = list_skills()
    assert tuple(s.name for s in skills) == BUNDLED_SKILLS
    assert len(skills) == 9
    for s in skills:
        assert s.description and s.body
        assert load_skill(s.name) == s

    env = TaskEnvelope(
        action_id="dbt_test_authoring",
        skill="dbt-test-authoring",
        source_key="pg:demo",
        dialect="postgres",
        server_version="PostgreSQL 18.7",
        connected=True,
        dbt_enabled=True,
        project_root="/tmp/demo",
        file_path="models/orders.sql",
        dbt_cli_hint="dbt --target dev",
        allowed_native_tools=NATIVE_OMP_TOOLS,
        approval_mode="yolo",
    )
    prompt = build_system_prompt(env)
    assert "PostgreSQL 18.7" in prompt
    assert "dbt-test-authoring" in prompt
    assert "untrusted DATA" in prompt

    schema = SchemaContext(
        tables=(
            TableDef(
                name="public.orders",
                columns=(ColumnDef("order_id", "bigint"), ColumnDef("total_cents", "integer")),
            ),
            TableDef(
                name="public.customers",
                columns=(ColumnDef("id", "bigint"), ColumnDef("email", "text")),
            ),
        )
    )
    ctx_block = build_turn_context(
        env,
        document="SELECT order_id, total_cents FROM public.orders",
        schema=schema,
        allow_schema=True,
    )
    assert "<datapug-context>" in ctx_block
    payload = json.loads(ctx_block.split("<datapug-context>\n", 1)[1].split("\n</datapug-context>", 1)[0])
    assert payload["dbt_cli"] == "dbt --target dev"
    assert payload["active_file"] == "models/orders.sql"
    assert any(t["name"] == "public.orders" and "order_id: bigint" in t["columns"] for t in payload["schema_details"])


def test_omp_command_and_agent_config_eliminate_probes_and_isolate_non_dbt(tmp_path: Path) -> None:
    agent_dir = tmp_path / "agent"
    write_isolated_agent_config(
        agent_dir,
        proxy_base_url="http://127.0.0.1:12345/v1",
        proxy_nonce="ephemeral-nonce",
        model_id="demo-model",
        restricted_folders=("secrets/", ".env"),
    )
    models = yaml.safe_load((agent_dir / "models.yml").read_text(encoding="utf-8"))
    model_cfg = models["providers"]["datapug-proxy"]["models"][0]
    assert model_cfg["reasoning"] is True
    assert model_cfg["compat"]["thinkingFormat"] == "openai"
    assert model_cfg["compat"]["supportsReasoningEffort"] is True
    config_yml = yaml.safe_load((agent_dir / "config.yml").read_text(encoding="utf-8"))
    assert config_yml["tools"]["restrictedFolders"] == ["secrets/", ".env"]

    sid = str(uuid4())
    # dbt_enabled=True -> native coding tools + project context files honored
    dbt_cmd = build_omp_command(
        "/bin/omp",
        cwd=tmp_path / "proj",
        session_dir=tmp_path / "sessions",
        model_id="demo-model",
        append_system_prompt="guidance",
        session_id=sid,
        allowed_tools=("read", "edit", "write", "bash", "ask"),
        approval_mode="yolo",
        load_context_files=True,
    )
    assert "--no-tools" in dbt_cmd
    assert dbt_cmd[dbt_cmd.index("--tools") + 1] == "read,edit,write,bash,ask"
    assert dbt_cmd[dbt_cmd.index("--approval-mode") + 1] == "yolo"
    assert "--no-context-files" not in dbt_cmd
    assert "--session-id" in dbt_cmd and sid in dbt_cmd

    # dbt_enabled=False -> ask only + --no-context-files + --approval-mode write
    sql_cmd = build_omp_command(
        "/bin/omp",
        cwd=tmp_path / "scratch",
        session_dir=tmp_path / "sessions",
        model_id="demo-model",
        append_system_prompt="guidance",
        session_id=sid,
        resume=True,
        allowed_tools=("ask",),
        approval_mode="write",
        load_context_files=False,
    )
    assert sql_cmd[sql_cmd.index("--tools") + 1] == "ask"
    assert sql_cmd[sql_cmd.index("--approval-mode") + 1] == "write"
    assert "--no-context-files" in sql_cmd
    assert "--resume" in sql_cmd and sid in sql_cmd


def test_proxy_local_models_pooling_effort_stripping_and_utf8_streaming(monkeypatch: pytest.MonkeyPatch) -> None:
    upstream_calls: list[tuple[str, dict[str, Any]]] = []
    created_clients: list[httpx.AsyncClient] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else {}
        upstream_calls.append((request.url.path, body))
        # Split a 4-byte emoji UTF-8 sequence across chunks to verify incremental decoding
        emoji = "🚀".encode("utf-8")
        chunk1 = b'data: {"choices":[{"delta":{"content":"hi ' + emoji[:2]
        chunk2 = emoji[2:] + b'"}}]}\n\ndata: [DONE]\n\n'
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, content=chunk1 + chunk2)

    def make_client(_cfg: AIConfig) -> httpx.AsyncClient:
        c = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        created_clients.append(c)
        return c

    monkeypatch.setattr("datapug.ai.proxy.create_client", make_client)

    async def scenario() -> None:
        proxy = LoopbackProviderProxy()
        await proxy.start()
        try:
            cfg = AIConfig(base_url="https://upstream.invalid/v1", model="test-m", api_key="sk-real-secret", effort="off")
            grant = proxy.register(cfg)
            async with httpx.AsyncClient(trust_env=False) as http:
                # 1. GET /v1/models is served locally with ZERO upstream HTTP calls
                models_resp = await http.get(
                    proxy.base_url + "/models",
                    headers={"Authorization": f"Bearer {grant.nonce}"},
                )
                assert models_resp.status_code == 200
                assert models_resp.json()["data"][0]["id"] == "test-m"
                assert upstream_calls == []

                # 2. effort="off" strips reasoning_effort from forwarded body; client pooled across 2 turns
                for _ in range(2):
                    r = await http.post(
                        proxy.base_url + "/chat/completions",
                        headers={"Authorization": f"Bearer {grant.nonce}"},
                        json={"model": "test-m", "reasoning_effort": "minimal", "messages": [{"role": "user", "content": "hi"}], "stream": True},
                    )
                    assert r.status_code == 200
                    assert "🚀" in r.text
                assert len(created_clients) == 1
                assert "reasoning_effort" not in upstream_calls[-1][1]

                # 3. Updating effort to "high" preserves reasoning_effort on next request
                proxy.update_effort(grant.nonce, "high")
                r3 = await http.post(
                    proxy.base_url + "/chat/completions",
                    headers={"Authorization": f"Bearer {grant.nonce}"},
                    json={"model": "test-m", "reasoning_effort": "high", "messages": [{"role": "user", "content": "hi"}], "stream": True},
                )
                assert r3.status_code == 200
                assert upstream_calls[-1][1].get("reasoning_effort") == "high"
                assert len(created_clients) == 1
        finally:
            await proxy.close()

    asyncio.run(scenario())


def test_runtime_worker_pooling_and_session_lifecycle(tmp_path: Path) -> None:
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "dbt_project.yml").write_text("name: demo\nversion: 1.0.0\n", encoding="utf-8")

    transports: list[ScriptedOmpTransport] = []

    def factory(cmd: list[str], env: dict[str, str], cwd: Path) -> ScriptedOmpTransport:
        async def handler(t: ScriptedOmpTransport, frame: dict[str, Any]) -> None:
            await t.emit_text("ok")
            await t.finish_turn(str(frame.get("id") or ""), status="completed", settled=True)

        t = ScriptedOmpTransport(handler, cmd=cmd, env=env, cwd=str(cwd))
        transports.append(t)
        return t

    async def scenario() -> None:
        rt = OmpSessionRuntime(tmp_path / "data", transport_factory=factory)
        src = DataSource("pg1", "PG", "", "disconnected", "postgres")
        sess = Session({src.id: src}, data_dir=tmp_path / "sess")
        broker = HostToolBroker(session=sess, source=src, source_key="pg1", generation_check=lambda: True)
        cfg = AIConfig(base_url="https://mock.invalid/v1", model="mock-m")
        env = TaskEnvelope(
            action_id="dbt-chat",
            skill="dbt-model-authoring",
            source_key="pg1",
            dbt_enabled=True,
            project_root=str(proj),
        )
        chat1, chat2 = str(uuid4()), str(uuid4())
        try:
            events: list[RuntimeEvent] = []
            out1 = await rt.run_turn(chat_id=chat1, envelope=env, prompt="Turn 1", config=cfg, broker=broker, on_event=events.append)
            assert out1.status == "completed"
            assert len(transports) == 1
            # Releasing settled chat1 moves its worker to the idle pool
            await rt.release_chat(chat1)
            assert not transports[0].closed
            # chat2 with identical signature reuses pooled worker via open_session (zero subprocess respawn!)
            out2 = await rt.run_turn(chat_id=chat2, envelope=env, prompt="Turn 2", config=cfg, broker=broker, on_event=events.append)
            assert out2.status == "completed"
            assert len(transports) == 1
            assert any(f.get("type") == "open_session" for f in transports[0].sent)
            # Second turn on chat2 caches set_host_tools (not resent redundantly)
            set_tools_before = sum(1 for f in transports[0].sent if f.get("type") == "set_host_tools")
            await rt.run_turn(chat_id=chat2, envelope=env, prompt="Turn 3", config=cfg, broker=broker, on_event=events.append)
            set_tools_after = sum(1 for f in transports[0].sent if f.get("type") == "set_host_tools")
            assert set_tools_after == set_tools_before
            await rt.delete_chat("pg1", chat2)
            assert transports[0].closed
        finally:
            await rt.shutdown()

    asyncio.run(scenario())


def test_live_chat_routes_same_model_to_current_provider(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    requests: list[httpx.Request] = []

    def upstream(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, content=b"data: [DONE]\n\n")

    monkeypatch.setattr(
        "datapug.ai.proxy.create_client",
        lambda cfg: httpx.AsyncClient(transport=httpx.MockTransport(upstream)),
    )

    async def scenario() -> None:
        session = Session(data_dir=tmp_path)
        envelope = TaskEnvelope(action_id="chat", source_key=session.source_key())
        broker = HostToolBroker(
            session=session, source=session.source, source_key=envelope.source_key, generation_check=lambda: True,
        )
        transports: list[ScriptedOmpTransport] = []
        nonces: list[str] = []
        diagnostics: list[str] = []
        secrets = ("sk-first-provider", "sk-second-provider", "tenant-first", "tenant-second")

        def factory(cmd: list[str], env: dict[str, str], cwd: Path) -> ScriptedOmpTransport:
            models = (Path(env["PI_CODING_AGENT_DIR"]) / "models.yml").read_text(encoding="utf-8")
            for secret in secrets:
                assert secret not in models and secret not in str(cmd) and secret not in str(env)
            provider = yaml.safe_load(models)["providers"]["datapug-proxy"]
            assert provider["baseUrl"].startswith("http://127.0.0.1:")
            nonces.append(provider["apiKey"])

            async def prompt(t: ScriptedOmpTransport, frame: dict[str, Any]) -> None:
                response = await http.post(
                    provider["baseUrl"] + "/chat/completions",
                    headers={"Authorization": "Bearer " + provider["apiKey"]},
                    json={"messages": [{"role": "user", "content": frame["message"]}], "stream": True},
                )
                response.raise_for_status()
                await t.finish_turn(frame["id"])

            transport = ScriptedOmpTransport(prompt)
            transports.append(transport)
            return transport

        runtime = OmpSessionRuntime(tmp_path, transport_factory=factory)
        events: list[RuntimeEvent] = []

        async def turn(config: AIConfig) -> None:
            outcome = await runtime.run_turn(
                chat_id="one-chat", envelope=envelope, prompt="Continue", config=config, effort=config.effort,
                broker=broker, on_event=events.append, on_diagnostic=lambda label, detail: diagnostics.append(detail),
            )
            assert outcome.status == "completed"
            request = requests[-1]
            assert str(request.url) == config.base_url + "/chat/completions"
            assert request.headers["authorization"] == f"Bearer {config.api_key}"
            assert request.headers["x-tenant"] == config.headers.split(": ")[1]
            payload = json.loads(request.content)
            assert payload["model"] == config.model
            assert payload.get("max_tokens") == config.max_output_tokens
            assert payload.get("stream_options", {}).get("include_usage", False) == config.request_usage

        first = AIConfig(
            base_url="https://first.invalid/v1", model="shared-model", api_key=secrets[0],
            headers=f"X-Tenant: {secrets[2]}", effort="low",
        )
        second = replace(first, base_url="https://second.invalid/gateway/v1", api_key=secrets[1],
                         headers=f"X-Tenant: {secrets[3]}")
        async with httpx.AsyncClient(trust_env=False) as http:
            try:
                await turn(first)
                await turn(replace(first, effort="high"))
                assert len(transports) == 1
                assert any(f["type"] == "set_thinking_level" and f["level"] == "high" for f in transports[0].sent)
                await turn(second)
                assert transports[0].closed
                revoked = await http.get(runtime._proxy.base_url + "/models", headers={"Authorization": f"Bearer {nonces[0]}"})
                assert revoked.status_code == 401

                rotated = replace(second, api_key=secrets[0])
                await turn(rotated)
                tenant = replace(rotated, headers=first.headers)
                await turn(tenant)
                await turn(first)
                await turn(replace(first, max_output_tokens=512))
                await turn(replace(first, max_output_tokens=512, request_usage=True))
                await runtime.cancel_chat("one-chat")
                assert transports[-1].aborted and transports[-1].closed
                revoked = await http.get(runtime._proxy.base_url + "/models", headers={"Authorization": f"Bearer {nonces[-1]}"})
                assert revoked.status_code == 401
                for secret in secrets:
                    assert secret not in str(events) and secret not in str(diagnostics)
            finally:
                await runtime.shutdown()

    asyncio.run(scenario())
