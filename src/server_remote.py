"""
Obsidian MCP Remote Server - exposes HTTP endpoint for remote MCP access
The full vault uses path authentication at /app/{MCP_API_KEY}/{sha256(MD5_SALT+key)}.
The optional, independent memory-only endpoint uses a bearer token at /mcp.
With neither credential, the full vault is available only on a loopback bind.
Start it only with `python -m src.server_remote`.
Designed to run behind a TLS-terminating gateway; supervises `ob sync` in its lifespan
"""

import asyncio
import hashlib
import hmac
import ipaddress
import logging
import os
import re
import socket
import urllib.parse
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import AsyncExitStack, asynccontextmanager
from typing import Any, Protocol

from fastapi import FastAPI, Request
from fastapi.responses import Response
from fastmcp.server.http import HostOriginGuardMiddleware
from starlette.datastructures import MutableHeaders
from starlette.requests import ClientDisconnect
from starlette.routing import Route
from starlette.types import ASGIApp, Message, Receive, Scope, Send

# server loads .env/.env.local (without overriding the environment) and configures
# logging on import
from . import server
from ._version import __version__
from .server import mcp
from .services.sync import SyncState

logger = logging.getLogger(__name__)

SERVER_NAME = "ObsidianMCP"
HEALTH_PATH = "/app/health"
# Default bind (HOST unset): all interfaces, as container orchestration needs. That
# requires a credential. create_app() refuses any unauthenticated public bind.
# The literal has its own line: bandit checks every string on a `nosec B104` line.
DEFAULT_HOST = "0.0.0.0"  # nosec B104
DEFAULT_PORT = "8080"
# Delay before answering a 404 under /app/ (anti-brute-force).
TARPIT_SECONDS: float = 30.0
MAX_TARPITS = 64
DEFAULT_MAX_REQUEST_BYTES = 4 * 1024 * 1024  # Match the MCP SDK default.
BODY_TIMEOUT_SECONDS = 30.0
# Indirection so tests can observe the tarpit (and its duration) without waiting.
_sleep = asyncio.sleep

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

# ASCII letters and digits, '-' and '_', with at least one letter or digit.
_API_KEY_PATTERN = re.compile(r"[A-Za-z0-9_-]*[A-Za-z0-9][A-Za-z0-9_-]*")
_MIN_KEY_LENGTH = 16


class SyncSupervisorLike(Protocol):
    async def start(self) -> None: ...

    async def stop(self) -> None: ...

    def status(self) -> dict[str, Any]: ...


def compute_api_key_hash(api_key: str, md5_salt: str = "") -> str:
    """sha256(MD5_SALT + key) hex, or sha256(key) without a salt (= scripts/verify_auth.py)."""
    hash_input = f"{md5_salt}{api_key}" if md5_salt else api_key
    return hashlib.sha256(hash_input.encode()).hexdigest()


def validate_api_key(api_key: str) -> None:
    """Exit unless the key is ASCII [A-Za-z0-9_-] only; warn on short keys.

    ASCII on purpose: str.isalnum() also accepts non-ASCII letters and digits, which
    reach the path in other normalizations and encodings. fullmatch (not `$`) also
    rejects a trailing newline. The exit message never echoes the key.
    """
    if not _API_KEY_PATTERN.fullmatch(api_key):
        raise SystemExit(
            "MCP_API_KEY contains invalid characters. Use only ASCII letters, digits, "
            "'-' and '_', with at least one letter or digit "
            "(for example: openssl rand -hex 32)."
        )

    if len(api_key) < _MIN_KEY_LENGTH:
        logger.warning(
            "API key is too short. Consider using a longer key for better security."
        )
    if len(api_key) < _MIN_REDACTED_SECRET:
        logger.warning(
            "API key is shorter than %d characters, so it is not redacted from logs "
            "(masking it would mangle every line containing it); its hash still is.",
            _MIN_REDACTED_SECRET,
        )


def normalize_bind_host(host: str) -> str:
    """HOST as it will be bound: trimmed, lower case, one pair of IPv6 brackets off.

    main() applies this exactly once and then checks, test-binds, logs and binds
    that one value, so what passes the loopback check is what gets bound
    (getaddrinfo cannot resolve "[::1]" or " 127.0.0.1"). It is not idempotent on
    purpose: "[[::1]]" becomes "[::1]", which is then refused, not bound.
    """
    host = host.strip().lower()
    if host.startswith("[") and host.endswith("]"):
        return host[1:-1]
    return host


def is_loopback_host(host: str) -> bool:
    """True for exactly `localhost` and plain loopback IP literals (127.0.0.0/8, ::1).

    Takes HOST as it will be bound (see normalize_bind_host) and normalizes nothing
    itself. Deliberately False for an IPv4-mapped (`::ffff:127.0.0.1`) or
    zone-scoped (`::1%lo0`) form: whether those are reachable only on loopback
    depends on the socket's dual-stack settings, and loopback never needs a zone id.
    """
    if host == "localhost":
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    if isinstance(address, ipaddress.IPv6Address) and (
        address.scope_id is not None or address.ipv4_mapped is not None
    ):
        return False
    return address.is_loopback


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


# Secrets shorter than this are not masked: masking "info" would mangle every line
# that contains the word, and a key that short protects nothing anyway (it already
# fails the 16-character recommendation). The hash is always 64 characters.
_MIN_REDACTED_SECRET = 8
_ASGI_TYPES = frozenset({"http", "websocket", "lifespan"})


def _public_or_redacted(value: object) -> object:
    """value if it is an allowlisted target, else the redaction marker (same type).

    Only text can be allowlisted; any other value (a list, an unhashable object) is
    replaced, so this never raises.
    """
    if isinstance(value, str):
        return value if value in _PUBLIC_TARGETS else _REDACTED
    if isinstance(value, bytes):
        return value if value.decode("latin-1") in _PUBLIC_TARGETS else b"[REDACTED]"
    return _REDACTED


def _hidden(value: object) -> object:
    return b"[REDACTED]" if isinstance(value, bytes) else _REDACTED


def _safe_str(value: object) -> str:
    try:
        return str(value)
    except Exception:  # an object whose __str__ raises
        return f"<unprintable {type(value).__name__}>"


def _is_asgi_mapping(mapping: Mapping[Any, object]) -> bool:
    """An ASGI scope or message (what uvicorn.asgi logs at trace level)."""
    try:
        kind = mapping.get("type")
    except Exception:
        return False
    return isinstance(kind, str) and kind.split(".", 1)[0] in _ASGI_TYPES


class _SecretRedactingFilter(logging.Filter):
    """Keeps request targets and credentials out of the logs.

    Applied to every record as it is created (see _RedactingRecordFactory), not
    attached to particular loggers or handlers.

    Allowlist, not pattern matching, where uvicorn gives structure: the request
    target in uvicorn's request lines (access log; websocket lines on uvicorn.error)
    and the `path`/`raw_path` of a logged ASGI scope or message (a mapping whose
    `type` is http/websocket/lifespan; uvicorn.asgi at trace level) are printed only
    if the raw target is exactly `/app/health`; anything else, in any encoding,
    case or shape, becomes `[REDACTED]`. Such a mapping's query string, root path
    and headers are always replaced: they carry client-controlled text (Referer,
    Cookie, the query) in which a near-miss of the key would not be an exact match.
    Arguments keep their position and type, so uvicorn's AccessFormatter can still
    unpack client/method/path/version/status.

    Everything else (other messages and arguments, including other mappings with a
    `path` key, exception text and stack info) has no structure to allowlist: there
    the exact credentials are masked, case-insensitively and after up to three
    percent-decodes, by the text each value renders to. If one survives in the
    formatted message (split across arguments, or produced by a `%r` repr) the
    record is flattened to its masked message. Every step is total over argument
    types, so the record factory's fail-closed drop stays a last resort.
    """

    def __init__(self) -> None:
        super().__init__()
        self._secrets: set[str] = set()
        self._pattern = re.compile(r"(?!)")  # matches nothing until add()

    def add(self, *values: str) -> None:
        self._secrets.update(
            value for value in values if len(value) >= _MIN_REDACTED_SECRET
        )
        if not self._secrets:
            return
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

    def _redact_asgi(self, mapping: Mapping[Any, object]) -> dict[Any, object]:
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
        if isinstance(value, Mapping) and _is_asgi_mapping(value):
            return self._redact_asgi(value)
        # Any other object (lists, ordinary dicts, unhashable or odd values): judged
        # by the text it renders to, kept as is unless that text holds a secret.
        try:
            text = str(value)
        except Exception:
            return _safe_str(value)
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
        elif isinstance(args, Mapping):  # "%(name)s" formatting: keep the keys
            if _is_asgi_mapping(args):
                record.args = self._redact_asgi(args)
            else:
                record.args = {key: self._redact_arg(v) for key, v in args.items()}
        if isinstance(msg, str):
            # The format string is never percent-decoded: "%de" is a placeholder.
            record.msg = self._pattern.sub(_REDACTED, msg)
        try:
            message: str | None = record.getMessage()
        except Exception:  # an arg no longer fits, or msg will not print
            message = None
        if message is None or self._leaks(message):
            text = _safe_str(record.msg) if message is None else message
            record.msg, record.args = self._mask(text), ()
        if record.exc_info:
            text = record.exc_text or logging.Formatter().formatException(
                record.exc_info
            )
            masked = self._mask(text)
            if masked != text:
                record.exc_text, record.exc_info = masked, None
        elif isinstance(record.exc_text, str):
            record.exc_text = self._mask(record.exc_text)
        if isinstance(record.stack_info, str):
            record.stack_info = self._mask(record.stack_info)
        return True


_redacting_filter = _SecretRedactingFilter()
_DROPPED = "[log record dropped: redaction failed]"


class _RedactingRecordFactory:
    """LogRecord factory that redacts every record as it is created.

    Logger and handler filters cannot cover every path: a logger's filters skip
    records propagated from its children, some loggers do not propagate to the root
    (fastmcp's, uvicorn's) and bring their own handlers, and handlers can be
    replaced after startup (fastmcp's configure_logging, uvicorn's dictConfig).
    Every record a `Logger` creates passes through the record factory, so redacting
    here covers all loggers and handlers, present and future, in this process.
    Not covered, because they are set after the factory runs: `extra` fields, and
    the attributes `logging.makeLogRecord(dict)` copies in (used by socket/queue
    receivers). This server uses neither, and no handler here formats `extra`.
    """

    def __init__(self, base: Callable[..., logging.LogRecord]) -> None:
        self._base = base

    def __call__(self, *args: Any, **kwargs: Any) -> logging.LogRecord:
        record = self._base(*args, **kwargs)
        try:
            # Looked up per call, so tests can swap in a fresh filter.
            _redacting_filter.filter(record)
        except Exception:  # fail closed: never emit a record that was not redacted
            record.msg, record.args = _DROPPED, ()
            record.exc_info = None
            record.exc_text = record.stack_info = None
        return record


def _install_log_redaction(*secrets: str) -> None:
    _redacting_filter.add(*secrets)
    if not isinstance(logging.getLogRecordFactory(), _RedactingRecordFactory):
        logging.setLogRecordFactory(
            _RedactingRecordFactory(logging.getLogRecordFactory())
        )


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
                        "Service initialization failed (%s); retrying on the next request",
                        type(exc).__name__,
                    )
                    return False
                self.initialized = True
                logger.info("Services initialized successfully")
        return True


class _MCPIngress:
    """Authenticate, bound the incoming request, then initialize the vault.

    A bearer credential applies to the exact memory route. The other mount is
    already gated by the secret path or the loopback Host/Origin guard.
    """

    def __init__(
        self,
        app: ASGIApp,
        state: _ServiceState,
        max_bytes: int,
        *,
        token: str | None = None,
    ) -> None:
        self.app = app
        self.state = state
        self.max_bytes = max_bytes
        self._token = token.encode("ascii") if token else None

    def _authorized(self, scope: Scope) -> bool:
        if self._token is None:
            return True
        values = [v for k, v in scope["headers"] if k.lower() == b"authorization"]
        if len(values) != 1:
            return False
        scheme, _, value = values[0].partition(b" ")
        return scheme.lower() == b"bearer" and hmac.compare_digest(
            value.lstrip(b" "), self._token
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        # The memory token is for machine clients. Reject requests from
        # browser contexts before checking any credentials.
        if self._token and any(k.lower() == b"origin" for k, _ in scope["headers"]):
            await Response(status_code=403)(scope, receive, send)
            return
        if not self._authorized(scope):
            await Response(status_code=401, headers={"WWW-Authenticate": "Bearer"})(
                scope, receive, send
            )
            return

        # Neither the MCP framework nor tools should receive the credential.
        scope = {
            **scope,
            "headers": [
                (k, v) for k, v in scope["headers"] if k.lower() != b"authorization"
            ],
        }
        request = Request(scope, receive)
        lengths = request.headers.getlist("content-length")
        if lengths:
            if len(lengths) != 1 or not re.fullmatch(r"[0-9]{1,20}", lengths[0]):
                await Response(status_code=400)(scope, receive, send)
                return
            if int(lengths[0]) > self.max_bytes:
                await Response(status_code=413)(scope, receive, send)
                return

        # Check actual bytes, including requests with no Content-Length. The
        # body of an MCP request is a single JSON document. Leave SSE outbound
        # responses and disconnect events untouched.
        body = bytearray()
        try:
            async with asyncio.timeout(BODY_TIMEOUT_SECONDS):
                async for chunk in request.stream():
                    if len(body) + len(chunk) > self.max_bytes:
                        await Response(status_code=413)(scope, receive, send)
                        return
                    body.extend(chunk)
        except ClientDisconnect:
            return
        except TimeoutError:
            await Response(status_code=408)(scope, receive, send)
            return

        if not await self.state.ensure_initialized():
            await Response(status_code=503)(scope, receive, send)
            return

        consumed = False

        async def replay() -> Message:
            nonlocal consumed
            if consumed:
                return await receive()
            consumed = True
            payload = bytes(body)
            body.clear()
            return {"type": "http.request", "body": payload, "more_body": False}

        await self.app(scope, replay, send)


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
    host: str = DEFAULT_HOST,
    memory_token: str | None = None,
    memory_access: str = "read",
    max_request_bytes: int = DEFAULT_MAX_REQUEST_BYTES,
    supervisor_factory: Callable[[], SyncSupervisorLike] | None = None,
) -> FastAPI:
    """Build independent full-vault and memory-only routes.

    Configuring a memory token disables unauthenticated loopback access, even
    when no full-vault key is set. An invalid credential always stops startup.
    """
    if max_request_bytes < 1:
        raise SystemExit("MCP_MAX_REQUEST_BYTES must be a positive integer.")
    if memory_access not in {"read", "edit", "manage"}:
        raise SystemExit("MCP_MEMORY_ACCESS must be read, edit or manage.")
    if api_key:
        validate_api_key(api_key)
    api_key_hash = compute_api_key_hash(api_key, md5_salt) if api_key else ""
    if memory_token and (
        not 32 <= len(memory_token) <= 256
        or not _API_KEY_PATTERN.fullmatch(memory_token)
        or memory_token in (api_key, api_key_hash, md5_salt)
    ):
        raise SystemExit(
            "MCP_MEMORY_TOKEN must be independent of path credentials. "
            "Use 32 to 256 ASCII letters, digits, '-' or '_', with at least one "
            "letter or digit (for example, openssl rand -hex 32)."
        )

    loopback_only = not api_key and not memory_token
    if loopback_only:
        if not is_loopback_host(host):
            raise SystemExit(
                f"Refusing to start: MCP_API_KEY is not set and HOST={host!r} is not a "
                "loopback address. Set MCP_API_KEY (and MD5_SALT) for full access or "
                "MCP_MEMORY_TOKEN for memory access, or set HOST=127.0.0.1 "
                "(or ::1, localhost) to serve unauthenticated on this machine only."
            )
        logger.warning("Serving UNAUTHENTICATED on loopback address %s", host)
    else:
        _install_log_redaction(
            api_key or "", api_key_hash, memory_token or "", md5_salt
        )
        if api_key and not md5_salt:
            logger.warning("No MD5_SALT configured - using unsalted hash")
    mount_path = f"/app/{api_key}/{api_key_hash}" if api_key else ""

    if not os.getenv("VAULT_PATH"):
        logger.warning("VAULT_PATH not set - services will fail to initialize")

    services = _ServiceState()
    sync = _SyncHandle(supervisor_factory or (lambda: server.get_sync_supervisor()))

    # Build only enabled transports. The memory registry is separate, so
    # permission checks never depend on inspecting incoming JSON-RPC methods.
    vault_app = (
        mcp.http_app(
            stateless_http=True,
            host_origin_protection=False,
            max_request_body_size=max_request_bytes,
        )
        if api_key or loopback_only
        else None
    )
    memory_app = None
    if memory_token:
        try:
            memory_server = server.create_memory_mcp(memory_access)
        except ValueError:
            raise SystemExit("Invalid memory endpoint configuration.") from None
        memory_app = memory_server.http_app(
            path="/mcp",
            stateless_http=True,
            host_origin_protection=False,
            max_request_body_size=max_request_bytes,
        )
    for endpoint in (vault_app, memory_app):
        if endpoint is not None:
            # A trailing-slash redirect could echo path secrets in Location.
            endpoint.router.redirect_slashes = False

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        async with AsyncExitStack() as stack:
            for endpoint in (vault_app, memory_app):
                if endpoint is not None:
                    await stack.enter_async_context(endpoint.lifespan(app))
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

    if loopback_only:
        # DNS-rebinding guard for the keyless (loopback-only) server: a Host that is
        # not loopback (or the bound address) gets 421, a foreign or "null" Origin
        # 403. Outermost but for the headers, so it answers before lazy
        # initialization (same status whether or not that would work) and covers
        # health. "strict" because a keyless server always binds loopback. With a key
        # the path secret covers this, and a reverse proxy forwards the public Host.
        app.add_middleware(HostOriginGuardMiddleware, mode="strict")
    # Added last, so outermost: wraps every response, including the guard's
    # 421/403 and the 503 from a failed lazy initialization.
    app.add_middleware(SecurityHeadersMiddleware)

    # Ultra-lightweight health check endpoint - no service initialization.
    # Public and unauthenticated (keyless: behind the Host/Origin guard like the rest
    # of the app): it carries no pid, path, error text or secret, and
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

    if memory_app is not None:
        # A Route passes the /mcp path unchanged to the inner ASGI router.
        app.router.routes.append(
            Route(
                "/mcp",
                _MCPIngress(
                    memory_app, services, max_request_bytes, token=memory_token
                ),
            )
        )
    if vault_app is not None:
        app.mount(
            mount_path or "/", _MCPIngress(vault_app, services, max_request_bytes)
        )

    # This counter belongs to one event loop. Saturation returns the same
    # empty 404 immediately instead of creating an unbounded queue of sleepers.
    pending_tarpits = 0

    async def not_found_handler(request: Request, exc: Exception) -> Response:
        nonlocal pending_tarpits
        path = request.scope["path"]
        if (
            mount_path
            and path.startswith("/app/")
            and path != HEALTH_PATH
            and pending_tarpits < MAX_TARPITS
        ):
            pending_tarpits += 1
            try:
                logger.warning(
                    "Invalid authentication path attempted from %s",
                    request.client.host if request.client else "unknown",
                )
                await _sleep(TARPIT_SECONDS)
            finally:
                pending_tarpits -= 1

        # Return an empty 404 so any upstream (e.g. reverse proxy)
        # can render its own 404 page.
        return Response(status_code=404)

    async def server_error_handler(request: Request, exc: Exception) -> Response:
        # Runs outside the middleware stack, so it sets the headers itself; no detail.
        return Response(status_code=500, headers=SECURITY_HEADERS)

    app.add_exception_handler(404, not_found_handler)
    app.add_exception_handler(Exception, server_error_handler)

    return app


def port_from_env() -> int:
    """PORT as an integer from 1 to 65535 (empty or unset means DEFAULT_PORT)."""
    raw = os.getenv("PORT") or DEFAULT_PORT
    try:
        port = int(raw)
    except ValueError:
        port = 0
    if not 1 <= port <= 65535:
        raise SystemExit(f"PORT must be an integer from 1 to 65535, got {raw!r}.")
    return port


def _check_bindable(host: str, port: int) -> None:
    """Exit 1 unless every address HOST resolves to can be bound on PORT.

    uvicorn binds the same addresses (asyncio: SO_REUSEADDR, IPv6-only for
    AF_INET6) and exits 3 with a traceback on failure; checking first keeps every
    refusal to start at exit 1 with one message, e.g. for a 127.x address no
    interface carries, a port in use, or a name that cannot be resolved or encoded.
    Each test socket is closed before the next is opened, and on any failure.
    """
    try:
        infos = socket.getaddrinfo(
            host, port, type=socket.SOCK_STREAM, flags=socket.AI_PASSIVE
        )
        for family, kind, proto, _, address in infos:
            with socket.socket(family, kind, proto) as sock:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                if family == socket.AF_INET6:
                    sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
                sock.bind(address)
    except OSError as exc:  # includes socket.gaierror (resolution failures)
        reason = exc.strerror or exc.__class__.__name__
        raise SystemExit(
            f"Cannot listen on HOST={host!r} PORT={port}: {reason}."
        ) from None
    except ValueError as exc:  # UnicodeError: IDNA refuses e.g. a label over 63
        raise SystemExit(
            f"Cannot listen on HOST={host!r} PORT={port}: {exc}."
        ) from None


# No module-level app: `uvicorn src.server_remote:app --host ...` would skip the bind
# check, so main() (`python -m src.server_remote`) is the only start path.
def main() -> None:
    """Serve over HTTP, configured from the environment (empty means unset).

    Every refusal to start exits 1 with one line on stderr, before any endpoint is
    logged or uvicorn starts: invalid PORT or credentials, no auth on a non-loopback
    HOST, or HOST/PORT that cannot be bound.
    """
    import uvicorn

    # Normalized exactly once; this one value is checked, test-bound, logged and
    # bound, so what passes the loopback check is what uvicorn binds.
    host = normalize_bind_host(os.getenv("HOST") or "") or DEFAULT_HOST
    port = port_from_env()
    api_key = os.getenv("MCP_API_KEY") or None
    memory_token = os.getenv("MCP_MEMORY_TOKEN") or None
    try:
        max_bytes = int(os.getenv("MCP_MAX_REQUEST_BYTES") or DEFAULT_MAX_REQUEST_BYTES)
    except ValueError:
        raise SystemExit("MCP_MAX_REQUEST_BYTES must be a positive integer.") from None
    app = create_app(
        api_key,
        os.getenv("MD5_SALT", ""),
        host=host,
        memory_token=memory_token,
        memory_access=os.getenv("MCP_MEMORY_ACCESS") or "read",
        max_request_bytes=max_bytes,
    )
    _check_bindable(host, port)

    base = f"http://[{host}]:{port}" if ":" in host else f"http://{host}:{port}"
    if api_key:
        logger.info("MCP endpoint: %s/app/%s/%s/mcp", base, _REDACTED, _REDACTED)
        logger.warning("Keep your API key secret and use HTTPS in production!")
        logger.info("Use scripts/verify_auth.py to calculate the correct endpoint URL")
    if memory_token:
        logger.info("Memory-only MCP endpoint (bearer authorization): %s/mcp", base)
    elif not api_key:
        logger.info("Starting Obsidian MCP remote server (UNAUTHENTICATED)")
        logger.info("MCP endpoint: %s/mcp", base)
        logger.info("Set MCP_API_KEY or MCP_MEMORY_TOKEN to require authentication")
    logger.info("Health check (public): %s%s", base, HEALTH_PATH)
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
