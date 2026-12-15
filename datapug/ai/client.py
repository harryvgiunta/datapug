"""Minimal stateless OpenAI-compatible transport for bounded utilities and model discovery."""

from __future__ import annotations

import asyncio
import json
import math
import re
import ssl
import threading
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field, fields, is_dataclass
from typing import TypeGuard
from urllib.parse import urlsplit

import httpx

from .diagnostics import secret_forms

MAX_RESPONSE_BYTES = 16_777_216
MAX_REQUEST_BYTES = 16_777_216
MAX_OUTPUT_TOKENS = 2**31 - 1
MAX_EVENT_BYTES = 2_097_152
MAX_CONTENT_BYTES = 4_194_304
MAX_HEADER_BYTES = 16_384
MAX_HEADERS = 32
MAX_MODELS = 5000
MAX_DISCOVERY_TIMEOUT = 30.0
_HEADER_NAME = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+")
EFFORT_LEVELS = ("", "off", "minimal", "low", "medium", "high", "xhigh", "max", "auto")
_RESERVED_HEADERS = frozenset({
    "host", "content-length", "transfer-encoding", "connection", "content-type",
    "accept", "accept-encoding", "content-encoding", "keep-alive", "te", "trailer",
    "upgrade", "expect", "proxy-authenticate", "proxy-authorization", "proxy-connection",
    "forwarded", "x-original-url", "x-rewrite-url",
})


def parse_headers(text: str) -> dict[str, str]:
    """Parse confidential Header: value lines; errors never include their input."""
    if not isinstance(text, str):
        raise ValueError("AI request headers must be text.")
    try:
        size = len(text.encode("ascii"))
    except UnicodeError:
        raise ValueError("AI request headers must contain printable ASCII text and line breaks.") from None
    if size > MAX_HEADER_BYTES:
        raise ValueError("AI request headers must not exceed 16 KiB.")
    normalized = text.replace("\r\n", "\n")
    if any((ord(c) < 32 and c != "\n") or ord(c) == 127 for c in normalized):
        raise ValueError("AI request headers contain invalid control characters.")
    headers: dict[str, str] = {}
    seen: set[str] = set()
    for line in normalized.split("\n"):
        if not line.strip():
            continue
        name, separator, value = line.partition(":")
        if not separator or not _HEADER_NAME.fullmatch(name):
            raise ValueError("Use one Header-Name: value per AI request header line.")
        lower = name.lower()
        if lower in _RESERVED_HEADERS or lower.startswith("x-forwarded-"):
            raise ValueError("AI request headers cannot override protocol or routing headers.")
        if lower in seen:
            raise ValueError("AI request header names must be unique, ignoring case.")
        if len(headers) >= MAX_HEADERS:
            raise ValueError("Configure at most 32 AI request headers.")
        seen.add(lower)
        headers[name] = value.strip(" ")
    return headers


def _is_token_count(value: object) -> TypeGuard[int]:
    return type(value) is int and 1 <= value <= MAX_OUTPUT_TOKENS


@dataclass(frozen=True)
class AIConfig:
    base_url: str = ""
    model: str = ""
    api_key: str = field(default="", repr=False)
    max_attempts: int = 5
    timeout: float = 300.0
    sample_rows: int = 50
    headers: str = field(default="", repr=False)
    effort: str = ""
    request_usage: bool = False
    max_output_tokens: int | None = None

    def validate(self) -> None:
        """Reject invalid settings without including their values in errors."""
        self.validate_connection()
        if (
            not isinstance(self.model, str)
            or not self.model.strip()
            or len(self.model) > 256
            or any(ord(c) < 32 or ord(c) == 127 for c in self.model)
        ):
            raise ValueError("An AI model name of at most 256 characters is required.")

    def validate_connection(self) -> None:
        """Validate a provider connection without requiring a selected model."""
        if not isinstance(self.base_url, str) or not self.base_url.strip():
            raise ValueError("An AI provider base URL is required.")
        url = self.base_url.strip()
        if len(url) > 4096 or any(ord(c) < 33 or ord(c) == 127 for c in url) or "\\" in url:
            raise ValueError("The AI provider URL is invalid.")
        try:
            parts = urlsplit(url)
            parsed = httpx.URL(url)
            valid = (
                parts.scheme in {"http", "https"}
                and bool(parts.hostname)
                and bool(parsed.host)
                and (parts.port is None or 1 <= parts.port <= 65535)
                and parts.username is None
                and parts.password is None
                and "?" not in url
                and "#" not in url
            )
        except (ValueError, httpx.InvalidURL):
            valid = False
        if not valid:
            raise ValueError("Use an HTTP(S) AI provider URL without credentials, query, or fragment.")
        if (
            not isinstance(self.api_key, str)
            or len(self.api_key) > 8192
            or any(not 33 <= ord(c) <= 126 for c in self.api_key)
        ):
            raise ValueError("The AI API key must contain only printable non-space ASCII characters.")
        headers = parse_headers(self.headers)
        if self.api_key and any(name.lower() == "authorization" for name in headers):
            raise ValueError("Use either an AI API key or an Authorization header, not both.")
        self.validate_limits()

    def validate_limits(self) -> None:
        """Validate execution limits even before a provider is configured."""
        if not isinstance(self.effort, str) or self.effort not in EFFORT_LEVELS:
            raise ValueError("Choose a supported AI effort level or provider default.")
        if type(self.request_usage) is not bool:
            raise ValueError("Request streaming usage must be a boolean.")
        if self.max_output_tokens is not None and not _is_token_count(self.max_output_tokens):
            raise ValueError(f"Max output tokens must be Auto or a whole number between 1 and {MAX_OUTPUT_TOKENS:,}.")
        if type(self.sample_rows) is not int or not 1 <= self.sample_rows <= 1000:
            raise ValueError("AI sample records per read must be an integer between 1 and 1000.")
        if type(self.max_attempts) is not int or not 1 <= self.max_attempts <= 20:
            raise ValueError("AI attempts must be an integer between 1 and 20.")
        if (
            type(self.timeout) not in {int, float}
            or not 0 < self.timeout <= 3600
            or not math.isfinite(self.timeout)
        ):
            raise ValueError("AI timeout must be greater than zero and at most 3600 seconds.")


class AIError(Exception):
    """A safe, user-facing transport or protocol error."""


class CredentialEcho(AIError):
    def __init__(self) -> None:
        super().__init__("The AI response contained a configured credential and was discarded.")


def credential_values(config: AIConfig) -> tuple[str, ...]:
    values = [config.api_key]
    for name, value in parse_headers(config.headers).items():
        values.append(value)
        if name.lower() == "authorization":
            scheme, _, token = value.partition(" ")
            if scheme.lower() in {"bearer", "basic"}:
                values.append(token.strip())
    return secret_forms(values)


def reject_credentials(value: object, secrets: tuple[str, ...]) -> None:
    """Check strings after protocol decoding as well as in their wire representation."""
    if not secrets:
        return
    pending = [value]
    while pending:
        item = pending.pop()
        if isinstance(item, str):
            if any(secret in item for secret in secrets):
                raise CredentialEcho()
        elif isinstance(item, dict):
            pending.extend(item)
            pending.extend(item.values())
        elif isinstance(item, (list, tuple)):
            pending.extend(item)
        elif is_dataclass(item) and not isinstance(item, type):
            pending.extend(getattr(item, attr.name) for attr in fields(item))


@dataclass
class _CredentialStream:
    secrets: tuple[str, ...] = field(repr=False)
    pending: str = field(default="", repr=False)

    def feed(self, text: str, *, final: bool) -> str:
        text = self.pending + text
        self.pending = ""
        reject_credentials(text, self.secrets)
        if final or not text:
            return text
        # Only an unfinished credential prefix needs to wait for another delta.
        end = len(text)
        for secret in self.secrets:
            start = text.find(secret[0], max(0, len(text) - len(secret) + 1), end)
            while start >= 0:
                if secret.startswith(text[start:]):
                    end = start
                    break
                start = text.find(secret[0], start + 1, end)
        self.pending = text[end:]
        return text[:end]


@dataclass
class AIEvent:
    kind: str
    text: str


@dataclass(frozen=True)
class AIUsage:
    """Provider-reported counts; an omitted or malformed field is unknown, not zero."""

    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    total_tokens: int | None = None

    def merge(self, payload: object) -> AIUsage:
        if not isinstance(payload, dict):
            return self
        counts = {}
        for name in ("prompt_tokens", "completion_tokens", "total_tokens"):
            value = payload.get(name)
            counts[name] = value if type(value) is int and 0 <= value <= 2**63 - 1 else getattr(self, name)
        return AIUsage(**counts)


UsageCallback = Callable[[str, AIUsage | None], None]


_SSL_LOCK = threading.Lock()
_DEFAULT_SSL_CONTEXT: ssl.SSLContext | None = None


def _default_ssl_context() -> ssl.SSLContext:
    """Cache the default OS trust store once so httpx doesn't reload it per request."""
    global _DEFAULT_SSL_CONTEXT
    if _DEFAULT_SSL_CONTEXT is None:
        with _SSL_LOCK:
            if _DEFAULT_SSL_CONTEXT is None:
                _DEFAULT_SSL_CONTEXT = ssl.create_default_context()
    return _DEFAULT_SSL_CONTEXT


def create_client(config: AIConfig) -> httpx.AsyncClient:
    """The injection point for offline transports; redirects never receive keys."""
    return httpx.AsyncClient(
        timeout=config.timeout,
        follow_redirects=False,
        verify=_default_ssl_context(),
    )


def _request_headers(config: AIConfig, accept: str) -> dict[str, str]:
    headers = parse_headers(config.headers)
    if config.api_key:
        # Match a manually supplied `authorization: Bearer …` even on the wire.
        headers["authorization"] = f"Bearer {config.api_key}"
    headers["Accept"] = accept
    return headers


@dataclass(frozen=True)
class ModelLimits:
    context_window: int | None = None
    max_output_tokens: int | None = None

    @property
    def chat_cap(self) -> int | None:
        if self.context_window is None:
            return self.max_output_tokens
        if self.max_output_tokens is None:
            return self.context_window
        return min(self.context_window, self.max_output_tokens)

    @classmethod
    def from_entry(cls, entry: dict, secrets: tuple[str, ...]) -> ModelLimits:
        # OpenRouter also reports routing-specific bounds under top_provider;
        # some proxies expose the same fields in model_info or metadata.
        sections = (entry, entry.get("top_provider"), entry.get("model_info"), entry.get("metadata"))

        def bound(*aliases: str) -> int | None:
            value = min((n for section in sections if isinstance(section, dict) for key in aliases
                         if _is_token_count(n := section.get(key))), default=None)
            # Only validated numbers leave the parser. A numeric credential
            # echoed as metadata must not become a request parameter or log entry.
            if value is not None and any(secret in str(value) for secret in secrets):
                return None
            return value

        return cls(bound("context_length", "context_window", "max_model_len", "max_context_length"),
                   bound("max_output_tokens", "max_completion_tokens"))


async def discover_models(config: AIConfig) -> dict[str, ModelLimits]:
    """Single-attempt, ordered model discovery without chat or SQL context."""
    try:
        config.validate_connection()
    except ValueError as exc:
        raise AIError(str(exc)) from None
    url = config.base_url.strip().rstrip("/").removesuffix("/chat/completions") + "/models"
    headers = _request_headers(config, "application/json")
    # Refuse compressed responses so decoding cannot allocate an unbounded body.
    headers["Accept-Encoding"] = "identity"
    try:
        async with asyncio.timeout(min(config.timeout, MAX_DISCOVERY_TIMEOUT)):
            async with create_client(config) as client:
                async with client.stream("GET", url, headers=headers, follow_redirects=False) as response:
                    status = response.status_code
                    if status in {401, 403}:
                        raise AIError(f"The AI provider rejected authentication (HTTP {status}). Check credentials and required headers.")
                    if status != 200:
                        raise AIError(f"The AI provider rejected model discovery (HTTP {status}). Check its URL and model-list support.")
                    if response.headers.get("content-encoding", "identity").strip().lower() != "identity":
                        raise AIError("The AI provider returned an unsupported compressed model list.")
                    body = bytearray()
                    async for chunk in response.aiter_bytes():
                        if len(body) + len(chunk) > MAX_RESPONSE_BYTES:
                            raise AIError("The AI provider model list exceeded the response size limit.")
                        body.extend(chunk)
                    try:
                        payload = _object(body.decode("utf-8"))
                    except UnicodeError:
                        raise AIError("The AI provider returned invalid model-list text.") from None
                    data = payload.get("data")
                    if not isinstance(data, list) or not data or len(data) > MAX_MODELS:
                        raise AIError("The AI provider must return a nonempty model list of at most 1000 entries.")
                    models: dict[str, ModelLimits] = {}
                    secrets = credential_values(config)
                    for entry in data:
                        model = entry.get("id") if isinstance(entry, dict) else None
                        if (
                            not isinstance(model, str)
                            or not model.strip()
                            or len(model) > 256
                            or any(ord(c) < 32 or 127 <= ord(c) <= 159 for c in model)
                        ):
                            raise AIError("The AI provider returned an invalid model identifier.")
                        _size(model)
                        reject_credentials(model, secrets)
                        if model not in models:
                            models[model] = ModelLimits.from_entry(entry, secrets)
                    return models
    except (httpx.TimeoutException, TimeoutError):
        raise AIError("AI model discovery timed out.") from None
    except httpx.HTTPError:
        raise AIError("AI model discovery failed to connect or read the response.") from None


def _size(text: str) -> int:
    try:
        return len(text.encode("utf-8"))
    except UnicodeError:
        raise AIError("The AI provider returned invalid text.") from None


def _reject_constant(value: str) -> None:
    raise ValueError("Non-finite JSON number")


def _object(text: str) -> dict:
    try:
        value = json.loads(text, parse_constant=_reject_constant)
    except (ValueError, RecursionError):
        raise AIError("The AI provider returned malformed JSON.") from None
    if not isinstance(value, dict):
        raise AIError("The AI provider returned an invalid response object.")
    return value


async def _sse(response: httpx.Response, max_bytes: int) -> AsyncIterator[tuple[str, str]]:
    """Frame SSE before decoding UTF-8; even unterminated lines have a byte cap."""
    line = bytearray()
    data: list[str] = []
    event_type = ""
    total = event_size = 0
    skip_lf = False
    first_line = True
    async for chunk in response.aiter_bytes():
        total += len(chunk)
        if total > max_bytes:
            raise AIError(f"The AI stream exceeded DataPug's response size limit ({max_bytes:,} bytes); no proposal is available.")
        pos = 0
        end = len(chunk)
        while pos < end:
            if skip_lf:
                skip_lf = False
                if chunk[pos] == 10:
                    pos += 1
                    continue
            lf = chunk.find(10, pos)
            cr = chunk.find(13, pos)
            if lf == -1 and cr == -1:
                segment = chunk[pos:]
                if len(line) + len(segment) + event_size > MAX_EVENT_BYTES:
                    raise AIError("An AI stream event exceeded DataPug's event size limit; no proposal is available.")
                line.extend(segment)
                break
            sep = lf if cr == -1 else (cr if lf == -1 else min(lf, cr))
            segment = chunk[pos:sep]
            if len(line) + len(segment) + event_size > MAX_EVENT_BYTES:
                raise AIError("An AI stream event exceeded DataPug's event size limit; no proposal is available.")
            line.extend(segment)
            skip_lf = chunk[sep] == 13
            pos = sep + 1
            try:
                text = line.decode("utf-8")
            except UnicodeError:
                raise AIError("The AI stream contained invalid UTF-8.") from None
            event_size += len(line) + 1
            line.clear()
            if event_size > MAX_EVENT_BYTES:
                raise AIError("An AI stream event exceeded DataPug's event size limit; no proposal is available.")
            if first_line:
                text = text.removeprefix("\ufeff")
                first_line = False
            if not text:
                if data:
                    yield event_type, "\n".join(data)
                data = []
                event_type = ""
                event_size = 0
            elif not text.startswith(":"):
                name, separator, value = text.partition(":")
                if separator and value.startswith(" "):
                    value = value[1:]
                if name == "data":
                    data.append(value)
                elif name == "event":
                    event_type = value
    # A final line/event without its blank delimiter is not a complete SSE event.


@dataclass
class _Response:
    """Single-shot, tool-free streaming response accumulator for bounded utilities."""

    credentials: _CredentialStream | None = None
    started: bool = False
    content: list[str] = field(default_factory=list)
    content_size: int = 0
    finish: str | None = None

    def accept(self, payload: dict) -> str:
        if "error" in payload:
            raise AIError("The AI provider reported a streaming error.")
        choices = payload.get("choices")
        if not isinstance(choices, list):
            raise AIError("The AI provider returned an invalid streaming response.")
        if not choices:  # Optional usage-only chunk, including after the finish chunk.
            return ""
        if len(choices) != 1 or not isinstance(choices[0], dict):
            raise AIError("The AI provider returned unexpected response choices.")
        choice = choices[0]
        if choice.get("index", 0) != 0 or self.finish is not None:
            raise AIError("The AI provider returned an unexpected response sequence.")
        delta = choice.get("delta")
        if not isinstance(delta, dict):
            raise AIError("The AI provider returned an invalid response delta.")
        if delta.get("role") not in (None, "assistant"):
            raise AIError("The AI provider returned an unexpected response role.")
        if delta.get("refusal") or "function_call" in delta:
            raise AIError("The AI provider refused the request or used an unsupported response format.")
        fragments = delta.get("tool_calls")
        if fragments:
            raise AIError("The AI requested a tool instead of a final answer; the call was not run.")
        content = delta.get("content")
        if content is not None:
            if not isinstance(content, str):
                raise AIError("The AI provider returned invalid response content.")
            self.content_size += _size(content)
            if self.content_size > MAX_CONTENT_BYTES:
                raise AIError("The AI answer exceeded DataPug's text size limit; no proposal is available.")
            self.started |= bool(content)
        text = content or ""
        if self.credentials is not None:
            text = self.credentials.feed(text, final=choice.get("finish_reason") is not None)
        if text:
            self.content.append(text)
        finish = choice.get("finish_reason")
        if finish is not None:
            if finish not in ("stop", "length", "content_filter"):
                raise AIError("The AI provider returned an unsupported finish reason; no proposal is available.")
            self.started |= finish in ("length", "content_filter")
            self.finish = finish
        return text

    def complete(self) -> str:
        if self.finish is None:
            raise AIError("The AI stream ended without a complete response.")
        if self.finish == "length":
            raise AIError(
                "The AI provider reached its output token limit (finish_reason=length); "
                "no proposal is available. Ask for a shorter draft or split the request."
            )
        if self.finish == "content_filter":
            raise AIError("The AI provider blocked the response (finish_reason=content_filter); no proposal is available.")
        answer = "".join(self.content)
        if not answer.strip():
            raise AIError("The AI provider returned an empty answer.")
        return answer


def _request_body(payload: dict) -> bytes:
    encoder = json.JSONEncoder(ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    body = bytearray()
    try:
        for piece in encoder.iterencode(payload):
            remaining = MAX_REQUEST_BYTES - len(body)
            if len(piece) > remaining or len(encoded := piece.encode("utf-8")) > remaining:
                raise AIError("The AI request exceeds the conversation size limit. Shorten the draft or start a new chat.")
            body.extend(encoded)
    except (ValueError, TypeError, RecursionError):
        raise AIError("The AI request contains invalid text or history.") from None
    return bytes(body)


async def complete_once(
    config: AIConfig,
    messages: list[dict],
    *,
    max_output_tokens: int | None = None,
    max_response_chars: int = MAX_CONTENT_BYTES,
    timeout: float | None = None,
    on_usage: UsageCallback | None = None,
    check_current: Callable[[], bool] | None = None,
    stream_max_bytes: int = MAX_RESPONSE_BYTES,
    oversized_message: str = "The AI response exceeded DataPug's size limit and was discarded.",
    timeout_message: str = "The AI request timed out.",
    stale_message: str = "Context or provider changed; response discarded.",
) -> str:
    """Stateless, single-attempt, tool-free OpenAI-compatible completion request.

    Used exclusively by bounded utility features (inline SQL completion, page
    metadata, dbt documentation descriptions,
    reviewed evidence explanations, synthetic regressions, Dreams explanations).
    Never enters an agent loop, never exposes tools, never follows redirects,
    and screens both request and response against configured credentials.
    """
    try:
        config.validate()
    except ValueError as exc:
        raise AIError(str(exc)) from None
    effective_timeout = min(config.timeout, timeout) if timeout is not None else config.timeout
    url = config.base_url.strip().rstrip("/")
    if not url.endswith("/chat/completions"):
        url += "/chat/completions"
    headers = _request_headers(config, "text/event-stream")
    headers["Content-Type"] = "application/json"
    secrets = credential_values(config)
    try:
        reject_credentials(messages, secrets)
    except CredentialEcho:
        raise AIError("The AI context contains a configured credential; nothing was sent in this request.") from None
    if check_current is not None and not check_current():
        raise AIError(stale_message)

    payload: dict = {"model": config.model.strip(), "messages": messages, "stream": True}
    if config.request_usage or urlsplit(url).hostname == "api.openai.com":
        payload["stream_options"] = {"include_usage": True}
    if max_output_tokens is not None:
        payload["max_tokens"] = max_output_tokens
    body = _request_body(payload)

    state = _Response(credentials=_CredentialStream(secrets) if secrets else None)
    usage = AIUsage()
    loop = asyncio.get_running_loop()
    if on_usage is not None:
        on_usage("request", None)
    size = 0
    try:
        async with asyncio.timeout(effective_timeout) as deadline:
            async with create_client(config) as client:
                async with client.stream("POST", url, headers=headers, content=body) as response:
                    status = response.status_code
                    if status in {401, 403}:
                        raise AIError(
                            f"The AI provider rejected authentication (HTTP {status}). "
                            "Check credentials and required headers."
                        )
                    if status in {408, 429} or 500 <= status <= 599:
                        raise AIError(f"The AI provider is temporarily unavailable (HTTP {status}).")
                    if status != 200:
                        raise AIError(f"The AI provider rejected the request (HTTP {status}). Check its URL and model.")
                    ctype = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
                    if ctype != "text/event-stream":
                        raise AIError("The AI provider did not return an event stream.")
                    deadline.reschedule(loop.time() + effective_timeout)
                    done = False
                    async for event_type, data in _sse(response, stream_max_bytes):
                        if check_current is not None and not check_current():
                            raise AIError(stale_message)
                        if event_type == "error":
                            raise AIError("The AI provider reported a streaming error.")
                        if data.strip() == "[DONE]":
                            done = True
                            break
                        envelope = _object(data)
                        usage = usage.merge(envelope.get("usage"))
                        if "choices" not in envelope and isinstance(envelope.get("usage"), dict) and "error" not in envelope:
                            envelope["choices"] = []
                        text = state.accept(envelope)
                        deadline.reschedule(loop.time() + effective_timeout)
                        if text:
                            size += len(text)
                            if size > max_response_chars:
                                raise AIError(oversized_message)
                    if not done:
                        raise AIError("The AI stream was interrupted before completion; no proposal is available.")
                    answer = state.complete()
                    if len(answer) > max_response_chars:
                        raise AIError(oversized_message)
                    reject_credentials(answer, secrets)
                    if check_current is not None and not check_current():
                        raise AIError(stale_message)
                    return answer
    except (httpx.TimeoutException, TimeoutError):
        raise AIError(timeout_message) from None
    except CredentialEcho:
        raise
    except AIError:
        raise
    except httpx.HTTPError:
        raise AIError("The AI request failed.") from None
    finally:
        if on_usage is not None:
            on_usage("usage", usage)
