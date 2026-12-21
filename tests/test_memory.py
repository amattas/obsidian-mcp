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
    folder = tmp_path / "Agents/Memories"
    (folder / (a["memory_id"] + " (conflict).md")).write_text("other")
    (folder / ("a" * 32 + ".md")).write_text("broken")
    assert len(store.search()["issues"]) == 2
    with pytest.raises(VaultError, match="conflict"):
        store.remove(a["memory_id"], a["sha256"])


@pytest.mark.parametrize(
    "body",
    ["", "%% Waypoint %%", "%% Begin Waypoint %%\n[[profile]]\n%% End Waypoint %%"],
)
def test_folder_note_is_not_a_memory_issue(store, tmp_path, body):
    folder = tmp_path / "Agents/Memories"
    folder.mkdir(parents=True)
    (folder / "Memories.md").write_text(body)
    (folder / "profile.md").write_text(body)
    result = store.search(include_deleted=True)
    assert result["memories"] == []
    assert [issue["file"] for issue in result["issues"]] == ["profile.md"]


def test_capacity_preserves_access(store, tmp_path, monkeypatch):
    monkeypatch.setattr("src.services.vault.MAX_LIST_ENTRIES", 1)
    with pytest.raises(VaultError, match="too_large"):
        store.add("first", "global")
    assert not (tmp_path / "Agents/Memories").exists()
    monkeypatch.setattr("src.services.vault.MAX_LIST_ENTRIES", 2)
    a = store.add("x", "global")
    assert (tmp_path / "Agents/Memories/Memories.md").is_file()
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
