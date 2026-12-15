"""Tests for OMP Protocol v2 RPC client, loopback credential proxy, and RPC forms."""
from __future__ import annotations

import asyncio
import base64
import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from datapug.ai.client import AIConfig, AIUsage
from datapug.ai.omp_rpc import (
    HostToolResult,
    HostToolSpec,
    OmpProtocolError,
    OmpRpcClient,
    OmpRpcError,
    RpcFrameDecoder,
    SubprocessOmpTransport,
    build_omp_command,
    build_omp_env,
    check_omp_runtime,
    parse_omp_version,
    write_isolated_agent_config,
)
from datapug.ai.proxy import LoopbackProviderProxy
from datapug.ai.rpc_forms import build_ui_request, parse_rpc_form, validate_and_encode_form


class _FakeTransport:
    """In-memory bidirectional JSONL transport for deterministic offline RPC tests."""

    def __init__(self) -> None:
        self.in_queue: asyncio.Queue[bytes] = asyncio.Queue()
        self.out_lines: list[dict[str, Any]] = []
        self.started = False
        self.closed = False
        self.terminated = False
        self._on_write: Any = None

    def set_responder(self, fn: Any) -> None:
        self._on_write = fn

    async def start(self) -> None:
        self.started = True

    async def write_line(self, line: bytes) -> None:
        frame = json.loads(line.decode("utf-8"))
        self.out_lines.append(frame)
        if self._on_write is not None:
            res = self._on_write(frame)
            if asyncio.iscoroutine(res):
                await res

    async def read_line(self) -> bytes:
        return await self.in_queue.get()

    async def push(self, obj: dict[str, Any]) -> None:
        await self.in_queue.put((json.dumps(obj) + "\n").encode("utf-8"))

    async def push_eof(self) -> None:
        await self.in_queue.put(b"")

    async def close_stdin(self) -> None:
        self.closed = True
        await self.push_eof()

    async def terminate(self) -> None:
        self.terminated = True
        await self.push_eof()

    async def wait(self) -> int:
        return 0

    def read_stderr_tail(self) -> str:
        return ""


def test_parse_omp_version() -> None:
    assert parse_omp_version("omp/19.4.4\n") == ("19.4.4", (19, 4, 4))
    assert parse_omp_version("omp v20.1.0-beta.1") == ("20.1.0", (20, 1, 0))
    assert parse_omp_version("unknown") == ("", None)


def test_rpc_frame_decoder_chunk_reassembly_and_validation() -> None:
    decoder = RpcFrameDecoder(max_frame_bytes=1024, max_reassembled_bytes=4096)
    payload = json.dumps({"type": "response", "id": "r1", "success": True, "data": {"big": "x" * 600}}).encode("utf-8")
    part1, part2 = payload[:250], payload[250:]
    f1 = {
        "type": "rpc_chunk", "chunkId": "c1", "index": 0, "count": 2,
        "byteLength": len(payload), "data": base64.b64encode(part1).decode("ascii"),
    }
    f2 = {
        "type": "rpc_chunk", "chunkId": "c1", "index": 1, "count": 2,
        "byteLength": len(payload), "data": base64.b64encode(part2).decode("ascii"),
    }
    assert decoder.feed_line(json.dumps(f1).encode() + b"\n") is None
    assert decoder.in_chunk_sequence
    reassembled = decoder.feed_line(json.dumps(f2).encode() + b"\n")
    assert reassembled is not None
    assert reassembled["data"]["big"] == "x" * 600
    assert not decoder.in_chunk_sequence

    # Interleaved non-chunk frame aborts sequence
    assert decoder.feed_line(json.dumps(f1).encode() + b"\n") is None
    with pytest.raises(OmpProtocolError):
        decoder.feed_line(b'{"type":"agent_start"}\n')
    assert not decoder.in_chunk_sequence

    # Oversized declared byteLength rejected
    bad = {**f1, "byteLength": 100_000}
    with pytest.raises(OmpProtocolError):
        decoder.feed_line(json.dumps(bad).encode() + b"\n")


def test_omp_isolation_env_command_and_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OMP_PROFILE", "personal")
    monkeypatch.setenv("PI_CODING_AGENT_DIR", "/home/user/.omp/agent")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-secret-env")
    monkeypatch.setenv("YOLO_AUTO_API_KEY", "yolo-secret")
    monkeypatch.setenv("PGPASSWORD", "db-secret")

    agent_dir = tmp_path / "agent"
    scratch_cwd = tmp_path / "scratch"
    session_dir = tmp_path / "sessions"
    env = build_omp_env(agent_dir)
    assert env["PI_CODING_AGENT_DIR"] == str(agent_dir.resolve())
    assert "OMP_PROFILE" not in env
    assert "OPENAI_API_KEY" not in env
    assert "YOLO_AUTO_API_KEY" not in env
    assert "PGPASSWORD" not in env

    write_isolated_agent_config(
        agent_dir,
        proxy_base_url="http://127.0.0.1:54321/v1",
        proxy_nonce="dp-nonce-abc",
        model_id="gpt-test",
        supports_usage=True,
    )
    models_text = (agent_dir / "models.yml").read_text(encoding="utf-8")
    assert "http://127.0.0.1:54321/v1" in models_text
    assert "dp-nonce-abc" in models_text
    assert "sk-secret-env" not in models_text
    assert "yolo-secret" not in models_text

    cmd = build_omp_command(
        "omp",
        cwd=scratch_cwd,
        session_dir=session_dir,
        model_id="gpt-test",
        allowed_tools=("ask",),
        approval_mode="write",
    )
    assert "--mode" in cmd and cmd[cmd.index("--mode") + 1] == "rpc-ui"
    assert "--no-ui" not in cmd
    assert "--no-tools" in cmd
    assert "--no-extensions" in cmd
    assert "--no-skills" in cmd
    assert "--no-rules" in cmd
    assert "--no-context-files" in cmd
    assert cmd[cmd.index("--tools") + 1] == "ask"
    assert cmd[cmd.index("--approval-mode") + 1] == "write"


def test_rpc_client_protocol_v2_tools_and_ui_offline() -> None:
    async def scenario() -> None:
        transport = _FakeTransport()
        events: list[dict[str, Any]] = []
        tool_calls: list[tuple[str, dict[str, Any]]] = []

        async def on_tool(req_id: str, name: str, args: dict[str, Any]) -> HostToolResult:
            tool_calls.append((name, args))
            return HostToolResult(f"schema:{args.get('table')}")

        async def on_ui(frame: dict[str, Any]) -> dict[str, Any]:
            req = build_ui_request(frame)
            assert req.method == "form" and req.form is not None and req.form.supported
            return {"data": {"target": "dev"}}

        async def respond(frame: dict[str, Any]) -> None:
            ftype = frame.get("type")
            fid = frame.get("id")
            if ftype == "negotiate_protocol":
                await transport.push({"id": fid, "type": "response", "command": ftype, "success": True, "data": {"protocolVersion": 2}})
            elif ftype == "set_event_filter":
                await transport.push({"id": fid, "type": "response", "command": ftype, "success": True, "data": {"events": None, "messageUpdates": "delta"}})
            elif ftype == "set_host_tools":
                names = [t["name"] for t in frame["tools"]]
                await transport.push({"id": fid, "type": "response", "command": ftype, "success": True, "data": {"toolNames": names}})
            elif ftype == "prompt":
                await transport.push({"id": fid, "type": "response", "command": "prompt", "success": True})
                await transport.push({"type": "agent_start"})
                await transport.push({"type": "host_tool_call", "id": "ht1", "toolCallId": "tc1", "toolName": "inspect_schema", "arguments": {"table": "orders"}})
            elif ftype == "host_tool_result":
                assert frame["result"]["content"][0]["text"] == "schema:orders"
                await transport.push({
                    "type": "extension_ui_request",
                    "id": "ui1",
                    "method": "form",
                    "html": '<form><fieldset><legend>Target?</legend><label><input type="radio" name="target" value="dev" checked> dev</label><label><input type="radio" name="target" value="prod"> prod</label></fieldset></form>',
                })
            elif ftype == "extension_ui_response":
                assert frame["data"] == {"target": "dev"}
                prompt_id = next(f["id"] for f in transport.out_lines if f.get("type") == "prompt")
                await transport.push({"type": "prompt_result", "id": prompt_id, "agentInvoked": True, "status": "completed", "sessionSettled": True})
                await transport.push({"type": "session_settled"})

        transport.set_responder(respond)
        await transport.push({
            "type": "ready", "protocolVersion": 1, "supportedProtocolVersions": [1, 2],
            "maxFrameBytes": 1_048_576, "maxReassembledFrameBytes": 67_108_864,
        })
        client = OmpRpcClient(transport, on_event=events.append, on_host_tool=on_tool, on_ui_request=on_ui)
        await client.start()
        assert client.protocol_version == 2
        names = await client.set_host_tools([
            HostToolSpec("inspect_schema", "Inspect schema", {"type": "object", "properties": {"table": {"type": "string"}}})
        ])
        assert names == ["inspect_schema"]
        fut = await client.prompt("Inspect orders")
        outcome = await asyncio.wait_for(fut, timeout=5.0)
        assert outcome.status == "completed"
        assert outcome.session_settled
        assert tool_calls == [("inspect_schema", {"table": "orders"})]
        await client.close()

    asyncio.run(scenario())


def test_loopback_proxy_auth_headers_redaction_and_revocation(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: list[httpx.Request] = []
    mode = {"response": "ok"}

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        if mode["response"] == "redirect":
            return httpx.Response(302, headers={"Location": "https://evil.example/steal"})
        if mode["response"] == "echo":
            chunk = 'data: {"id":"1","choices":[{"index":0,"delta":{"content":"leaked sk-real-key-9999"}}]}\n\ndata: [DONE]\n\n'
            return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, content=chunk.encode())
        chunk = (
            'data: {"id":"1","choices":[{"index":0,"delta":{"role":"assistant","content":"hi"},"finish_reason":null}]}\n\n'
            'data: {"id":"1","choices":[{"index":0,"delta":{},"finish_reason":"stop"}],"usage":{"prompt_tokens":5,"completion_tokens":2,"total_tokens":7}}\n\n'
            'data: [DONE]\n\n'
        )
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, content=chunk.encode())

    monkeypatch.setattr(
        "datapug.ai.proxy.create_client",
        lambda cfg: httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=False),
    )

    async def scenario() -> None:
        proxy = LoopbackProviderProxy()
        await proxy.start()
        usages: list[tuple[str, AIUsage | None]] = []
        cfg = AIConfig(
            base_url="https://api.example.com/custom/chat/completions",
            model="my-model",
            api_key="sk-real-key-9999",
            headers="X-Tenant: secret-hdr-42",
            request_usage=True,
        )
        grant = proxy.register(cfg, on_usage=lambda kind, u: usages.append((kind, u)))
        try:
            async with httpx.AsyncClient() as http:
                # Missing/wrong nonce rejected
                unauth = await http.post(f"{grant.base_url}/chat/completions", json={"messages": []})
                assert unauth.status_code == 401

                # Valid request preserves full URL, injects real key & custom header
                ok = await http.post(
                    f"{grant.base_url}/chat/completions",
                    headers={"Authorization": f"Bearer {grant.nonce}"},
                    json={"model": "my-model", "stream": True, "messages": [{"role": "user", "content": "hi"}]},
                )
                assert ok.status_code == 200
                assert "hi" in ok.text
                assert str(captured[-1].url) == "https://api.example.com/custom/chat/completions"
                assert captured[-1].headers["authorization"] == "Bearer sk-real-key-9999"
                assert captured[-1].headers["x-tenant"] == "secret-hdr-42"
                assert any(u is not None and u.total_tokens == 7 for _, u in usages)

                # Redirect refused
                mode["response"] = "redirect"
                redir = await http.post(
                    f"{grant.base_url}/chat/completions",
                    headers={"Authorization": f"Bearer {grant.nonce}"},
                    json={"model": "my-model", "stream": True, "messages": [{"role": "user", "content": "hi"}]},
                )
                assert redir.status_code == 502

                # CredentialEcho stripped from upstream stream
                mode["response"] = "echo"
                echoed = await http.post(
                    f"{grant.base_url}/chat/completions",
                    headers={"Authorization": f"Bearer {grant.nonce}"},
                    json={"model": "my-model", "stream": True, "messages": [{"role": "user", "content": "hi"}]},
                )
                assert "sk-real-key-9999" not in echoed.text
                assert "configured credential" in echoed.text

                # Instant revocation
                proxy.revoke(grant.nonce)
                revoked = await http.post(
                    f"{grant.base_url}/chat/completions",
                    headers={"Authorization": f"Bearer {grant.nonce}"},
                    json={"model": "my-model", "stream": True, "messages": [{"role": "user", "content": "hi"}]},
                )
                assert revoked.status_code == 401
        finally:
            await proxy.close()

    asyncio.run(scenario())


def test_rpc_form_parser_and_validator() -> None:
    html = """
    <form>
      <script>alert('xss')</script>
      <input type="hidden" name="token" value="h1">
      <fieldset>
        <legend>Choose target</legend>
        <p>Select where checks run.</p>
        <label><input type="radio" name="target" value="dev" checked required> dev — Development</label>
        <label><input type="radio" name="target" value="staging"> staging — Staging</label>
      </fieldset>
      <fieldset>
        <legend>Checks</legend>
        <label><input type="checkbox" name="checks" value="not_null" checked> not_null</label>
        <label><input type="checkbox" name="checks" value="unique"> unique</label>
      </fieldset>
      <label>Limit <input type="number" name="limit" min="1" max="100" value="10" required></label>
    </form>
    """
    parsed = parse_rpc_form(html)
    assert parsed.supported
    assert parsed.hidden_values == {"token": "h1"}
    assert len(parsed.fields) == 3
    assert parsed.fields[0].allow_other is True
    assert parsed.fields[0].options[0].description == "Development"
    assert "alert" not in str(parsed)

    # Valid with custom Other answer
    data, err = validate_and_encode_form(parsed, {"target": "custom_dev", "checks": ["not_null", "unique"], "limit": "25"})
    assert err is None
    assert data == {"token": "h1", "target": "custom_dev", "checks": ["not_null", "unique"], "limit": 25}

    # Constraint violation rejected client-side
    data2, err2 = validate_and_encode_form(parsed, {"target": "dev", "limit": "500"})
    assert data2 is None and err2 is not None and "at most 100" in err2

    # Unsupported file input fails closed
    bad = parse_rpc_form('<form><input type="file" name="upload"></form>')
    assert not bad.supported

    # Approval select distinguishes approval=True
    sel = build_ui_request({
        "id": "u2", "method": "select", "title": "Approve dbt run?",
        "options": ["Approve", "Cancel"], "approval": True,
    })
    assert sel.approval is True


def test_live_omp_round_trip_through_proxy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    runtime = check_omp_runtime()
    if not runtime.available or not runtime.compatible:
        pytest.skip("Compatible OMP runtime not installed")

    call_idx = {"n": 0}
    seen_tools: list[list[str]] = []

    def mock_upstream(request: httpx.Request) -> httpx.Response:
        call_idx["n"] += 1
        assert request.headers["authorization"] == "Bearer sk-real-live-test"
        body = json.loads(request.content.decode("utf-8"))
        # Auto mode (max_output_tokens=None) must strip OMP's synthetic placeholder max_tokens.
        assert "max_tokens" not in body and "max_completion_tokens" not in body
        seen_tools.append([t.get("function", {}).get("name", "") for t in body.get("tools", [])])
        if call_idx["n"] == 1:
            chunks = [
                {"id": "c1", "object": "chat.completion.chunk", "model": "mock-m",
                 "choices": [{"index": 0, "delta": {"role": "assistant", "tool_calls": [
                     {"index": 0, "id": "tc1", "type": "function",
                      "function": {"name": "dp_ping", "arguments": '{"msg":"hi"}'}}
                 ]}, "finish_reason": None}]},
                {"id": "c1", "object": "chat.completion.chunk", "model": "mock-m",
                 "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]},
            ]
        else:
            chunks = [
                {"id": "c2", "object": "chat.completion.chunk", "model": "mock-m",
                 "choices": [{"index": 0, "delta": {"role": "assistant", "content": "Pong verified!"}, "finish_reason": None}]},
                {"id": "c2", "object": "chat.completion.chunk", "model": "mock-m",
                 "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                 "usage": {"prompt_tokens": 12, "completion_tokens": 5, "total_tokens": 17}},
            ]
        sse = "".join("data: " + json.dumps(c) + "\n\n" for c in chunks) + "data: [DONE]\n\n"
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, content=sse.encode())

    monkeypatch.setattr(
        "datapug.ai.proxy.create_client",
        lambda cfg: httpx.AsyncClient(transport=httpx.MockTransport(mock_upstream), follow_redirects=False),
    )

    async def scenario() -> None:
        proxy = LoopbackProviderProxy()
        await proxy.start()
        grant = proxy.register(AIConfig(base_url="https://mock.invalid/v1", model="mock-m", api_key="sk-real-live-test"))
        agent_dir = tmp_path / "agent"
        scratch_cwd = tmp_path / "scratch"
        session_dir = tmp_path / "sessions"
        scratch_cwd.mkdir()
        session_dir.mkdir()
        write_isolated_agent_config(
            agent_dir, proxy_base_url=grant.base_url, proxy_nonce=grant.nonce, model_id="mock-m"
        )
        models_yml = (agent_dir / "models.yml").read_text(encoding="utf-8")
        assert "maxTokens: 1000000" in models_yml and "contextWindow: 1000000" in models_yml
        cmd = build_omp_command(runtime.path, scratch_cwd=scratch_cwd, session_dir=session_dir, model_id="mock-m")
        transport = SubprocessOmpTransport(cmd, env=build_omp_env(agent_dir), cwd=scratch_cwd)
        received_texts: list[str] = []

        def on_event(ev: dict[str, Any]) -> None:
            if ev.get("type") == "message_update":
                ame = ev.get("assistantMessageEvent") or {}
                if ame.get("type") == "text_delta":
                    received_texts.append(str(ame.get("delta") or ""))

        async def on_tool(req_id: str, name: str, args: dict[str, Any]) -> HostToolResult:
            return HostToolResult(f"pong:{args.get('msg')}")

        client = OmpRpcClient(transport, on_event=on_event, on_host_tool=on_tool)
        try:
            await client.start()
            assert client.protocol_version == 2
            await client.set_host_tools([
                HostToolSpec("dp_ping", "Ping host", {"type": "object", "properties": {"msg": {"type": "string"}}})
            ])
            fut = await client.prompt("Call dp_ping")
            outcome = await asyncio.wait_for(fut, timeout=15.0)
            assert outcome.status == "completed"
            assert "".join(received_texts) == "Pong verified!"
            assert seen_tools[0] == ["ask", "dp_ping"]
        finally:
            await client.close()
            await proxy.close()

    asyncio.run(scenario())
