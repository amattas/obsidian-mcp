"""Opt-in integration with a real Hermes installation, using only a temporary vault."""

import logging
import os
import secrets
import shutil
import socket
import subprocess
import threading
import time
from pathlib import Path

import pytest
import uvicorn

from src import server, server_remote

ROOT = Path(__file__).resolve().parents[2]
PROVIDER = ROOT / "integrations" / "hermes" / "obsidian-shared"

# Import in the Hermes environment, never in the server's Python process.
EXERCISE = """
import json, os
from plugins.memory import load_memory_provider,discover_memory_providers
from agent.memory_manager import MemoryManager
assert any(row[0]=="obsidian-shared" and row[2] for row in discover_memory_providers())
provider = load_memory_provider("obsidian-shared")
assert provider and provider.is_available()
manager=MemoryManager()
manager.add_provider(provider)
manager.initialize_all("integration",hermes_home=os.environ["HERMES_HOME"],agent_context="primary")
try:
    assert "shared_get" in manager.get_all_tool_names()
    def call(name,**args):
        data=json.loads(manager.handle_tool_call("shared_"+name,args))
        assert data.get("ok"),data
        return data
    first=manager.prefetch_all("What color is the kiwi dial?",session_id="integration")
    assert "blue" in first and "crimson" in first and "indigo" not in first,first
    assert len(call("search",query="kiwi")["memories"])==2
    row=call("add",title="Supplier",content="The mango crate is green",scope="project")
    key=row["memory_id"]
    assert "green" in manager.prefetch_all("Where is the mango crate?",session_id="integration")
    old=call("get",memory_id=key)
    args=dict(memory_id=key,expected_sha256=old["sha256"])
    current=call("update",content="The mango crate is yellow",**args)
    conflict=json.loads(manager.handle_tool_call("shared_update", dict(content="stale",**args)))
    assert conflict["error"]["code"]=="conflict",conflict
    assert "yellow" in call("get",memory_id=key)["content"]
    assert call("remove",memory_id=key,expected_sha256=current["sha256"])["deleted"]
    assert "yellow" not in manager.prefetch_all("mango",session_id="integration")
    assert "blue" in manager.prefetch_all("kiwi",session_id="integration")
finally:
    manager.shutdown_all()
"""


def test_real_hermes(tmp_path, monkeypatch):
    python = os.environ.get("HERMES_TEST_PYTHON")
    if not python:
        pytest.skip("Set HERMES_TEST_PYTHON to a Hermes environment interpreter")
    home = tmp_path / "profile"
    shutil.copytree(
        PROVIDER,
        home / "plugins" / "obsidian-shared",
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    (home / "config.yaml").write_text("memory:\n  provider: obsidian-shared\n")
    vault = tmp_path / "vault"
    vault.mkdir()
    token = secrets.token_hex(32)
    project = "example.com/test/repo"
    monkeypatch.setenv("MCP_MEMORY_PROJECT", project)
    monkeypatch.setenv("VAULT_PATH", str(vault))
    monkeypatch.setenv("OBSIDIAN_SYNC_ENABLED", "false")
    monkeypatch.setattr(
        server_remote, "_redacting_filter", server_remote._SecretRedactingFilter()
    )
    factory = logging.getLogRecordFactory()
    server.reset_services()
    store = server.get_memory_store()
    store.add("The kiwi dial is blue.", "global", title="Dials")
    store.add("A kiwi handle is crimson.", "project", project, "Handles")
    store.add("A kiwi cover is indigo.", "project", "other", "Covers")
    try:
        app = server_remote.create_app(
            None, host="127.0.0.1", memory_token=token, memory_access="manage"
        )
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            url = f"http://127.0.0.1:{sock.getsockname()[1]}/mcp"
            runner = uvicorn.Server(
                uvicorn.Config(app, log_config=None, access_log=False, ws="none")
            )
            thread = threading.Thread(
                target=runner.run, kwargs={"sockets": [sock]}, daemon=True
            )
            thread.start()
            try:
                for _ in range(200):
                    if runner.started:
                        break
                    time.sleep(0.025)
                assert runner.started
                env = {
                    "HOME": str(tmp_path),
                    "PATH": os.environ["PATH"],
                    "HERMES_HOME": str(home),
                    "OBSIDIAN_SHARED_URL": url,
                    "OBSIDIAN_SHARED_TOKEN": token,
                    "OBSIDIAN_SHARED_PROJECT": project,
                    "OBSIDIAN_SHARED_WRITES": "manage",
                }
                subprocess.run(
                    [os.path.abspath(python), "-c", EXERCISE],
                    env=env,
                    cwd=tmp_path,
                    timeout=75,
                    check=True,
                )
                assert any(
                    r["deleted"]
                    for r in store.search(project=project, include_deleted=True)[
                        "memories"
                    ]
                )
            finally:
                runner.should_exit = True
                thread.join(5)
    finally:
        logging.setLogRecordFactory(factory)
        server.reset_services()
