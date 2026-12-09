"""
Obsidian MCP Remote Server - exposes HTTP endpoint for remote MCP access
Supports dual-factor path-based authentication: /app/{MCP_API_KEY}/{sha256(MD5_SALT+key)}
Designed to run behind a TLS-terminating gateway; supervises `ob sync` in its lifespan
"""

import asyncio
import hashlib
import logging
import os
import re
import urllib.parse
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager
from typing import Any, Protocol

from dotenv import load_dotenv
from fastapi import FastAPI, Request
from fastapi.responses import Response
from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

# server loads .env/.env.local (without overriding the environment) and configures
# logging on import
from . import server
from ._version import __version__
from .server import mcp
from .services.sync import SyncState

# Load environment variables
load_dotenv(".env.local")
load_dotenv(".env")

logger = logging.getLogger(__name__)

SERVER_NAME = "ObsidianMCP"
HEALTH_PATH = "/app/health"
# Delay before answering a 404 under /app/ (anti-brute-force). Tests patch this.
TARPIT_SECONDS: float = 30.0

SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "X-XSS-Protection": "1; mode=block",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store, no-cache, must-revalidate, private",
    "Content-Security-Policy": "default-src 'none'",
}
_STRIPPED_HEADERS = ("server", "x-powered-by")
_SYNC_STATES = frozenset(state.value for state in SyncState)


class SyncSupervisorLike(Protocol):
    async def start(self) -> None: ...

    async def stop(self) -> None: ...

    def status(self) -> dict[str, Any]: ...


def compute_api_key_hash(api_key: str, md5_salt: str = "") -> str:
    """sha256(MD5_SALT + key) hex, or sha256(key) without a salt (= scripts/verify_auth.py)."""
    hash_input = f"{md5_salt}{api_key}" if md5_salt else api_key
    return hashlib.sha256(hash_input.encode()).hexdigest()


def validate_api_key(api_key: str) -> None:
    """Exit on characters outside [alnum-_] (prevents path tricks); warn on short keys."""
    if not api_key.replace("-", "").replace("_", "").isalnum():
        logger.error(
            "API key contains invalid characters. Use only alphanumeric, dash, and underscore."
        )
        raise SystemExit(1)

    if len(api_key) < 16:
        logger.warning(
            "API key is too short. Consider using a longer key for better security."
        )


_REDACTED = "[REDACTED]"
# The only request target uvicorn's loggers may print, compared byte for byte with
# the raw target (no query, no suffix, no encoding).
_PUBLIC_TARGETS = frozenset({HEALTH_PATH})
# uvicorn's (0.56) request-line formats -> index of the request-target argument:
# the access line (h11/httptools/zttp) and the websocket lines on uvicorn.error.
_REQUEST_LINE_TARGET = {
    '%s - "%s %s HTTP/%s" %d': 2,
    '%s - "WebSocket %s" [accepted]': 1,
    '%s - "WebSocket %s" 403': 1,
    '%s - "WebSocket %s" %d': 1,
}
# Scope keys (the scope uvicorn.asgi logs at trace level): the path keys follow the
# allowlist; the others are always replaced, whatever they hold.
_SCOPE_PATH_KEYS = frozenset({"path", "raw_path"})
_SCOPE_HIDDEN_KEYS = frozenset({"query_string", "root_path", "headers"})
_MAX_DECODES = 3


def _public_or_redacted(value: object) -> object:
    """value if it is an allowlisted target, else the redaction marker (same type)."""
    if isinstance(value, bytes):
        return value if value.decode("latin-1") in _PUBLIC_TARGETS else b"[REDACTED]"
    return value if value in _PUBLIC_TARGETS else _REDACTED


def _hidden(value: object) -> object:
    return b"[REDACTED]" if isinstance(value, bytes) else _REDACTED


class _SecretRedactingFilter(logging.Filter):
    """Keeps request targets and the path secrets out of uvicorn's own loggers.

    Allowlist, not pattern matching: the request target in uvicorn's request lines
    (access log; websocket lines on uvicorn.error) and the `path`/`raw_path` of a
    logged scope (uvicorn.asgi at trace level) are printed only if the raw target
    is exactly `/app/health`; anything else, in any encoding, case or shape,
    becomes `[REDACTED]`. The scope's query string, root path and headers are
    always replaced. Arguments keep their position and type, so uvicorn's
    AccessFormatter can still unpack client/method/path/version/status.

    Free text (other messages, exception text) has no structure to allowlist: there
    the exact key and hash are masked, case-insensitively and after up to three
    percent-decodes. If one survives in the formatted message (split across
    arguments, or produced by a `%r` repr) the record is flattened to its masked
    message.
    """

    def __init__(self) -> None:
        super().__init__()
        self._secrets: set[str] = set()
        self._pattern = re.compile(r"(?!)")  # matches nothing until add()

    def add(self, *values: str) -> None:
        self._secrets.update(value for value in values if value)
        alternatives = sorted(self._secrets, key=len, reverse=True)
        self._pattern = re.compile(
            "|".join(re.escape(value) for value in alternatives), re.IGNORECASE
        )

    def _leaks(self, text: str) -> bool:
        for _ in range(_MAX_DECODES + 1):
            if self._pattern.search(text):
                return True
            decoded = urllib.parse.unquote(text)
            if decoded == text:
                return False
            text = decoded
        return False

    def _mask(self, text: str) -> str:
        masked = self._pattern.sub(_REDACTED, text)
        for _ in range(_MAX_DECODES):  # only an encoded secret is left: decode it
            if not self._leaks(masked):
                break
            masked = self._pattern.sub(_REDACTED, urllib.parse.unquote(masked))
        return masked

    def _redact_mapping(self, mapping: Mapping[Any, object]) -> dict[Any, object]:
        """A scope or ASGI message: allowlist the path, hide query/root/headers."""
        redacted: dict[Any, object] = {}
        for key, item in mapping.items():
            if key in _SCOPE_PATH_KEYS:
                redacted[key] = _public_or_redacted(item)
            elif key in _SCOPE_HIDDEN_KEYS:
                redacted[key] = _hidden(item)
            else:
                redacted[key] = self._redact_arg(item)
        return redacted

    def _redact_arg(self, value: object) -> object:
        if isinstance(value, str):
            return self._mask(value)
        if isinstance(value, bytes):
            text = value.decode("latin-1")
            masked = self._mask(text)
            return value if masked == text else masked.encode("utf-8", "replace")
        # Numbers stay numbers so %d/%f keep working; filter()'s final check applies.
        if value is None or isinstance(value, (int, float)):
            return value
        if isinstance(value, Mapping):
            return self._redact_mapping(value)
        try:
            text = str(value)
        except Exception:  # an unprintable arg: the final check below decides
            return value
        masked = self._mask(text)
        return value if masked == text else masked

    def filter(self, record: logging.LogRecord) -> bool:
        if not self._secrets:
            return True
        msg, args = record.msg, record.args
        if isinstance(args, tuple):
            redacted = [self._redact_arg(arg) for arg in args]
            target = _REQUEST_LINE_TARGET.get(msg) if isinstance(msg, str) else None
            if target is not None and target < len(args):
                redacted[target] = _public_or_redacted(args[target])
            record.args = tuple(redacted)
        elif isinstance(args, Mapping):
            record.args = self._redact_mapping(args)
        if isinstance(msg, str):
            # The format string is never percent-decoded: "%de" is a placeholder.
            record.msg = self._pattern.sub(_REDACTED, msg)
        try:
            message: str | None = record.getMessage()
        except Exception:  # a redacted arg no longer fits its placeholder
            message = None
        if message is None or self._leaks(message):
            record.msg = self._mask(str(record.msg) if message is None else message)
            record.args = ()
        if record.exc_info:
            text = record.exc_text or logging.Formatter().formatException(
                record.exc_info
            )
            masked = self._mask(text)
            if masked != text:
                record.exc_text, record.exc_info = masked, None
        return True


_redacting_filter = _SecretRedactingFilter()
# Every logger uvicorn writes to (uvicorn 0.56). A logger's filters see only the
# records created on that logger, not those propagated from children, so each one
# is listed: access (request line), error (tracebacks), asgi (scope at trace level).
_UVICORN_LOGGERS = ("uvicorn.access", "uvicorn.error", "uvicorn.asgi")


def _install_log_redaction(*secrets: str) -> None:
    _redacting_filter.add(*secrets)
    for name in _UVICORN_LOGGERS:
        uvicorn_logger = logging.getLogger(name)
        if _redacting_filter not in uvicorn_logger.filters:
            uvicorn_logger.addFilter(_redacting_filter)


class SecurityHeadersMiddleware:
    """Sets the security headers on every response start (streaming included)."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                message.setdefault("headers", [])
                headers = MutableHeaders(scope=message)
                for name, value in SECURITY_HEADERS.items():
                    headers[name] = value
                for name in _STRIPPED_HEADERS:
                    if name in headers:
                        del headers[name]
            await send(message)

        await self.app(scope, receive, send_with_headers)


class _ServiceState:
    """Lazy, lock-guarded one-time initialization of the vault services."""

    def __init__(self) -> None:
        self.initialized = False
        self._lock = asyncio.Lock()

    async def ensure_initialized(self) -> bool:
        if self.initialized:
            return True

        async with self._lock:
            # Re-check under the lock: another request may have initialized meanwhile.
            if not self.initialized:
                logger.info("Lazy initializing services on first request...")
                try:
                    # Blocking filesystem work runs in a thread so health stays responsive.
                    await asyncio.to_thread(server.initialize_services)
                except Exception as exc:
                    logger.error(
                        "Service initialization failed (%s: %s); retrying on the next request",
                        type(exc).__name__,
                        exc,
                    )
                    return False
                self.initialized = True
                logger.info("Services initialized successfully")
        return True


class LazyInitApp:
    """Wraps the mounted MCP app: initializes services on its first request, 503 if
    that fails.

    It sits inside the mount, so only requests the router has already matched to
    the authenticated prefix (or to "/" without a key) ever trigger initialization
    or see a 503. Every other path, health included, is routed past it, so the
    tarpit answers a wrong guess identically whether or not initialization works.
    """

    def __init__(self, app: ASGIApp, state: _ServiceState) -> None:
        self.app = app
        self.state = state

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and not await self.state.ensure_initialized():
            await Response(status_code=503)(scope, receive, send)
            return
        await self.app(scope, receive, send)


class _SyncHandle:
    """Owns the supervisor for one app lifespan; reports a bare state string."""

    def __init__(self, factory: Callable[[], SyncSupervisorLike]) -> None:
        self._factory = factory
        self.supervisor: SyncSupervisorLike | None = None
        self.config_error = False

    async def start(self) -> None:
        self.config_error = False
        try:
            supervisor = self._factory()
        except ValueError as exc:  # SyncConfig.from_env messages never include values
            self.config_error = True
            logger.error("Obsidian sync not started: %s", exc)
            return
        await supervisor.start()  # returns at once; sync runs in a background task
        self.supervisor = supervisor

    async def stop(self) -> None:
        if self.supervisor is not None:
            await self.supervisor.stop()

    def state(self) -> str:
        if self.config_error:
            return SyncState.FAILED.value
        if self.supervisor is None:
            return SyncState.STOPPED.value
        try:
            raw = self.supervisor.status().get("state")
        except Exception as exc:
            logger.warning("Obsidian sync status unavailable (%s)", type(exc).__name__)
            return "unknown"
        return raw if isinstance(raw, str) and raw in _SYNC_STATES else "unknown"


def create_app(
    api_key: str | None,
    md5_salt: str = "",
    *,
    supervisor_factory: Callable[[], SyncSupervisorLike] | None = None,
) -> FastAPI:
    """Build the ASGI app. With a key, MCP is served only under /app/{key}/{hash}."""
    if api_key:
        # Use dual-factor path-based authentication if API key is set
        logger.info("MCP_API_KEY is set - using dual-factor path-based authentication")
        validate_api_key(api_key)

        # Calculate hash of API key with optional salt for additional security layer
        if md5_salt:
            logger.info("Using MD5 salt from MD5_SALT environment variable")
        else:
            logger.warning("No MD5_SALT configured - using unsalted hash")
        api_key_hash = compute_api_key_hash(api_key, md5_salt)
        # Encoded spellings need no entry: the filter also checks decoded text.
        _install_log_redaction(api_key, api_key_hash)
        mount_path = f"/app/{api_key}/{api_key_hash}"
    else:
        # Use simple unauthenticated mode if no API key is set
        logger.warning("MCP_API_KEY not set - running in UNAUTHENTICATED mode")
        logger.warning("This is not recommended for production use!")
        mount_path = ""

    if not os.getenv("VAULT_PATH"):
        logger.warning("VAULT_PATH not set - services will fail to initialize")

    services = _ServiceState()
    sync = _SyncHandle(supervisor_factory or (lambda: server.get_sync_supervisor()))

    # Get the MCP HTTP app without a path since we'll mount it
    mcp_app = mcp.http_app(stateless_http=True)
    # A trailing-slash redirect would echo the key and hash in a Location header.
    mcp_app.router.redirect_slashes = False

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        # REQUIRED: run the MCP app's lifespan (its session manager) around ours
        async with mcp_app.lifespan(app):
            # Sync starts in the background: the app is healthy before it settles.
            await sync.start()
            try:
                yield
            finally:
                await sync.stop()

    # Create FastAPI app with security settings and the chained lifespan
    app = FastAPI(
        title="Obsidian MCP Remote Server",
        docs_url=None,  # Disable Swagger UI
        redoc_url=None,  # Disable ReDoc
        openapi_url=None,  # Disable OpenAPI schema
        redirect_slashes=False,  # see above: no Location header with the secrets
        lifespan=lifespan,
    )

    # Wraps every response, including the 503 from a failed lazy initialization.
    app.add_middleware(SecurityHeadersMiddleware)

    # Ultra-lightweight health check endpoint - no service initialization.
    # Public and unauthenticated: it carries no pid, path, error text or secret, and
    # stays 200 when sync has FAILED (a credentials problem is not a liveness failure).
    @app.get(HEALTH_PATH)
    async def health_check() -> dict[str, object]:
        return {
            "status": "healthy",
            "initialized": services.initialized,
            "version": __version__,
            "server": SERVER_NAME,
            "sync": sync.state(),
        }

    # Mount the MCP app at /app/{api_key}/{api_key_hash} (or / without a key).
    # The MCP app has its internal route /mcp. Lazy initialization lives inside the
    # mount (see LazyInitApp): an unauthenticated request never reaches it.
    app.mount(mount_path or "/", LazyInitApp(mcp_app, services))

    # Add a custom 404 handler with anti-brute-force delay
    async def not_found_handler(request: Request, exc: Exception) -> Response:
        path = request.url.path
        if mount_path and path.startswith("/app/") and path != HEALTH_PATH:
            # The path is never logged: a near-miss can carry the real key or hash.
            logger.warning(
                "Invalid authentication path attempted from %s",
                request.client.host if request.client else "unknown",
            )
            await asyncio.sleep(TARPIT_SECONDS)

        # Return an empty 404 so any upstream (e.g. reverse proxy)
        # can render its own 404 page.
        return Response(status_code=404)

    async def server_error_handler(request: Request, exc: Exception) -> Response:
        # Runs outside the middleware stack, so it sets the headers itself; no detail.
        return Response(status_code=500, headers=SECURITY_HEADERS)

    app.add_exception_handler(404, not_found_handler)
    app.add_exception_handler(Exception, server_error_handler)

    return app


# Module-level app for `uvicorn src.server_remote:app` (exits on an invalid key)
app = create_app(os.getenv("MCP_API_KEY"), os.getenv("MD5_SALT", ""))


def main() -> None:
    import uvicorn

    # Get configuration
    port = int(os.getenv("PORT", "8080"))
    # Binding to all interfaces is required for container orchestration; HOST
    # overrides it. The literal has its own line: bandit checks every string on a
    # `nosec B104` line and warns about the ones (like "HOST") it does not flag.
    all_interfaces = "0.0.0.0"  # nosec B104
    host = os.getenv("HOST", all_interfaces)

    if os.getenv("MCP_API_KEY"):
        logger.info(
            "Starting Obsidian MCP remote server with dual-factor path authentication"
        )
        logger.info(
            "MCP endpoint: http://%s:%s/app/%s/%s/mcp",
            host,
            port,
            "[REDACTED]",
            "[REDACTED]",
        )
        logger.warning("Keep your API key secret and use HTTPS in production!")
        logger.info("Use scripts/verify_auth.py to calculate the correct endpoint URL")
    else:
        logger.info("Starting Obsidian MCP remote server (UNAUTHENTICATED)")
        logger.info("MCP endpoint: http://%s:%s/mcp", host, port)
        logger.info(
            "Note: Set MCP_API_KEY environment variable to enable authentication"
        )
    logger.info("Health check (public): http://%s:%s%s", host, port, HEALTH_PATH)
    logger.info("Services will initialize lazily on first MCP request")

    # Use uvloop and httptools for performance
    uvicorn.run(
        app,
        host=host,
        port=port,
        loop="uvloop",  # Faster event loop
        http="httptools",  # Faster HTTP parser
        log_level="warning",  # Reduce log verbosity
        access_log=False,  # Disable access logs to prevent API key leakage
        server_header=False,  # Don't send server header
        date_header=False,  # Don't send date header
        # Tarpitted requests would otherwise hold shutdown for TARPIT_SECONDS and
        # delay stopping `ob sync` past the pod's termination grace period.
        timeout_graceful_shutdown=10,
    )


if __name__ == "__main__":
    main()
