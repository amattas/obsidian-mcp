"""Stateless Streamable HTTP for the direct Obsidian MCP server (stdlib only)."""

from __future__ import annotations

import http.client
import ipaddress
import json
import math
import re
import socket
import threading
from collections.abc import Iterator
from contextlib import suppress
from time import monotonic
from typing import Any, Self
from urllib.parse import urlsplit

_MODERN = "2026-07-28"
_LEGACY = ("2025-11-25", "2025-06-18", "2025-03-26")
_INFO = {"name": "obsidian-shared", "version": "1.0.0"}
_LIMIT = 16 * 1024 * 1024


class ToolUnavailable(RuntimeError):
    """The server explicitly reported that this tool is absent or disabled."""


def validate_url(url: str, *, token: str = "") -> None:
    """The legacy endpoint path contains credentials. Never echo a rejected URL."""
    validate_token(token)
    try:
        if (
            not isinstance(url, str)
            or not url.isascii()
            or any(not 33 <= ord(c) <= 126 or c in "\\?#" for c in url)
        ):
            raise ValueError
        u = urlsplit(url)
        if not u.hostname or u.username is not None or u.port == 0 or not u.path:
            raise ValueError
        # A configured bearer must never silently select full-vault path auth.
        if token and (
            not u.path.endswith("/mcp") or re.search(r"/app/[^/]+/[^/]+/mcp$", u.path)
        ):
            raise ValueError
        if u.scheme == "https":
            return
        if u.scheme == "http" and (
            u.hostname == "localhost" or ipaddress.ip_address(u.hostname).is_loopback
        ):
            return
    except ValueError:
        pass
    raise ValueError(
        "Use HTTPS or loopback HTTP and a separate /mcp URL for bearer auth"
    )


def validate_token(token: str) -> None:
    if isinstance(token, str) and not token:
        return
    if not (
        isinstance(token, str)
        and re.fullmatch(r"[A-Za-z0-9_-]{32,256}", token)
        and re.search(r"[A-Za-z0-9]", token)
    ):
        raise ValueError("Invalid Obsidian bearer token format")


def _messages(response: http.client.HTTPResponse) -> Iterator[dict[str, Any]]:
    """Bound the whole response, including SSE comments and priming events."""
    media = response.headers.get_content_type()
    expected = response.length
    if expected is not None and not 0 <= expected <= _LIMIT:
        raise ValueError
    if media == "application/json":
        raw = response.read(_LIMIT + 1)
        if len(raw) > _LIMIT or (expected is not None and len(raw) != expected):
            raise ValueError
        yield json.loads(raw)
    elif media == "text/event-stream":
        # A stream may stay open after its matching result. Dispatch at blank
        # lines, without waiting for EOF or buffering subsequent events.
        left = _LIMIT
        data = bytearray()
        while line := response.readline(left + 1):
            left -= len(line)
            if left < 0:
                raise ValueError
            line = line.rstrip(b"\r\n")
            if line.startswith(b"data:"):
                data.extend(line[5:].removeprefix(b" "))
                data.extend(b"\n")
            elif not line and data:
                if data.strip():
                    yield json.loads(data)
                data.clear()


def _unknown(message: object, tool: str) -> bool:
    # MCP's -32602 also covers malformed input. Require the exact name, with
    # or without FastMCP's repr quotes, before enabling a legacy read fallback.
    return message in (f"Unknown tool: {tool}", f"Unknown tool: {tool!r}")


class Client:
    """One context per job. No redirects, proxy environment, logging or replays."""

    def __init__(self, url: str, timeout: float = 5.0, *, token: str = ""):
        validate_url(url, token=token)
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("Expected a finite positive timeout")
        u = urlsplit(url)
        impl = (
            http.client.HTTPSConnection
            if u.scheme == "https"
            else http.client.HTTPConnection
        )
        host = (
            "127.0.0.1"
            if u.scheme == "http" and u.hostname == "localhost"
            else u.hostname
        )
        self._http = impl(host or "", u.port, timeout=timeout)
        self._http.set_debuglevel(0)
        self._path = u.path
        self._token = token
        self._seq = 0
        self._version: str | None = _MODERN
        self._timeout = timeout
        self._end = 0.0
        self._active: socket.socket | None = None
        # Socket timeouts cover only idle intervals. Interrupt a slow response
        # even if the server keeps the connection alive with SSE heartbeats.
        self._alarm = threading.Timer(timeout, self._interrupt)
        self._alarm.daemon = True

    def _interrupt(self) -> None:
        sock = self._active
        if sock is not None:
            with suppress(OSError):
                sock.shutdown(socket.SHUT_RDWR)

    def _remaining(self) -> float:
        left = self._end - monotonic()
        if left <= 0:
            raise TimeoutError
        return left

    def __enter__(self) -> Self:
        self._end = monotonic() + self._timeout
        self._alarm.start()
        try:
            versions = self._rpc("server/discover", {})["supportedVersions"]
            if not isinstance(versions, list):
                raise TypeError
            if _MODERN not in versions:
                if not any(v in _LEGACY for v in versions):
                    raise ValueError
                self._version = None
                hello = self._rpc(
                    "initialize",
                    {
                        "protocolVersion": _LEGACY[0],
                        "clientInfo": _INFO,
                        "capabilities": {},
                    },
                )
                self._version = hello["protocolVersion"]
                if self._version not in _LEGACY:
                    raise ValueError
                self._rpc("notifications/initialized", {})
            return self
        except Exception:
            self._close()
        raise RuntimeError("Memory MCP negotiation failed")

    def _close(self) -> None:
        self._alarm.cancel()
        self._end = 0.0
        self._active = None
        self._http.close()

    def __exit__(self, *exc: object) -> None:
        self._close()

    def _rpc(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        headers = {
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
        }
        if self._token:
            headers["Authorization"] = "Bearer " + self._token
        if self._version:
            headers["MCP-Protocol-Version"] = self._version
        if self._version == _MODERN:
            headers["Mcp-Method"] = method
            if method == "tools/call":
                headers["Mcp-Name"] = params["name"]
            params["_meta"] = {
                "io.modelcontextprotocol/protocolVersion": _MODERN,
                "io.modelcontextprotocol/clientInfo": _INFO,
                "io.modelcontextprotocol/clientCapabilities": {},
            }
        payload: dict[str, Any] = {"jsonrpc": "2.0", "method": method, "params": params}
        if method != "notifications/initialized":
            self._seq += 1
            payload["id"] = self._seq
        body = json.dumps(payload, allow_nan=False).encode()
        if self._http.sock is None:
            self._http.timeout = self._remaining()
            self._http.connect()
        self._active = self._http.sock
        if self._active is None:
            raise ConnectionError
        self._active.settimeout(self._remaining())
        self._http.request("POST", self._path, body, headers)
        with self._http.getresponse() as response:
            if response.getheader("Mcp-Session-Id") is not None:
                raise ValueError
            if method == "server/discover" and response.status in (400, 422):
                self._http.close()  # Older peers reject the modern version header.
                return {"supportedVersions": list(_LEGACY)}
            if response.status == 202 and "id" not in payload:
                self._http.close()
                return {}
            if response.status != 200 or "id" not in payload:
                raise ValueError
            for msg in _messages(response):
                self._remaining()
                if msg.get("jsonrpc") != "2.0":
                    raise ValueError
                if "id" not in msg and "method" in msg:
                    continue  # notifications
                if type(msg.get("id")) is not int or msg["id"] != self._seq:
                    raise ValueError
                if "error" in msg:
                    if "result" in msg:
                        raise ValueError
                    error = msg["error"]
                    code = error.get("code")
                    if method == "server/discover" and code in (-32600, -32601, -32602):
                        return {"supportedVersions": list(_LEGACY)}
                    if (
                        method == "tools/call"
                        and code == -32602
                        and _unknown(error.get("message"), params["name"])
                    ):
                        raise ToolUnavailable("Unknown memory tool")
                    raise ValueError
                result = msg["result"]
                if (
                    not isinstance(result, dict)
                    or result.get("resultType", "complete") != "complete"
                ):
                    raise ValueError
                if response.headers.get_content_type() == "text/event-stream":
                    self._http.close()
                return result
        raise ValueError

    def call(self, tool: str, args: dict[str, Any]) -> dict[str, Any]:
        """Preserve Obsidian's domain envelopes. Never surface raw RPC diagnostics."""
        try:
            reply = self._rpc("tools/call", {"name": tool, "arguments": args})
            if reply.get("isError", False) is not False:
                parts = reply.get("content", [])
                if (
                    reply["isError"] is True
                    and len(parts) == 1
                    and parts[0].get("type") == "text"
                    and _unknown(parts[0].get("text"), tool)
                ):
                    raise ToolUnavailable("Unknown memory tool")
                raise ValueError
            value = reply.get("structuredContent")
            if value is None:
                value = json.loads(
                    next(c["text"] for c in reply["content"] if c["type"] == "text")
                )
            if isinstance(value, dict) and type(value.get("ok")) is bool:
                return value
        except ToolUnavailable:
            raise
        except Exception:
            self._close()
        raise RuntimeError("Memory MCP call failed")
