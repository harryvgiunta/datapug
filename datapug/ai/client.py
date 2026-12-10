"""Bounded streaming chat; tool capabilities are supplied by the editor context."""

from __future__ import annotations

import asyncio
import json
import math
import re
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field, fields, is_dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from time import monotonic
from typing import TypeGuard
from urllib.parse import urlsplit

import httpx

from .diagnostics import secret_forms

MAX_RESPONSE_BYTES = 1_048_576
MAX_REQUEST_BYTES = 1_048_576  # Entire serialized POST, including tools and prior exchanges.
# Token-sized SSE deltas repeat the envelope (IDs, model, choice, etc.). Budget
# those bytes separately from answer text and from small auxiliary requests.
MAX_CHAT_STREAM_BYTES = 8_388_608
MAX_OUTPUT_TOKENS = 2**31 - 1
MAX_EVENT_BYTES = 262_144
MAX_CONTENT_BYTES = 262_144
MAX_ARGUMENT_BYTES = 65_536
MAX_TOOL_RESULT_BYTES = 262_144
MAX_RETRY_DELAY = 30.0
MAX_HEADER_BYTES = 16_384
MAX_HEADERS = 32
MAX_MODELS = 1000
MAX_DISCOVERY_TIMEOUT = 30.0
_HEADER_NAME = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+")
THINKING_LEVELS = ("", "minimal", "low", "medium", "high")
REASONING_EFFORTS = ("", "none", "minimal", "low", "medium", "high", "xhigh")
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
    max_attempts: int = 3
    timeout: float = 60.0
    max_tool_rounds: int = 50
    max_tool_calls: int = 32
    sample_rows: int = 5
    headers: str = field(default="", repr=False)
    thinking_level: str = ""
    reasoning_effort: str = ""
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
        if not isinstance(self.thinking_level, str) or self.thinking_level not in THINKING_LEVELS:
            raise ValueError("Choose a supported AI thinking level or provider default.")
        if not isinstance(self.reasoning_effort, str) or self.reasoning_effort not in REASONING_EFFORTS:
            raise ValueError("Choose a supported AI reasoning effort or provider default.")
        if type(self.request_usage) is not bool:
            raise ValueError("Request streaming usage must be a boolean.")
        if self.max_output_tokens is not None and not _is_token_count(self.max_output_tokens):
            raise ValueError(f"Max output tokens must be Auto or a whole number between 1 and {MAX_OUTPUT_TOKENS:,}.")
        for value, maximum, label in (
            (self.max_tool_rounds, 1000, "tool rounds"),
            (self.max_tool_calls, 1000, "tool calls per round"),
            (self.sample_rows, 100, "sample records per read"),
        ):
            if type(value) is not int or not 1 <= value <= maximum:
                raise ValueError(f"AI {label} must be an integer between 1 and {maximum}.")
        if type(self.max_attempts) is not int or not 1 <= self.max_attempts <= 5:
            raise ValueError("AI attempts must be an integer between 1 and 5.")
        if (
            type(self.timeout) not in {int, float}
            or not 0 < self.timeout <= 300
            or not math.isfinite(self.timeout)
        ):
            raise ValueError("AI timeout must be greater than zero and at most 300 seconds.")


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


def create_client(config: AIConfig) -> httpx.AsyncClient:
    """The injection point for offline transports; redirects never receive keys."""
    return httpx.AsyncClient(timeout=config.timeout, follow_redirects=False)


def _request_headers(config: AIConfig, accept: str) -> dict[str, str]:
    headers = parse_headers(config.headers)
    headers["Accept"] = accept
    if config.api_key:
        headers["Authorization"] = f"Bearer {config.api_key}"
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


class ChatOutputBudget:
    """Lazy, single-model cache. Its owner replaces it on active provider revision changes."""

    def __init__(self) -> None:
        self._limits: ModelLimits | None = None
        self._lock = asyncio.Lock()
        self._retry_after = math.inf

    async def resolve(self, config: AIConfig) -> tuple[int | None, str]:
        if config.max_output_tokens is not None:
            return config.max_output_tokens, "manual override"
        async with self._lock:
            if self._limits is None or monotonic() >= self._retry_after:
                try:
                    catalog = await discover_models(config)
                except AIError:
                    # Unavailable or untrusted catalog: never expose its body/error.
                    # Cancellation propagates, leaving the next turn free to retry.
                    self._limits = ModelLimits()
                    self._retry_after = monotonic() + 60
                else:
                    self._limits = catalog.get(config.model.strip()) or ModelLimits()
                    self._retry_after = math.inf
        cap = self._limits.chat_cap
        if cap is None:
            return None, "Auto: no advertised limit for this model"
        if cap == self._limits.max_output_tokens:
            return cap, "Auto: advertised output maximum"
        return cap, "Auto: model context window"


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
        for byte in chunk:
            if skip_lf:
                skip_lf = False
                if byte == 10:
                    continue
            if byte not in {10, 13}:
                line.append(byte)
                if len(line) + event_size > MAX_EVENT_BYTES:
                    raise AIError("An AI stream event exceeded DataPug's event size limit; no proposal is available.")
                continue
            skip_lf = byte == 13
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
class _ToolCall:
    id: str = ""
    name: str = ""
    arguments: list[str] = field(default_factory=list)
    argument_size: int = 0

    def add(self, fragment: dict) -> None:
        if fragment.get("type") not in (None, "function"):
            raise AIError("The AI provider requested an unsupported tool type.")
        function = fragment.get("function", {})
        if not isinstance(function, dict):
            raise AIError("The AI provider returned an invalid tool call.")
        for key, value in (("id", fragment.get("id")), ("name", function.get("name"))):
            if value is None:
                continue
            if not isinstance(value, str):
                raise AIError("The AI provider returned an invalid tool identifier.")
            current = getattr(self, key) + value
            if _size(current) > 256 or any(ord(c) < 33 or ord(c) == 127 for c in current):
                raise AIError("The AI provider returned an invalid tool identifier.")
            setattr(self, key, current)
        arguments = function.get("arguments")
        if arguments is not None:
            if not isinstance(arguments, str):
                raise AIError("The AI provider returned invalid tool arguments.")
            self.argument_size += _size(arguments)
            if self.argument_size > MAX_ARGUMENT_BYTES:
                raise AIError("AI tool arguments exceeded DataPug's size limit; no proposal is available.")
            self.arguments.append(arguments)


# Model templates sometimes leak these opening tags or control tokens into
# delta.content. They are never a source of tool names or arguments; only
# delta.tool_calls is.
_TOOL_NAMES = ("tool_call", "tool_calls", "function_call", "function_calls", "invoke")
_TOOL_NAME_PREFIXES = frozenset(name[:n] for name in _TOOL_NAMES for n in range(len(name) + 1))
_DSML_PREFIXES = ("|dsml|", "\uff5cdsml\uff5c", "||dsml||", "\uff5c\uff5cdsml\uff5c\uff5c")
_CONTROL_TOKENS = frozenset(
    f"<{bar}{name}{bar}"
    for bar in ("|", "\uff5c")
    for name in (
        "start", "call", "tool_call", "tool_calls", "tool_calls_section_begin",
        "tool_call_begin", "function_call", "function_calls", "channel",
        "message", "eom", "im_start", "python_tag", "plugin",
    )
)
_TOOL_TAGS = (
    frozenset(f"<{name}" for name in _TOOL_NAMES)
    | frozenset(f"<{prefix}{name}" for prefix in _DSML_PREFIXES for name in ("", "calls", *_TOOL_NAMES))
    | _CONTROL_TOKENS
)
_TAG_PREFIXES = frozenset(tag[:n] for tag in _TOOL_TAGS for n in range(1, len(tag) + 1))
_NS_TAG = re.compile(r"<[a-z][a-z0-9_.-]{0,31}:([a-z_]+)\Z")
_NS_PREFIX = re.compile(r"<[a-z][a-z0-9_.-]{0,31}(?::([a-z_]*))?\Z")
_CHAT_TOKENS = re.compile(r"`+|<[\w:.|\uff5c-]*")
MAX_PRINTED_CALL_RECOVERIES = 2


def _is_tool_tag(tag: str) -> bool:
    if tag in _TOOL_TAGS:
        return True
    match = _NS_TAG.match(tag)
    return match is not None and match.group(1) in _TOOL_NAMES


def _is_tag_prefix(tag: str) -> bool:
    if tag in _TAG_PREFIXES:
        return True
    match = _NS_PREFIX.match(tag)
    if match is None:
        return False
    local = match.group(1)
    return local is None or local in _TOOL_NAME_PREFIXES


@dataclass
class _ChatText:
    """Stream prose and backtick-quoted examples; quarantine a printed tool round."""

    pending: str = ""
    printed_call: bool = False
    code_ticks: int = 0
    trailing_ticks: int = 0

    def _end_ticks(self) -> None:
        if not self.code_ticks:
            self.code_ticks = self.trailing_ticks
        elif self.trailing_ticks == self.code_ticks or self.trailing_ticks >= self.code_ticks >= 3:
            self.code_ticks = 0
        self.trailing_ticks = 0

    def feed(self, text: str, *, final: bool) -> str:
        if self.printed_call or not (text or final):
            return ""
        text = self.pending + text
        self.pending = ""
        end = 0
        for token in _CHAT_TOKENS.finditer(text):
            start = token.start()
            ticks = text[start] == "`"
            if self.trailing_ticks and (start != end or not ticks):
                self._end_ticks()
            end = token.end()
            if ticks:
                self.trailing_ticks += end - start
            elif not self.code_ticks:
                tag = token[0].lower()
                if end == len(text) and not final and _is_tag_prefix(tag):
                    self.pending = text[start:]
                    return text[:start]
                if _is_tool_tag(tag) and (end == len(text) or text[end] in " \t\r\n/>"):
                    self.printed_call = True
                    return text[:start]
        if self.trailing_ticks and end < len(text):
            self._end_ticks()
        return text


@dataclass
class _Response:
    max_tool_calls: int
    chat_text: _ChatText | None = None
    credentials: _CredentialStream | None = None
    tools_disabled: str | None = None
    allow_printed_retry: bool = False
    started: bool = False
    content: list[str] = field(default_factory=list)
    content_size: int = 0
    calls: dict[int, _ToolCall] = field(default_factory=dict)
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
        content = delta.get("content")
        if content is not None:
            if not isinstance(content, str):
                raise AIError("The AI provider returned invalid response content.")
            self.content_size += _size(content)
            if self.content_size > MAX_CONTENT_BYTES:
                raise AIError("The AI answer exceeded DataPug's text size limit; no proposal is available.")
            self.started |= bool(content)
        text = content or ""
        if self.chat_text is not None:
            text = self.chat_text.feed(text, final=choice.get("finish_reason") is not None)
        if self.credentials is not None:
            text = self.credentials.feed(text, final=choice.get("finish_reason") is not None)
        if text:
            self.content.append(text)
        fragments = delta.get("tool_calls", [])
        if not isinstance(fragments, list):
            raise AIError("The AI provider returned invalid tool calls.")
        if fragments and self.tools_disabled:
            raise AIError("The AI requested a tool instead of a final answer; the call was not run. " + self.tools_disabled)
        for fragment in fragments:
            if not isinstance(fragment, dict):
                raise AIError("The AI provider returned an invalid tool call.")
            index = fragment.get("index")
            if type(index) is not int or not 0 <= index < self.max_tool_calls:
                raise AIError("The AI provider exceeded the tool-call limit or returned an invalid index.")
            if index not in self.calls:
                self.calls[index] = _ToolCall()
            self.calls[index].add(fragment)
        self.started |= bool(self.calls)
        finish = choice.get("finish_reason")
        if finish is not None:
            if finish not in ("stop", "tool_calls", "length", "content_filter"):
                raise AIError("The AI provider returned an unsupported finish reason; no proposal is available.")
            if finish in ("stop", "tool_calls") and self.chat_text and self.chat_text.printed_call and not self.calls:
                if self.tools_disabled:
                    raise AIError("The AI printed a tool call instead of a final answer. Nothing was run from that text. "
                                  + self.tools_disabled)
                error = ("The AI provider printed a tool call instead of sending a structured tool call. "
                         "Nothing was run from that text. Use a model and endpoint with tool calling enabled.")
                if self.allow_printed_retry:
                    raise _PrintedToolCall(error)
                raise AIError(error)
            if finish in ("stop", "tool_calls") and (finish == "tool_calls") != bool(self.calls):
                raise AIError("The AI provider returned an incomplete tool response.")
            # Keep consuming the terminal usage envelope even when the answer
            # cannot be applied, without retrying this completed attempt.
            self.started |= finish in ("length", "content_filter")
            self.finish = finish
        return text

    def complete(self, *, configurable_output: bool) -> tuple[dict, list[tuple[str, dict]]]:
        if self.finish is None:
            raise AIError("The AI stream ended without a complete response.")
        if self.finish == "length":
            guidance = ("Check Settings → AI providers → Max output tokens, or ask for a shorter draft."
                        if configurable_output else "Ask for a shorter draft or split the request.")
            raise AIError("The AI provider reached its output token limit (finish_reason=length); "
                          "no proposal is available. " + guidance)
        if self.finish == "content_filter":
            raise AIError("The AI provider blocked the response (finish_reason=content_filter); no proposal is available.")
        message: dict = {"role": "assistant", "content": "".join(self.content)}
        requests: list[tuple[str, dict]] = []
        if self.calls:
            if sorted(self.calls) != list(range(len(self.calls))):
                raise AIError("The AI provider returned incomplete tool calls.")
            tool_calls = []
            ids: set[str] = set()
            for index in sorted(self.calls):
                call = self.calls[index]
                if not call.id or not call.name or call.id in ids:
                    raise AIError("The AI provider returned incomplete or duplicate tool identifiers.")
                ids.add(call.id)
                arguments = "".join(call.arguments)
                parsed = _object(arguments)
                tool_calls.append({
                    "id": call.id,
                    "type": "function",
                    "function": {"name": call.name, "arguments": arguments},
                })
                requests.append((call.name, parsed))
            message["tool_calls"] = tool_calls
            message["content"] = message["content"] or None
        elif not message["content"].strip():
            raise AIError("The AI provider returned an empty answer.")
        return message, requests

    def diagnostic(self) -> str:
        """Unfinished model output, never treated as a completed tool request."""
        parts = ["Incomplete assistant response (not applicable):", "".join(self.content)]
        if self.calls:
            parts.append("Unfinished tool identifiers and arguments withheld.")
        return "\n".join(parts)


def _retry_after(value: str | None) -> float:
    if not value:
        return 0.0
    try:
        seconds = float(value)
    except ValueError:
        try:
            date = parsedate_to_datetime(value)
            if date.tzinfo is None:
                date = date.replace(tzinfo=timezone.utc)
            seconds = (date - datetime.now(timezone.utc)).total_seconds()
        except (ValueError, TypeError, OverflowError):
            return 0.0
    if not math.isfinite(seconds):
        return 0.0
    return max(0.0, min(seconds, MAX_RETRY_DELAY))


class _Retryable(Exception):
    def __init__(self, message: str, delay: float = 0.0):
        self.message = message
        self.delay = delay


class _PrintedToolCall(Exception):
    def __init__(self, message: str):
        self.message = message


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


def _guard_results(messages: list[dict], guard: Callable[[str, str], str]) -> None:
    names = {}
    for message in messages:
        if message["role"] == "assistant":
            names = {call["id"]: call["function"]["name"] for call in message.get("tool_calls", [])}
        elif message["role"] == "tool":
            message["content"] = guard(names[message["tool_call_id"]], message["content"])


async def run_turn(
    config: AIConfig,
    messages: list[dict],
    tools: list[dict],
    call_tool: Callable[[str, dict], Awaitable[str]],
    *,
    max_output_tokens: ChatOutputBudget | int | None = None,
    on_usage: UsageCallback | None = None,
    guard_result: Callable[[str, str], str] | None = None,
) -> AsyncGenerator[AIEvent, None]:
    """Stream a turn; only normal iterator exhaustion makes the answer complete.

    Text may include narration before a tool round. The final assistant message
    in ``messages`` is the final answer. Failed responses never enter history;
    completed tool exchanges are appended atomically. The caller may use a copy
    of its history to discard the whole turn on cancellation or failure.

    ``max_attempts - 1`` is a shared retry budget, not a budget reset per tool
    round. After ``max_tool_rounds`` context rounds, the final request disables tools.
    Human clarification tools wait without a network/tool deadline and remain
    cancellable; provider requests and all other tools retain their deadlines.
    Provider timeouts measure inactivity between complete stream events, not
    total generation time. Keepalive comments alone do not extend the deadline.
    Long-form chat and repairs resolve the active budget once per turn and use
    the larger SSE envelope cap even when the provider chooses the token limit.
    Auxiliary requests retain their existing explicit or omitted budget.
    Tool-budget guidance is merged into the initial system message on a copy;
    it never enters ``messages`` or creates a second system message.
    Diagnostic events expose request stages and model/tool output, not HTTP
    bodies, headers, or hidden model reasoning. Consumers must redact and bound
    them before display or retention.
    Usage callbacks report each dispatched attempt ("request") and the last known
    provider counts once at its close ("usage"). They include failed/cancelled
    attempts and all tool rounds. Use ``contextlib.aclosing()`` to ensure the
    stream is closed if consumption ends early.
    """
    try:
        config.validate()
    except ValueError as exc:
        raise AIError(str(exc)) from None
    url = config.base_url.strip().rstrip("/")
    if not url.endswith("/chat/completions"):
        url += "/chat/completions"
    headers = _request_headers(config, "text/event-stream")
    headers["Content-Type"] = "application/json"
    secrets = credential_values(config)
    max_stream_bytes = MAX_RESPONSE_BYTES if max_output_tokens is None else MAX_CHAT_STREAM_BYTES
    if isinstance(max_output_tokens, ChatOutputBudget):
        token_cap, source = await max_output_tokens.resolve(config)
    else:
        token_cap, source = max_output_tokens, "fixed request limit"
    retries = rounds = 0
    printed_recoveries = 0
    printed_reminder = False
    request_number = 0
    loop = asyncio.get_running_loop()
    async with create_client(config) as client:
        while True:
            remaining = config.max_tool_rounds - rounds
            tools_disabled = None if tools else "Tools are disabled for this request."
            if not remaining:
                tools_disabled = ("This turn reached its tool-round limit. Check the earlier Tool result entries "
                                  "in Logs for any rejection.")
            # Tool-free auxiliary requests return data, not user-visible chat text.
            state = _Response(
                config.max_tool_calls,
                _ChatText() if tools or max_output_tokens is not None else None,
                _CredentialStream(secrets) if secrets else None,
                tools_disabled=tools_disabled,
                allow_printed_retry=bool(tools and remaining and rounds > 0
                                         and printed_recoveries < MAX_PRINTED_CALL_RECOVERIES),
            )
            payload = {"model": config.model.strip(), "messages": messages, "stream": True}
            for option in ("thinking_level", "reasoning_effort"):
                if value := getattr(config, option):
                    payload[option] = value
            # Older OpenAI-compatible endpoints may reject stream_options. They
            # can leave the opt-in disabled, while OpenAI itself supports usage.
            if config.request_usage or urlsplit(url).hostname == "api.openai.com":
                payload["stream_options"] = {"include_usage": True}
            if token_cap is not None:
                payload["max_tokens"] = token_cap
            if tools:
                if remaining:
                    payload["tools"] = tools
                    guidance = (
                        f"You have {remaining} tool rounds remaining for this turn. "
                        f"Request at most {config.max_tool_calls} tool calls per round. "
                        "Send calls through the API's structured tool_calls field, not as markup in your reply. "
                        "Reuse context already collected and batch independent lookups. "
                        "Use save_function only if supplied for this turn's explicitly named save. "
                        "For query edits, return a complete proposal for the IDE's Apply or auto-accept "
                        "flow; do not ask permission to update the page or claim it is already applied."
                    )
                    if printed_reminder:
                        guidance = (
                            "IMPORTANT: Your previous attempt printed raw tool-call markup in plain text instead "
                            "of using the API's structured tool_calls field, so DataPug discarded it and executed "
                            "nothing. Send tool calls ONLY through the API's structured tool_calls field (never "
                            "raw XML, function-call tags, or template control tokens), or return a plain final answer "
                            "without tool tags.\n" + guidance
                        )
                else:
                    guidance = (
                        "You have 0 tool rounds remaining. Tools are disabled; do not "
                        "request any more tools. Provide your final answer using the context "
                        "already collected. If a tool rejected the request, explain its reason in plain text. "
                        "If the context is insufficient or the requested "
                        "operation is unsupported, explain the concrete missing information "
                        "or unsupported operation instead. Never pretend success, ask for redundant "
                        "approval, or invent a query that is not supported by the collected context."
                    )
                # Strict chat templates accept only one initial system message.
                # Copy it so retries, tool rounds and later turns never accumulate guidance.
                if messages and messages[0]["role"] == "system":
                    system = {**messages[0], "content": guidance + "\n\n" + messages[0]["content"]}
                    payload["messages"] = [system, *messages[1:]]
                else:
                    payload["messages"] = [{"role": "system", "content": guidance}, *messages]
            request_number += 1
            yield AIEvent("diagnostic", f"Request {request_number}: {rounds}/{config.max_tool_rounds} tool rounds used; "
                          f"tools {'disabled' if tools_disabled else 'available'}. "
                          f"Limit: {config.max_tool_calls} calls per round.")
            if max_output_tokens is not None:
                limit = "provider default (max_tokens omitted)" if token_cap is None else f"provider max_tokens={token_cap:,}"
                yield AIEvent("diagnostic", f"Request {request_number}: {limit} ({source}); "
                              f"DataPug decoded stream cap={max_stream_bytes:,} bytes.")
            if guard_result is not None:
                _guard_results(messages, guard_result)
            try:
                reject_credentials(messages, secrets)
            except CredentialEcho:
                raise AIError("The AI context contains a configured credential; nothing was sent in this request.") from None
            body = _request_body(payload)
            usage = AIUsage()
            if on_usage is not None:
                on_usage("request", None)
            outcome: tuple[dict, list[tuple[str, dict]]] | _Retryable | _PrintedToolCall
            try:
                async with asyncio.timeout(config.timeout) as deadline:
                    async with client.stream("POST", url, headers=headers, content=body) as response:
                        status = response.status_code
                        yield AIEvent("diagnostic", f"Request {request_number}: HTTP {status}.")
                        if status in {408, 429} or 500 <= status <= 599:
                            raise _Retryable(
                                f"The AI provider is temporarily unavailable (HTTP {status}).",
                                _retry_after(response.headers.get("retry-after")),
                            )
                        if status in {401, 403}:
                            raise AIError(f"The AI provider rejected authentication (HTTP {status}). Check credentials and required headers.")
                        if status == 400 and isinstance(max_output_tokens, ChatOutputBudget) and token_cap is not None:
                            raise AIError("The AI provider rejected the request (HTTP 400). Check its URL and model. "
                                          "If the prompt and requested output together exceed the model's context, "
                                          "lower Settings → AI providers → Max output tokens.")
                        if status != 200:
                            raise AIError(f"The AI provider rejected the request (HTTP {status}). Check its URL and model.")
                        if response.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "text/event-stream":
                            raise AIError("The AI provider did not return an event stream.")
                        deadline.reschedule(loop.time() + config.timeout)
                        done = False
                        async for event_type, data in _sse(response, max_stream_bytes):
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
                            deadline.reschedule(loop.time() + config.timeout)
                            if text:
                                yield AIEvent("text", text)
                        if not done:
                            raise AIError("The AI stream was interrupted before completion; no proposal is available.")
                        outcome = state.complete(configurable_output=isinstance(max_output_tokens, ChatOutputBudget))
                        message, requests = outcome
                        reject_credentials(message, secrets)
                        reject_credentials(requests, secrets)
            except (_Retryable, _PrintedToolCall) as exc:
                outcome = exc
            except CredentialEcho:
                raise  # Never emit a raw-response diagnostic for a credential rejection.
            except AIError as exc:
                yield AIEvent("diagnostic", f"Request {request_number}: {exc}")
                if state.started:
                    yield AIEvent("diagnostic", state.diagnostic())
                raise
            except (httpx.TransportError, TimeoutError) as exc:
                reason = "The AI request timed out." if isinstance(exc, (httpx.TimeoutException, TimeoutError)) else "The AI connection failed."
                if state.started:
                    yield AIEvent("diagnostic", state.diagnostic())
                    raise AIError(reason + " The partial answer was discarded; retry manually.") from None
                outcome = _Retryable(reason)
            except httpx.HTTPError:
                raise AIError("The AI request failed.") from None
            finally:
                if on_usage is not None:
                    on_usage("usage", usage)
            if isinstance(outcome, _PrintedToolCall):
                printed_recoveries += 1
                printed_reminder = True
                yield AIEvent(
                    "diagnostic",
                    f"Request {request_number}: provider printed raw tool-call markup instead of structured "
                    f"tool_calls; discarded without running anything. Retrying ({printed_recoveries}/{MAX_PRINTED_CALL_RECOVERIES}).",
                )
                yield AIEvent("status", f"Retrying after malformed tool output ({printed_recoveries}/{MAX_PRINTED_CALL_RECOVERIES})…")
                continue
            if isinstance(outcome, _Retryable):
                if retries >= config.max_attempts - 1:
                    raise AIError(outcome.message + " Automatic attempts exhausted.") from None
                delay = min(MAX_RETRY_DELAY, max(2.0 ** retries, outcome.delay))
                retries += 1
                yield AIEvent("status", f"Retrying AI request in {delay:g}s ({retries + 1}/{config.max_attempts}).")
                await asyncio.sleep(delay)
                continue
            printed_reminder = False
            message, requests = outcome
            yield AIEvent("diagnostic", "Completed assistant response:\n" + (message.get("content") or "[Tool calls only]"))
            for tool_call, (name, arguments) in zip(message.get("tool_calls", []), requests):
                yield AIEvent("diagnostic", f"Requested tool {tool_call['id']} ({name}):\n"
                              + json.dumps(arguments, ensure_ascii=False, indent=2))
            if not requests:
                messages.append(message)
                return
            yield AIEvent("status", "Processing requested AI tools…")
            results = []
            for tool_call, (name, arguments) in zip(message["tool_calls"], requests):
                yield AIEvent("diagnostic", f"Executing tool {tool_call['id']} ({name}).")
                try:
                    if name in {"ask_user", "execute_dbt"}:
                        # Waiting for the user's answer is not a stalled provider request.
                        result = await call_tool(name, arguments)
                    else:
                        async with asyncio.timeout(config.timeout):
                            result = await call_tool(name, arguments)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    yield AIEvent("diagnostic", f"Tool {tool_call['id']} ({name}) failed: {type(exc).__name__}; details withheld.")
                    raise AIError("An AI context tool failed; no final answer is available.") from None
                if not isinstance(result, str) or _size(result) > MAX_TOOL_RESULT_BYTES:
                    raise AIError("An AI context tool returned an invalid or oversized result.")
                reject_credentials(result, secrets)
                yield AIEvent("diagnostic", f"Tool result {tool_call['id']} ({name}):\n{result}")
                results.append({"role": "tool", "tool_call_id": tool_call["id"], "content": result})
            if guard_result is not None:
                for (name, _), result_message in zip(requests, results):
                    result_message["content"] = guard_result(name, result_message["content"])
            messages.extend([message, *results])
            rounds += 1
