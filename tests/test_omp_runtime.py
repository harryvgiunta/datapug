"""Tests for bundled skills, TaskEnvelope prompts, and OmpSessionRuntime lifecycle."""
from __future__ import annotations

import asyncio
from dataclasses import replace
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml

from datapug.ai.client import AIConfig
from datapug.ai.host_tools import HostToolBroker
from datapug.ai.overlay import WorkspaceOverlay
from datapug.ai.runtime import OmpSessionRuntime, RuntimeEvent
from datapug.ai.sandbox import SandboxRunner
from datapug.ai.tasks import BUNDLED_SKILLS, TaskEnvelope, build_system_prompt, list_skills, load_skill
from datapug.engine import DataSource
from datapug.tui.session import Session
from tests.omp_test_support import ScriptedOmpTransport


class _ScriptedTransport:
    def __init__(self, script: Any) -> None:
        self.q: asyncio.Queue[bytes] = asyncio.Queue()
        self.sent: list[dict[str, Any]] = []
        self._script = script

    async def start(self) -> None:
        await self.push({
            "type": "ready", "protocolVersion": 1, "supportedProtocolVersions": [1, 2],
            "maxFrameBytes": 1_048_576, "maxReassembledFrameBytes": 67_108_864,
        })

    async def write_line(self, line: bytes) -> None:
        frame = json.loads(line.decode("utf-8"))
        self.sent.append(frame)
        res = self._script(self, frame)
        if asyncio.iscoroutine(res):
            await res

    async def read_line(self) -> bytes:
        return await self.q.get()

    async def push(self, obj: dict[str, Any]) -> None:
        await self.q.put((json.dumps(obj) + "\n").encode("utf-8"))

    async def close_stdin(self) -> None:
        await self.q.put(b"")

    async def terminate(self) -> None:
        await self.q.put(b"")

    async def wait(self) -> int:
        return 0

    def read_stderr_tail(self) -> str:
        return ""


def test_bundled_skills_and_system_prompt() -> None:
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
        execution_mode="overlay",
    )
    prompt = build_system_prompt(env)
    assert "PostgreSQL 18.7" in prompt
    assert "dbt-test-authoring" in prompt
    assert "untrusted DATA" in prompt


def test_runtime_per_chat_concurrency_and_delete(tmp_path: Path) -> None:
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "dbt_project.yml").write_text("name: demo\nversion: 1.0.0\n", encoding="utf-8")

    def make_script():
        async def script(t: _ScriptedTransport, frame: dict[str, Any]) -> None:
            ft = frame.get("type")
            fid = frame.get("id")
            if ft in {"negotiate_protocol", "set_event_filter", "set_host_tools", "set_thinking_level"}:
                data: dict[str, Any] = {"protocolVersion": 2} if ft == "negotiate_protocol" else {}
                await t.push({"id": fid, "type": "response", "command": ft, "success": True, "data": data})
            elif ft in {"prompt", "abort_and_prompt"}:
                await t.push({"id": fid, "type": "response", "command": ft, "success": True})
                await t.push({"type": "agent_start"})
                await t.push({
                    "type": "host_tool_call", "id": "h1", "toolCallId": "tc1",
                    "toolName": "write_file",
                    "arguments": {"path": "tests/t1.sql", "content": "select 1 where false\n", "create_only": True},
                })
            elif ft == "host_tool_result":
                await t.push({
                    "type": "message_update", "messageId": "m1",
                    "assistantMessageEvent": {"type": "text_delta", "delta": "Created tests/t1.sql"},
                })
                pid = next(f["id"] for f in reversed(t.sent) if f.get("type") in {"prompt", "abort_and_prompt"})
                await t.push({"type": "prompt_result", "id": pid, "agentInvoked": True, "status": "completed", "sessionSettled": True})
                await t.push({"type": "session_settled"})
            elif ft == "abort":
                await t.push({"id": fid, "type": "response", "command": "abort", "success": True})
        return script

    async def scenario() -> None:
        rt = OmpSessionRuntime(
            tmp_path / "data",
            transport_factory=lambda cmd, env, cwd: _ScriptedTransport(make_script()),
        )
        src = DataSource("pg1", "PG", "", "disconnected", "postgres")
        sess = type("S", (), {
            "sources": {"pg1": src},
            "ai_allow_schema_refreshes": True,
            "ai_allow_sample_data": False,
            "ai_test_queries": True,
            "ai_allow_query_execution": False,
            "ai_config": AIConfig(base_url="https://mock.invalid/v1", model="mock-m"),
            "chat_history_grant": lambda self, k: None,
            "functions_for": lambda self, sid: {},
            "source_connected": lambda self, sid: False,
            "schema_cache_info": lambda self, sid: "",
        })()
        overlay = WorkspaceOverlay(
            project_root=proj, dbt_enabled=True,
            checkpoint_path=rt.overlay_checkpoint_path("pg1", "chat-1"),
        )
        broker = HostToolBroker(
            session=sess, source=src, source_key="pg1", overlay=overlay,
            sandbox=SandboxRunner("overlay", overlay), generation_check=lambda: True,
        )
        events: list[RuntimeEvent] = []
        outcome = await rt.run_turn(
            chat_id="chat-1",
            envelope=TaskEnvelope(action_id="chat", skill="dbt-test-authoring", source_key="pg1", dbt_enabled=True),
            prompt="Create a test",
            config=AIConfig(base_url="https://mock.invalid/v1", model="mock-m"),
            broker=broker,
            on_event=events.append,
        )
        assert outcome.status == "completed"
        assert "tests/t1.sql" in overlay.staged_files
        assert any(e.kind == "text_delta" and "Created tests/t1.sql" in e.text for e in events)
        assert any(e.kind == "settled" for e in events)
        assert rt.overlay_checkpoint_path("pg1", "chat-1").is_file()

        # Deleting chat cancels/cleans up its source-scoped OMP artifacts & checkpoint
        await rt.delete_chat("pg1", "chat-1")
        assert not rt.overlay_checkpoint_path("pg1", "chat-1").exists()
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
        overlay = WorkspaceOverlay(project_root=None, dbt_enabled=False)
        broker = HostToolBroker(
            session=session, source=session.source, source_key=envelope.source_key, overlay=overlay,
            sandbox=SandboxRunner("overlay", overlay), generation_check=lambda: True,
        )
        transports: list[ScriptedOmpTransport] = []
        nonces: list[str] = []
        diagnostics: list[str] = []
        secrets = ("sk-first-provider", "sk-second-provider", "tenant-first", "tenant-second")

        def factory(cmd: list[str], env: dict[str, str], cwd: Path) -> ScriptedOmpTransport:
            # Like a real worker, bind to the loopback credentials present at startup.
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

                # Each change alone must take effect even when the model ID stays fixed.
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
