"""The bearer server owns an independent tool registry and a bounded store."""

import asyncio
from pathlib import Path

import fastmcp
import pytest

from src import server

PROJECT = "github.com/example/board"
READ = {"search_memories", "list_memories", "get_memory", "recall_memories"}
EDIT = READ | {"add_memory", "update_memory"}


@pytest.fixture
def vault(tmp_path: Path, monkeypatch):
    server.reset_services()
    monkeypatch.setenv("VAULT_PATH", str(tmp_path))
    monkeypatch.setenv("OBSIDIAN_SYNC_ENABLED", "false")
    monkeypatch.delenv("MCP_MEMORY_PROJECT", raising=False)
    yield tmp_path
    server.reset_services()


@pytest.mark.parametrize(
    ("mode", "names"),
    [("read", READ), ("edit", EDIT), ("manage", EDIT | {"remove_memory"})],
)
def test_registry(vault, mode, names):
    registry = server.create_memory_mcp(mode)
    tools = {t.name: t for t in asyncio.run(registry.list_tools())}
    assert set(tools) == names
    for name, tool in tools.items():
        assert tool.annotations.read_only_hint == (name in READ)
        assert not tool.annotations.open_world_hint
        assert "path" not in tool.parameters["properties"]
    assert not list(vault.iterdir())


def test_invalid_settings(vault, monkeypatch):
    with pytest.raises(ValueError):
        server.create_memory_mcp("invalid")
    monkeypatch.setenv("MCP_MEMORY_PROJECT", "https://example.com/not-a-key")
    with pytest.raises(ValueError):
        server.create_memory_mcp("read")


def test_hermes_setup_and_full_vault_recall(vault):
    instructions = server.install_memory("hermes")
    assert instructions["ok"]
    assert "hermes memory setup" in instructions["instructions"]
    assert "provider: obsidian-shared" in instructions["block"]
    assert not list(vault.iterdir())
    server.add_memory("The dial color is blue.", "global", title="Color")
    assert (
        server.recall_memories("dial")["memories"][0]["excerpt"]
        == "The dial color is blue."
    )
    assert server.recall_memories(" ")["error"]["code"] == "invalid_argument"


def test_read_only_metadata_and_no_stamping(vault):
    row = server.add_memory("Inspect the calibration dial.", "global", title="Global")
    server.add_memory("Hidden dial", "project", PROJECT, "Elsewhere")
    (vault / "Agents/Memories/Draft.md").write_text("draft dial")
    before = {f: f.read_bytes() for f in vault.rglob("*.md")}

    async def check():
        async with fastmcp.Client(server.create_memory_mcp("read")) as client:
            for name, args in [
                ("search_memories", {"query": "dial"}),
                ("list_memories", {"query": "Glob"}),
                ("recall_memories", {"query": "dial"}),
                ("get_memory", {"memory_id": row["memory_id"]}),
            ]:
                response = (await client.call_tool(name, args)).structured_content
                assert response["ok"]
                result = response if name == "get_memory" else response["memories"][0]
                assert result["memory_id"] == row["memory_id"] and "path" not in result
                assert "Hidden" not in str(response) and "Draft.md" not in str(response)
            for args in (
                {"query": "dial", "project": PROJECT},
                {"query": "dial", "include_deleted": True},
                {"query": "dial", "limit": 100},
                {"query": ""},
            ):
                res = await client.call_tool("search_memories", args)
                assert res.structured_content["error"]["code"] == "invalid_argument"

    asyncio.run(check())
    assert before == {f: f.read_bytes() for f in vault.rglob("*.md")}


def test_project_grant_and_conflict(vault, monkeypatch):
    monkeypatch.setenv("MCP_MEMORY_PROJECT", PROJECT.upper() + ".git")
    other = server.add_memory("other dial", "project", "other", "Private")
    shared = server.add_memory("global dial", "global", title="Common")

    async def check():
        async with fastmcp.Client(server.create_memory_mcp("manage")) as client:

            async def call(name, **args):
                return (await client.call_tool(name, args)).structured_content

            rejected = await call(
                "add_memory", title="Blocked", content="x", scope="global"
            )
            assert not rejected["ok"]
            hidden = await call(
                "get_memory", memory_id=other["memory_id"], project=PROJECT
            )
            assert hidden["error"]["code"] == "not_found"
            assert "other dial" not in str(hidden)
            for proj in (None, PROJECT, "other"):
                denied = await call(
                    "remove_memory",
                    memory_id=shared["memory_id"],
                    expected_sha256=shared["sha256"],
                    project=proj,
                )
                assert not denied["ok"]
            added = await call(
                "add_memory",
                scope="project",
                project=PROJECT,
                title="Local",
                content="local dial",
            )
            assert added["ok"] and "path" not in added
            found = await call("recall_memories", query="dial", project=PROJECT)
            assert found["total"] == 2
            assert {hit["title"] for hit in found["memories"]} == {"Local", "Common"}
            kw = {
                "memory_id": added["memory_id"],
                "project": PROJECT,
                "expected_sha256": added["sha256"],
            }
            updated = await call("update_memory", content="next", **kw)
            assert updated["ok"] and updated["sha256"] != added["sha256"]
            conflict = await call("remove_memory", **kw)
            assert conflict["error"]["code"] == "conflict"
            assert conflict["error"]["current_sha256"] == updated["sha256"]
            kw["expected_sha256"] = updated["sha256"]
            removed = await call("remove_memory", **kw)
            assert removed["ok"] and removed["deleted"]

    asyncio.run(check())
    assert server.get_memory(shared["memory_id"])["sha256"] == shared["sha256"]


def test_large_handwritten_memory_is_bounded_and_protected(vault):
    row = server.add_memory("Old body", "global", title="Large")
    note = vault / "Agents/Memories" / row["path"]
    note.write_text(note.read_text().replace("Old body", "x" * 17000))
    before = note.read_bytes()

    async def check():
        async with fastmcp.Client(server.create_memory_mcp("manage")) as client:

            async def call(name, **args):
                return (await client.call_tool(name, args)).structured_content

            args = {"memory_id": row["memory_id"]}
            item = await call("get_memory", **args)
            found = await call("search_memories", query="Large")
            for record in (item, found["memories"][0]):
                assert record["truncated"] and len(record["content"]) == 16000
            args["expected_sha256"] = item["sha256"]
            update = await call("update_memory", content="new", **args)
            remove = await call("remove_memory", **args)
            for response in (update, remove):
                assert response["error"]["code"] == "too_large"

    asyncio.run(check())
    assert note.read_bytes() == before
