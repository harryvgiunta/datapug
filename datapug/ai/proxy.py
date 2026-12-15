"""In-process 127.0.0.1 loopback credential forwarder for OMP sessions.

Keeps real API keys and secret custom headers strictly inside DataPug's Python
process. OMP receives only an ephemeral per-worker bearer nonce in models.yml
and talks exclusively to 127.0.0.1:<port>. Upstream calls use httpx with
follow_redirects=False, CredentialEcho screening, and instant nonce revocation.
This is a private loopback HTTP client relay, never a browser or web app server.
"""
from __future__ import annotations

import asyncio
import codecs
import hmac
import json
import secrets
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from typing import Any
from urllib.parse import urlsplit

import httpx

from .client import (
    AIConfig,
    AIError,
    AIUsage,
    CredentialEcho,
    MAX_REQUEST_BYTES,
    UsageCallback,
    _CredentialStream,
    _request_headers,
    create_client,
    credential_values,
    reject_credentials,
)

DiagnosticCallback = Callable[[str, str], None]
_MAX_INBOUND_BODY = 64 * 1024 * 1024
_MAX_INBOUND_HEADERS = 65_536


@dataclass(frozen=True)
class ProxyGrant:
    base_url: str
    nonce: str = field(repr=False)
    model_id: str


@dataclass
class _Route:
    config: AIConfig
    secrets: tuple[str, ...] = field(repr=False)
    effort: str = ""
    on_diagnostic: DiagnosticCallback | None = None
    on_usage: UsageCallback | None = None
    client: httpx.AsyncClient | None = field(default=None, repr=False)
    client_factory: object = field(default=None, repr=False)


def _chat_completions_url(base_url: str) -> str:
    url = base_url.strip().rstrip("/")
    if not url.endswith("/chat/completions"):
        url += "/chat/completions"
    return url


def _models_url(base_url: str) -> str:
    return base_url.strip().rstrip("/").removesuffix("/chat/completions") + "/models"


class LoopbackProviderProxy:
    """Strictly 127.0.0.1 ephemeral credential-injecting relay for OMP."""

    def __init__(self) -> None:
        self._server: asyncio.AbstractServer | None = None
        self._port: int = 0
        self._routes: dict[str, _Route] = {}
        self._closing_clients: set[asyncio.Task[None]] = set()
        self._lock = asyncio.Lock()

    @property
    def port(self) -> int:
        return self._port

    @property
    def base_url(self) -> str:
        if not self._port:
            raise AIError("Loopback provider proxy is not started.")
        return f"http://127.0.0.1:{self._port}/v1"

    async def start(self) -> str:
        async with self._lock:
            if self._server is not None:
                return self.base_url
            server = await asyncio.start_server(self._handle_connection, host="127.0.0.1", port=0)
            sockets = server.sockets or []
            if not sockets:
                server.close()
                await server.wait_closed()
                raise AIError("Could not bind local loopback provider proxy.")
            self._port = int(sockets[0].getsockname()[1])
            self._server = server
            return self.base_url

    def _schedule_close_client(self, client: httpx.AsyncClient | None) -> None:
        if client is None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        task = loop.create_task(self._close_client_safe(client))
        self._closing_clients.add(task)
        task.add_done_callback(self._closing_clients.discard)

    @staticmethod
    async def _close_client_safe(client: httpx.AsyncClient) -> None:
        try:
            await client.aclose()
        except Exception:
            pass

    def _route_client(self, route: _Route) -> httpx.AsyncClient:
        # Reuse one pooled client per route for TCP/TLS keep-alive while honoring test monkeypatches.
        factory = create_client
        if route.client is None or route.client.is_closed or route.client_factory is not factory:
            if route.client is not None and not route.client.is_closed:
                self._schedule_close_client(route.client)
            route.client = factory(route.config)
            route.client_factory = factory
        return route.client

    async def close(self) -> None:
        async with self._lock:
            routes = list(self._routes.values())
            self._routes.clear()
            server = self._server
            self._server = None
            self._port = 0
        for route in routes:
            if route.client is not None and not route.client.is_closed:
                await self._close_client_safe(route.client)
                route.client = None
        pending = list(self._closing_clients)
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        if server is not None:
            server.close()
            try:
                await asyncio.wait_for(server.wait_closed(), timeout=2.0)
            except TimeoutError:
                pass

    def register(
        self,
        config: AIConfig,
        *,
        on_diagnostic: DiagnosticCallback | None = None,
        on_usage: UsageCallback | None = None,
    ) -> ProxyGrant:
        config.validate()
        nonce = "dp-" + secrets.token_urlsafe(32)
        self._routes[nonce] = _Route(
            config=config,
            secrets=credential_values(config),
            effort=(config.effort or "").strip().lower(),
            on_diagnostic=on_diagnostic,
            on_usage=on_usage,
        )
        return ProxyGrant(base_url=self.base_url, nonce=nonce, model_id=config.model.strip())

    def matches_config(self, nonce: str, config: AIConfig) -> bool:
        """Compare the live route in process, without copying credentials to the worker."""
        route = self._routes.get(nonce)
        if route is None:
            return False
        # Effort is switched independently via OMP's set_thinking_level RPC + update_effort.
        if config.effort != route.config.effort:
            config = replace(config, effort=route.config.effort)
        return route.config == config

    def update_effort(self, nonce: str, effort: str) -> None:
        route = self._routes.get(nonce)
        if route is not None:
            route.effort = (effort or "").strip().lower()

    def set_callbacks(
        self,
        nonce: str,
        *,
        on_diagnostic: DiagnosticCallback | None = None,
        on_usage: UsageCallback | None = None,
    ) -> None:
        route = self._routes.get(nonce)
        if route is not None:
            route.on_diagnostic = on_diagnostic
            route.on_usage = on_usage

    def revoke(self, nonce: str) -> None:
        route = self._routes.pop(nonce, None)
        if route is not None and route.client is not None:
            self._schedule_close_client(route.client)
            route.client = None

    def revoke_all(self) -> None:
        routes = list(self._routes.values())
        self._routes.clear()
        for route in routes:
            if route.client is not None:
                self._schedule_close_client(route.client)
                route.client = None

    def _authenticate(self, auth_header: str) -> tuple[str, _Route] | None:
        scheme, _, token = auth_header.partition(" ")
        if scheme.lower() != "bearer" or not token:
            return None
        token = token.strip()
        for nonce, route in list(self._routes.items()):
            if hmac.compare_digest(token, nonce):
                return nonce, route
        return None

    async def _handle_connection(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            raw_head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=15.0)
            if len(raw_head) > _MAX_INBOUND_HEADERS:
                await self._write_json(writer, 431, {"error": {"message": "Headers too large"}})
                return
            head_text = raw_head[:-4].decode("latin-1")
            lines = head_text.split("\r\n")
            if not lines:
                return
            parts = lines[0].split(" ")
            if len(parts) < 2:
                await self._write_json(writer, 400, {"error": {"message": "Malformed HTTP request"}})
                return
            method, target = parts[0].upper(), parts[1]
            headers: dict[str, str] = {}
            for line in lines[1:]:
                if ":" in line:
                    k, _, v = line.partition(":")
                    headers[k.strip().lower()] = v.strip()
            auth = self._authenticate(headers.get("authorization", ""))
            if auth is None:
                await self._write_json(writer, 401, {"error": {"message": "Unauthorized or revoked session token"}})
                return
            nonce, route = auth
            body = await self._read_body(reader, headers)
            if body is None:
                await self._write_json(writer, 413, {"error": {"message": "Request body exceeded limit"}})
                return
            path = urlsplit(target).path
            if method == "POST" and path.endswith("/chat/completions"):
                await self._forward_chat(writer, nonce, route, body)
            elif method == "GET" and path.endswith("/models"):
                await self._forward_models(writer, route)
            else:
                await self._write_json(writer, 404, {"error": {"message": "Unsupported local proxy path"}})
        except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, TimeoutError, ConnectionError, OSError):
            pass
        finally:
            try:
                writer.close()
                await writer.wait_closed()
            except OSError:
                pass

    async def _read_body(self, reader: asyncio.StreamReader, headers: dict[str, str]) -> bytes | None:
        te = headers.get("transfer-encoding", "").lower()
        if "chunked" in te:
            buf = bytearray()
            while True:
                size_line = await asyncio.wait_for(reader.readline(), timeout=15.0)
                if not size_line:
                    break
                size_str = size_line.split(b";", 1)[0].strip()
                chunk_len = int(size_str, 16)
                if chunk_len == 0:
                    await asyncio.wait_for(reader.readline(), timeout=15.0)
                    break
                if len(buf) + chunk_len > _MAX_INBOUND_BODY:
                    return None
                chunk = await asyncio.wait_for(reader.readexactly(chunk_len), timeout=30.0)
                buf.extend(chunk)
                await asyncio.wait_for(reader.readexactly(2), timeout=15.0)
            return bytes(buf)
        length_str = headers.get("content-length", "0").strip()
        try:
            length = int(length_str)
        except ValueError:
            return None
        if length < 0 or length > _MAX_INBOUND_BODY:
            return None
        if length == 0:
            return b""
        return await asyncio.wait_for(reader.readexactly(length), timeout=30.0)

    async def _forward_models(self, writer: asyncio.StreamWriter, route: _Route) -> None:
        # Serve the configured single model locally so OMP startup never hits the remote /models endpoint.
        model_id = route.config.model.strip()
        await self._write_json(
            writer,
            200,
            {"object": "list", "data": [{"id": model_id, "object": "model"}]},
        )

    async def _forward_chat(
        self, writer: asyncio.StreamWriter, nonce: str, route: _Route, raw_body: bytes
    ) -> None:
        try:
            payload = json.loads(raw_body.decode("utf-8"))
            if not isinstance(payload, dict):
                raise ValueError("not object")
        except (UnicodeDecodeError, ValueError):
            await self._write_json(writer, 400, {"error": {"message": "Invalid JSON body"}})
            return
        try:
            reject_credentials(payload, route.secrets)
        except CredentialEcho:
            await self._write_json(
                writer, 400, {"error": {"message": "The AI context contains a configured credential; nothing was sent."}}
            )
            return
        url = _chat_completions_url(route.config.base_url)
        payload["model"] = route.config.model.strip()
        if route.config.max_output_tokens is not None:
            payload["max_tokens"] = route.config.max_output_tokens
        else:
            # Auto: never let OMP's synthetic models.yml placeholder cap upstream output.
            payload.pop("max_tokens", None)
            payload.pop("max_completion_tokens", None)
        # Preserve true "Provider default" ("") and "off" without forcing reasoning_effort upstream.
        if route.effort in {"", "off", "none"}:
            payload.pop("reasoning_effort", None)
        if payload.get("stream") and (route.config.request_usage or urlsplit(url).hostname == "api.openai.com"):
            payload.setdefault("stream_options", {"include_usage": True})
        out_bytes = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        headers = _request_headers(
            route.config,
            "text/event-stream" if payload.get("stream") else "application/json",
        )
        headers["Content-Type"] = "application/json"
        if route.on_usage is not None:
            route.on_usage("request", None)
        usage = AIUsage()
        try:
            client = self._route_client(route)
            async with client.stream("POST", url, headers=headers, content=out_bytes, follow_redirects=False) as resp:
                status = resp.status_code
                if route.on_diagnostic is not None:
                    route.on_diagnostic("Provider relay", f"Upstream HTTP {status}")
                if 300 <= status <= 399:
                    await self._write_json(
                        writer, 502, {"error": {"message": f"Upstream redirect (HTTP {status}) refused."}}
                    )
                    return
                if status != 200:
                    safe_msg = (
                        f"The AI provider rejected authentication (HTTP {status}). Check credentials and headers."
                        if status in {401, 403}
                        else f"The AI provider rejected the request (HTTP {status})."
                    )
                    await self._write_json(writer, status, {"error": {"message": safe_msg}})
                    return
                ct = resp.headers.get("content-type", "text/event-stream")
                head = (
                    f"HTTP/1.1 200 OK\r\n"
                    f"Content-Type: {ct}\r\n"
                    f"Transfer-Encoding: chunked\r\n"
                    f"Connection: close\r\n\r\n"
                ).encode("latin-1")
                writer.write(head)
                await writer.drain()
                cred_stream = _CredentialStream(route.secrets) if route.secrets else None
                utf8_decoder = codecs.getincrementaldecoder("utf-8")("replace")
                sse_buf = ""
                async for chunk in resp.aiter_bytes():
                    if nonce not in self._routes:
                        # Revoked mid-stream: terminate immediately.
                        break
                    text = utf8_decoder.decode(chunk, final=False)
                    if not text:
                        continue
                    if cred_stream is not None:
                        safe_text = cred_stream.feed(text, final=False)
                    else:
                        safe_text = text
                    if safe_text:
                        sse_buf = self._sniff_usage(sse_buf + safe_text, usage_box := [usage])
                        usage = usage_box[0]
                        out = safe_text.encode("utf-8")
                        writer.write(f"{len(out):x}\r\n".encode("ascii") + out + b"\r\n")
                        await writer.drain()
                if nonce in self._routes:
                    rem = utf8_decoder.decode(b"", final=True)
                    tail = cred_stream.feed(rem, final=True) if cred_stream is not None else rem
                    if tail:
                        sse_buf = self._sniff_usage(sse_buf + tail, usage_box := [usage])
                        usage = usage_box[0]
                        out = tail.encode("utf-8")
                        writer.write(f"{len(out):x}\r\n".encode("ascii") + out + b"\r\n")
                writer.write(b"0\r\n\r\n")
                await writer.drain()
        except CredentialEcho:
            if route.on_diagnostic is not None:
                route.on_diagnostic("Provider relay", "Discarded upstream response containing configured credential.")
            try:
                err_chunk = b'data: {"error":{"message":"The AI response contained a configured credential and was discarded."}}\n\n'
                writer.write(f"{len(err_chunk):x}\r\n".encode("ascii") + err_chunk + b"\r\n0\r\n\r\n")
                await writer.drain()
            except OSError:
                pass
        except (httpx.TimeoutException, TimeoutError):
            await self._write_json(writer, 504, {"error": {"message": "The AI provider timed out."}})
        except httpx.HTTPError:
            await self._write_json(writer, 502, {"error": {"message": "The AI provider connection failed."}})
        finally:
            if route.on_usage is not None:
                route.on_usage("usage", usage)

    @staticmethod
    def _sniff_usage(buffer: str, usage_box: list[AIUsage]) -> str:
        if "\n" not in buffer:
            return buffer[-4096:]
        lines = buffer.split("\n")
        for line in lines[:-1]:
            stripped = line.strip()
            if stripped.startswith("data:") and "usage" in stripped:
                raw = stripped[5:].strip()
                if raw and raw != "[DONE]":
                    try:
                        obj = json.loads(raw)
                        if isinstance(obj, dict) and isinstance(obj.get("usage"), dict):
                            usage_box[0] = usage_box[0].merge(obj["usage"])
                    except ValueError:
                        pass
        return lines[-1][-4096:]

    @staticmethod
    async def _write_json(writer: asyncio.StreamWriter, status: int, body: dict[str, Any]) -> None:
        raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
        await LoopbackProviderProxy._write_bytes(writer, status, "application/json", raw)

    @staticmethod
    async def _write_bytes(
        writer: asyncio.StreamWriter, status: int, content_type: str, raw: bytes
    ) -> None:
        reason = {200: "OK", 400: "Bad Request", 401: "Unauthorized", 403: "Forbidden",
                  404: "Not Found", 413: "Payload Too Large", 429: "Too Many Requests",
                  431: "Request Header Fields Too Large", 500: "Internal Server Error",
                  502: "Bad Gateway", 504: "Gateway Timeout"}.get(status, "Error")
        header = (
            f"HTTP/1.1 {status} {reason}\r\n"
            f"Content-Type: {content_type}\r\n"
            f"Content-Length: {len(raw)}\r\n"
            f"Connection: close\r\n\r\n"
        ).encode("latin-1")
        try:
            writer.write(header + raw)
            await writer.drain()
        except OSError:
            pass
