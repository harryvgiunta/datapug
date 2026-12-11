"""Tests for bundled skills, TaskEnvelope prompts, and OmpSessionRuntime lifecycle."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from datapug.ai.client import AIConfig
from datapug.ai.host_tools import HostToolBroker
from datapug.ai.overlay import WorkspaceOverlay
from datapug.ai.runtime import OmpSessionRuntime, RuntimeEvent
from datapug.ai.sandbox import SandboxRunner
from datapug.ai.tasks import BUNDLED_SKILLS, TaskEnvelope, build_system_prompt, list_skills, load_skill
from datapug.engine import DataSource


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
            "fns_for": lambda self, sid: {},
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
