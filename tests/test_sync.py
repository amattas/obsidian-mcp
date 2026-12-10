"""Tests for src/services/sync.py, driven against a fake `ob` executable."""

import asyncio
import itertools
import json
import logging
import os
import stat
import sys
import textwrap
import time
from pathlib import Path

import pytest

from src.services.sync import (
    SyncConfig,
    SyncState,
    SyncSupervisor,
    redact,
    totp,
)

EMAIL = "alice@example.com"
PASSWORD = "hunter2-Pa$$ w0rd"
VAULT_PASSWORD = "vault-e2ee-s3cret"
TOTP_SECRET = "JBSWY3DPEHPK3PXP"
SECRETS = (EMAIL, PASSWORD, VAULT_PASSWORD, TOTP_SECRET)

# The fake behaves like `ob` 0.0.14 (see DECISIONS.md "ob CLI findings"): local state lives
# in files under STATE, per-invocation behaviour is scripted through control.json, and every
# invocation is appended to calls.jsonl (argv, stdin, env names, cwd, pid).
FAKE_OB = textwrap.dedent(
    """\
    #!{python}
    import json, os, signal, subprocess, sys, time
    from pathlib import Path

    STATE = Path({state!r})
    args = sys.argv[1:]
    cmd = args[0] if args else ""
    data = sys.stdin.read()
    with (STATE / "calls.jsonl").open("a") as fh:
        fh.write(json.dumps({{"cmd": cmd, "args": args, "stdin": data,
                             "env": sorted(os.environ), "cwd": os.getcwd(),
                             "pid": os.getpid()}}) + "\\n")
    control_file = STATE / "control.json"
    control = json.loads(control_file.read_text()) if control_file.exists() else {{}}
    steps = control.get(cmd, [])
    counter = STATE / ("count-" + cmd)
    n = int(counter.read_text()) if counter.exists() else 0
    counter.write_text(str(n + 1))
    spec = steps[min(n, len(steps) - 1)] if steps else {{}}

    def opt(name):
        return args[args.index(name) + 1] if name in args else None

    if spec.get("stdout"):
        print(spec["stdout"], flush=True)
    if spec.get("stderr"):
        print(spec["stderr"], file=sys.stderr, flush=True)
    if "exit" in spec:
        sys.exit(spec["exit"])

    linked, token = STATE / "linked", STATE / "token"
    if cmd == "sync-list-local":
        vaults = [{{"id": "v1", "path": linked.read_text(), "host": "h"}}] if linked.exists() else []
        print(json.dumps({{"vaults": vaults}}, indent=2))
    elif cmd == "sync-status":
        if not linked.exists():
            print("No sync configuration found", file=sys.stderr)
            sys.exit(3)
        if not token.exists():
            print("Not logged in.")
        print("Sync Configuration:")
    elif cmd == "login":
        token.write_text("tok")
        print("Logged in as Test (" + opt("--email") + ")")
    elif cmd == "sync-setup":
        linked.write_text(opt("--path"))
        print("Vault configured successfully!")
    elif cmd == "sync":
        if spec.get("ignore_term"):
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
        else:
            signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
        if spec.get("grandchild"):
            gc = subprocess.Popen([sys.executable, "-c",
                "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(600)"])
            (STATE / "grandchild.pid").write_text(str(gc.pid))
        (STATE / "sync.pid").write_text(str(os.getpid()))
        print("Starting sync:", flush=True)
        while True:
            time.sleep(0.05)
    """
)


class FakeOb:
    def __init__(self, root: Path) -> None:
        self.state = root / "state"
        self.state.mkdir()
        self.vault = root / "vault"
        self.path = root / "bin" / "ob"
        self.path.parent.mkdir()
        self.path.write_text(
            FAKE_OB.format(python=sys.executable, state=str(self.state))
        )
        self.path.chmod(self.path.stat().st_mode | stat.S_IXUSR)

    def control(self, **steps: list[dict]) -> None:
        (self.state / "control.json").write_text(json.dumps(steps))

    def link(self, *, logged_in: bool = True) -> None:
        (self.state / "linked").write_text(str(self.vault))
        if logged_in:
            (self.state / "token").write_text("tok")

    def calls(self) -> list[dict]:
        log = self.state / "calls.jsonl"
        if not log.exists():
            return []
        return [json.loads(line) for line in log.read_text().splitlines()]

    def cmds(self) -> list[str]:
        return [c["cmd"] for c in self.calls()]

    def config(self, **overrides) -> SyncConfig:
        values = {
            "ob_path": str(self.path),
            "vault_path": self.vault,
            "vault_name": "My Vault",
            "device_name": "mcp-test",
            "email": EMAIL,
            "password": PASSWORD,
            "vault_password": VAULT_PASSWORD,
            "totp_secret": None,
        }
        values.update(overrides)
        return SyncConfig(**values)


class FakeSleep:
    """Records requested delays; returns at once until `block_after` calls, then parks."""

    def __init__(self, block_after: int = 1_000) -> None:
        self.delays: list[float] = []
        self.block_after = block_after

    async def __call__(self, delay: float) -> None:
        self.delays.append(delay)
        if len(self.delays) >= self.block_after:
            await asyncio.Event().wait()
        await asyncio.sleep(0)


def drive(config, until, *, sleep=None, stop_timeout=2.0, timeout=15.0, **kwargs):
    """Start a supervisor, wait for `until(supervisor, sleep)`, stop it; return results."""
    sleeper = sleep or FakeSleep()

    async def main():
        sup = SyncSupervisor(config, sleep=sleeper, rng=lambda: 0.0, **kwargs)
        await sup.start()
        deadline = time.monotonic() + timeout
        while not until(sup, sleeper):
            if time.monotonic() > deadline:
                await sup.stop(timeout=stop_timeout)
                raise AssertionError(f"condition not reached; status={sup.status()}")
            await asyncio.sleep(0.01)
        snapshot = sup.status()
        await sup.stop(timeout=stop_timeout)
        return sup, sleeper, snapshot

    return asyncio.run(main())


def running(sup, _sleep) -> bool:
    """The sync child is up and has printed something (so the fake recorded its call)."""
    status = sup.status()
    return status["state"] == SyncState.RUNNING and status["last_output_at"] is not None


def assert_no_secrets(text: str) -> None:
    for secret in SECRETS:
        assert secret not in text


def messages(caplog, level: int, *, exact: bool = True) -> list[str]:
    """Messages logged at `level` (or at `level` and above when not `exact`)."""
    return [
        r.getMessage()
        for r in caplog.records
        if (r.levelno == level if exact else r.levelno >= level)
    ]


def logged(caplog, text: str) -> bool:
    return any(text in r.getMessage() for r in caplog.records)


def pid_gone(pid: int, wait: float = 3.0) -> bool:
    deadline = time.monotonic() + wait
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.02)
    return False


@pytest.fixture
def fake_ob(tmp_path) -> FakeOb:
    return FakeOb(tmp_path)


# --- TOTP / redaction / config ---------------------------------------------------------

RFC6238_SEED = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"  # base32("12345678901234567890")


@pytest.mark.parametrize(
    ("seed", "at", "expected"),
    [
        (RFC6238_SEED, 59, "94287082"),
        (RFC6238_SEED, 1111111109, "07081804"),
        (RFC6238_SEED, 1111111111, "14050471"),
        (RFC6238_SEED, 1234567890, "89005924"),
        (RFC6238_SEED, 2000000000, "69279037"),
        (RFC6238_SEED, 20000000000, "65353130"),
        # Seeds as authenticator apps display them: lower case, grouped, unpadded.
        ("gezd gnbv gy3t qojq gezd gnbv gy3t qojq", 59, "94287082"),
    ],
)
def test_totp_rfc6238_sha1_vectors(seed, at, expected):
    assert totp(seed, at, digits=8) == expected
    assert totp(seed, at) == expected[-6:]


@pytest.mark.parametrize(
    ("text", "secrets", "expected"),
    [
        ("nothing to hide", [PASSWORD], "nothing to hide"),
        (f"pw={PASSWORD}!", [PASSWORD], "pw=[REDACTED]!"),
        (
            f"{EMAIL} and {VAULT_PASSWORD}",
            [EMAIL, VAULT_PASSWORD],
            "[REDACTED] and [REDACTED]",
        ),
        # longest secret first, so a shorter secret that prefixes it leaves no fragment
        ("abcdef", ["abc", "abcdef"], "[REDACTED]"),
        # JSON-escaped and URL-encoded renderings of a secret
        ('{"p": "a\\"b"}', ['a"b'], '{"p": "[REDACTED]"}'),
        ("q=a%20b%26c", ["a b&c"], "q=[REDACTED]"),
        # token-shaped key/value pairs even when the value is not a configured secret
        ("{ token: 'abc123def', id: 'v1' }", [], "{ token: [REDACTED], id: 'v1' }"),
        (
            '{"password":"zzz","keyhash":"k1"}',
            [],
            '{"password":[REDACTED],"keyhash":[REDACTED]}',
        ),
        ("Authorization: Bearer abc.def", [], "Authorization: [REDACTED]"),
        ("", [PASSWORD], ""),
        ("empty secrets ignored", ["", None], "empty secrets ignored"),
    ],
)
def test_redact_matrix(text, secrets, expected):
    assert redact(text, secrets) == expected


BASE_ENV = {"VAULT_PATH": "/data/vault"}


@pytest.mark.parametrize(
    ("env", "expected"),
    [
        (
            BASE_ENV,
            {"ob_path": "ob", "enabled": True, "email": None, "totp_secret": None},
        ),
        (
            {
                **BASE_ENV,
                "OB_PATH": "/app/node_modules/.bin/ob",
                "OBSIDIAN_VAULT": "Notes",
                "OBSIDIAN_DEVICE_NAME": "gke",
                "OBSIDIAN_EMAIL": EMAIL,
                "OBSIDIAN_PASSWORD": PASSWORD,
                "OBSIDIAN_VAULT_PASSWORD": VAULT_PASSWORD,
                "OBSIDIAN_TOTP_SECRET": TOTP_SECRET,
            },
            {
                "ob_path": "/app/node_modules/.bin/ob",
                "vault_name": "Notes",
                "device_name": "gke",
                "email": EMAIL,
                "password": PASSWORD,
                "vault_password": VAULT_PASSWORD,
                "totp_secret": TOTP_SECRET,
            },
        ),
        ({**BASE_ENV, "OBSIDIAN_PASSWORD": ""}, {"password": None}),
        ({**BASE_ENV, "OBSIDIAN_SYNC_ENABLED": "False"}, {"enabled": False}),
        ({"OBSIDIAN_SYNC_ENABLED": "0"}, {"enabled": False}),
        ({**BASE_ENV, "OBSIDIAN_SYNC_ENABLED": "yes"}, {"enabled": True}),
    ],
)
def test_config_from_env(env, expected):
    config = SyncConfig.from_env(env)
    for name, value in expected.items():
        assert getattr(config, name) == value
    assert config.vault_path.is_absolute()
    assert_no_secrets(repr(config))


@pytest.mark.parametrize(
    "env",
    [
        {"OBSIDIAN_PASSWORD": PASSWORD},  # enabled but no VAULT_PATH
        {**BASE_ENV, "OBSIDIAN_SYNC_ENABLED": "maybe", "OBSIDIAN_PASSWORD": PASSWORD},
        {**BASE_ENV, "OBSIDIAN_TOTP_SECRET": "!!bad-seed!!", "OBSIDIAN_EMAIL": EMAIL},
    ],
)
def test_config_from_env_rejects_invalid_without_leaking(env):
    with pytest.raises(ValueError) as excinfo:
        SyncConfig.from_env(env)
    assert_no_secrets(str(excinfo.value))
    assert "bad-seed" not in str(excinfo.value)


# --- supervisor -------------------------------------------------------------------------


def test_disabled_mode_never_spawns(fake_ob):
    config = SyncConfig.from_env(
        {"OBSIDIAN_SYNC_ENABLED": "false", "OB_PATH": str(fake_ob.path)}
    )

    async def main():
        sup = SyncSupervisor(config)
        await sup.start()
        await asyncio.sleep(0.05)
        await sup.stop()
        return sup.status()

    status = asyncio.run(main())
    assert status["state"] == SyncState.DISABLED
    assert status["pid"] is None
    assert fake_ob.calls() == []


def test_already_linked_skips_bootstrap(fake_ob):
    fake_ob.link()
    sup, sleeper, snapshot = drive(fake_ob.config(), running)

    assert fake_ob.cmds() == ["sync-list-local", "sync-status", "sync"]
    assert fake_ob.calls()[-1]["args"] == [
        "sync",
        "--path",
        str(fake_ob.vault),
        "--continuous",
    ]
    assert snapshot["pid"] == fake_ob.calls()[-1]["pid"]
    assert snapshot["last_started"] is not None
    assert sleeper.delays == []
    assert sup.status()["state"] == SyncState.STOPPED
    assert sup.status()["pid"] is None


def test_fresh_bootstrap_sequence_keeps_secrets_out(fake_ob, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG, logger="src.services.sync")
    for name, value in {
        "OBSIDIAN_EMAIL": EMAIL,
        "OBSIDIAN_PASSWORD": PASSWORD,
        "OBSIDIAN_VAULT_PASSWORD": VAULT_PASSWORD,
        "OBSIDIAN_TOTP_SECRET": TOTP_SECRET,
        "MCP_API_KEY": "mcp-key-value",
    }.items():
        monkeypatch.setenv(name, value)
    leak = " ".join(SECRETS) + f" token: 'tok-{PASSWORD}'"
    fake_ob.control(
        login=[{"stderr": f"debug echo {leak}"}],
        **{"sync-setup": [{"stdout": f"setup echo {leak}"}]},
        sync=[{"stdout": f"sync echo {leak}", "stderr": f"err echo {leak}"}],
    )
    config = fake_ob.config(totp_secret=TOTP_SECRET)

    _, _, snapshot = drive(config, running)

    calls = fake_ob.calls()
    assert [c["cmd"] for c in calls] == [
        "sync-list-local",
        "login",
        "sync-setup",
        "sync",
    ]
    login, setup = calls[1], calls[2]
    assert login["args"][:3] == ["login", "--email", EMAIL]
    assert (
        login["args"][3] == "--mfa"
        and login["args"][4].isdigit()
        and len(login["args"][4]) == 6
    )
    assert login["stdin"] == PASSWORD
    assert setup["args"] == [
        "sync-setup",
        "--vault",
        "My Vault",
        "--path",
        str(fake_ob.vault),
        "--device-name",
        "mcp-test",
    ]
    assert setup["stdin"] == VAULT_PASSWORD
    for call in calls:
        assert PASSWORD not in call["args"] and VAULT_PASSWORD not in call["args"]
        assert TOTP_SECRET not in call["args"]
        assert not [k for k in call["env"] if k.startswith(("OBSIDIAN_", "MCP_"))]
        assert call["cwd"] == os.path.realpath(fake_ob.vault)
        if call["cmd"] not in {"login", "sync-setup"}:
            assert call["stdin"] == ""

    log_text = "\n".join(r.getMessage() for r in caplog.records)
    assert "sync echo" in log_text and "err echo" in log_text  # output was streamed
    assert_no_secrets(log_text)
    assert "tok-" not in log_text
    assert_no_secrets(json.dumps(snapshot))
    assert set(snapshot) == {
        "state",
        "pid",
        "restarts",
        "last_exit_code",
        "last_started",
        "last_error",
        "last_output_at",
    }


@pytest.mark.parametrize(
    ("run_seconds", "expected_delays"),
    [
        (0, [1.0, 2.0, 4.0, 4.0, 4.0]),  # exponential, capped at backoff_max
        (61, [1.0, 1.0, 1.0, 1.0, 1.0]),  # every run stayed up > 60 s: backoff resets
    ],
)
def test_restart_backoff(fake_ob, caplog, run_seconds, expected_delays):
    caplog.set_level(logging.DEBUG, logger="src.services.sync")
    fake_ob.link()
    fake_ob.control(sync=[{"exit": 1, "stderr": "Sync failed: boom"}])
    clock = itertools.count(step=run_seconds).__next__
    sleeper = FakeSleep(block_after=len(expected_delays))

    _, sleeper, snapshot = drive(
        fake_ob.config(),
        lambda s, sl: len(sl.delays) == len(expected_delays),
        sleep=sleeper,
        clock=clock,
        backoff_initial=1.0,
        backoff_max=4.0,
    )

    assert sleeper.delays == expected_delays
    assert fake_ob.cmds().count("sync") == len(expected_delays)
    assert snapshot["state"] == SyncState.BACKOFF
    assert snapshot["last_exit_code"] == 1
    assert snapshot["restarts"] == len(expected_delays) - 1
    assert snapshot["last_error"] == "ob sync exited with code 1: Sync failed: boom"
    # ob's own words can name notes: above DEBUG only the supervisor's reason is logged
    assert not [m for m in messages(caplog, logging.INFO, exact=False) if "boom" in m]
    assert (
        "Obsidian sync backoff: ob sync exited with code 1 (retrying in 1s);"
        " ob output withheld, enable DEBUG to see it"
    ) in messages(caplog, logging.WARNING)
    assert logged(caplog, "Sync failed: boom")  # at DEBUG
    assert len(
        [m for m in messages(caplog, logging.WARNING) if "error output" in m]
    ) == len(expected_delays)


@pytest.mark.parametrize(
    ("linked", "control", "failing_cmd", "reason", "raw"),
    [
        (
            False,
            {"login": [{"exit": 2, "stderr": f"Login failed: wrong {PASSWORD}"}]},
            "login",
            "login",
            "Login failed: wrong",
        ),
        # ob 0.0.14 exits 0 without logging in when 2FA is required and no code is given
        (False, {"login": [{"exit": 0, "stdout": ""}]}, "login", "2FA", None),
        (
            False,
            {"sync-setup": [{"exit": 2, "stderr": "Failed to validate password."}]},
            "sync-setup",
            "validate password",
            "Failed to validate password.",
        ),
        (
            True,
            {
                "sync": [
                    {
                        "exit": 1,
                        "stderr": "Your subscription to Obsidian Sync has expired",
                    }
                ]
            },
            "sync",
            "subscription",
            "Your subscription",
        ),
    ],
)
def test_fatal_failures_land_in_failed_without_rapid_retries(
    fake_ob, caplog, linked, control, failing_cmd, reason, raw
):
    caplog.set_level(logging.DEBUG, logger="src.services.sync")
    if linked:
        fake_ob.link()
    fake_ob.control(**control)

    _, sleeper, snapshot = drive(
        fake_ob.config(),
        lambda s, sl: len(sl.delays) == 1,
        sleep=FakeSleep(block_after=1),
        auth_backoff_initial=900.0,
    )

    assert snapshot["state"] == SyncState.FAILED
    assert sleeper.delays == [900.0]
    assert fake_ob.cmds().count(failing_cmd) == 1
    assert reason in snapshot["last_error"]
    assert_no_secrets(json.dumps(snapshot))
    above_debug = messages(caplog, logging.INFO, exact=False)
    assert [m for m in above_debug if "Obsidian sync failed" in m]
    if raw is not None:  # ob's own output is DEBUG-only
        assert not [m for m in above_debug if raw in m]
        assert raw in "\n".join(messages(caplog, logging.DEBUG))


@pytest.mark.parametrize(
    ("overrides", "fragment"),
    [
        ({"password": None}, "OBSIDIAN_PASSWORD"),
        ({"vault_name": None}, "OBSIDIAN_VAULT"),
        ({"ob_path": "/nonexistent/bin/ob"}, "not found"),
    ],
)
def test_missing_config_or_binary_fails_without_raising(fake_ob, overrides, fragment):
    _, _, snapshot = drive(
        fake_ob.config(**overrides),
        lambda s, sl: len(sl.delays) == 1,
        sleep=FakeSleep(block_after=1),
    )
    assert snapshot["state"] == SyncState.FAILED
    assert fragment in snapshot["last_error"]
    assert "sync-setup" not in fake_ob.cmds()
    assert "sync" not in fake_ob.cmds()


def test_auth_rejected_while_syncing_forces_one_relogin(fake_ob):
    fake_ob.link()
    fake_ob.control(
        sync=[
            {"stderr": "Failed to authenticate: Invalid token"},
            {},
        ]
    )

    _, sleeper, snapshot = drive(
        fake_ob.config(),
        lambda s, sl: fake_ob.cmds().count("sync") == 2 and running(s, sl),
    )

    assert fake_ob.cmds() == [
        "sync-list-local",
        "sync-status",
        "sync",
        "sync-list-local",
        "sync-status",
        "login",
        "sync",
    ]
    assert snapshot["restarts"] == 1
    assert len(sleeper.delays) == 1 and sleeper.delays[0] < 60


def test_stop_kills_stubborn_child_and_its_group(fake_ob):
    fake_ob.link()
    fake_ob.control(sync=[{"ignore_term": True, "grandchild": True}])
    grandchild_file = fake_ob.state / "grandchild.pid"

    started = time.monotonic()
    sup, _, snapshot = drive(
        fake_ob.config(),
        lambda s, sl: running(s, sl) and grandchild_file.exists(),
        stop_timeout=0.3,
    )

    assert time.monotonic() - started < 10
    assert pid_gone(snapshot["pid"])
    assert pid_gone(int(grandchild_file.read_text()))
    assert sup.status()["state"] == SyncState.STOPPED


# --- sync output logging ----------------------------------------------------------------
# ob 0.0.14 prints per-file progress on stdout as `<verb> <vault-relative path>` and errors
# (often with a path) on stderr; see DECISIONS.md "ob CLI findings" 10. Note names are
# private, so above DEBUG only counts and exact, path-free status lines are logged.

NOTE = "Gifts/2025/Some Note.md"
STATUS_LINES = [
    "Connecting...",
    "Connection successful. Detecting changes...",
    "Fully synced",
]
ERROR_LINES = [
    f"Sync error: Error: ENOENT: no such file or directory, open '/vault/{NOTE}'",
    "    at async open (node:internal/fs/promises:639:25)",
]


@pytest.mark.parametrize(
    ("progress", "summary"),
    [
        (
            [
                f"Downloading {NOTE}",
                f"Downloaded {NOTE}",
                f"Accepted {NOTE}",
                "Downloading Gifts/2025",
            ],
            "downloaded=2 uploaded=0 deleted=0",
        ),
        (
            [
                f"Uploading file {NOTE}",
                f"Upload complete {NOTE}",
                "Uploading Gifts/2026",
                f"Deleting remote file {NOTE}",
                "Deleting remote folder Gifts/2024",
                f"Deleting {NOTE}",
                f"Removing local-only file {NOTE}",
            ],
            "downloaded=0 uploaded=2 deleted=4",
        ),
        # unknown shapes and near-misses: DEBUG only, counted nowhere
        (
            [
                "  Vault: Gifts (v1)",
                "  Excluded folders: Gifts",
                "Fully synced Gifts",
                f"Merging conflicted file {NOTE}",
                "Downloading",
                f" Uploading {NOTE}",
                f"downloading {NOTE}",
            ],
            None,
        ),
    ],
    ids=["downloads", "uploads-deletes", "unrecognised"],
)
def test_sync_output_above_debug_is_counts_and_known_status_lines(
    fake_ob, caplog, progress, summary
):
    caplog.set_level(logging.DEBUG, logger="src.services.sync")
    fake_ob.link()
    stdout = [STATUS_LINES[0], *progress, *STATUS_LINES[1:]]
    fake_ob.control(
        sync=[{"stdout": "\n".join(stdout), "stderr": "\n".join(ERROR_LINES)}]
    )

    _, _, snapshot = drive(
        fake_ob.config(),
        lambda s, sl: (
            logged(caplog, "Starting sync:") and logged(caplog, ERROR_LINES[-1].strip())
        ),
        clock=lambda: 0.0,  # the summary interval never elapses: one summary at the end
    )

    pid = snapshot["pid"]
    debug, info = messages(caplog, logging.DEBUG), messages(caplog, logging.INFO)
    for line in [*progress, *ERROR_LINES]:
        assert f"ob[{pid}]: {line}" in debug
    for line in [*STATUS_LINES, "Starting sync:"]:
        assert f"ob[{pid}]: {line}" in info
    assert [m for m in info if "sync activity" in m] == (
        [f"ob[{pid}]: sync activity: {summary}"] if summary else []
    )
    assert [m for m in messages(caplog, logging.WARNING) if f"ob[{pid}]" in m] == [
        f"ob[{pid}]: 2 lines of error output withheld; enable DEBUG to see them"
    ]
    for message in messages(caplog, logging.INFO, exact=False):
        assert "Gifts" not in message and "Some Note" not in message


@pytest.mark.parametrize(
    ("clock", "interval", "expected"),
    [
        # quiet after a burst: one summary once the interval has passed, while ob runs
        (time.monotonic, 0.2, ["downloaded=3 uploaded=0 deleted=0"]),
        # by this clock each line comes 100 s after the last: at most one per interval
        (
            itertools.count(step=100).__next__,
            30.0,
            ["downloaded=1 uploaded=0 deleted=0"] * 3,
        ),
    ],
    ids=["idle-flush", "interval-elapsed-per-line"],
)
def test_sync_activity_summary_is_rate_limited(
    fake_ob, caplog, clock, interval, expected
):
    caplog.set_level(logging.INFO, logger="src.services.sync")
    fake_ob.link()
    fake_ob.control(
        sync=[{"stdout": "\n".join(f"Downloading Gifts/{n}.md" for n in range(3))}]
    )

    def summaries() -> list[str]:
        return [
            m.split("sync activity: ")[1]
            for m in messages(caplog, logging.INFO)
            if "sync activity: " in m
        ]

    drive(
        fake_ob.config(),
        lambda s, sl: running(s, sl) and len(summaries()) == len(expected),
        clock=clock,
        activity_log_interval=interval,
    )

    assert summaries() == expected  # flushed while running; nothing left at the end
