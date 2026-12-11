"""Offline behavioral coverage for the minimal stateless AI transport and model discovery."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from copy import deepcopy
from dataclasses import replace
import json
import traceback
from typing import Any

import httpx
import pytest

from datapug.ai import client as ai

SECRET = "never-echo-this-api-key"
CONFIG = ai.AIConfig("https://provider.invalid/v1", "test-model", SECRET)


class Parts(httpx.AsyncByteStream):
    def __init__(self, *parts: bytes | Exception):
        self.parts = parts
        self.closed = False

    async def __aiter__(self):
        for part in self.parts:
            if isinstance(part, Exception):
                raise part
            yield part

    async def aclose(self) -> None:
        self.closed = True


def event(payload: dict[str, Any], *, newline: str = "\n") -> bytes:
    return ("data: " + json.dumps(payload, ensure_ascii=False) + newline * 2).encode("utf-8")


def delta(content: str | None = None, *, tools: list[dict[str, Any]] | None = None, finish: str | None = None) -> dict[str, Any]:
    body: dict[str, Any] = {}
    if content is not None:
        body["content"] = content
    if tools is not None:
        body["tool_calls"] = tools
    return {"choices": [{"index": 0, "delta": body, "finish_reason": finish}]}


def tool_call(name: str = "schema", arguments: str = "{}", *, index: int = 0, id: str = "call_a") -> dict[str, Any]:
    return {"index": index, "id": id, "type": "function", "function": {"name": name, "arguments": arguments}}


def completed(text: str = "An ordinary answer.") -> bytes:
    return (
        event(delta(text))
        + event(delta(finish="stop"))
        + event({"choices": [], "usage": {"total_tokens": 10}})
        + b"data: [DONE]\n\n"
    )


def stream_response(*parts: bytes | Exception) -> httpx.Response:
    return httpx.Response(200, headers={"Content-Type": "text/event-stream; charset=utf-8"}, stream=Parts(*parts))


@pytest.fixture
def transport(monkeypatch: pytest.MonkeyPatch) -> Callable[[Callable[[httpx.Request], httpx.Response]], list[httpx.Request]]:
    def install(handler: Callable[[httpx.Request], httpx.Response]) -> list[httpx.Request]:
        requests: list[httpx.Request] = []

        def recording(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return handler(request)

        monkeypatch.setattr(
            ai,
            "create_client",
            lambda config: httpx.AsyncClient(transport=httpx.MockTransport(recording), timeout=config.timeout),
        )
        return requests

    return install


def test_complete_once_streams_byte_boundaries_and_bom(transport):
    raw = (
        b"\xef\xbb\xbf: keepalive\r\n\r\n"
        + b'event: message\r\ndata: {"choices": [],\r\ndata: "usage": null}\r\n\r\n'
        + event(delta("SELECT 'café'"), newline="\r\n")
        + event(delta(finish="stop"), newline="\r\n")
        + event({"choices": [], "usage": {"prompt_tokens": 3, "completion_tokens": 4, "total_tokens": 7}}, newline="\r\n")
        + b"data: [DONE]\r\n\r\n"
    )
    stream = Parts(*(raw[i : i + 1] for i in range(len(raw))))
    usage_events: list[tuple[str, ai.AIUsage | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "https://provider.invalid/v1/chat/completions"
        assert request.headers["Authorization"] == f"Bearer {SECRET}"
        body = json.loads(request.content)
        assert "tools" not in body
        assert body["stream"] is True
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, stream=stream)

    requests = transport(handler)
    answer = asyncio.run(
        ai.complete_once(
            CONFIG,
            [{"role": "user", "content": "Query café"}],
            on_usage=lambda kind, u: usage_events.append((kind, u)),
        )
    )
    assert answer == "SELECT 'café'"
    assert len(requests) == 1
    assert stream.closed
    assert usage_events == [("request", None), ("usage", ai.AIUsage(3, 4, 7))]


def test_complete_once_rejects_tool_calls_and_never_retries(transport):
    requests = transport(
        lambda _: stream_response(event(delta(tools=[tool_call()], finish="stop")), b"data: [DONE]\n\n")
    )
    with pytest.raises(ai.AIError, match="tool"):
        asyncio.run(ai.complete_once(CONFIG, [{"role": "user", "content": "Hi"}]))
    assert len(requests) == 1


@pytest.mark.parametrize("status", [301, 302, 307, 308, 400, 401, 403, 404, 408, 429, 500, 503])
def test_complete_once_never_retries_or_follows_redirects(transport, status):
    stream = Parts(SECRET.encode())
    requests = transport(
        lambda _: httpx.Response(
            status,
            headers={"Location": "https://evil.invalid/steal", "Retry-After": "1"},
            stream=stream,
        )
    )
    with pytest.raises(ai.AIError) as exc:
        asyncio.run(ai.complete_once(CONFIG, [{"role": "user", "content": "Hi"}]))
    assert len(requests) == 1
    assert stream.closed
    assert SECRET not in "".join(traceback.format_exception(exc.value))


def test_complete_once_honors_check_current_before_and_during_stream(transport):
    active = True

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal active
        active = False
        return stream_response(completed("late response"))

    requests = transport(handler)
    with pytest.raises(ai.AIError, match="discarded"):
        asyncio.run(ai.complete_once(CONFIG, [{"role": "user", "content": "Hi"}], check_current=lambda: active))
    assert len(requests) == 1

    # Already stale before dispatch -> zero HTTP requests
    requests2 = transport(lambda _: pytest.fail("Stale request must not reach network"))
    with pytest.raises(ai.AIError, match="discarded"):
        asyncio.run(ai.complete_once(CONFIG, [{"role": "user", "content": "Hi"}], check_current=lambda: False))
    assert requests2 == []


def test_complete_once_enforces_max_response_chars_and_timeout(transport):
    transport(lambda _: stream_response(event(delta("x" * 100)), event(delta(finish="stop")), b"data: [DONE]\n\n"))
    with pytest.raises(ai.AIError, match="size limit"):
        asyncio.run(ai.complete_once(CONFIG, [{"role": "user", "content": "Hi"}], max_response_chars=50))

    class Hanging(Parts):
        async def __aiter__(self):
            await asyncio.Event().wait()
            yield b""

    stream = Hanging()
    transport(lambda _: httpx.Response(200, headers={"Content-Type": "text/event-stream"}, stream=stream))
    with pytest.raises(ai.AIError, match="timed out"):
        asyncio.run(ai.complete_once(CONFIG, [{"role": "user", "content": "Hi"}], timeout=0.02))
    assert stream.closed


def test_create_client_disables_redirects():
    async def check() -> None:
        async with ai.create_client(CONFIG) as client:
            assert client.follow_redirects is False

    asyncio.run(check())


def test_header_parser_accepts_line_endings_and_preserves_values():
    assert ai.parse_headers("\nX-Token: secret:with:colons\r\n\r\nX-Empty:\nX-Scope:  team one  \n") == {
        "X-Token": "secret:with:colons",
        "X-Empty": "",
        "X-Scope": "team one",
    }
    config = replace(CONFIG, headers=f"X-Token: {SECRET}")
    config.validate()
    assert SECRET not in repr(config)


@pytest.mark.parametrize(
    "headers",
    [
        None,
        1,
        "Missing colon",
        ": empty-name",
        " X-Token: folded",
        "X Token: bad",
        "X-Token: value\rInjected: value",
        "X-Token: value\n injected: value",
        "X-Token: value\t",
        "X-Token: value\x00",
        "X-Token: value\x7f",
        "X-Token: value\x85",
        "X-Token: value\u2028",
        "X-Token: value\ud800",
        "X-Token: first\nx-token: second",
        "X-Token: " + "a" * 16_384,
        "\n".join(f"X-{index}: value" for index in range(33)),
    ],
)
def test_header_parser_rejects_unsafe_input_without_echoing(headers: Any):
    if isinstance(headers, str):
        headers += f"\nX-Sensitive: {SECRET}"
    with pytest.raises(ValueError) as error:
        ai.parse_headers(headers)
    assert SECRET not in str(error.value)


@pytest.mark.parametrize(
    "name",
    [
        "Host",
        "CONTENT-LENGTH",
        "Transfer-Encoding",
        "Connection",
        "Content-Type",
        "Accept",
        "Accept-Encoding",
        "Content-Encoding",
        "Keep-Alive",
        "TE",
        "Trailer",
        "Upgrade",
        "Expect",
        "Proxy-Authorization",
        "Proxy-Connection",
        "Forwarded",
        "X-Forwarded-Host",
        "X-Rewrite-URL",
    ],
)
def test_header_parser_refuses_protocol_and_routing_overrides(name: str):
    with pytest.raises(ValueError):
        ai.parse_headers(f"{name}: {SECRET}")


def test_header_parser_exact_limits():
    text = "X: " + "a" * (ai.MAX_HEADER_BYTES - 3)
    assert ai.parse_headers(text) == {"X": text[3:]}
    assert len(ai.parse_headers("\n".join(f"X-{index}: a" for index in range(32)))) == 32


def test_connection_validation_does_not_require_model_but_checks_limits():
    config = replace(CONFIG, model="")
    config.validate_connection()
    with pytest.raises(ValueError):
        config.validate()
    with pytest.raises(ValueError):
        replace(config, timeout=0).validate_connection()
    with pytest.raises(ValueError):
        replace(config, effort="unsupported").validate_connection()
    replace(config, effort="xhigh").validate_connection()


@pytest.mark.parametrize("discovery", [False, True])
def test_ambiguous_authorization_is_rejected_before_network(transport, discovery: bool):
    requests = transport(lambda _request: pytest.fail("Invalid credentials must remain offline"))
    config = replace(CONFIG, headers=f"aUtHoRiZaTiOn: Basic {SECRET}")
    with pytest.raises(ai.AIError) as error:
        asyncio.run(ai.discover_models(config) if discovery else ai.complete_once(config, []))
    assert requests == []
    assert SECRET not in "".join(traceback.format_exception(error.value))


@pytest.mark.parametrize("custom_auth", [False, True])
def test_complete_once_and_inline_share_custom_headers(transport, custom_auth: bool):
    from datapug.ai.sql_completion import CompletionRequest, complete_sql
    from datapug.sql import SchemaContext

    headers = f"X-Private-Token: {SECRET}\r\nX-Scope: team"
    if custom_auth:
        headers += f"\r\nAuthorization: Basic {SECRET}"
    config = replace(CONFIG, api_key="" if custom_auth else SECRET, headers=headers)

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["x-private-token"] == SECRET
        assert request.headers["x-scope"] == "team"
        assert request.headers["authorization"] == ("Basic " if custom_auth else "Bearer ") + SECRET
        assert request.headers["accept"] == "text/event-stream"
        assert request.headers["content-type"] == "application/json"
        return stream_response(completed('{"suggestions": [{"insert": "SELECT 1"}]}'))

    requests = transport(handler)
    asyncio.run(ai.complete_once(config, [{"role": "user", "content": "Hi"}]))
    context = CompletionRequest("SEL", 3, 0, 3, "postgres", "18.7", SchemaContext())
    assert asyncio.run(complete_sql(config, context))[0].insert == "SELECT 1"
    assert len(requests) == 2


@pytest.mark.parametrize(
    "base_url",
    [
        "https://provider.invalid/v1",
        "https://provider.invalid/v1/",
        "https://provider.invalid/v1/chat/completions",
        "https://provider.invalid/v1/chat/completions/",
    ],
)
@pytest.mark.parametrize("custom_auth", [False, True])
def test_discovery_derives_url_and_deduplicates_without_model(transport, base_url: str, custom_auth: bool):
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert str(request.url) == "https://provider.invalid/v1/models"
        assert request.content == b""
        assert request.headers["accept"] == "application/json"
        assert request.headers["accept-encoding"] == "identity"
        assert request.headers["x-private-token"] == SECRET
        assert request.headers["authorization"] == ("Basic " if custom_auth else "Bearer ") + SECRET
        return httpx.Response(200, json={"data": [{"id": "beta"}, {"id": "[red]alpha"}, {"id": "beta"}]})

    requests = transport(handler)
    headers = f"X-Private-Token: {SECRET}"
    if custom_auth:
        headers += f"\nAuthorization: Basic {SECRET}"
    config = replace(CONFIG, base_url=base_url, model="", api_key="" if custom_auth else SECRET, headers=headers)
    assert list(asyncio.run(ai.discover_models(config))) == ["beta", "[red]alpha"]
    assert len(requests) == 1


def test_keyless_discovery_does_not_add_authorization(transport):
    requests = transport(lambda _request: httpx.Response(200, json={"data": [{"id": "local"}]}))
    assert list(asyncio.run(ai.discover_models(ai.AIConfig("http://localhost:8080/v1")))) == ["local"]
    assert "authorization" not in requests[0].headers


@pytest.mark.parametrize("status", [301, 302, 307, 308, 401, 403, 404, 408, 429, 500, 503])
def test_discovery_never_retries_redirects_or_reveals_error_body(transport, status: int):
    stream = Parts(SECRET.encode())
    requests = transport(
        lambda _request: httpx.Response(
            status,
            headers={"Location": "https://other.invalid/models", "Retry-After": "1"},
            stream=stream,
        )
    )
    with pytest.raises(ai.AIError) as error:
        asyncio.run(ai.discover_models(replace(CONFIG, headers=f"X-Token: {SECRET}")))
    assert len(requests) == 1
    assert stream.closed
    assert SECRET not in "".join(traceback.format_exception(error.value))
    if status in {401, 403}:
        assert "required headers" in str(error.value)


@pytest.mark.parametrize(
    "body",
    [
        b"not JSON",
        b"\xff",
        b"[]",
        b"{}",
        b'{"data": null}',
        b'{"data": []}',
        b'{"data": {"id": "model"}}',
        b'{"data": [null]}',
        b'{"data": ["model"]}',
        b'{"data": [{}]}',
        b'{"data": [{"id": 12}]}',
        b'{"data": [{"id": " "}]}',
        b'{"data": [{"id": "x\\n"}]}',
        b'{"data": [{"id": "\\ud800"}]}',
        b'{"data": [{"id": NaN}]}',
        b"[" * 2000,
        json.dumps({"data": [{"id": "a" * 257}]}).encode(),
        pytest.param(json.dumps({"data": [{"id": "duplicate"}] * (ai.MAX_MODELS + 1)}).encode(), id="too-many-models"),
        json.dumps({"data": [{"id": "good"}, {"id": None}]}).encode(),
    ],
)
def test_discovery_rejects_malformed_empty_or_oversized_models(transport, body: bytes):
    stream = Parts(body)
    requests = transport(lambda _request: httpx.Response(200, stream=stream))
    with pytest.raises(ai.AIError):
        asyncio.run(ai.discover_models(CONFIG))
    assert len(requests) == 1
    assert stream.closed


def test_discovery_accepts_model_count_and_identifier_boundaries(transport):
    ids = ["a" * 256] + [f"model-{index}" for index in range(999)]
    transport(lambda _request: httpx.Response(200, json={"data": [{"id": value} for value in ids]}))
    assert list(asyncio.run(ai.discover_models(CONFIG))) == ids


@pytest.mark.parametrize(
    ("metadata", "context", "output"),
    [
        ({"context_length": 128_000}, 128_000, None),
        ({"context_window": 50_000, "max_output_tokens": 90_000}, 50_000, 90_000),
        ({"max_model_len": 64_000, "max_completion_tokens": 4_000}, 64_000, 4_000),
        (
            {"max_context_length": 128_000, "top_provider": {"context_length": 96_000, "max_completion_tokens": 16_000}},
            96_000,
            16_000,
        ),
        ({"metadata": {"context_window": 32_000}, "model_info": {"max_output_tokens": 8191}}, 32_000, 8191),
        ({"context_length": False, "max_output_tokens": 1234}, None, 1234),
    ],
)
def test_auto_uses_exact_model_and_tightest_advertised_bounds(transport, metadata, context, output):
    data = [{"id": CONFIG.model.upper(), "context_length": 999}, {"id": CONFIG.model, **metadata}]
    requests = transport(lambda _r: httpx.Response(200, json={"data": data}))
    limits = asyncio.run(ai.discover_models(CONFIG))[CONFIG.model]
    cap = min(n for n in (context, output) if n is not None)
    assert (limits.context_window, limits.max_output_tokens, limits.chat_cap) == (context, output, cap)
    assert len(requests) == 1


def test_discovery_bounds_streamed_body_and_stops_reading(transport):
    class Oversized(Parts):
        async def __aiter__(self):
            yield b" " * (ai.MAX_RESPONSE_BYTES // 2)
            yield b" " * (ai.MAX_RESPONSE_BYTES // 2 + 1)
            pytest.fail("Oversized body must not be drained")

    stream = Oversized()
    transport(lambda _request: httpx.Response(200, stream=stream))
    with pytest.raises(ai.AIError, match="size limit"):
        asyncio.run(ai.discover_models(CONFIG))
    assert stream.closed


def test_discovery_rejects_compression_without_reading_body(transport):
    class Compressed(Parts):
        async def __aiter__(self):
            pytest.fail("Compressed body must not be decoded")
            yield b""

    stream = Compressed()
    transport(lambda _request: httpx.Response(200, headers={"Content-Encoding": "gzip"}, stream=stream))
    with pytest.raises(ai.AIError, match="compressed"):
        asyncio.run(ai.discover_models(CONFIG))
    assert stream.closed


def test_discovery_uses_whole_request_deadline_not_progress_timeout(transport, monkeypatch):
    class Trickle(Parts):
        async def __aiter__(self):
            while True:
                yield b" "
                await asyncio.sleep(0.002)

    monkeypatch.setattr(ai, "MAX_DISCOVERY_TIMEOUT", 0.02)
    stream = Trickle()
    requests = transport(lambda _request: httpx.Response(200, stream=stream))
    with pytest.raises(ai.AIError, match="timed out"):
        asyncio.run(asyncio.wait_for(ai.discover_models(CONFIG), timeout=1))
    assert len(requests) == 1
    assert stream.closed


def test_discovery_respects_shorter_configured_timeout(transport):
    class Idle(Parts):
        async def __aiter__(self):
            await asyncio.Event().wait()
            yield b""

    stream = Idle()
    requests = transport(lambda _request: httpx.Response(200, stream=stream))
    with pytest.raises(ai.AIError, match="timed out"):
        asyncio.run(asyncio.wait_for(ai.discover_models(replace(CONFIG, timeout=0.01)), timeout=1))
    assert stream.closed
    assert len(requests) == 1


@pytest.mark.parametrize("failure", [httpx.ConnectError, httpx.ReadError, httpx.ReadTimeout, httpx.DecodingError])
def test_discovery_transport_errors_are_safe_and_never_retry(transport, failure):
    stream = Parts(failure(SECRET))
    requests = transport(lambda _request: httpx.Response(200, stream=stream))
    with pytest.raises(ai.AIError) as error:
        asyncio.run(ai.discover_models(CONFIG))
    assert len(requests) == 1
    assert stream.closed
    assert SECRET not in "".join(traceback.format_exception(error.value))


@pytest.mark.parametrize("base_url,includes_usage", [(CONFIG.base_url, False), ("https://api.openai.com/v1", True)])
def test_provider_default_options_are_omitted(transport, base_url: str, includes_usage: bool):
    requests = transport(lambda _request: stream_response(completed()))
    asyncio.run(ai.complete_once(replace(CONFIG, base_url=base_url), [{"role": "user", "content": "Hi"}]))
    payload = json.loads(requests[0].content)
    assert "thinking_level" not in payload and "reasoning_effort" not in payload
    assert ("stream_options" in payload) is includes_usage


def test_truncated_response_still_reports_final_usage(transport):
    transport(
        lambda _request: stream_response(
            event(delta("partial", finish="length")),
            event({"choices": [], "usage": {"total_tokens": 42}}),
            b"data: [DONE]\n\n",
        )
    )
    observed: list[tuple[str, ai.AIUsage | None]] = []
    with pytest.raises(ai.AIError, match="finish_reason=length"):
        asyncio.run(
            ai.complete_once(
                CONFIG,
                [{"role": "user", "content": "Hi"}],
                on_usage=lambda kind, u: observed.append((kind, u)),
            )
        )
    assert observed == [("request", None), ("usage", ai.AIUsage(total_tokens=42))]


@pytest.mark.parametrize("source", ["api-key", "header", "bearer-token"])
def test_split_credentials_rejected_by_credential_echo(transport, source: str):
    config = (
        CONFIG
        if source == "api-key"
        else replace(
            CONFIG,
            api_key="",
            headers=("X-Device: " if source == "header" else "Authorization: Bearer ") + SECRET,
        )
    )
    transport(lambda _: stream_response(event(delta("Safe prose. ")), *(event(delta(ch)) for ch in SECRET), completed(".")))
    with pytest.raises(ai.CredentialEcho):
        asyncio.run(ai.complete_once(config, [{"role": "user", "content": "Hi"}]))


def test_outbound_credential_echo_never_reaches_network(transport):
    requests = transport(lambda _: pytest.fail("Outbound secret must be blocked before POST"))
    with pytest.raises(ai.AIError, match="credential"):
        asyncio.run(ai.complete_once(CONFIG, [{"role": "user", "content": f"leak {SECRET}"}]))
    assert requests == []


def test_oversized_serialized_request_is_not_dispatched(transport, monkeypatch):
    monkeypatch.setattr(ai, "MAX_REQUEST_BYTES", 1024)
    requests = transport(lambda _: pytest.fail("Oversized request reached the provider"))
    messages = [{"role": "system", "content": "\u754c" * 400}]
    original = deepcopy(messages)
    usage: list[tuple[str, ai.AIUsage | None]] = []
    with pytest.raises(ai.AIError, match="conversation size limit"):
        asyncio.run(ai.complete_once(CONFIG, messages, on_usage=lambda k, u: usage.append((k, u))))
    assert not requests and not usage and messages == original
