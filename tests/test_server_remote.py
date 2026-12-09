"""Tests for src/server_remote.py: path-secret auth, health, headers, lifespan, logs."""

import asyncio
import importlib.util
import logging
import threading
import time
import urllib.parse
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from http import HTTPStatus
from pathlib import Path
from typing import Any

import httpx2
import pytest
from fastapi import FastAPI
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
SALT = "pepper"
HASH = verify_auth.calculate_mcp_url(KEY, "testserver", False, SALT)["api_key_hash"]
MCP_PATH = f"/app/{KEY}/{HASH}/mcp"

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
def _isolated(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(server_remote, "TARPIT_SECONDS", 0)
    monkeypatch.setenv("VAULT_PATH", str(tmp_path / "vault"))
    monkeypatch.delenv("MAX_FILE_BYTES", raising=False)
    for name in ("_vault", "_link_index", "_sync_supervisor"):
        monkeypatch.setattr(server, name, None)


@contextmanager
def running(
    api_key: str | None = KEY,
    salt: str = SALT,
    supervisor_factory: Callable[[], Any] | None = None,
) -> Iterator[TestClient]:
    supervisor = FakeSupervisor()
    app = server_remote.create_app(
        api_key, salt, supervisor_factory=supervisor_factory or (lambda: supervisor)
    )
    with TestClient(app, raise_server_exceptions=False) as client:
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


@pytest.mark.parametrize("salt", ["", SALT, "s@lt with spaces/and:colons"])
def test_url_from_verify_auth_reaches_mcp_endpoint(salt: str) -> None:
    url = verify_auth.calculate_mcp_url(KEY, "testserver", False, salt)["endpoints"][
        "mcp"
    ]
    with running(salt=salt) as client:
        response = client.post(url, json=INITIALIZE, headers=MCP_HEADERS)
    assert response.status_code == 200
    assert '"ObsidianMCP"' in response.text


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
    monkeypatch: pytest.MonkeyPatch, path: str, tarpitted: bool, init_fails: bool
) -> None:
    delay = 0.2
    monkeypatch.setattr(server_remote, "TARPIT_SECONDS", delay)
    init_calls: list[int] = []

    def initialize() -> None:
        init_calls.append(1)
        if init_fails:
            raise RuntimeError("vault unavailable")

    monkeypatch.setattr(server, "initialize_services", initialize)
    # Only a request carrying the right key and hash reaches the services.
    authenticated = path.startswith(f"/app/{KEY}/{HASH}/")
    with running() as client:
        started = time.monotonic()
        response = client.post(path, json=INITIALIZE, headers=MCP_HEADERS)
        elapsed = time.monotonic() - started
    assert response.status_code == (503 if authenticated and init_fails else 404)
    assert_no_secrets(response)
    assert (elapsed >= delay) is tarpitted
    assert bool(init_calls) is authenticated
    if tarpitted:
        assert response.content == b""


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


def test_no_key_falls_back_to_unauthenticated_mcp(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(server_remote, "TARPIT_SECONDS", 30)
    with caplog.at_level(logging.WARNING), running(api_key=None) as client:
        mcp = client.post("/mcp", json=INITIALIZE, headers=MCP_HEADERS)
        health = client.get("/app/health")
        started = time.monotonic()
        missing = client.post("/app/nope/nope/mcp")
        elapsed = time.monotonic() - started
    assert mcp.status_code == 200
    assert '"ObsidianMCP"' in mcp.text
    assert health.json()["sync"] == "running"
    assert_security_headers(mcp)
    assert missing.status_code == 404
    assert elapsed < 5  # nothing to brute-force, so no tarpit
    assert "UNAUTHENTICATED" in caplog.text


@pytest.mark.parametrize(
    ("api_key", "outcome"),
    [
        ("bad/key-0123456789", "exit"),
        ("has space-0123456789", "exit"),
        ("dots.key.0123456789", "exit"),
        ("semi;colon0123456789", "exit"),
        ("pct%2e%2e0123456789", "exit"),
        ("---___", "exit"),
        ("short-key", "warn"),
        (KEY, "ok"),
    ],
)
def test_api_key_validation(
    caplog: pytest.LogCaptureFixture, api_key: str, outcome: str
) -> None:
    with caplog.at_level(logging.INFO, logger=server_remote.logger.name):
        if outcome == "exit":
            with pytest.raises(SystemExit) as exc:
                server_remote.create_app(api_key, SALT)
            assert exc.value.code == 1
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
