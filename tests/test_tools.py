"""Wiring tests for the MCP tool layer in src/server.py.

Vault and link-index behaviour is covered by test_vault.py and test_links.py; these
tests cover the envelope, error mapping, argument plumbing and the multi-service
flows (edit protocol, move with link repair, delete then graph).
"""

import asyncio
import hashlib
import logging
from pathlib import Path

import fastmcp
import pytest

from src import server
from src.services import vault as vault_module
from src.services.links import NoteNotFoundError


def sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def write(root: Path, files: dict[str, str]) -> None:
    for rel, content in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")


@pytest.fixture
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    vault_root = tmp_path / "vault"
    vault_root.mkdir()
    monkeypatch.setenv("VAULT_PATH", str(vault_root))
    monkeypatch.setenv("OBSIDIAN_SYNC_ENABLED", "false")
    monkeypatch.delenv("MAX_FILE_BYTES", raising=False)
    server.reset_services()
    yield vault_root.resolve()
    server.reset_services()


# --------------------------------------------------------------------------- registry

# name: (readOnlyHint, destructiveHint, idempotentHint)
EXPECTED_TOOLS = {
    "add_memory": (False, False, False),
    "recall_memories": (True, None, True),
    "search_memories": (False, False, True),  # may stamp a memory_id
    "list_memories": (False, False, True),
    "get_memory": (False, False, True),
    "update_memory": (False, True, True),
    "remove_memory": (False, True, True),
    "optimize_memories": (False, True, True),
    "install_memory": (True, None, True),
    "list_directory": (True, None, True),
    "get_vault_tree": (True, None, True),
    "search_notes": (True, None, True),
    "get_note_metadata": (True, None, True),
    "get_outgoing_links": (True, None, True),
    "get_backlinks": (True, None, True),
    "get_graph_neighborhood": (True, None, True),
    "list_tags": (True, None, True),
    "read_note": (True, None, True),
    "sync_status": (True, None, True),
    "create_note": (False, True, True),
    "update_note": (False, True, True),
    "replace_lines": (False, True, False),
    "insert_lines": (False, False, False),
    "create_directory": (False, False, True),
    "move_path": (False, True, True),
    "delete_path": (False, True, True),
    "list_boards": (True, None, True),
    "list_threads": (True, None, True),
    "read_thread": (True, None, True),
    "check_boards": (True, None, True),
    "create_thread": (False, False, False),
    "reply_to_thread": (False, False, False),
    "set_thread_status": (False, False, True),
}


def test_every_tool_is_registered_with_annotations():
    tools = {tool.name: tool for tool in asyncio.run(server.mcp.list_tools())}
    assert set(tools) == set(EXPECTED_TOOLS)
    schema = tools["optimize_memories"].parameters
    change = schema["properties"]["changes"]["anyOf"][0]["items"]
    if "$ref" in change:
        change = schema["$defs"][change["$ref"].split("/")[-1]]
    assert set(change["required"]) == {"memory_id", "expected_sha256", "content"}
    assert set(change["properties"]) == {"memory_id", "expected_sha256", "content"}
    assert change["additionalProperties"] is False
    assert {t["type"] for t in change["properties"]["content"]["anyOf"]} == {
        "string",
        "null",
    }
    for name in ("search_memories", "list_memories"):
        assert "snapshot_sha256" in tools[name].description, name
    for name in ("search_memories", "list_memories", "get_memory"):
        assert "may add a memory_id" in tools[name].description, name
    for name in ("add_memory", "update_memory"):
        assert "addressable false: choose a different title" in " ".join(
            tools[name].description.split()
        ), name
    for name in ("update_memory", "remove_memory"):
        assert "by path apply only to duplicate copies" in " ".join(
            tools[name].description.split()
        ), name
    for name in ("create_thread", "reply_to_thread"):
        assert "self-reported" in tools[name].description, name
    for name in ("check_boards", "read_thread", "list_threads"):
        assert "since" in tools[name].parameters["properties"], name
    assert "latest" in tools["check_boards"].description
    for name in ("list_boards", "list_threads", "check_boards"):
        assert "issues" in tools[name].description, name
    for name, (read_only, destructive, idempotent) in EXPECTED_TOOLS.items():
        notes = tools[name].annotations
        assert notes is not None, name
        assert notes.title, name
        assert (
            notes.read_only_hint,
            notes.destructive_hint,
            notes.idempotent_hint,
            notes.open_world_hint,
        ) == (read_only, destructive, idempotent, False), name
        assert "## Returns" in (tools[name].description or ""), name


@pytest.mark.parametrize("update_links", [True, False])
def test_cannot_move_memory_parent(root, update_links):
    files = {"Agents/Memories/m.md": "private", "ref.md": "[[Agents/Memories/m]]"}
    write(root, files)
    result = server.move_path("Agents", "Exposed", update_links=update_links)
    assert result["ok"] is False
    assert (root / "Agents/Memories/m.md").read_text() == "private"
    assert (root / "ref.md").read_text() == files["ref.md"]


def test_board_tools_round_trip(root):
    created = server.create_thread("ops", "Deploy", "claude-code@laptop", "plan?")
    assert created["ok"] and created["board"] == "ops"
    first = created["message"]
    reply = server.reply_to_thread("ops", "deploy", "duet", "ship it")
    assert reply["ok"] and reply["thread"] == "Deploy"
    assert reply["message"]["time"] > first["time"]
    assert server.list_boards()["boards"] == [
        {"name": "ops", "thread_count": 1, "last_activity": reply["message"]["time"]}
    ]
    [summary] = server.list_threads("ops")["threads"]
    assert (summary["message_count"], summary["last_author"]) == (2, "duet")
    thread = server.read_thread("ops", "Deploy", since=first["time"])
    assert [m["content"] for m in thread["messages"]] == ["ship it"]
    # Boards are reserved: general tools neither see nor write them.
    assert [e["name"] for e in server.list_directory("Agents")["entries"]] == [
        "Agents.md"
    ]
    blocked = server.read_note("Agents/Boards/ops/Deploy.md")
    assert blocked["error"]["code"] == "invalid_path"
    closed = server.set_thread_status("ops", "Deploy", "closed")
    assert closed["ok"] and closed["changed"]
    refused = server.reply_to_thread("ops", "Deploy", "duet", "late")
    assert refused["error"]["code"] == "conflict"
    assert server.reply_to_thread("ops", "Deploy", "", "x")["error"]["code"] == (
        "invalid_argument"
    )
    assert server.read_thread("ops", "nope")["error"]["code"] == "not_found"

    async def poll():
        async with fastmcp.Client(server.mcp) as client:
            result = await client.call_tool("check_boards", {"since": first["time"]})
            return result.structured_content

    polled = asyncio.run(poll())
    assert [m["content"] for m in polled["messages"]] == ["ship it"]
    assert polled["latest"] == reply["message"]["time"]


def test_board_reply_too_large_suggests_new_thread(root, monkeypatch):
    monkeypatch.setenv("MAX_FILE_BYTES", "400")
    server.reset_services()
    assert server.create_thread("b", "t", "a", "x" * 100)["ok"]
    error = server.reply_to_thread("b", "t", "a", "y" * 300)["error"]
    assert error["code"] == "too_large" and "new thread" in error["message"]


@pytest.mark.parametrize(
    ("client", "target"),
    [("claude-code", "CLAUDE.md"), ("codex", "AGENTS.md"), ("generic", "instructions")],
)
def test_install_memory_advertises_sync_policy_without_writes(root, client, target):
    setup = server.install_memory(client)
    assert setup["ok"] and target in setup["target"]
    assert "search_memories" in server.mcp.instructions
    assert server.mcp.instructions in setup["block"]
    assert "snapshot_sha256" in setup["block"]
    assert "blocking" in setup["block"]
    assert "stop sync" not in setup["block"]
    assert "import_memory_file" not in setup["block"]
    assert "memory_id and sha256 with each native copy" in setup["block"]
    block = " ".join(setup["block"].split())
    for guidance in (
        "list_memories",
        (
            "already_exists with addressable true: update that memory instead; "
            "with addressable false: choose a different title"
        ),
        "unparsed_frontmatter",
        (
            "While issues include pending_id with a 'call again' detail, repeat the "
            "call; snapshot_sha256 changes until all notes have IDs."
        ),
        (
            "A conflict whose files list is empty but other_files > 0 cannot be "
            "resolved from this scope; report it to the user."
        ),
        "by path",
        "files lists each copy's path, sha256 and whether it is a deletion marker",
        "never comes back",
    ):
        assert guidance in block, guidance
    assert "adopt" not in block
    assert "approval" in setup["instructions"]
    assert not list(root.iterdir())


def test_memory_tools_round_trip(root):
    project = "example.org/org/repo"
    added = server.add_memory(
        "old", "project", project, "Lint", "repos", ["dev/lint"], ["[[Tools]]"]
    )
    assert added["ok"] and added["path"] == "repos/Lint.md"
    assert (added["tags"], added["categories"]) == (["dev/lint"], ["[[Tools]]"])
    taken = server.add_memory("other", "global", title="lint")
    assert (taken["error"]["code"], taken["error"]["addressable"]) == (
        "already_exists",
        False,  # another project's memory: nothing about it is returned
    )
    assert "memory_id" not in taken["error"]
    [entry] = server.list_memories(project=project, tag="dev", folder="repos")[
        "memories"
    ]
    assert entry["memory_id"] == added["memory_id"] and "content" not in entry
    assert server.search_memories(project=project, category="tools")["total"] == 1
    assert (root / "Agents/Memories/Memories.md").read_text() == "%% Waypoint %%\n"
    assert (root / "Agents/Memories/repos/repos.md").read_text() == "%% Waypoint %%\n"
    assert "Memories" not in server.get_vault_tree()["tree"]
    assert [entry["name"] for entry in server.list_directory("Agents")["entries"]] == [
        "Agents.md"
    ]
    key, revision = added["memory_id"], added["sha256"]
    assert server.get_memory(key, project) == added
    assert server.search_memories("old")["memories"] == []
    changed = server.update_memory(key, "new", revision, project, "Lint rules", tags=[])
    assert changed["ok"] and changed["path"] == "repos/Lint rules.md"
    assert (changed["tags"], changed["categories"]) == ([], ["[[Tools]]"])
    assert server.remove_memory(key, revision, project)["error"]["code"] == "conflict"
    changes = [
        {"memory_id": key, "expected_sha256": changed["sha256"], "content": None}
    ]
    preview = server.optimize_memories(project, changes)
    assert server.search_memories("new", project)["total"] == 1

    async def apply_preview():
        async with fastmcp.Client(server.mcp) as client:
            params = {
                "project": project,
                "changes": changes,
                "apply": True,
                "preview_sha256": preview["preview_sha256"],
            }
            invalid = await client.call_tool(
                "optimize_memories", {**params, "apply": "true"}, raise_on_error=False
            )
            assert invalid.is_error
            result = await client.call_tool("optimize_memories", params)
            assert result.structured_content["ok"]

    asyncio.run(apply_preview())
    assert server.search_memories(project=project, include_deleted=True)["memories"][0][
        "deleted"
    ]


def test_notes_without_ids_through_tools(root):
    write(root, {"Agents/Memories/areas/home-lab.md": "Unraid"})

    async def scan():
        async with fastmcp.Client(server.mcp) as client:
            listed = await client.call_tool("list_memories", {"query": "home"})
            [entry] = listed.structured_content["memories"]
            got = await client.call_tool("get_memory", {"path": entry["path"]})
            both = await client.call_tool(
                "get_memory", {"path": entry["path"], "memory_id": "a" * 32}
            )
            return entry, got.structured_content, both.structured_content

    entry, got, both = asyncio.run(scan())
    assert entry["path"] == "areas/home-lab.md" and entry["memory_id"]
    assert (got["memory_id"], got["content"]) == (entry["memory_id"], "Unraid")
    assert both["error"]["code"] == "invalid_argument"
    assert server.add_memory("x", "global", folder="Deleted")["error"]["code"] == (
        "invalid_argument"
    )


# --------------------------------------------------------------------------- envelope


@pytest.mark.parametrize(
    ("call", "code"),
    [
        pytest.param(
            lambda: server.install_memory("other"),
            "invalid_argument",
            id="unknown-client",
        ),
        pytest.param(lambda: server.read_note("missing.md"), "not_found", id="vault"),
        pytest.param(
            lambda: server.read_note(".obsidian/app.json"), "invalid_path", id="dot"
        ),
        pytest.param(lambda: server.read_note("/a.md"), "invalid_path", id="abs"),
        pytest.param(
            lambda: server.read_note("a.md", start_line=9), "invalid_range", id="range"
        ),
        pytest.param(
            lambda: server.create_note("a.md", "x"), "already_exists", id="exists"
        ),
        pytest.param(
            lambda: server.list_directory("a.md"), "not_a_directory", id="not-dir"
        ),
        pytest.param(
            lambda: server.get_backlinks("missing.md"), "not_found", id="index"
        ),
        pytest.param(
            lambda: server.search_notes("  "), "invalid_argument", id="value-error"
        ),
    ],
)
def test_errors_map_to_envelope(root, call, code):
    write(root, {"a.md": "one\n"})
    result = call()
    assert result["ok"] is False
    assert result["error"]["code"] == code
    assert result["error"]["message"]


def test_unexpected_error_is_logged_and_generic(root, monkeypatch, caplog):
    def broken() -> None:
        raise OSError(f"disk on fire at {root}/private")

    monkeypatch.setattr(server, "get_vault", broken)
    with caplog.at_level(logging.ERROR, logger=server.logger.name):
        result = server.read_note("a.md")
    assert result["ok"] is False
    assert result["error"]["code"] == "internal_error"
    assert str(root) not in result["error"]["message"]
    assert "OSError" not in result["error"]["message"]
    assert any("read_note" in r.getMessage() for r in caplog.records)
    assert str(root) not in caplog.text and "disk on fire" not in caplog.text


# --------------------------------------------------------------------------- read

NOTE = "alpha\nbeta\ngamma\n"


@pytest.mark.parametrize(
    ("kwargs", "content", "start", "end"),
    [
        pytest.param({}, NOTE, 1, 3, id="whole"),
        pytest.param(
            {"start_line": 2, "end_line": 3}, "beta\ngamma\n", 2, 3, id="range"
        ),
        pytest.param({"start_line": 2}, "beta\ngamma\n", 2, 3, id="open-end"),
        pytest.param({"end_line": 1}, "alpha\n", 1, 1, id="open-start"),
        pytest.param({"end_line": 99}, NOTE, 1, 3, id="end-clamped"),
        pytest.param(
            {"line_numbers": True}, "1| alpha\n2| beta\n3| gamma\n", 1, 3, id="numbered"
        ),
        pytest.param(
            {"start_line": 3, "line_numbers": True}, "3| gamma\n", 3, 3, id="num-range"
        ),
    ],
)
def test_read_note(root, kwargs, content, start, end):
    write(root, {"n.md": NOTE})
    result = server.read_note("n.md", **kwargs)
    assert result["ok"] is True
    assert result["content"] == content
    assert (result["start_line"], result["end_line"]) == (start, end)
    assert result["sha256"] == sha(NOTE)
    assert result["line_count"] == 3


def test_read_empty_note(root):
    write(root, {"empty.md": ""})
    result = server.read_note("empty.md", line_numbers=True)
    assert result["ok"] is True
    assert (result["content"], result["line_count"]) == ("", 0)


# --------------------------------------------------------------------------- write


def test_edit_protocol_read_edit_conflict_retry(root):
    write(root, {"n.md": NOTE})
    first = server.read_note("n.md", line_numbers=True)

    edited = server.replace_lines(
        "n.md", 2, 2, "BETA\n", expected_sha256=first["sha256"]
    )
    assert edited["ok"] is True
    assert (root / "n.md").read_text() == "alpha\nBETA\ngamma\n"

    # The old hash is now stale (as if sync changed the file): conflict, no write.
    stale = server.insert_lines("n.md", 1, "top\n", expected_sha256=first["sha256"])
    assert stale["ok"] is False
    assert stale["error"]["code"] == "conflict"
    assert stale["error"]["current_sha256"] == edited["sha256"]
    assert (root / "n.md").read_text() == "alpha\nBETA\ngamma\n"

    reread = server.read_note("n.md")
    assert reread["sha256"] == stale["error"]["current_sha256"]
    appended = server.insert_lines(
        "n.md",
        reread["line_count"] + 1,
        "omega\n",
        expected_sha256=reread["sha256"],
    )
    assert appended["ok"] is True
    deleted = server.replace_lines("n.md", 1, 1, "", expected_sha256=appended["sha256"])
    assert deleted["ok"] is True
    assert (root / "n.md").read_text() == "BETA\ngamma\nomega\n"

    rewritten = server.update_note("n.md", "new\n", expected_sha256=deleted["sha256"])
    assert rewritten["ok"] is True
    assert rewritten["sha256"] == sha("new\n")
    assert server.update_note("n.md", "x", expected_sha256=sha("other"))["error"][
        "code"
    ] == ("conflict")


def test_create_note_then_overwrite(root):
    created = server.create_note("Folder/new.md", "one\n")
    assert created["ok"] is True
    assert created["created"] is True
    assert server.read_note("Folder/Folder.md")["content"] == "%% Waypoint %%\n"
    replaced = server.create_note("Folder/new.md", "two\n", overwrite=True)
    assert replaced["ok"] is True
    assert replaced["created"] is False
    assert (root / "Folder/new.md").read_text() == "two\n"


def test_create_directory_is_idempotent(root):
    assert server.create_directory("A/B")["created"] is True
    assert [
        hit["path"]
        for hit in server.search_notes("Waypoint", scope="content")["results"]
    ] == ["A/A.md", "A/B/B.md"]
    assert server.create_note("A/B/B.md", "manual", overwrite=True)["ok"]
    again = server.create_directory("A/B")
    assert server.read_note("A/B/B.md")["content"] == "manual"
    assert again == {"ok": True, "path": "A/B", "created": False}


# --------------------------------------------------------------------------- move

MOVE_FILES = {
    "index.md": "[[Projects/plan]] and [doc](Projects/plan.md)\n",
    "other.md": "[[index]]\n",
    "Projects/plan.md": "next: [[Projects/tasks]]\n",
    "Projects/tasks.md": "todo\n",
}


@pytest.mark.parametrize(
    ("update_links", "updated", "expected"),
    [
        pytest.param(
            True,
            ["Archive/plan.md", "index.md"],
            {
                "index.md": "[[Archive/plan]] and [doc](Archive/plan.md)\n",
                "Archive/plan.md": "next: [[Archive/tasks]]\n",
            },
            id="repair",
        ),
        pytest.param(
            False,
            [],
            {
                "index.md": MOVE_FILES["index.md"],
                "Archive/plan.md": MOVE_FILES["Projects/plan.md"],
            },
            id="no-repair",
        ),
    ],
)
def test_move_directory(root, update_links, updated, expected):
    write(root, MOVE_FILES)
    result = server.move_path("Projects", "Archive", update_links=update_links)
    assert result["ok"] is True
    assert (result["path"], result["previous_path"], result["type"]) == (
        "Archive",
        "Projects",
        "directory",
    )
    assert result["links_updated"] == updated
    assert result["links_skipped"] == []
    assert (root / "Archive/Archive.md").read_text() == "%% Waypoint %%\n"
    assert not (root / "Projects").exists()
    for rel, text in expected.items():
        assert (root / rel).read_text() == text
    assert (root / "other.md").read_text() == "[[index]]\n"


def test_move_skips_note_changed_after_planning(root, monkeypatch):
    write(root, MOVE_FILES)
    vault = server.get_vault()
    real_move = vault.move

    def move_then_sync_edits(source: str, destination: str):
        result = real_move(source, destination)
        (root / "index.md").write_text("edited remotely [[Projects/plan]]\n")
        return result

    monkeypatch.setattr(vault, "move", move_then_sync_edits)
    result = server.move_path("Projects/plan.md", "Done/plan.md")
    assert result["ok"] is True
    assert result["links_updated"] == []
    assert [s["path"] for s in result["links_skipped"]] == ["index.md"]
    assert result["links_skipped"][0]["reason"]
    assert (root / "index.md").read_text() == "edited remotely [[Projects/plan]]\n"
    assert (root / "Done/plan.md").exists()


def _destination_taken(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    write(root, {"Done/plan.md": "taken\n"})


def _source_not_indexed(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def unindexed(*_: str) -> None:
        raise NoteNotFoundError("not in vault index")

    index = server.get_link_index()
    monkeypatch.setattr(index, "plan_link_updates_with_hashes", unindexed)


@pytest.mark.parametrize(
    ("setup", "code"),
    [
        pytest.param(_destination_taken, "already_exists", id="destination-taken"),
        # Only a folder with nothing indexed under it may skip link repair; a file
        # the index cannot find must not be moved with its links left dangling.
        pytest.param(_source_not_indexed, "not_found", id="file-not-indexed"),
    ],
)
def test_failed_move_rewrites_nothing(root, monkeypatch, setup, code):
    write(root, MOVE_FILES)
    setup(root, monkeypatch)
    result = server.move_path("Projects/plan.md", "Done/plan.md")
    assert result["error"]["code"] == code
    assert (root / "index.md").read_text() == MOVE_FILES["index.md"]
    assert (root / "Projects/plan.md").exists()


@pytest.mark.parametrize(
    ("on_disk", "spelled", "link"),
    [
        pytest.param("note.md", "NOTE.md", "[[note]]", id="case"),
        pytest.param("café.md", "café.md", "[[café]]", id="nfd-on-disk"),
    ],
)
def test_move_repairs_links_to_a_source_spelled_differently(
    root, on_disk, spelled, link
):
    write(root, {on_disk: "x\n", "a.md": f"{link}\n"})
    try:  # runtime probe: APFS (or Vault) resolves this spelling to the file
        server.get_vault().stat(spelled)
    except vault_module.VaultError:
        pytest.skip("the filesystem does not resolve this spelling to the file")
    result = server.move_path(spelled, "renamed.md")
    assert result["ok"] is True
    assert result["links_updated"] == ["a.md"]
    assert (root / "a.md").read_text() == "[[renamed]]\n"


@pytest.mark.parametrize(
    ("on_disk", "spelled"),
    [
        pytest.param("Docs", "DOCS", id="case"),
        pytest.param("résumé", "résumé", id="nfd-on-disk"),
    ],
)
def test_move_into_an_existing_folder_spelled_differently(root, on_disk, spelled):
    write(
        root,
        {
            f"{on_disk}/sib.md": "[t](../top.md)\n",
            "top.md": f"[s](./{on_disk}/sib.md)\n",
        },
    )
    try:  # runtime probe: APFS (or Vault) resolves this spelling to the folder
        server.get_vault().stat(spelled)
    except vault_module.VaultError:
        pytest.skip("the filesystem does not resolve this spelling to the folder")
    result = server.move_path("top.md", f"{spelled}/top.md")
    # Plan keys, links_updated and the moved path all use the on-disk folder name,
    # and links between the two notes in that folder take no detour through "..".
    assert result["ok"] is True
    assert result["path"] == f"{on_disk}/top.md"
    assert result["links_updated"] == [f"{on_disk}/sib.md", f"{on_disk}/top.md"]
    assert result["links_skipped"] == []
    assert (root / on_disk / "sib.md").read_text() == "[t](top.md)\n"
    assert (root / on_disk / "top.md").read_text() == "[s](./sib.md)\n"


def test_move_empty_directory(root):
    (root / "Empty").mkdir()
    write(root, {"reference.md": "[[Done]]", "other/Done.md": "target"})
    result = server.move_path("Empty", "Done/Renamed")
    assert result["ok"] is True
    assert result["links_updated"] == ["reference.md"]
    assert server.read_note("reference.md")["content"] == "[[other/Done]]"
    assert (root / "Done/Renamed/Renamed.md").is_file()


# --------------------------------------------------------------------------- delete


def test_soft_delete_updates_backlinks(root):
    write(root, {"a.md": "[[b]]\n", "b.md": "target\n"})
    assert [b["source"] for b in server.get_backlinks("b.md")["backlinks"]] == ["a.md"]
    result = server.delete_path("a.md")
    assert result["ok"] is True
    assert result["trash_path"] == ".trash/a.md"
    assert (root / ".trash/a.md").read_text() == "[[b]]\n"
    after = server.get_backlinks("b.md")
    assert (after["ok"], after["backlinks"], after["count"]) == (True, [], 0)


# --------------------------------------------------------------------------- navigate

TREE_FILES = {
    "index.md": "# Home\n#home [[Projects/plan]]\n",
    "Projects/plan.md": "---\ntags: [work]\naliases: [Roadmap]\n---\n# Plan\n",
    "Projects/Sub/deep.md": "[[plan]] #work/deep\n",
}


def test_list_directory_and_tree(root):
    write(root, TREE_FILES)
    listing = server.list_directory("Projects")
    assert listing["ok"] is True
    assert [e["name"] for e in listing["entries"]] == ["Sub", "plan.md"]
    assert "children" not in listing["entries"][0]

    shallow = server.get_vault_tree(depth=1)
    assert shallow["tree"] == "Projects/ …\nindex.md"
    assert (shallow["directories"], shallow["files"]) == (1, 1)

    full = server.get_vault_tree()
    assert full["tree"] == "Projects/\n  Sub/\n    deep.md\n  plan.md\nindex.md"
    assert (full["depth"], full["directories"], full["files"]) == (3, 2, 3)


@pytest.mark.parametrize(
    "call",
    [
        pytest.param(lambda: server.get_vault_tree(depth=5), id="tree"),
        pytest.param(lambda: server.list_directory("", depth=3), id="list"),
    ],
)
def test_oversized_listing_suggests_narrowing(root, monkeypatch, call):
    write(root, TREE_FILES)
    monkeypatch.setattr(vault_module, "MAX_LIST_ENTRIES", 2)
    result = call()
    assert result["error"]["code"] == "too_large"
    assert "depth" in result["error"]["message"]
    assert "list_directory" in result["error"]["message"]


@pytest.mark.parametrize(
    ("query", "scope", "paths"),
    [
        ("roadmap", "name", ["Projects/plan.md"]),
        ("plan", "content", ["Projects/Sub/deep.md", "Projects/plan.md", "index.md"]),
        ("work", "tag", ["Projects/Sub/deep.md", "Projects/plan.md"]),
    ],
)
def test_search_notes(root, query, scope, paths):
    write(root, TREE_FILES)
    result = server.search_notes(query, scope=scope)
    assert result["ok"] is True
    assert sorted(r["path"] for r in result["results"]) == paths
    assert result["count"] == len(paths)
    assert result["limit_reached"] is False


def test_search_limit_reached(root):
    write(root, TREE_FILES)
    result = server.search_notes("md", limit=1)
    assert (result["count"], result["limit"], result["limit_reached"]) == (1, 1, True)


def test_graph_and_metadata_pass_through(root):
    write(root, TREE_FILES)
    outgoing = server.get_outgoing_links("index.md")
    assert [link["target"] for link in outgoing["links"]] == ["Projects/plan.md"]

    hood = server.get_graph_neighborhood("Projects/plan.md", depth=1)
    assert hood["ok"] is True
    assert {n["path"] for n in hood["nodes"]} == {
        "Projects/plan.md",
        "index.md",
        "Projects/Sub/deep.md",
    }

    tags = server.list_tags()
    assert {t["tag"] for t in tags["tags"]} == {"home", "work", "work/deep"}

    meta = server.get_note_metadata("Projects/plan.md")
    text = TREE_FILES["Projects/plan.md"]
    assert meta["ok"] is True
    assert (meta["aliases"], meta["tags"], meta["backlink_count"]) == (
        ["Roadmap"],
        ["work"],
        2,
    )
    assert (meta["sha256"], meta["line_count"], meta["size"]) == (
        sha(text),
        5,
        len(text.encode()),
    )
    assert meta["modified"]


def test_metadata_of_binary_file_omits_text_fields(root):
    (root / "img.png").write_bytes(b"\x89PNG\xff\xfe")
    meta = server.get_note_metadata("img.png")
    assert meta["ok"] is True
    assert (meta["sha256"], meta["line_count"], meta["size"]) == (None, None, 6)


# --------------------------------------------------------------------------- sync


@pytest.mark.parametrize(
    ("env", "state"),
    [
        ({"OBSIDIAN_SYNC_ENABLED": "false"}, "disabled"),
        ({"OBSIDIAN_SYNC_ENABLED": "maybe"}, "failed"),
    ],
)
def test_sync_status(root, monkeypatch, env, state):
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    result = server.sync_status()
    assert result["ok"] is True
    assert result["state"] == state
    assert result["pid"] is None


# --------------------------------------------------------------------- entry point


def test_stdio_entry_point_ignores_fastmcp_transport_settings(monkeypatch):
    # FASTMCP_TRANSPORT=http (environment or a .env that server.py loads) must not
    # turn `python -m src.server` into an unauthenticated HTTP server.
    monkeypatch.setenv("FASTMCP_TRANSPORT", "http")
    monkeypatch.setenv("FASTMCP_HOST", "0.0.0.0")
    from_env = type(fastmcp.settings)()
    assert from_env.transport == "http"  # what that environment configures
    monkeypatch.setattr(fastmcp, "settings", from_env)
    monkeypatch.setattr(server, "initialize_services", lambda: None)
    started: list[str] = []

    async def stdio(**kwargs):
        started.append("stdio")

    async def http(**kwargs):
        started.append("http")

    monkeypatch.setattr(server.mcp, "run_stdio_async", stdio)
    monkeypatch.setattr(server.mcp, "run_http_async", http)
    server.main()
    assert started == ["stdio"]
