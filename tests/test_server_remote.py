"""Tests for src/server_remote.py: path-secret auth, health, headers, lifespan, logs."""

import asyncio
import importlib.util
import io
import logging
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import contextmanager
from http import HTTPStatus
from pathlib import Path
from typing import Any

import httpx2
import pytest
import uvicorn
from fastapi import FastAPI
from starlette.applications import Starlette
from starlette.testclient import TestClient
from uvicorn.logging import TRACE_LOG_LEVEL, AccessFormatter, DefaultFormatter
from uvicorn.middleware.message_logger import MessageLoggerMiddleware
from uvicorn.protocols.utils import get_client_addr, get_path_with_query_string

from src import server, server_remote
from src.services.sync import SyncState

# scripts/ is not a package: load verify_auth.py by path (as test_verify_auth does)
_SPEC = importlib.util.spec_from_file_location(
    "verify_auth", Path(__file__).parent.parent / "scripts" / "verify_auth.py"
)
assert _SPEC is not None and _SPEC.loader is not None
verify_auth = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(verify_auth)

KEY = "test-api-key_0123456789"
MEMORY_TOKEN = "synthetic_token_for_HTTP_tests_only-12345"
SALT = "pepper"
HASH = verify_auth.calculate_mcp_url(KEY, "testserver", False, SALT)["api_key_hash"]
MCP_PATH = f"/app/{KEY}/{HASH}/mcp"
# Captured before the autouse fixture replaces it with a recorder.
REAL_SLEEP = server_remote._sleep

INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "test", "version": "0"},
    },
}
MCP_HEADERS = {"Accept": "application/json, text/event-stream"}

EXPECTED_SECURITY_HEADERS = {
    "x-content-type-options": "nosniff",
    "x-frame-options": "DENY",
    "x-xss-protection": "1; mode=block",
    "referrer-policy": "no-referrer",
    "cache-control": "no-store, no-cache, must-revalidate, private",
    "content-security-policy": "default-src 'none'",
}


class FakeSupervisor:
    """Stands in for SyncSupervisor; status() carries fields health must not expose."""

    def __init__(self, state: str = "running") -> None:
        self.state = state
        self.started = 0
        self.stopped = 0

    async def start(self) -> None:
        self.started += 1

    async def stop(self) -> None:
        self.stopped += 1

    def status(self) -> dict[str, Any]:
        return {
            "state": self.state,
            "pid": 4242,
            "restarts": 3,
            "last_exit_code": 2,
            "last_started": "2026-01-01T00:00:00+00:00",
            "last_error": "Login failed: password=hunter2",
            "last_output_at": None,
        }


def _invalid_sync_config() -> FakeSupervisor:
    raise ValueError("VAULT_PATH is required when Obsidian sync is enabled")


@pytest.fixture(autouse=True)
def tarpit_calls(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Replace the tarpit sleep with a recorder: no delay, but every call is seen."""
    calls: list[float] = []

    async def record(seconds: float) -> None:
        calls.append(seconds)

    monkeypatch.setattr(server_remote, "_sleep", record)
    return calls


@pytest.fixture(autouse=True)
def fresh_log_redaction(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Each test starts with a redaction filter that knows no secret.

    The filter and the record factory are process-global: without this a secret
    registered by an earlier test would keep redacting and hide a missing
    installation in a later one.
    """
    monkeypatch.setattr(
        server_remote, "_redacting_filter", server_remote._SecretRedactingFilter()
    )
    factory = logging.getLogRecordFactory()
    yield
    logging.setLogRecordFactory(factory)


@pytest.fixture(autouse=True)
def _isolated(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("VAULT_PATH", str(tmp_path / "vault"))
    monkeypatch.delenv("MAX_FILE_BYTES", raising=False)
    monkeypatch.delenv("MCP_MEMORY_PROJECT", raising=False)
    for name in ("_vault", "_link_index", "_sync_supervisor"):
        monkeypatch.setattr(server, name, None)


@contextmanager
def running(
    api_key: str | None = KEY,
    salt: str = SALT,
    supervisor_factory: Callable[[], Any] | None = None,
    base_url: str = "http://testserver",
    **app_kwargs: Any,
) -> Iterator[TestClient]:
    supervisor = FakeSupervisor()
    app = server_remote.create_app(
        api_key,
        salt,
        supervisor_factory=supervisor_factory or (lambda: supervisor),
        **app_kwargs,
    )
    with TestClient(app, base_url=base_url, raise_server_exceptions=False) as client:
        yield client


def assert_no_secrets(response: httpx2.Response) -> None:
    exposed = response.text + repr(response.headers.multi_items())
    assert KEY not in exposed
    assert HASH not in exposed
    assert HASH[:8] not in exposed
    assert "location" not in response.headers


def assert_security_headers(response: httpx2.Response) -> None:
    for name, value in EXPECTED_SECURITY_HEADERS.items():
        assert response.headers.get(name) == value, name
    assert "server" not in response.headers
    assert "x-powered-by" not in response.headers


ODD_SALT = "s@lt with spaces/and:colons"


@pytest.mark.parametrize(
    ("server_salt", "client_salt", "status"),
    [
        ("", "", 200),
        (SALT, SALT, 200),
        (ODD_SALT, ODD_SALT, 200),
        (SALT, "", 404),
        ("", SALT, 404),
        (SALT, SALT + "x", 404),
    ],
    ids=["unsalted", "salted", "odd-salt", "salt-dropped", "salt-added", "changed"],
)
def test_url_from_verify_auth_reaches_mcp_only_with_the_server_salt(
    tarpit_calls: list[float], server_salt: str, client_salt: str, status: int
) -> None:
    url = verify_auth.calculate_mcp_url(KEY, "testserver", False, client_salt)[
        "endpoints"
    ]["mcp"]
    with running(salt=server_salt) as client:
        response = client.post(url, json=INITIALIZE, headers=MCP_HEADERS)
    assert response.status_code == status
    assert ('"ObsidianMCP"' in response.text) is (status == 200)
    # A wrong salt is a wrong hash: tarpitted for the full, unpatched duration.
    assert tarpit_calls == ([] if status == 200 else [30.0])


@pytest.mark.parametrize(
    ("path", "tarpitted"),
    [
        (f"/app/wrong-key-0123456789/{HASH}/mcp", True),
        (f"/app/{KEY}/{'0' * 64}/mcp", True),  # right key, wrong hash
        (f"/app/{KEY}/{HASH[:-1]}/mcp", True),  # truncated hash
        (f"/app/{KEY}/{HASH.upper()}/mcp", True),  # hash is case-sensitive
        (f"/app/{HASH}/{KEY}/mcp", True),  # swapped
        (f"/app/{KEY}/mcp", True),  # right key without hash
        (f"/app/{KEY}", True),
        (f"/app/{KEY}/", True),
        (f"/app/{KEY}/{HASH}", True),  # prefix only: no trailing-slash redirect
        ("/app/", True),
        ("/app/health/", True),  # no redirect to /app/health
        ("/mcp", False),  # the unauthenticated endpoint does not exist with a key
        ("/", False),
        (f"/app/{KEY}/{HASH}/mcp/", False),  # inner 404, no redirect
        (f"/app/{KEY}/{HASH}/unknown", False),
    ],
)
@pytest.mark.parametrize("init_fails", [False, True])
def test_unknown_paths_404_without_leaking_secrets(
    monkeypatch: pytest.MonkeyPatch,
    tarpit_calls: list[float],
    path: str,
    tarpitted: bool,
    init_fails: bool,
) -> None:
    init_calls: list[int] = []

    def initialize() -> None:
        init_calls.append(1)
        if init_fails:
            raise RuntimeError("vault unavailable")

    monkeypatch.setattr(server, "initialize_services", initialize)
    # Only a request carrying the right key and hash reaches the services.
    authenticated = path.startswith(f"/app/{KEY}/{HASH}/")
    with running() as client:
        response = client.post(path, json=INITIALIZE, headers=MCP_HEADERS)
    assert response.status_code == (503 if authenticated and init_fails else 404)
    assert_no_secrets(response)
    assert tarpit_calls == ([30.0] if tarpitted else [])
    assert bool(init_calls) is authenticated
    if tarpitted:
        assert response.content == b""


def test_tarpit_really_sleeps_for_thirty_seconds() -> None:
    # The recorder above proves the call and its argument; this proves what is
    # being called, so a no-op sleep or a shorter delay cannot pass the suite.
    assert REAL_SLEEP is asyncio.sleep
    assert server_remote.TARPIT_SECONDS == 30.0


@pytest.mark.parametrize(
    ("factory", "expected_sync"),
    [
        *[
            (lambda state=state: FakeSupervisor(state), state)
            for state in [s.value for s in SyncState]
        ],
        (lambda: FakeSupervisor("<script>"), "unknown"),  # never echo arbitrary text
        (_invalid_sync_config, "failed"),
    ],
)
def test_health_is_public_and_reports_only_allowed_fields(
    factory: Callable[[], Any], expected_sync: str
) -> None:
    with running(supervisor_factory=factory) as client:
        response = client.get("/app/health")
    assert response.status_code == 200
    assert response.json() == {
        "status": "healthy",
        "initialized": False,
        "version": server_remote.__version__,
        "server": "ObsidianMCP",
        "sync": expected_sync,
    }
    assert_security_headers(response)


def test_security_headers_on_every_response_class() -> None:
    supervisor = FakeSupervisor()
    app = server_remote.create_app(KEY, SALT, supervisor_factory=lambda: supervisor)

    @app.get(f"/app/{KEY}/boom")
    async def boom() -> None:
        raise RuntimeError("internal detail")

    requests = [
        ("GET", "/app/health", 200),
        ("POST", MCP_PATH, 200),
        ("POST", "/app/nope/nope/mcp", 404),  # outer, tarpitted
        ("POST", f"/app/{KEY}/{HASH}/nope", 404),  # inner
        ("GET", MCP_PATH, 405),  # stateless MCP has no GET stream
        ("POST", "/app/health", 405),
        ("GET", f"/app/{KEY}/boom", 500),
    ]
    with TestClient(app, raise_server_exceptions=False) as client:
        for method, path, status in requests:
            response = client.request(
                method, path, json=INITIALIZE, headers=MCP_HEADERS
            )
            assert response.status_code == status, path
            assert_security_headers(response)
            if status == 500:
                assert "internal detail" not in response.text


def test_lazy_init_runs_once_under_concurrent_first_requests(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[int] = []
    lock = threading.Lock()

    def slow_init() -> None:
        with lock:
            calls.append(threading.get_ident())
        time.sleep(0.1)

    monkeypatch.setattr(server, "initialize_services", slow_init)
    app = server_remote.create_app(KEY, SALT, supervisor_factory=FakeSupervisor)

    async def scenario() -> tuple[bool, list[int], bool]:
        transport = httpx2.ASGITransport(app=app)
        async with (
            app.router.lifespan_context(app),
            httpx2.AsyncClient(transport=transport, base_url="http://t") as client,
        ):
            before = (await client.get("/app/health")).json()["initialized"]
            responses = await asyncio.gather(
                *[
                    client.post(MCP_PATH, json=INITIALIZE, headers=MCP_HEADERS)
                    for _ in range(8)
                ]
            )
            after = (await client.get("/app/health")).json()["initialized"]
        return before, [r.status_code for r in responses], after

    before, statuses, after = asyncio.run(scenario())
    assert before is False
    assert statuses == [200] * 8
    assert len(calls) == 1
    assert after is True


def test_failed_init_returns_503_and_retries(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    vault.write_text("not a directory")
    with running() as client:
        failed = client.post(MCP_PATH, json=INITIALIZE, headers=MCP_HEADERS)
        health = client.get("/app/health").json()
        vault.unlink()
        recovered = client.post(MCP_PATH, json=INITIALIZE, headers=MCP_HEADERS)
    assert failed.status_code == 503
    assert failed.content == b""
    assert_security_headers(failed)
    assert health["initialized"] is False
    assert recovered.status_code == 200
    assert vault.is_dir()


# create_app() gets HOST as main() normalized it; other spellings: see the main tests.
@pytest.mark.parametrize("host", ["127.0.0.1", "127.8.9.10", "::1", "localhost"])
def test_no_key_serves_unauthenticated_mcp_on_loopback(
    caplog: pytest.LogCaptureFixture, tarpit_calls: list[float], host: str
) -> None:
    with caplog.at_level(logging.WARNING), running(api_key=None, host=host) as client:
        mcp = client.post("/mcp", json=INITIALIZE, headers=MCP_HEADERS)
        health = client.get("/app/health")
        missing = client.post("/app/nope/nope/mcp")
    assert mcp.status_code == 200
    assert '"ObsidianMCP"' in mcp.text
    assert health.json()["sync"] == "running"
    assert_security_headers(mcp)
    assert missing.status_code == 404
    assert tarpit_calls == []  # nothing to brute-force, so no tarpit
    assert "UNAUTHENTICATED" in caplog.text


@pytest.mark.parametrize(
    ("api_key", "app_kwargs"),
    [
        (None, {}),  # the default bind (HOST unset) is all interfaces
        (None, {"host": "0.0.0.0"}),
        ("", {"host": "0.0.0.0"}),  # MCP_API_KEY= (empty) means no key
        (None, {"host": "::"}),
        (None, {"host": "192.168.1.10"}),
        (None, {"host": "example.com"}),
        (None, {"host": ""}),
        # Loopback in theory, but deliberately refused: whether the mapped form is
        # reachable depends on dual-stack settings, and a zone id is never needed.
        (None, {"host": "::ffff:127.0.0.1"}),
        (None, {"host": "::1%lo0"}),
        # The check takes HOST exactly as it will be bound (main() normalizes it
        # once): a spelling uvicorn could not bind is never loopback.
        (None, {"host": "[::1]"}),
        (None, {"host": "[[::1]]"}),
        (None, {"host": " 127.0.0.1"}),
    ],
    ids=[
        "default",
        "any-v4",
        "empty-key",
        "any-v6",
        "lan",
        "hostname",
        "empty-host",
        "v4-mapped",
        "zone-id",
        "brackets-not-normalized",
        "double-brackets",
        "whitespace-not-normalized",
    ],
)
def test_no_key_refuses_a_non_loopback_bind(
    api_key: str | None, app_kwargs: dict[str, str]
) -> None:
    with pytest.raises(SystemExit) as exc:
        server_remote.create_app(api_key, SALT, **app_kwargs)
    message = str(exc.value.code)
    assert message.startswith("Refusing to start: MCP_API_KEY is not set")
    # It names what to set: a key, or a loopback HOST.
    assert "Set MCP_API_KEY" in message and "HOST=127.0.0.1" in message


@pytest.mark.parametrize("init_fails", [False, True], ids=["init-ok", "init-fails"])
@pytest.mark.parametrize(
    ("api_key", "headers", "rejected"),
    [
        (None, {"Host": "127.0.0.1:8080"}, None),
        (None, {"Host": "localhost:8080", "Origin": "http://localhost:3000"}, None),
        (None, {"Host": "attacker.example"}, 421),  # DNS rebinding
        (None, {"Host": "127.0.0.1:8080", "Origin": "https://attacker.example"}, 403),
        (None, {"Host": "127.0.0.1:8080", "Origin": "null"}, 403),  # sandboxed page
        # A keyed server behind a local reverse proxy keeps the public Host header.
        (KEY, {"Host": "mcp.example.com", "Origin": "https://mcp.example.com"}, None),
    ],
    ids=[
        "loopback-host",
        "loopback-origin",
        "rebound-host",
        "foreign-origin",
        "null-origin",
        "keyed",
    ],
)
def test_host_origin_guard_only_without_key_and_before_initialization(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    api_key: str | None,
    headers: dict[str, str],
    rejected: int | None,
    init_fails: bool,
) -> None:
    vault = tmp_path / "vault"  # VAULT_PATH (see _isolated)
    if init_fails:
        vault.write_text("not a directory")
    init_calls: list[int] = []
    real_initialize = server.initialize_services

    def counting_initialize() -> None:
        init_calls.append(1)
        real_initialize()

    monkeypatch.setattr(server, "initialize_services", counting_initialize)
    path = MCP_PATH if api_key else "/mcp"
    # The ASGI server address is loopback, as it is for any keyless bind.
    with running(
        api_key=api_key, host="127.0.0.1", base_url="http://127.0.0.1:8080"
    ) as client:
        response = client.post(
            path, json=INITIALIZE, headers={**MCP_HEADERS, **headers}
        )
        health = client.get("/app/health", headers=headers)
    # A rejected request gets the same answer whether or not initialization would
    # work, and never triggers it (no retry, no error log, no vault directory).
    # Keyed mode keeps its order: authenticated requests initialize, 503 on failure.
    assert response.status_code == (rejected or (503 if init_fails else 200))
    assert health.status_code == (rejected or 200)
    assert init_calls == ([] if rejected else [1])
    assert vault.is_dir() is (rejected is None and not init_fails)
    assert_security_headers(response)
    assert_security_headers(health)


@pytest.mark.parametrize(
    ("api_key", "outcome"),
    [
        ("bad/key-0123456789", "exit"),
        ("has space-0123456789", "exit"),
        ("dots.key.0123456789", "exit"),
        ("semi;colon0123456789", "exit"),
        ("pct%2e%2e0123456789", "exit"),
        ("newline-0123456789\n", "exit"),
        ("unicodeé٣-0123456789", "exit"),  # str.isalnum() accepts these
        ("fullwidth１２-0123456789", "exit"),
        ("---___", "exit"),
        ("short-key", "warn"),
        (KEY, "ok"),
    ],
    ids=[
        "slash",
        "space",
        "dots",
        "semicolon",
        "percent",
        "trailing-newline",
        "non-ascii-letter-and-digit",
        "fullwidth-digits",
        "no-alnum",
        "short",
        "valid",
    ],
)
def test_api_key_validation(
    caplog: pytest.LogCaptureFixture, api_key: str, outcome: str
) -> None:
    with caplog.at_level(logging.INFO, logger=server_remote.logger.name):
        if outcome == "exit":
            with pytest.raises(SystemExit) as exc:
                server_remote.create_app(api_key, SALT)
            # SystemExit(message): printed to stderr, exit status 1; never the key.
            message = str(exc.value.code)
            assert "MCP_API_KEY" in message and "invalid characters" in message
            assert api_key.strip() not in message
        else:
            assert isinstance(server_remote.create_app(api_key, SALT), FastAPI)
    assert ("too short" in caplog.text) is (outcome == "warn")
    assert api_key not in caplog.text


def test_lifespan_starts_and_stops_supervisor() -> None:
    supervisor = FakeSupervisor("bootstrapping")
    app = server_remote.create_app(KEY, SALT, supervisor_factory=lambda: supervisor)
    with TestClient(app) as client:
        assert (supervisor.started, supervisor.stopped) == (1, 0)
        assert client.get("/app/health").json()["sync"] == "bootstrapping"
        # MCP is served while sync is still bootstrapping
        response = client.post(MCP_PATH, json=INITIALIZE, headers=MCP_HEADERS)
        assert response.status_code == 200
    assert (supervisor.started, supervisor.stopped) == (1, 1)


def test_no_asgi_app_is_built_at_import() -> None:
    # A module-level app would let `uvicorn src.server_remote:app --host 0.0.0.0`
    # serve without the bind check; main() is the only start path.
    assert not [
        name
        for name, value in vars(server_remote).items()
        if isinstance(value, Starlette)
    ]


_SERVER_ENV = (
    "MCP_API_KEY",
    "MD5_SALT",
    "MCP_MEMORY_TOKEN",
    "MCP_MEMORY_ACCESS",
    "MCP_MEMORY_PROJECT",
    "MCP_MAX_REQUEST_BYTES",
    "HOST",
    "PORT",
)


@pytest.mark.parametrize(
    ("env", "host", "port"),
    [
        ({"MCP_API_KEY": KEY, "MD5_SALT": SALT}, "0.0.0.0", 8080),
        ({"MCP_MEMORY_TOKEN": MEMORY_TOKEN}, "0.0.0.0", 8080),
        ({"MCP_API_KEY": KEY, "HOST": "", "PORT": "9001"}, "0.0.0.0", 9001),
        ({"HOST": "127.0.0.1"}, "127.0.0.1", 8080),  # keyless on loopback
        # HOST is normalized once (trimmed, lower case, one pair of IPv6 brackets
        # dropped), and that one value is checked, test-bound, logged and bound.
        ({"HOST": "[::1]"}, "::1", 8080),
        ({"HOST": "LOCALHOST"}, "localhost", 8080),
        ({"HOST": " 127.0.0.1 ", "PORT": " 9002 "}, "127.0.0.1", 9002),
        ({"HOST": "\t[::1]\n"}, "::1", 8080),
        ({"MCP_API_KEY": KEY, "HOST": "[::]"}, "::", 8080),
    ],
    ids=[
        "keyed-defaults",
        "memory-only",
        "empty-host-means-default",
        "keyless-loopback",
        "keyless-bracketed-v6",
        "keyless-uppercase",
        "keyless-padded",
        "keyless-padded-bracketed-v6",
        "keyed-bracketed-v6",
    ],
)
def test_main_builds_the_app_from_env_and_never_logs_secrets(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    env: dict[str, str],
    host: str,
    port: int,
) -> None:
    for name in _SERVER_ENV:
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    events: list[tuple[Any, ...]] = []
    monkeypatch.setattr(
        server_remote, "_check_bindable", lambda h, p: events.append(("check", h, p))
    )
    monkeypatch.setattr(
        uvicorn, "run", lambda app, **kw: events.append(("run", app, kw))
    )
    caplog.set_level(logging.INFO)
    server_remote.main()
    [check, (_, app, kwargs)] = events
    assert check == ("check", host, port)  # test-bound before uvicorn starts
    assert isinstance(app, FastAPI)
    assert (kwargs["host"], kwargs["port"]) == (host, port)
    assert kwargs["access_log"] is False
    # Logged URLs are well-formed, IPv6 literals in brackets.
    base = f"http://[{host}]:{port}" if ":" in host else f"http://{host}:{port}"
    assert f"{base}/app/health" in caplog.text
    assert f"{base}/{'mcp' if 'MCP_API_KEY' not in env else 'app/'}" in caplog.text
    assert KEY not in caplog.text
    assert HASH not in caplog.text
    assert MEMORY_TOKEN not in caplog.text
    if "MCP_MEMORY_TOKEN" in env:
        assert "UNAUTHENTICATED" not in caplog.text


@pytest.fixture
def held_port() -> Iterator[int]:
    """A port that a socket of this test holds open (listening) on 127.0.0.1."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen()
        yield sock.getsockname()[1]


def test_bind_check_leaves_no_socket_open(held_port: int) -> None:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        free = probe.getsockname()[1]
    server_remote._check_bindable("127.0.0.1", free)
    with socket.socket() as again:
        again.bind(("127.0.0.1", free))  # nothing of the check is still bound
    # Where localhost resolves to ::1 before 127.0.0.1 (macOS does), ::1 binds
    # first and must be released when 127.0.0.1 then fails.
    with pytest.raises(SystemExit) as exc:
        server_remote._check_bindable("localhost", held_port)
    assert str(exc.value.code).startswith(
        f"Cannot listen on HOST='localhost' PORT={held_port}: "
    )
    resolved = [info[4][0] for info in socket.getaddrinfo("localhost", held_port)]
    if "::1" in resolved:
        with socket.socket(socket.AF_INET6) as again:
            again.bind(("::1", held_port))


@pytest.mark.parametrize(
    ("env", "expected"),
    [
        ({}, "MCP_API_KEY is not set and HOST='0.0.0.0'"),  # the image's defaults
        ({"HOST": "10.1.2.3"}, "HOST='10.1.2.3' is not a loopback address"),
        ({"MCP_API_KEY": "bad/key-0123456789abcdef"}, "invalid characters"),
        # Normalized once: "[[::1]]" becomes "[::1]", which is not loopback.
        ({"HOST": "[[::1]]"}, "HOST='[::1]' is not a loopback address"),
        ({"PORT": "eighty"}, "PORT must be an integer from 1 to 65535, got 'eighty'"),
        ({"PORT": "65536"}, "PORT must be an integer from 1 to 65535, got '65536'"),
        ({"PORT": "0"}, "PORT must be an integer from 1 to 65535, got '0'"),
        (
            {"MCP_API_KEY": KEY, "HOST": "127.0.0.1", "PORT": "{held_port}"},
            "Cannot listen on HOST='127.0.0.1' PORT={held_port}: ",
        ),
        (
            {"MCP_API_KEY": KEY, "HOST": "a" * 64 + ".example"},  # label > 63
            "Cannot listen on HOST='" + "a" * 64 + ".example' PORT=8080: ",
        ),
    ],
    ids=[
        "no-key-default-host",
        "no-key-lan",
        "bad-key",
        "double-brackets",
        "port-not-a-number",
        "port-too-high",
        "port-zero",
        "port-in-use",
        "label-too-long",
    ],
)
def test_entry_point_refuses_to_start(
    tmp_path: Path, held_port: int, env: dict[str, str], expected: str
) -> None:
    env = {name: value.format(held_port=held_port) for name, value in env.items()}
    expected = expected.format(held_port=held_port)
    # Every server variable is set (empty means unset), so no .env file can fill
    # one in; the module comes from this checkout.
    child_env = {
        **{k: v for k, v in os.environ.items() if k not in _SERVER_ENV},
        **dict.fromkeys(_SERVER_ENV, ""),
        **env,
        "PYTHONPATH": str(Path(__file__).parent.parent),
    }
    result = subprocess.run(
        [sys.executable, "-m", "src.server_remote"],
        cwd=tmp_path,
        env=child_env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 1
    assert expected in result.stderr
    assert "Traceback" not in result.stderr
    if env.get("MCP_API_KEY"):
        assert env["MCP_API_KEY"] not in result.stderr


class UvicornAccessLog:
    """Logs each request exactly as uvicorn's HTTP protocols do (`--access-log`)."""

    last_target = ""  # the raw request target uvicorn prints

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_and_log(message: Any) -> None:
            if message["type"] == "http.response.start":
                target = get_path_with_query_string(scope)  # raw, still encoded
                UvicornAccessLog.last_target = target
                logging.getLogger("uvicorn.access").info(
                    '%s - "%s %s HTTP/%s" %d',
                    get_client_addr(scope),
                    scope["method"],
                    target,
                    scope["http_version"],
                    message["status"],
                )
            await send(message)

        await self.app(scope, receive, send_and_log)


def _encoded(text: str, upper: bool = False, times: int = 1) -> str:
    encoded = "".join(f"%{b:02X}" if upper else f"%{b:02x}" for b in text.encode())
    for _ in range(times - 1):
        encoded = encoded.replace("%", "%25")  # "%74" -> "%2574"
    return encoded


def _runs(secret: str, length: int = 12) -> set[str]:
    folded = secret.casefold()
    return {folded[i : i + length] for i in range(len(folded) - length + 1)}


SECRET_RUNS = _runs(KEY) | _runs(HASH)
NEAR_KEY, NEAR_HASH = KEY[:-1], HASH[:-1]
R = "[REDACTED]"


@pytest.mark.parametrize(
    ("path", "status", "logged"),
    [
        (MCP_PATH, 200, R),
        (f"/app/%74{KEY[1:]}/{HASH}/mcp", 200, R),  # 1 char encoded
        (f"/app/{_encoded(KEY)}/{HASH}/mcp", 200, R),
        (f"/app/{KEY}/{_encoded(HASH, upper=True)}/mcp", 200, R),
        (f"/app%2F{KEY}%2f{HASH}/mcp", 200, R),  # encoded slashes
        (f"/%61pp/{KEY}/{HASH}/mcp", 200, R),  # encoded "app"
        # Double-encoded: 200 only because TestClient decodes the path twice (httpx's
        # URL.path, then unquote); uvicorn decodes once, so a real server says 404.
        (f"/%2561pp/{_encoded(KEY, times=2)}/{_encoded(HASH, times=2)}/mcp", 200, R),
        (f"/app%252F{KEY}%252F{HASH}/mcp", 200, R),
        (f"/app/{KEY}/{HASH.upper()}/mcp", 404, R),
        (f"/app/{KEY.upper()}/{HASH}/mcp", 404, R),
        (f"/app/{NEAR_KEY}/{HASH}/mcp", 404, R),
        (f"/app/{KEY}/{NEAR_HASH}/mcp", 404, R),  # 63 characters
        (f"/app/{KEY}/{'0' * 64}/mcp", 404, R),
        (f"/app/{KEY}/{HASH}", 404, R),
        (f"/app/health'{NEAR_KEY}/{NEAR_HASH}", 404, R),
        (f'/app/health"{NEAR_KEY}', 404, R),
        (f"/app;{NEAR_KEY}/{NEAR_HASH}", 404, R),
        (f"/app%5C{NEAR_KEY}%5C{NEAR_HASH}", 404, R),
        (f"/?k={NEAR_KEY}", 404, R),
        (f"/app/health?x={KEY}", 405, R),
        ("/app/health/", 404, R),
        ("/app/health", 405, "/app/health"),  # the one target that stays readable
    ],
    ids=[
        "exact",
        "key_partly_encoded",
        "key_fully_encoded",
        "hash_encoded_upper_hex",
        "slashes_encoded",
        "app_encoded",
        "double_encoded",
        "slashes_double_encoded",
        "hash_uppercase",
        "key_uppercase",
        "key_truncated",
        "hash_63_chars",
        "hash_wrong",
        "prefix_only",
        "health_quote",
        "health_double_quote",
        "semicolon",
        "backslash_encoded",
        "query",
        "health_query",
        "health_slash",
        "health",
    ],
)
def test_key_and_hash_never_logged(
    caplog: pytest.LogCaptureFixture, path: str, status: int, logged: str
) -> None:
    caplog.set_level(logging.INFO)
    caplog.set_level(TRACE_LOG_LEVEL, logger="uvicorn.asgi")  # --log-level trace
    supervisor = FakeSupervisor()
    app = server_remote.create_app(KEY, SALT, supervisor_factory=lambda: supervisor)
    # uvicorn's own wrapping: MessageLoggerMiddleware at --log-level trace logs the
    # scope (path and raw_path bytes); the protocol writes the access line.
    traced = MessageLoggerMiddleware(UvicornAccessLog(app))  # type: ignore[arg-type]
    with TestClient(traced, raise_server_exceptions=False) as client:
        response = client.post(path, json=INITIALIZE, headers=MCP_HEADERS)
        try:
            raise RuntimeError(f"failed on {MCP_PATH}")
        except RuntimeError:
            logging.getLogger("uvicorn.error").exception("Exception in ASGI app")
        error_log = logging.getLogger("uvicorn.error")
        # uvicorn's websocket protocols log the target on this logger
        target = UvicornAccessLog.last_target
        error_log.info('%s - "WebSocket %s" 403', "testclient:50000", target)
        error_log.warning("%(path)s", {"path": MCP_PATH})  # mapping args
        error_log.warning("%s%s", KEY[:4], KEY[4:])  # split across args: flattened
    # uvicorn's own formatters (LOGGING_CONFIG); AccessFormatter unpacks record.args
    access = AccessFormatter('%(client_addr)s - "%(request_line)s" %(status_code)s')
    default = DefaultFormatter("%(levelprefix)s %(message)s", use_colors=False)
    server_side: dict[str, list[str]] = {}
    for record in caplog.records:
        if not record.name.startswith("httpx"):
            formatter = access if record.name == "uvicorn.access" else default
            server_side.setdefault(record.name, []).append(formatter.format(record))
    assert response.status_code == status
    # the capture is live for every uvicorn logger that can carry the path
    assert {"uvicorn.access", "uvicorn.asgi", "uvicorn.error"} <= server_side.keys()
    phrase = HTTPStatus(status).phrase
    assert server_side["uvicorn.access"] == [
        f'testclient:50000 - "POST {logged} HTTP/1.1" {status} {phrase}'
    ]
    assert f'testclient:50000 - "WebSocket {logged}" 403' in "\n".join(
        server_side["uvicorn.error"]
    )
    # in any encoding or case, and for near-misses: no 12-character run of either
    for message in [m for messages in server_side.values() for m in messages]:
        forms = [message]
        for _ in range(3):
            forms.append(urllib.parse.unquote(forms[-1]))
        for form in forms:
            folded = form.casefold()
            assert not [run for run in SECRET_RUNS if run in folded], form


@contextmanager
def late_fastmcp_handler(monkeypatch: pytest.MonkeyPatch) -> Iterator[io.StringIO]:
    """A handler added after startup to FastMCP's logger, which does not propagate."""
    fastmcp_logger = logging.getLogger("fastmcp")
    monkeypatch.setattr(fastmcp_logger, "propagate", False)
    stream = io.StringIO()
    late = logging.StreamHandler(stream)
    late.setFormatter(logging.Formatter("%(name)s %(message)s"))
    fastmcp_logger.addHandler(late)
    try:
        yield stream
    finally:
        fastmcp_logger.removeHandler(late)


@pytest.mark.parametrize("name", ["fastmcp", "fastmcp.server.http"])
def test_records_on_any_logger_and_late_handlers_are_redacted(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], name: str
) -> None:
    server_remote.create_app(KEY, SALT, supervisor_factory=FakeSupervisor)
    log = logging.getLogger(name)
    with late_fastmcp_handler(monkeypatch) as stream:
        log.warning("request for %s", MCP_PATH)
        log.warning("raw %s", MCP_PATH.encode())
        log.warning(f"inline {MCP_PATH}")
        log.warning("%r", {"path": _encoded(MCP_PATH)})
        try:
            raise RuntimeError(f"failed on {MCP_PATH}")
        except RuntimeError:
            log.exception("handler crashed")
    late_text = stream.getvalue()
    assert late_text.count(R) >= 5, late_text
    assert "handler crashed" in late_text
    # FastMCP's own handlers (Rich) write to stderr.
    for form in (late_text, capsys.readouterr().err):
        folded = form.casefold()
        assert not [run for run in SECRET_RUNS if run in folded], form


def test_redaction_failure_drops_the_record_content(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server_remote.create_app(KEY, SALT, supervisor_factory=FakeSupervisor)

    def broken(record: logging.LogRecord) -> bool:
        raise RuntimeError("filter bug")

    monkeypatch.setattr(server_remote._redacting_filter, "filter", broken)
    with late_fastmcp_handler(monkeypatch) as stream:
        try:
            raise RuntimeError(f"failed on {MCP_PATH}")
        except RuntimeError:
            logging.getLogger("fastmcp").exception("request for %s", MCP_PATH)
    assert stream.getvalue() == "fastmcp [log record dropped: redaction failed]\n"


STACK_HEADER = "Stack (most recent call last):\n"


class _Unprintable:
    def __str__(self) -> str:
        raise RuntimeError("no text")


def _with_stack(log: logging.Logger) -> None:
    # Logger._log hands stack_info to the record factory; build it the same way.
    stack = f'{STACK_HEADER}  File "{MCP_PATH}", line 1'
    factory = logging.getLogRecordFactory()
    log.handle(
        factory(log.name, logging.WARNING, __file__, 1, "stack", (), None, None, stack)
    )


SCOPE_LIKE = {"type": "http", "path": f"/app/{NEAR_KEY}", "headers": [(b"a", b"b")]}


@pytest.mark.parametrize(
    ("emit", "expected"),
    [
        (
            lambda log: log.warning("payload %s", {"path": ["a", "b"]}),
            "payload {'path': ['a', 'b']}",
        ),
        (
            lambda log: log.warning(
                '%s - "%s %s HTTP/%s" %d', "c:1", "GET", ["x"], "1.1", 200
            ),
            'c:1 - "GET [REDACTED] HTTP/1.1" 200',
        ),
        (
            lambda log: log.warning("moved %(path)s", {"path": "notes/a.md"}),
            "moved notes/a.md",
        ),
        (
            lambda log: log.warning("%s %s", "payload", {"path": "notes/a.md"}),
            "payload {'path': 'notes/a.md'}",
        ),
        (
            lambda log: log.warning("moved %(path)s", {"path": MCP_PATH}),
            "moved /app/[REDACTED]/[REDACTED]/mcp",
        ),
        (
            lambda log: log.warning("%s %s", "payload", {"path": MCP_PATH}),
            "payload {'path': '/app/[REDACTED]/[REDACTED]/mcp'}",
        ),
        (
            lambda log: log.warning("%s %s", "scope", SCOPE_LIKE),
            "scope {'type': 'http', 'path': '[REDACTED]', 'headers': '[REDACTED]'}",
        ),
        (lambda log: log.warning(_Unprintable()), "<unprintable _Unprintable>"),
        (
            _with_stack,
            "stack\n"
            + STACK_HEADER
            + '  File "/app/[REDACTED]/[REDACTED]/mcp", line 1',
        ),
    ],
    ids=[
        "unhashable-in-mapping",
        "unhashable-request-target",
        "path-without-secret",
        "path-without-secret-in-tuple",
        "path-with-secret",
        "path-with-secret-in-tuple",
        "asgi-scope-still-allowlisted",
        "unprintable-msg",
        "stack-info",
    ],
)
def test_redaction_is_total_and_masks_only_secrets(
    monkeypatch: pytest.MonkeyPatch,
    emit: Callable[[logging.Logger], None],
    expected: str,
) -> None:
    server_remote.create_app(KEY, SALT, supervisor_factory=FakeSupervisor)
    with late_fastmcp_handler(monkeypatch) as stream:
        emit(logging.getLogger("fastmcp"))
    assert stream.getvalue() == f"fastmcp {expected}\n"


@pytest.mark.parametrize(
    ("api_key", "redacted"),
    [("info", False), ("abcdefg", False), ("abcdefgh", True), (KEY, True)],
    ids=["4-chars", "7-chars", "8-chars", "normal"],
)
def test_keys_shorter_than_eight_characters_are_not_redacted(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    api_key: str,
    redacted: bool,
) -> None:
    # Masking a 4-character key would mangle every line that contains the word.
    with caplog.at_level(logging.WARNING, logger=server_remote.logger.name):
        server_remote.create_app(api_key, SALT, supervisor_factory=FakeSupervisor)
    with late_fastmcp_handler(monkeypatch) as stream:
        logging.getLogger("fastmcp").warning("info: key %s", api_key)
    shown = R if redacted else api_key
    assert stream.getvalue() == f"fastmcp info: key {shown}\n"
    assert ("not redacted from logs" in caplog.text) is (not redacted)


def test_service_accessors_are_lazy_singletons(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    (tmp_path / "vault").mkdir()
    monkeypatch.setenv("MAX_FILE_BYTES", "1234")
    vault = server.get_vault()
    index = server.get_link_index()
    supervisor = server.get_sync_supervisor()
    assert server.get_vault() is vault
    assert server.get_link_index() is index
    assert server.get_sync_supervisor() is supervisor
    assert vault._max_file_bytes == 1234
    assert index._max_file_size == 1234


@pytest.mark.parametrize(
    ("env", "error"),
    [
        ({"VAULT_PATH": ""}, RuntimeError),
        ({"MAX_FILE_BYTES": "lots"}, ValueError),
        ({"MAX_FILE_BYTES": "0"}, ValueError),
    ],
)
def test_initialize_services_rejects_bad_config(
    monkeypatch: pytest.MonkeyPatch, env: dict[str, str], error: type[Exception]
) -> None:
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    with pytest.raises(error):
        server.initialize_services()


@pytest.mark.parametrize("key", [None, KEY])
def test_memory_token_exposes_only_memory_tools(key: str | None) -> None:
    headers = {**MCP_HEADERS, "Authorization": f"bEaReR {MEMORY_TOKEN}"}
    tools = {"jsonrpc": "2.0", "method": "tools/list", "params": {}, "id": 7}
    with running(api_key=key, memory_token=MEMORY_TOKEN) as client:
        assert client.get("/app/health").json()["initialized"] is False
        auth = client.post("/mcp", headers=headers, json=INITIALIZE)
        assert auth.status_code == 200
        assert client.get("/app/health").json()["initialized"] is True
        limited = client.post("/mcp", headers=headers, json=tools)
        full = client.post(MCP_PATH, headers=MCP_HEADERS, json=tools)
        missing = client.post("/mcp/", headers=headers, json=INITIALIZE)
    assert limited.status_code == 200
    assert "recall_memories" in limited.text
    assert "read_note" not in limited.text
    assert "add_memory" not in limited.text
    assert full.status_code == (200 if key else 404)
    assert ("read_note" in full.text) == bool(key)
    assert missing.status_code == 404
    for response in (auth, limited, full, missing):
        assert MEMORY_TOKEN not in response.text
        assert_security_headers(response)
        assert_no_secrets(response)


@pytest.mark.parametrize(
    "authorization",
    [
        [],
        ["Basic " + MEMORY_TOKEN],
        ["Bearer " + MEMORY_TOKEN.swapcase()],
        ["Bearer " + MEMORY_TOKEN, "Bearer " + MEMORY_TOKEN],
        ["Bearer " + MEMORY_TOKEN + ",Bearer " + MEMORY_TOKEN],
        ["Bearer " + KEY],
    ],
)
def test_memory_token_rejected_before_body_and_initialization(
    authorization: list[str], tmp_path: Path
) -> None:
    with running(
        api_key=None,
        memory_token=MEMORY_TOKEN,
        host="127.0.0.1",
        max_request_bytes=1,
    ) as client:
        headers = [("Authorization", value) for value in authorization]
        rejected = client.post("/mcp", json=INITIALIZE, headers=headers)
        assert rejected.status_code == 401
        assert rejected.headers["www-authenticate"] == "Bearer"
        assert rejected.content == b""
        assert_security_headers(rejected)
        assert client.get("/app/health").json()["initialized"] is False
    assert not (tmp_path / "vault").exists()


@pytest.mark.parametrize(
    "token", ["a" * 31, "x" * 257, "é" * 40, "-" * 32, MEMORY_TOKEN + "\n", HASH]
)
def test_invalid_memory_credentials_are_never_echoed(
    token: str, caplog: pytest.LogCaptureFixture
) -> None:
    with pytest.raises(SystemExit) as exc:
        server_remote.create_app(KEY, SALT, memory_token=token)
    assert "MCP_MEMORY_TOKEN" in str(exc.value)
    assert token.strip() not in str(exc.value) + caplog.text


def test_memory_token_must_be_independent() -> None:
    with pytest.raises(SystemExit, match="MCP_MEMORY_TOKEN"):
        server_remote.create_app(MEMORY_TOKEN, memory_token=MEMORY_TOKEN)
    with pytest.raises(SystemExit, match="MCP_MEMORY_ACCESS"):
        server_remote.create_app(None, memory_token=MEMORY_TOKEN, memory_access="all")


def test_memory_token_redacted_on_every_logger(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server_remote.create_app(None, memory_token=MEMORY_TOKEN)
    with late_fastmcp_handler(monkeypatch) as stream:
        logging.getLogger("fastmcp").warning("Bearer %s", MEMORY_TOKEN)
    assert stream.getvalue() == "fastmcp Bearer [REDACTED]\n"


@pytest.mark.parametrize("length", ["0", "-5", "not-a-number"])
def test_bad_request_limit_refused_at_startup(
    monkeypatch: pytest.MonkeyPatch, length: str
) -> None:
    monkeypatch.setenv("MCP_MAX_REQUEST_BYTES", length)
    with pytest.raises(SystemExit, match="MCP_MAX_REQUEST_BYTES"):
        server_remote.main()


@pytest.mark.parametrize("use_token", [True, False])
def test_content_length_limit_before_initialization(use_token: bool) -> None:
    headers = dict(MCP_HEADERS)
    if use_token:
        headers["Authorization"] = f"Bearer {MEMORY_TOKEN}"
    with running(memory_token=MEMORY_TOKEN, max_request_bytes=32) as client:
        response = client.post(
            "/mcp" if use_token else MCP_PATH, headers=headers, json=INITIALIZE
        )
        assert response.status_code == 413
        assert_security_headers(response)
        assert client.get("/app/health").json()["initialized"] is False


def test_request_limit_checks_streamed_bytes() -> None:
    app = server_remote.create_app(
        KEY, SALT, supervisor_factory=FakeSupervisor, max_request_bytes=16
    )

    async def chunks() -> AsyncIterator[bytes]:
        yield b"1" * 8
        yield b"2" * 9

    async def scenario() -> None:
        async with (
            app.router.lifespan_context(app),
            httpx2.AsyncClient(
                transport=httpx2.ASGITransport(app=app), base_url="http://t"
            ) as client,
        ):
            response = await client.post(MCP_PATH, content=chunks())
            assert response.status_code == 413
            assert_security_headers(response)
            health = await client.get("/app/health")
            assert health.json()["initialized"] is False

    asyncio.run(scenario())


def test_tarpit_capacity_is_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    app = server_remote.create_app(KEY, SALT, supervisor_factory=FakeSupervisor)
    monkeypatch.setattr(server_remote, "MAX_TARPITS", 1)

    async def scenario() -> None:
        entered, release = asyncio.Event(), asyncio.Event()

        async def wait(seconds: float) -> None:
            entered.set()
            await release.wait()

        monkeypatch.setattr(server_remote, "_sleep", wait)
        async with (
            app.router.lifespan_context(app),
            httpx2.AsyncClient(
                transport=httpx2.ASGITransport(app=app), base_url="http://t"
            ) as client,
        ):
            first = asyncio.create_task(client.get("/app/unknown"))
            try:
                await asyncio.wait_for(entered.wait(), 2)
                second = await asyncio.wait_for(client.get("/app/unknown"), 2)
                assert second.status_code == 404
                assert_security_headers(second)
                assert not first.done()
            finally:
                release.set()
                assert (await first).status_code == 404

    asyncio.run(scenario())


def test_memory_endpoint_rejects_browser_requests() -> None:
    headers = {
        "Authorization": f"Bearer {MEMORY_TOKEN}",
        "Origin": "https://example.org",
        **MCP_HEADERS,
    }
    with running(api_key=None, memory_token=MEMORY_TOKEN) as client:
        response = client.post("/mcp", headers=headers, json=INITIALIZE)
        assert response.status_code == 403
        assert_security_headers(response)
        assert client.get("/app/health").json()["initialized"] is False


def test_memory_invalid_project_refused_without_logging_project(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    invalid = "https://example.org/noncanonical"
    monkeypatch.setenv("MCP_MEMORY_PROJECT", invalid)
    with pytest.raises(SystemExit) as exc:
        server_remote.create_app(None, memory_token=MEMORY_TOKEN)
    assert invalid not in str(exc.value) + caplog.text


def test_body_timeout_precedes_initialization(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(server_remote, "BODY_TIMEOUT_SECONDS", 0.01)
    app = server_remote.create_app(KEY, SALT, supervisor_factory=FakeSupervisor)

    async def delayed() -> AsyncIterator[bytes]:
        await REAL_SLEEP(1)
        yield b"{}"

    async def scenario() -> None:
        async with (
            app.router.lifespan_context(app),
            httpx2.AsyncClient(
                transport=httpx2.ASGITransport(app=app), base_url="http://t"
            ) as client,
        ):
            response = await client.post(MCP_PATH, content=delayed())
            assert response.status_code == 408
            assert_security_headers(response)
            health = await client.get("/app/health")
            assert health.json()["initialized"] is False

    asyncio.run(scenario())


def test_initialization_error_details_withheld(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    detail = "private-note.md"

    def unavailable() -> None:
        raise OSError(detail)

    monkeypatch.setattr(server, "initialize_services", unavailable)
    headers = {**MCP_HEADERS, "Authorization": f"Bearer {MEMORY_TOKEN}"}
    with running(api_key=None, memory_token=MEMORY_TOKEN) as client:
        response = client.post("/mcp", headers=headers, json=INITIALIZE)
    assert response.status_code == 503
    assert detail not in response.text + caplog.text
    assert_security_headers(response)
