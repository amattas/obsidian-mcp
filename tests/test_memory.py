"""Shared memory contract, including native cache reconciliation."""

from concurrent.futures import ThreadPoolExecutor

import pytest

from src.services.memory import MemoryStore
from src.services.vault import Vault, VaultError


@pytest.fixture
def store(tmp_path):
    return MemoryStore(Vault(tmp_path, memory_only=True))


def test_project_search_and_reconciliation(store, tmp_path):
    assert store.search()["total"] == 0
    g = store.add("Use npm", "global")
    p = store.add("npm run lint", "project", "GitHub.com/Org/App.git/")
    other = store.add("npm run build", "project", "other")
    assert store.search()["memories"] == [g]
    assert store.search("NPM", "github.com/org/app", offset=1, limit=1)["memories"] == [
        g
    ]
    with pytest.raises(VaultError, match="not_found"):
        store.get(other["memory_id"], p["project"])
    removed = store.remove(p["memory_id"], p["sha256"], p["project"])
    restarted = MemoryStore(Vault(tmp_path, memory_only=True))
    assert restarted.search(project=p["project"])["memories"] == [g]
    assert (
        removed
        in restarted.search(project=p["project"], include_deleted=True)["memories"]
    )
    assert (
        "npm run lint"
        not in (tmp_path / "Agents/Memories" / (p["memory_id"] + ".md")).read_text()
    )
    with pytest.raises(VaultError, match="not_found"):
        restarted.update(p["memory_id"], "restore", removed["sha256"], p["project"])


@pytest.mark.parametrize(
    "args",
    [
        ("", "global"),
        ("x", "project"),
        ("x", "global", "repo"),
        ("x", "project", "../foo"),
        ("x", "project", "host/repo.git.git"),
        ("x", "project", "https://user@github.com/a/b"),
    ],
)
def test_invalid_memory(store, args):
    with pytest.raises(ValueError):
        store.add(*args)


def test_competing_writers(store, tmp_path):
    original = store.add("before", "global")

    def edit(value):
        try:
            return MemoryStore(Vault(tmp_path, memory_only=True)).update(
                original["memory_id"], value, original["sha256"]
            )
        except VaultError as error:
            return error.code

    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(edit, ["A", "B"]))
    assert "conflict" in results
    assert store.get(original["memory_id"]) in results


def test_review(store, tmp_path):
    a, b = [store.add("Use npm", "global") for _ in range(2)]
    store.add("Use npm", "project", "other")
    proposals = store.optimize()["candidates"]
    assert len(proposals) == 1
    changes = [
        {"memory_id": r["memory_id"], "expected_sha256": r["sha256"], "content": c}
        for r, c in [(a, "npm only"), (b, None)]
    ]
    preview = store.optimize(changes=changes)
    assert store.get(a["memory_id"]) == a
    assert store.get(b["memory_id"]) == b
    with pytest.raises(ValueError):
        store.optimize(
            changes=changes[:1], apply=True, preview_sha256=preview["preview_sha256"]
        )
    store.optimize(
        changes=changes, apply=True, preview_sha256=preview["preview_sha256"]
    )
    assert [m["content"] for m in store.search()["memories"]] == ["npm only"]


def test_stale_batch(store):
    a, b = [store.add("Use npm", "global") for _ in range(2)]
    changes = [
        {"memory_id": r["memory_id"], "expected_sha256": r["sha256"], "content": None}
        for r in [a, b]
    ]
    preview = store.optimize(changes=changes)
    store.update(b["memory_id"], "new", b["sha256"])
    with pytest.raises(VaultError, match="conflict"):
        store.optimize(
            changes=changes, apply=True, preview_sha256=preview["preview_sha256"]
        )
    assert store.get(a["memory_id"]) == a


def test_sync_issues(store, tmp_path):
    a = store.add("x", "global")
    b = store.add("y", "global")
    folder = tmp_path / "Agents/Memories"
    (folder / (a["memory_id"] + " (conflict).md")).write_text("other")
    (folder / ("a" * 32 + ".md")).write_text("broken")
    (folder / "profile.md").write_text("hand written")
    result = store.search()
    issues = {i["file"]: i for i in result["issues"]}
    assert issues == {
        a["memory_id"] + " (conflict).md": {
            "file": a["memory_id"] + " (conflict).md",
            "reason": "sync_copy",
            "memory_id": a["memory_id"],
            "blocking": True,
        },
        "a" * 32 + ".md": {
            "file": "a" * 32 + ".md",
            "reason": "malformed",
            "memory_id": "a" * 32,
            "blocking": True,
        },
        "profile.md": {
            "file": "profile.md",
            "reason": "foreign_file",
            "memory_id": None,
            "blocking": False,
        },
    }
    # Records no blocking issue names are still listed and editable.
    assert {m["memory_id"] for m in result["memories"]} == {
        a["memory_id"],
        b["memory_id"],
    }
    store.update(b["memory_id"], "z", b["sha256"])
    with pytest.raises(VaultError, match="conflict"):
        store.remove(a["memory_id"], a["sha256"])


_YAML_META = (
    "memory_id: {mid}\nscope: {scope}\nproject: {project}\n"
    "updated: {updated}\ndeleted: {deleted}\n"
)


@pytest.mark.parametrize(
    ("project", "scope", "updated", "deleted", "body", "expected_project"),
    [
        ("", "global", "2026-12-21T19:00:00+00:00", "false", "Use npm", None),
        ("null", "global", "'2026-12-21T19:00:00+00:00'", "false", "Use npm", None),
        ("~", "global", '"2026-12-21T19:00:00.000000+00:00"', "true", "", None),
        (
            "github.com/o/r",
            "project",
            "2026-12-21T19:00:00Z",
            "false",
            "x\n",
            "github.com/o/r",
        ),
        (
            '"github.com/o/r"',
            "project",
            "2026-12-21T19:00:00Z",
            "false",
            "x",
            "github.com/o/r",
        ),
    ],
)
def test_obsidian_rewritten_frontmatter_is_accepted(
    store, tmp_path, project, scope, updated, deleted, body, expected_project
):
    mid = "b" * 32
    folder = tmp_path / "Agents/Memories"
    folder.mkdir(parents=True)
    meta = _YAML_META.format(
        mid=mid, scope=scope, project=project, updated=updated, deleted=deleted
    )
    (folder / f"{mid}.md").write_text(f"---\n{meta}---\n{body}")
    result = store.search(project=expected_project, include_deleted=True)
    assert result["issues"] == []
    [item] = result["memories"]
    assert (item["project"], item["deleted"]) == (expected_project, deleted == "true")
    assert item["content"] == (None if deleted == "true" else body)
    if deleted == "false":
        # The next write restores the canonical encoding.
        store.update(mid, "fixed", item["sha256"], expected_project)
        assert store.get(mid, expected_project)["content"] == "fixed"


@pytest.mark.parametrize(
    "meta",
    [
        _YAML_META + "tags: [x]\n",  # unknown key
        _YAML_META.replace("deleted: {deleted}", "deleted: yes"),
        _YAML_META.replace("scope: {scope}", "scope:\n  - global"),
        _YAML_META.replace("memory_id: {mid}", "memory_id: " + "c" * 32),
        _YAML_META + "deleted: false\n",  # duplicate key
    ],
)
def test_invalid_rewritten_frontmatter_is_malformed(store, tmp_path, meta):
    mid = "b" * 32
    folder = tmp_path / "Agents/Memories"
    folder.mkdir(parents=True)
    text = meta.format(
        mid=mid,
        scope="global",
        project="",
        updated="2026-12-21T19:00:00Z",
        deleted="false",
    )
    (folder / f"{mid}.md").write_text(f"---\n{text}---\nbody")
    assert store.search()["issues"][0]["reason"] == "malformed"


def test_import_foreign_file(store, tmp_path):
    folder = tmp_path / "Agents/Memories"
    folder.mkdir(parents=True)
    (folder / "profile.md").write_text("Prefers conda")
    preview = store.import_file("profile.md", "project", "Example.org/O/R")
    assert preview["imported"] is False and preview["content"] == "Prefers conda"
    assert (folder / "profile.md").exists()
    with pytest.raises(VaultError, match="conflict"):
        store.import_file("profile.md", "global", expected_sha256="0" * 64)
    done = store.import_file(
        "profile.md", "project", "example.org/o/r", expected_sha256=preview["sha256"]
    )
    assert done["imported"] is True
    assert done["trash_path"] == ".trash/Agents/Memories/profile.md"
    assert not (folder / "profile.md").exists()
    assert (tmp_path / done["trash_path"]).read_text() == "Prefers conda"
    result = store.search(project="example.org/o/r")
    assert result["issues"] == []
    assert result["memories"] == [done["memory"]]
    assert done["memory"]["content"] == "Prefers conda"


@pytest.mark.parametrize(
    "file",
    [
        "{id}.md",
        "{ID}.md",  # the record itself on a case-insensitive filesystem
        "{id} (conflict).md",
        "{ID} 1.md",
        "../x.md",
        "sub/x.md",
        "notes.txt",
        "",
        "missing.md",
    ],
)
def test_import_refuses_records_copies_and_bad_paths(store, tmp_path, file):
    record = store.add("x", "global")
    mid = record["memory_id"]
    folder = tmp_path / "Agents/Memories"
    (folder / f"{mid} (conflict).md").write_text("stale copy")
    (folder / f"{mid.upper()} 1.md").write_text("stale copy")
    name = file.format(id=mid, ID=mid.upper())
    for expected_sha256 in (None, "0" * 64):
        with pytest.raises((ValueError, VaultError)):
            store.import_file(name, "global", expected_sha256=expected_sha256)
    assert store.get(mid) == record
    assert {i["reason"] for i in store.search()["issues"]} == {"sync_copy"}


def test_capacity_preserves_access(store, tmp_path, monkeypatch):
    monkeypatch.setattr("src.services.vault.MAX_LIST_ENTRIES", 2)
    a = store.add("x", "global")
    (tmp_path / "Agents/Memories/readme.txt").write_text("manual")
    with pytest.raises(VaultError, match="too_large"):
        store.add("y", "global")
    assert store.search()["memories"] == [a]
    store.remove(a["memory_id"], a["sha256"])


def test_preflight_merge_and_preserve_sources_on_failure(tmp_path, monkeypatch):
    vault = Vault(tmp_path, max_file_bytes=300, memory_only=True)
    store = MemoryStore(vault)
    a, b = [store.add("old", "global") for _ in range(2)]
    changes = [
        {"memory_id": r["memory_id"], "expected_sha256": r["sha256"], "content": c}
        for r, c in [(a, None), (b, "💾" * 75)]
    ]
    with pytest.raises(VaultError, match="too_large"):
        store.optimize(changes=changes)
    changes[1]["content"] = "new"
    preview = store.optimize(changes=changes)
    write = vault.write_file

    def fail_merge(path, *args, **kw):
        if b["memory_id"] in path:
            raise OSError("disk full")
        return write(path, *args, **kw)

    monkeypatch.setattr(vault, "write_file", fail_merge)
    with pytest.raises(VaultError, match="conflict"):
        store.optimize(
            changes=changes, apply=True, preview_sha256=preview["preview_sha256"]
        )
    assert store.get(a["memory_id"]) == a


def test_review_suggests_related_and_stale(store, tmp_path):
    a = store.add("Use npm for builds", "global")
    b = store.add("Avoid npm for builds", "global")
    path = tmp_path / "Agents/Memories" / (a["memory_id"] + ".md")
    path.write_text(path.read_text().replace(a["updated"], "2000-01-01T00:00:00+00:00"))
    proposals = store.optimize()["candidates"]
    assert {p["reason"]: set(p["memory_ids"]) for p in proposals} == {
        "review_for_contradiction_or_consolidation": {a["memory_id"], b["memory_id"]},
        "possibly_stale": {a["memory_id"]},
    }


def test_snapshot_changes_on_edit_between_pages(store):
    a = store.add("a", "global")
    store.add("b", "global")
    before = store.search(limit=1)["snapshot_sha256"]
    assert before == store.search(offset=1)["snapshot_sha256"]
    store.update(a["memory_id"], "A", a["sha256"])
    assert before != store.search(offset=1)["snapshot_sha256"]


@pytest.mark.parametrize(
    ("name", "text", "issue"),
    [
        ("Memories.md", "%% Waypoint %%\n", None),
        (
            "Memories.md",
            "Index\n%% Begin Waypoint %%\n- [[x]]\n%% End Waypoint %%\n",
            None,
        ),
        ("Memories.md", "%% Begin Landmark %%\n%% End Landmark %%", None),
        ("memories.md", "%% Waypoint %%", "foreign_file"),  # not the folder's name
        ("Memories.md", "hand-written notes", "foreign_file"),
        ("Other.md", "%% Waypoint %%", "foreign_file"),
    ],
)
def test_waypoint_folder_note_is_expected(store, tmp_path, name, text, issue):
    record = store.add("x", "global")
    (tmp_path / "Agents/Memories" / name).write_text(text)
    result = store.search()
    assert [i["reason"] for i in result["issues"]] == ([issue] if issue else [])
    assert result["memories"] == [record]
    if issue is None:
        with pytest.raises(ValueError):
            store.import_file(name, "global")
