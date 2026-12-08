"""
Obsidian MCP Remote Server - exposes HTTP endpoint for remote MCP access
Supports dual-factor path-based authentication: /app/{MCP_API_KEY}/{sha256(MD5_SALT+key)}
Designed to run behind a TLS-terminating gateway; supervises `ob sync` in its lifespan
"""

import asyncio
import hashlib
import logging
import os
import urllib.parse
from collections.abc import AsyncIterator, Callable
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


class _SecretRedactingFilter(logging.Filter):
    """Masks the path secrets in records of uvicorn's own loggers.

    uvicorn's access log (on by default under the `uvicorn` CLI) prints the request
    path, which carries the key and hash; error tracebacks can include it too.
    """

    def __init__(self) -> None:
        super().__init__()
        self._secrets: set[str] = set()

    def add(self, *values: str) -> None:
        self._secrets.update(value for value in values if value)

    def _redact(self, text: str) -> str:
        for secret in sorted(self._secrets, key=len, reverse=True):
            text = text.replace(secret, "[REDACTED]")
        return text

    def filter(self, record: logging.LogRecord) -> bool:
        if not self._secrets:
            return True
        try:
            message = record.getMessage()
        except Exception:  # malformed record: let the handler report it
            return True
        redacted = self._redact(message)
        if redacted != message:
            record.msg, record.args = redacted, None
        if record.exc_info:
            text = record.exc_text or logging.Formatter().formatException(
                record.exc_info
            )
            redacted = self._redact(text)
            if redacted != text:
                record.exc_text, record.exc_info = redacted, None
        return True


_redacting_filter = _SecretRedactingFilter()


def _install_log_redaction(*secrets: str) -> None:
    _redacting_filter.add(*secrets)
    for name in ("uvicorn.access", "uvicorn.error"):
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


class LazyInitMiddleware:
    """Initializes services on the first non-health request; 503 if that fails."""

    def __init__(self, app: ASGIApp, state: _ServiceState) -> None:
        self.app = app
        self.state = state

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if (
            scope["type"] == "http"
            and scope["path"] != HEALTH_PATH
            and not await self.state.ensure_initialized()
        ):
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
        _install_log_redaction(
            api_key, urllib.parse.quote(api_key, safe=""), api_key_hash
        )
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

    # Middleware order: the last added runs first, so the security headers also
    # cover the 503 from a failed lazy initialization.
    app.add_middleware(LazyInitMiddleware, state=services)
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
    # The MCP app has its internal route /mcp.
    app.mount(mount_path or "/", mcp_app)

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
    # Binding to all interfaces is required for container orchestration; enforce via HOST env var.
    host = os.getenv("HOST", "0.0.0.0")  # nosec B104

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
