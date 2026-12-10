"""Supervisor for Obsidian's headless sync CLI (``ob``, npm package ``obsidian-headless``).

Logs ``ob`` in, links the vault directory to the remote vault, then keeps
``ob sync --continuous`` running as a supervised child for the life of the server so that
edits made through MCP tools are uploaded and remote edits arrive.

The CLI behaviour relied on here (credential channels, exit codes, output markers, state
locations) was established from the pinned package source; see DECISIONS.md,
"ob CLI findings". In short:

* ``ob login --email E [--mfa CODE]`` and ``ob sync-setup`` read their password from stdin
  when it is not a TTY (the whole stream, trailing whitespace trimmed), so passwords never
  go on argv. Only one secret can be read per invocation.
* ``ob`` reads no credential from the environment except ``OBSIDIAN_AUTH_TOKEN``, which is
  deliberately not forwarded. Children get an allow-listed environment only.
* Linux state lives under ``$XDG_CONFIG_HOME/obsidian-headless`` (else
  ``$HOME/.config/obsidian-headless``); point it at the persistent volume.

Nothing in this module raises out of the background task: when sync is down the server
keeps serving reads, and :meth:`SyncSupervisor.status` says why.
"""

import asyncio
import base64
import binascii
import contextlib
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import signal
import struct
import time
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any
from urllib.parse import quote, quote_plus

logger = logging.getLogger(__name__)

REDACTED = "[REDACTED]"
DEFAULT_DEVICE_NAME = "obsidian-mcp"

_TRUE = frozenset({"1", "true", "yes", "on"})
_FALSE = frozenset({"0", "false", "no", "off"})

# Everything else (OBSIDIAN_*, MCP_*, cloud credentials, ...) stays out of the child.
_CHILD_ENV_KEYS = frozenset(
    {
        "PATH",
        "HOME",
        "TMPDIR",
        "LANG",
        "LC_ALL",
        "LC_CTYPE",
        "TZ",
        "NODE_OPTIONS",
        "NODE_EXTRA_CA_CERTS",
    }
)
_STREAM_LIMIT = 1 << 20  # longest output line kept, in bytes
_MAX_ERROR_LEN = 500
_KILL_WAIT = 5.0  # seconds to wait for a SIGKILLed child to be reaped
_DRAIN_WAIT = 2.0  # seconds to wait for output readers after the child exits
_JITTER = 0.2  # delays are shortened by up to this fraction

# Key/value pairs whose value must never be logged even if it is not a configured
# secret: ob's API payloads carry `token`, `password`, `keyhash` and `mfa` fields, and a
# server error echoed by ob could include them.
_SENSITIVE_PAIR = re.compile(
    r"""(?ix)
    ( ["']? (?:token|password|passwd|keyhash|encryption_?key|mfa|secret|authorization)
      ["']? \s* [:=] \s* )
    ( "[^"]*" | '[^']*' | (?:bearer \s+)? [^\s,;}\]]+ )
    """
)

# Output markers (ob 0.0.14). See DECISIONS.md "ob CLI findings".
_AUTH_MARKER = "Failed to authenticate"  # token rejected; ob retries forever on its own
_LOGIN_OK_MARKER = "Logged in as"
_NOT_LOGGED_IN_MARKER = "Not logged in."
_FATAL_MARKERS = (
    (
        "subscription to Obsidian Sync has expired",
        "Obsidian Sync subscription has expired",
    ),
    ("remote vault no longer exists", "the linked remote vault no longer exists"),
    (
        "Could not locate the bindings file",
        "better-sqlite3 native addon is missing (its install script did not run)",
    ),
    ("Encryption key not found", "vault encryption key missing; re-run ob sync-setup"),
)
# What `ob sync` output may reach the log above DEBUG (DECISIONS.md 11). ob prints per-file
# progress as `<verb> <vault-relative path>` and errors with paths, and note names are
# private, so raw lines are DEBUG-only. At INFO the supervisor logs only per-verb counts
# and the complete status lines below, which carry no path (ob 0.0.14, "ob CLI findings"
# 10). Allowlist, not denylist: an unknown line is never logged above DEBUG.
_ACTIVITY_VERBS = (
    ("Downloading ", "downloaded"),
    ("Uploading ", "uploaded"),  # also "Uploading file "
    ("Deleting ", "deleted"),  # also "Deleting remote file|folder "
    ("Removing local-only ", "deleted"),  # mirror-remote mode
)
_ACTIVITY_KEYS = ("downloaded", "uploaded", "deleted")
_STATUS_LINES = frozenset(
    {
        "Starting sync:",
        "Waiting to connect to server",
        "Connecting...",
        "Connection successful. Detecting changes...",
        "Disconnected from server",
        "Fully synced",
        "Received signal to shut down...",
    }
)
_TRANSIENT_MARKERS = (
    "fetch failed",
    "HTTP Error 5",
    "ECONNREFUSED",
    "ECONNRESET",
    "ENOTFOUND",
    "EAI_AGAIN",
    "ETIMEDOUT",
    "UND_ERR_",
    "socket hang up",
    "Unable to connect",
)


def redact(text: str, values: Iterable[str | None]) -> str:
    """Replace every occurrence of each secret (and its common encodings) in ``text``."""
    variants: set[str] = set()
    for value in values:
        if not value:
            continue
        variants.update(
            {
                value,
                json.dumps(value)[1:-1],
                json.dumps(value, ensure_ascii=False)[1:-1],
                quote(value, safe=""),
                quote_plus(value),
            }
        )
    # Longest first, so a secret that is a prefix of another leaves no fragment behind.
    for variant in sorted(variants, key=len, reverse=True):
        text = text.replace(variant, REDACTED)
    return _SENSITIVE_PAIR.sub(lambda m: m.group(1) + REDACTED, text)


def _decode_base32_secret(seed: str) -> bytes:
    cleaned = "".join(seed.split()).replace("-", "").upper().rstrip("=")
    try:
        key = base64.b32decode(cleaned + "=" * (-len(cleaned) % 8))
    except binascii.Error, ValueError:
        raise ValueError("TOTP secret is not valid base32") from None
    if not key:
        raise ValueError("TOTP secret is empty")
    return key


def totp(seed: str, at: float | None = None, *, digits: int = 6, step: int = 30) -> str:
    """RFC 6238 TOTP (HMAC-SHA1) for a base32 ``seed`` at unix time ``at`` (default now)."""
    key = _decode_base32_secret(seed)
    counter = int((time.time() if at is None else at) // step)
    digest = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    (value,) = struct.unpack(">I", digest[offset : offset + 4])
    return str((value & 0x7FFFFFFF) % (10**digits)).zfill(digits)


def _parse_bool(name: str, raw: str | None, default: bool) -> bool:
    if raw is None or not raw.strip():
        return default
    value = raw.strip().lower()
    if value in _TRUE:
        return True
    if value in _FALSE:
        return False
    raise ValueError(f"{name} must be true or false")


@dataclass(frozen=True)
class SyncConfig:
    """Sync settings. Secret fields are excluded from ``repr``."""

    vault_path: Path
    ob_path: str = "ob"
    vault_name: str | None = None
    device_name: str = DEFAULT_DEVICE_NAME
    email: str | None = field(default=None, repr=False)
    password: str | None = field(default=None, repr=False)
    vault_password: str | None = field(default=None, repr=False)
    totp_secret: str | None = field(default=None, repr=False)
    enabled: bool = True

    def __post_init__(self) -> None:
        # ob matches --path against its stored vaultPath with node's lexical
        # path.resolve(), so normalise the same way; Path.resolve() would follow symlinks
        # and could stop the two from matching.
        object.__setattr__(self, "vault_path", Path(os.path.abspath(self.vault_path)))

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> SyncConfig:
        """Build from the environment. Error messages never include values."""
        env = os.environ if environ is None else environ

        def plain(name: str) -> str | None:
            return env.get(name, "").strip() or None

        def secret(name: str) -> str | None:
            return env.get(name) or None

        enabled = _parse_bool(
            "OBSIDIAN_SYNC_ENABLED", env.get("OBSIDIAN_SYNC_ENABLED"), True
        )
        vault_path = plain("VAULT_PATH")
        if vault_path is None:
            if enabled:
                raise ValueError("VAULT_PATH is required when Obsidian sync is enabled")
            vault_path = "."
        totp_secret = secret("OBSIDIAN_TOTP_SECRET")
        if totp_secret is not None:
            try:
                _decode_base32_secret(totp_secret)
            except ValueError:
                raise ValueError("OBSIDIAN_TOTP_SECRET is not valid base32") from None
        return cls(
            vault_path=Path(vault_path),
            ob_path=plain("OB_PATH") or "ob",
            vault_name=plain("OBSIDIAN_VAULT"),
            device_name=plain("OBSIDIAN_DEVICE_NAME") or DEFAULT_DEVICE_NAME,
            email=secret("OBSIDIAN_EMAIL"),
            password=secret("OBSIDIAN_PASSWORD"),
            vault_password=secret("OBSIDIAN_VAULT_PASSWORD"),
            totp_secret=totp_secret,
            enabled=enabled,
        )

    @property
    def has_login_credentials(self) -> bool:
        return bool(self.email and self.password)

    def secret_values(self) -> tuple[str, ...]:
        values = [self.email, self.password, self.vault_password, self.totp_secret]
        if self.totp_secret:
            values.append("".join(self.totp_secret.split()).upper())
        return tuple(v for v in values if v)


class SyncState(StrEnum):
    DISABLED = "disabled"
    STARTING = "starting"
    BOOTSTRAPPING = "bootstrapping"
    RUNNING = "running"
    BACKOFF = "backoff"
    FAILED = "failed"
    STOPPED = "stopped"


class _SyncFailure(Exception):
    """A failed step. ``fatal`` failures need a human (or time), so they back off long.

    ``reason`` is the supervisor's own wording and is logged; ``detail`` is ``ob``'s output,
    which can name notes, so it goes to ``last_error`` and DEBUG only.
    """

    def __init__(self, reason: str, *, fatal: bool, detail: str | None = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.fatal = fatal
        self.detail = detail


@dataclass(frozen=True)
class _CmdResult:
    returncode: int | None  # None: timed out and killed
    stdout: str  # already redacted
    stderr: str  # already redacted


@dataclass(frozen=True)
class _RunOutcome:
    returncode: int
    duration: float
    auth_failed: bool
    fatal_reason: str | None
    last_error_line: str | None


def _child_env() -> dict[str, str]:
    return {
        key: value
        for key, value in os.environ.items()
        if key in _CHILD_ENV_KEYS or key.startswith("XDG_")
    }


def _is_transient(result: _CmdResult) -> bool:
    text = result.stdout + "\n" + result.stderr
    return any(marker in text for marker in _TRANSIENT_MARKERS)


def _first_line(text: str) -> str | None:
    return next((line.strip() for line in text.splitlines() if line.strip()), None)


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _signal_group(pid: int, sig: signal.Signals) -> None:
    """Signal the child's process group (the child leads its own session)."""
    try:
        os.killpg(pid, sig)
    except ProcessLookupError:
        pass
    except PermissionError:  # macOS reports EPERM for a group of zombies
        logger.debug("cannot signal process group %d", pid)


def _activity(line: str) -> str | None:
    """The counter for an ``ob sync`` progress line, by its leading verb; None if none."""
    for prefix, key in _ACTIVITY_VERBS:
        if line.startswith(prefix):
            return key
    return None


class _Digest:
    """Counts for one output stream, handed to ``emit`` at most once per ``interval``.

    The first count after an emit opens a window; the counts are emitted once it has
    lasted ``interval`` (:meth:`wait_time` reaches 0), and by :meth:`flush` at the end.
    """

    def __init__(
        self,
        keys: Sequence[str],
        interval: float,
        clock: Callable[[], float],
        emit: Callable[[dict[str, int]], None],
    ) -> None:
        self._keys = keys
        self._interval = interval
        self._clock = clock
        self._emit = emit
        self._counts = dict.fromkeys(keys, 0)
        self._due_at: float | None = None

    def add(self, key: str) -> None:
        self._counts[key] += 1
        if self._due_at is None:
            self._due_at = self._clock() + self._interval

    def wait_time(self) -> float | None:
        """Seconds until pending counts are due; None if nothing is pending."""
        if self._due_at is None:
            return None
        return max(0.0, self._due_at - self._clock())

    def flush(self) -> None:
        if self._due_at is None:
            return
        counts, self._counts = self._counts, dict.fromkeys(self._keys, 0)
        self._due_at = None
        self._emit(counts)


class SyncSupervisor:
    """Runs ``ob sync --continuous`` under supervision; see the module docstring."""

    def __init__(
        self,
        config: SyncConfig,
        *,
        backoff_initial: float = 2.0,
        backoff_max: float = 300.0,
        auth_backoff_initial: float = 900.0,
        auth_backoff_max: float = 21600.0,
        stable_after: float = 60.0,
        command_timeout: float = 120.0,
        activity_log_interval: float = 30.0,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        clock: Callable[[], float] = time.monotonic,
        rng: Callable[[], float] | None = None,
    ) -> None:
        if not 0 < backoff_initial <= backoff_max:
            raise ValueError("need 0 < backoff_initial <= backoff_max")
        if not 0 < auth_backoff_initial <= auth_backoff_max:
            raise ValueError("need 0 < auth_backoff_initial <= auth_backoff_max")
        if not activity_log_interval > 0:
            raise ValueError("need activity_log_interval > 0")
        self._config = config
        self._backoff_initial = backoff_initial
        self._backoff_max = backoff_max
        self._auth_backoff_initial = auth_backoff_initial
        self._auth_backoff_max = auth_backoff_max
        self._stable_after = stable_after
        self._command_timeout = command_timeout
        self._activity_log_interval = activity_log_interval
        self._sleep = sleep
        self._clock = clock
        self._rng = rng or secrets.SystemRandom().random
        self._secrets = config.secret_values()

        self._state = SyncState.STOPPED if config.enabled else SyncState.DISABLED
        self._task: asyncio.Task[None] | None = None
        self._stopping = False
        self._proc: asyncio.subprocess.Process | None = None
        self._launches = 0
        self._last_exit_code: int | None = None
        self._last_started: str | None = None
        self._last_error: str | None = None
        self._last_output_at: str | None = None
        # per-run flags, set by the output readers
        self._restart_requested = asyncio.Event()
        self._run_auth_failed = False
        self._run_fatal_reason: str | None = None
        self._run_last_error_line: str | None = None

    # --- public API ---------------------------------------------------------------------

    async def start(self) -> None:
        """Start supervising in a background task; returns immediately."""
        if not self._config.enabled:
            self._state = SyncState.DISABLED
            logger.info("Obsidian sync is disabled (OBSIDIAN_SYNC_ENABLED)")
            return
        if self._task is not None and not self._task.done():
            return
        self._stopping = False
        self._task = asyncio.create_task(self._supervise(), name="obsidian-sync")

    async def stop(self, timeout: float = 20.0) -> None:
        """SIGTERM the child's process group, SIGKILL it after ``timeout``, end the task."""
        self._stopping = True
        task, self._task = self._task, None
        proc = self._proc
        if proc is not None and proc.returncode is None:
            await self._terminate(proc, timeout)
        if task is not None and not task.done():
            task.cancel()
            await asyncio.wait({task})
        if task is not None and not task.cancelled() and task.exception() is not None:
            logger.error("Obsidian sync task ended with an unexpected error")
        if self._state is not SyncState.DISABLED:
            self._set_state(SyncState.STOPPED)

    def status(self) -> dict[str, Any]:
        """Health snapshot. Contains no secrets (``last_error`` is redacted)."""
        proc = self._proc
        return {
            "state": self._state.value,
            "pid": proc.pid if proc is not None and proc.returncode is None else None,
            "restarts": max(0, self._launches - 1),
            "last_exit_code": self._last_exit_code,
            "last_started": self._last_started,
            "last_error": self._last_error,
            "last_output_at": self._last_output_at,
        }

    # --- supervision loop ---------------------------------------------------------------

    async def _supervise(self) -> None:
        try:
            await self._loop()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # the background task must never die with an error
            self._last_error = self._sanitize(
                f"supervisor crashed: {type(exc).__name__}"
            )
            self._set_state(SyncState.FAILED)
            logger.error("Obsidian sync supervisor stopped: %s", self._last_error)

    async def _loop(self) -> None:
        transient = 0  # consecutive transient failures
        fatal = 0  # consecutive credential/configuration failures
        force_login = False
        relogin_spent = False  # one immediate re-login per auth-failure streak
        while not self._stop_requested():
            try:
                self._set_state(SyncState.STARTING)
                await self._bootstrap(force_login=force_login)
                force_login = False
                outcome = await self._run_child()
            except _SyncFailure as failure:
                if failure.fatal:
                    fatal += 1
                    await self._back_off(
                        SyncState.FAILED,
                        failure.reason,
                        fatal,
                        auth=True,
                        detail=failure.detail,
                    )
                else:
                    transient += 1
                    await self._back_off(
                        SyncState.BACKOFF,
                        failure.reason,
                        transient,
                        detail=failure.detail,
                    )
                continue
            except Exception as exc:
                transient += 1
                await self._back_off(
                    SyncState.BACKOFF,
                    f"unexpected error: {type(exc).__name__}",
                    transient,
                    detail=str(exc) or None,
                )
                continue
            if self._stop_requested():  # the child exited because stop() ended it
                return

            healthy = not outcome.auth_failed and outcome.fatal_reason is None
            if healthy and outcome.duration > self._stable_after:
                transient = fatal = 0
                relogin_spent = False
            if outcome.auth_failed:
                force_login = True
                reason = "Obsidian Sync rejected the stored login token"
                if self._config.has_login_credentials and not relogin_spent:
                    relogin_spent = True
                    await self._back_off(
                        SyncState.BACKOFF, reason + "; logging in again", 1
                    )
                else:
                    fatal += 1
                    await self._back_off(SyncState.FAILED, reason, fatal, auth=True)
            elif outcome.fatal_reason is not None:
                fatal += 1
                await self._back_off(
                    SyncState.FAILED, outcome.fatal_reason, fatal, auth=True
                )
            else:
                transient += 1
                await self._back_off(
                    SyncState.BACKOFF,
                    f"ob sync exited with code {outcome.returncode}",
                    transient,
                    detail=outcome.last_error_line,
                )

    async def _back_off(
        self,
        state: SyncState,
        reason: str,
        attempt: int,
        *,
        auth: bool = False,
        detail: str | None = None,
    ) -> None:
        """Record the failure and sleep before the next attempt.

        ``last_error`` (returned to the authenticated client) keeps ``ob``'s ``detail``;
        the log keeps it at DEBUG only, because ``ob`` output can name notes.
        """
        initial, cap = (
            (self._auth_backoff_initial, self._auth_backoff_max)
            if auth
            else (self._backoff_initial, self._backoff_max)
        )
        delay = min(cap, initial * 2 ** min(attempt - 1, 32))
        delay *= 1 - _JITTER * self._rng()
        self._last_error = self._sanitize(f"{reason}: {detail}" if detail else reason)
        self._set_state(state)
        if detail:
            logger.debug(
                "Obsidian sync %s detail: %s", state.value, self._sanitize(detail)
            )
        logger.warning(
            "Obsidian sync %s: %s (retrying in %.0fs)%s",
            state.value,
            self._sanitize(reason),
            delay,
            "; ob output withheld, enable DEBUG to see it" if detail else "",
        )
        await self._sleep(delay)

    # --- bootstrap ----------------------------------------------------------------------

    async def _bootstrap(self, *, force_login: bool) -> None:
        """Make sure ob is logged in and the vault is linked; skip what is already done."""
        try:
            self._config.vault_path.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise _SyncFailure(
                f"cannot create vault directory: {exc}", fatal=False
            ) from None
        linked = await self._is_linked()
        logged_in = linked and await self._is_logged_in()
        if linked and logged_in and not force_login:
            return
        if not linked and not self._config.vault_name:
            raise _SyncFailure(
                "vault is not linked to Obsidian Sync and OBSIDIAN_VAULT is not set",
                fatal=True,
            )
        if not self._config.has_login_credentials:
            raise _SyncFailure(
                "Obsidian login is required but OBSIDIAN_EMAIL/OBSIDIAN_PASSWORD are not set",
                fatal=True,
            )
        self._set_state(SyncState.BOOTSTRAPPING)
        await self._login()
        if not linked:
            await self._setup()

    async def _is_linked(self) -> bool:
        result = await self._run_cmd("sync-list-local", "--json")
        if result.returncode != 0:
            raise self._cmd_failure("sync-list-local", result, fatal=False)
        try:
            vaults = json.loads(result.stdout)["vaults"]
            paths = {os.path.abspath(str(vault["path"])) for vault in vaults}
        except ValueError, KeyError, TypeError:
            raise _SyncFailure(
                "unexpected output from ob sync-list-local --json", fatal=False
            ) from None
        return str(self._config.vault_path) in paths

    async def _is_logged_in(self) -> bool:
        # Local only: prints "Not logged in." when no token is stored (ob 0.0.14).
        result = await self._run_cmd(
            "sync-status", "--path", str(self._config.vault_path)
        )
        if result.returncode != 0:
            # exit 2: the stored vault encryption key is missing; setup must be redone
            raise self._cmd_failure("sync-status", result, fatal=result.returncode == 2)
        return _NOT_LOGGED_IN_MARKER not in result.stdout

    async def _login(self) -> None:
        config = self._config
        if not config.email or not config.password:  # checked by _bootstrap
            raise _SyncFailure("Obsidian login credentials are not set", fatal=True)
        args = ["login", "--email", config.email]
        if config.totp_secret:
            try:
                code = totp(config.totp_secret)  # as late as possible: codes live ~30 s
            except ValueError:
                raise _SyncFailure(
                    "OBSIDIAN_TOTP_SECRET is not valid base32", fatal=True
                ) from None
            args += ["--mfa", code]
        result = await self._run_cmd(*args, stdin_data=config.password, log_output=True)
        if result.returncode == 0 and _LOGIN_OK_MARKER in result.stdout:
            return
        if result.returncode == 0:
            # ob asks for a 2FA code on stdin, finds it closed, and exits 0 without a token
            raise _SyncFailure(
                "ob login did not complete; the account may need 2FA (set OBSIDIAN_TOTP_SECRET)",
                fatal=True,
            )
        # Anything but a clear network error counts as a credential problem, so a bad
        # password backs off for a long time instead of hammering the login endpoint.
        raise self._cmd_failure(
            "login",
            result,
            fatal=result.returncode is None or not _is_transient(result),
        )

    async def _setup(self) -> None:
        config = self._config
        if not config.vault_name:  # checked by _bootstrap
            raise _SyncFailure("OBSIDIAN_VAULT is not set", fatal=True)
        result = await self._run_cmd(
            "sync-setup",
            "--vault",
            config.vault_name,
            "--path",
            str(config.vault_path),
            "--device-name",
            config.device_name,
            stdin_data=config.vault_password,
            log_output=True,
        )
        if result.returncode == 0:
            return
        # exit 2: no token / wrong vault password; 3: no such vault; 1: other
        raise self._cmd_failure(
            "sync-setup",
            result,
            fatal=result.returncode is not None and not _is_transient(result),
        )

    # --- processes ----------------------------------------------------------------------

    async def _spawn(
        self, args: Sequence[str], *, with_stdin: bool
    ) -> asyncio.subprocess.Process:
        try:
            # argv list, no shell; the executable comes from trusted deployment config.
            return await asyncio.create_subprocess_exec(
                self._config.ob_path,
                *args,
                stdin=(
                    asyncio.subprocess.PIPE
                    if with_stdin
                    else asyncio.subprocess.DEVNULL
                ),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=self._config.vault_path,
                env=_child_env(),
                start_new_session=True,  # own process group, so the whole group can be killed
                limit=_STREAM_LIMIT,
            )
        except FileNotFoundError:
            raise _SyncFailure(
                f"ob executable not found: {self._config.ob_path}", fatal=True
            ) from None
        except PermissionError:
            raise _SyncFailure(
                f"ob executable is not executable: {self._config.ob_path}", fatal=True
            ) from None

    async def _run_cmd(
        self, *args: str, stdin_data: str | None = None, log_output: bool = False
    ) -> _CmdResult:
        """Run a short ob command with a timeout; the secret, if any, goes via stdin."""
        proc = await self._spawn(args, with_stdin=stdin_data is not None)
        payload = stdin_data.encode() if stdin_data is not None else None
        try:
            out, err = await asyncio.wait_for(
                proc.communicate(payload), self._command_timeout
            )
        except TimeoutError:
            _signal_group(proc.pid, signal.SIGKILL)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(proc.wait(), _KILL_WAIT)
            return _CmdResult(None, "", "")
        finally:
            # Covers cancellation too; after a normal exit it only reaps stragglers.
            _signal_group(proc.pid, signal.SIGKILL)
        stdout = self._redact(out.decode("utf-8", "replace"))
        stderr = self._redact(err.decode("utf-8", "replace"))
        if log_output:  # DEBUG only: setup output names the vault and the account
            for line in stdout.splitlines():
                if line.strip():
                    logger.debug("ob %s: %s", args[0], line)
            for line in stderr.splitlines():
                if line.strip():
                    logger.debug("ob %s (stderr): %s", args[0], line)
        return _CmdResult(proc.returncode, stdout, stderr)

    async def _run_child(self) -> _RunOutcome:
        """Run ``ob sync --continuous`` until it exits (or must be restarted)."""
        proc = await self._spawn(
            ("sync", "--path", str(self._config.vault_path), "--continuous"),
            with_stdin=False,
        )
        if (
            proc.stdout is None or proc.stderr is None
        ):  # pragma: no cover - PIPE requested
            raise _SyncFailure("ob sync started without output pipes", fatal=False)
        self._proc = proc
        self._launches += 1
        self._restart_requested = asyncio.Event()
        self._run_auth_failed = False
        self._run_fatal_reason = None
        self._run_last_error_line = None
        started = self._clock()
        self._last_started = _now()
        self._set_state(SyncState.RUNNING)
        logger.info("ob sync started (pid %d)", proc.pid)

        readers = {
            asyncio.create_task(self._pump(proc.stdout, proc.pid, is_error=False)),
            asyncio.create_task(self._pump(proc.stderr, proc.pid, is_error=True)),
        }
        waiter = asyncio.create_task(proc.wait())
        trigger = asyncio.create_task(self._restart_requested.wait())
        try:
            await asyncio.wait({waiter, trigger}, return_when=asyncio.FIRST_COMPLETED)
            if not waiter.done():
                logger.warning("restarting ob sync (pid %d)", proc.pid)
                await self._terminate(proc, 20.0)
            returncode = await waiter
        finally:
            trigger.cancel()
            waiter.cancel()
            _signal_group(
                proc.pid, signal.SIGKILL
            )  # stragglers, or the child if cancelled
            try:
                await asyncio.wait(readers, timeout=_DRAIN_WAIT)
            finally:
                for reader in readers:
                    reader.cancel()
                self._proc = None
        self._last_exit_code = returncode
        logger.info("ob sync (pid %d) exited with code %d", proc.pid, returncode)
        return _RunOutcome(
            returncode=returncode,
            duration=self._clock() - started,
            auth_failed=self._run_auth_failed,
            fatal_reason=self._run_fatal_reason,
            last_error_line=self._run_last_error_line,
        )

    async def _pump(
        self, stream: asyncio.StreamReader, pid: int, *, is_error: bool
    ) -> None:
        """Watch a child's output for known markers and log it without note names.

        Every line is logged, redacted, at DEBUG only. Above DEBUG: stdout's allowlisted
        status lines verbatim (INFO), progress lines as counts per verb (INFO), stderr
        as a line count (WARNING). Counts are logged at most once per
        ``activity_log_interval`` and once more when the stream ends.
        """
        level = logging.WARNING if is_error else logging.INFO
        digest = _Digest(
            ("lines",) if is_error else _ACTIVITY_KEYS,
            self._activity_log_interval,
            self._clock,
            (lambda c: self._log_errors(pid, c))
            if is_error
            else (lambda c: self._log_activity(pid, c)),
        )
        try:
            while True:
                wait = digest.wait_time()
                if wait == 0:  # due while lines kept arriving
                    digest.flush()
                    wait = None
                try:
                    raw = await asyncio.wait_for(stream.readline(), wait)
                except TimeoutError:  # quiet since the counts became due
                    digest.flush()
                    continue
                except ValueError:  # over _STREAM_LIMIT; the reader skips the line
                    logger.log(level, "ob[%d]: <overlong output line dropped>", pid)
                    continue
                if not raw:
                    return
                self._last_output_at = _now()
                line = self._redact(raw.decode("utf-8", "replace").rstrip())
                if not line.strip():
                    continue
                self._inspect(line, is_error=is_error)
                if not is_error and line in _STATUS_LINES:
                    logger.info("ob[%d]: %s", pid, line)
                    continue
                logger.debug("ob[%d]: %s", pid, line)
                key = "lines" if is_error else _activity(line)
                if key is not None:
                    digest.add(key)
        finally:
            digest.flush()

    @staticmethod
    def _log_activity(pid: int, counts: dict[str, int]) -> None:
        logger.info(
            "ob[%d]: sync activity: %s",
            pid,
            " ".join(f"{key}={counts[key]}" for key in _ACTIVITY_KEYS),
        )

    @staticmethod
    def _log_errors(pid: int, counts: dict[str, int]) -> None:
        lines = counts["lines"]
        logger.warning(
            "ob[%d]: %d %s of error output withheld; enable DEBUG to see them",
            pid,
            lines,
            "line" if lines == 1 else "lines",
        )

    def _inspect(self, line: str, *, is_error: bool) -> None:
        if _AUTH_MARKER in line:
            # ob keeps retrying a rejected token forever; restart it with a fresh login.
            self._run_auth_failed = True
            self._restart_requested.set()
        for marker, reason in _FATAL_MARKERS:
            if marker in line:
                self._run_fatal_reason = reason
        if is_error and not line.lstrip().startswith("at "):  # skip stack frames
            self._run_last_error_line = line.strip()

    async def _terminate(
        self, proc: asyncio.subprocess.Process, timeout: float
    ) -> None:
        _signal_group(proc.pid, signal.SIGTERM)
        try:
            await asyncio.wait_for(proc.wait(), timeout)
        except TimeoutError:
            logger.warning(
                "ob (pid %d) ignored SIGTERM for %.1fs; sending SIGKILL",
                proc.pid,
                timeout,
            )
            _signal_group(proc.pid, signal.SIGKILL)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(proc.wait(), _KILL_WAIT)

    # --- helpers ------------------------------------------------------------------------

    def _cmd_failure(
        self, command: str, result: _CmdResult, *, fatal: bool
    ) -> _SyncFailure:
        if result.returncode is None:
            return _SyncFailure(
                f"ob {command} timed out after {self._command_timeout:g}s", fatal=fatal
            )
        return _SyncFailure(
            f"ob {command} failed (exit {result.returncode})",
            fatal=fatal,
            detail=_first_line(result.stderr) or _first_line(result.stdout),
        )

    def _redact(self, text: str) -> str:
        return redact(text, self._secrets)

    def _sanitize(self, reason: str) -> str:
        return self._redact(reason)[:_MAX_ERROR_LEN]

    def _stop_requested(self) -> bool:
        return self._stopping

    def _set_state(self, state: SyncState) -> None:
        if state is not self._state:
            logger.info("Obsidian sync state: %s -> %s", self._state.value, state.value)
            self._state = state
