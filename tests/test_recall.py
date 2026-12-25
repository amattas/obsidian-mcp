"""Read-only ranked recall and the limited memory store."""

import json
from contextlib import contextmanager

import pytest

from src.services import memory
from src.services.memory import MemoryStore
from src.services.vault import MEMORY_ROOT, Vault, VaultError


@pytest.fixture
def store(tmp_path):
    return MemoryStore(Vault(tmp_path, area=MEMORY_ROOT))


@pytest.fixture
def folder(tmp_path):
    path = tmp_path / "Agents/Memories"
    path.mkdir(parents=True)
    return path


def test_rank_scope_labels_and_projection(store):
    single = store.add("kiwi " * 500, "global", title="Orchard")
    label = store.add("Blue", "global", title="Kiwi dials")
    local = store.add("Green", "project", "host/org/repo", title="Kiwi-Dials!")
    store.add("Secret", "project", "other", title="Kiwi dials private")
    removed = store.add("Retired", "global", title="Old kiwi dials")
    store.remove(removed["memory_id"], removed["sha256"])
    terms = "What about KIWI dials?"
    result = store.recall(terms, project="Host/Org/Repo.git/", limit=2)
    assert result["total"] == 3
    assert result["issues"] == {}
    assert result["memories"] == [
        {
            **{
                name: r[name]
                for name in ("memory_id", "scope", "project", "title", "sha256")
            },
            "excerpt": r["content"],
            "truncated": False,
        }
        for r in (local, label)
    ]
    assert result == store.recall(terms, "host/org/repo", limit=2)
    assert [r["memory_id"] for r in store.recall(terms)["memories"]] == [
        label["memory_id"],
        single["memory_id"],
    ]
    assert terms not in json.dumps(result)


def test_terms_prefix_and_categories(store):
    r = store.add(
        "Prefer offline",
        "global",
        title="Private",
        tags=["Home/Synology"],
        categories=["[[Maintenance plan]]"],
    )
    for query in ("home", "synolo", "maintenANCE plan", "offline"):
        assert store.recall(query)["memories"][0]["memory_id"] == r["memory_id"]
    assert store.recall("syn")["total"] == 0


def test_phrase_beats_separated_words_and_distractors(store):
    store.add("A dial with a blue back", "global", title="A")
    best = store.add("A blue dial", "global", title="Z")
    assert store.recall("blue dial")["memories"][0]["memory_id"] == best["memory_id"]


def test_match_focus_and_budget(store):
    body = "ß " * 1000 + "The Cafe\u0301 switch is enabled." + "end " * 1000
    store.add(body, "global", title="Preferences")
    result = store.recall("café switch", max_chars=128)
    hit = result["memories"][0]
    assert hit["truncated"]
    assert "Cafe\u0301 switch is enabled" in hit["excerpt"]
    assert hit["excerpt"] in body
    for n in range(8):
        store.add("B" * 3000 + " switch", "global", title="Z" * 160 + str(n))
    for budget in (128, 191, 1024, 16000):
        result = store.recall("switch", limit=20, max_chars=budget)
        assert result["total"] == 9
        assert 1 <= len(result["memories"]) <= 9
        assert (
            sum(len(r["title"]) + len(r["excerpt"]) for r in result["memories"])
            <= budget
        )
        assert all("switch" in r["excerpt"] for r in result["memories"])


@pytest.mark.parametrize("query", ["the and how", "???", "a"])
def test_no_signal_does_not_scan(store, query, monkeypatch):
    monkeypatch.setattr(
        MemoryStore, "_walk", lambda self: pytest.fail("unexpected scan")
    )
    assert store.recall(query) == {"memories": [], "total": 0, "issues": {}}


@pytest.mark.parametrize(
    "args",
    [
        {"query": "  "},
        {"query": "private" * 147},
        {"query": "private\0"},
        {"query": None},
        {"project": "../private"},
        {"limit": True},
        {"limit": 1.1},
        {"limit": 0},
        {"limit": 21},
        {"max_chars": 127},
        {"max_chars": 16001},
        {"max_chars": True},
    ],
)
def test_validation_before_scan(store, args, monkeypatch):
    monkeypatch.setattr(
        MemoryStore, "_walk", lambda self: pytest.fail("unexpected scan")
    )
    with pytest.raises(ValueError) as exc:
        store.recall(**{"query": "private", **args})
    assert "private" not in str(exc.value)


def test_skip_unassigned_duplicate_and_hidden(store, folder):
    good = store.add("amber", "global", title="Visible")
    bad = store.add("amber", "global", title="Duplicate")
    other = store.add("amber", "project", "hidden", title="Private")
    for item in (bad, other):
        (folder / ("copy" + item["path"])).write_bytes(
            (folder / item["path"]).read_bytes()
        )
    pending = folder / "personal.md"
    pending.write_text("amber")
    (folder / "private.md").write_text("---\nmemory_project: hidden\n---\namber")
    result = store.recall("amber")
    assert result["issues"] == {"duplicate_id": 2, "pending_id": 1}
    assert [r["memory_id"] for r in result["memories"]] == [good["memory_id"]]
    assert "personal" not in json.dumps(result)
    assert pending.read_text() == "amber"
    assert (
        folder / "private.md"
    ).read_text() == "---\nmemory_project: hidden\n---\namber"


def test_limited_store_never_stamps_on_read_or_other_writes(store, folder):
    limited = MemoryStore(store._vault, assign_ids=False)
    path = folder / "Personal.md"
    path.write_text("do not touch")
    private = folder / "Hidden.md"
    secret = "---\nmemory_project: private\n---\nprivate"
    private.write_text(secret)
    for response in (limited.search(), limited.index(), limited.optimize()):
        assert [i["reason"] for i in response["issues"]] == ["pending_id"]
        assert not response["issues"][0]["blocking"]
        assert "Hidden" not in json.dumps(response)
    with pytest.raises(VaultError, match="not_found"):
        limited.get(path="Personal.md")
    with pytest.raises(VaultError, match="already_exists") as error:
        limited.add("duplicate", "global", title="personal", folder="elsewhere")
    assert error.value.details == {"addressable": False}
    r = limited.add("one", "global")
    with pytest.raises(VaultError, match="already_exists"):
        limited.update(r["memory_id"], "two", r["sha256"], title="hidden")
    r = limited.update(r["memory_id"], "two", r["sha256"])
    limited.remove(r["memory_id"], r["sha256"])
    assert path.read_text() == "do not touch" and private.read_text() == secret
    assert store.search()["total"] == 1
    assert "memory_id:" in path.read_text()


def test_limited_store_confirms_race_without_assigning(store, folder, monkeypatch):
    known = store.add("green", "global", title="Dial")
    pending = folder / "later.md"
    pending.write_text("green")
    real = store._vault.memory_write_lock
    locked = []

    @contextmanager
    def lock():
        locked.append(True)
        with real():
            yield

    monkeypatch.setattr(store._vault, "memory_write_lock", lock)
    store.recall("green")
    assert not locked
    walk = MemoryStore._walk

    def race(self):
        if not locked:
            return [], 0, 1
        return walk(self)

    monkeypatch.setattr(MemoryStore, "_walk", race)
    assert store.recall("green")["memories"][0]["memory_id"] == known["memory_id"]
    assert len(locked) == 1
    assert pending.read_text() == "green"


def test_limited_inventory_cap_fails_closed(store, folder, monkeypatch):
    known = store.add("green", "global")
    before = (folder / known["path"]).read_bytes()
    limited = MemoryStore(store._vault, assign_ids=False)
    monkeypatch.setattr(memory, "_MAX_SCAN_BYTES", len(before) - 1)
    for call in (
        lambda: store.recall("green"),
        limited.search,
        limited.index,
        lambda: limited.add("another", "global"),
        lambda: limited.remove(known["memory_id"], known["sha256"]),
    ):
        with pytest.raises(VaultError, match="too_large"):
            call()
    assert store.search()["memories"] == [known]


def test_limited_writes_preserve_next_scan_budget(store, folder, monkeypatch):
    r = store.add("amber", "global", title="One")
    (folder / "pending.md").write_text("🔵")
    pending = (folder / "pending.md").stat().st_size
    before = (folder / r["path"]).stat().st_size
    # Replacement can grow by one byte, not one arbitrary Unicode code point.
    monkeypatch.setattr(memory, "_MAX_SCAN_BYTES", before + pending + 1)
    limited = MemoryStore(store._vault, assign_ids=False)
    with pytest.raises(VaultError, match="too_large"):
        limited.add("other", "global")
    with pytest.raises(VaultError, match="too_large"):
        limited.update(r["memory_id"], "amber🔵", r["sha256"])
    assert limited.get(r["memory_id"]) == r
    edited = limited.update(r["memory_id"], "amber!", r["sha256"])
    assert limited.get(r["memory_id"]) == edited
    limited.update(r["memory_id"], "ok", edited["sha256"])
    assert limited.search()["total"] == 1
    assert not (folder / "other.md").exists()


def test_limited_removal_accounts_for_tombstone_growth(store, folder, monkeypatch):
    path = folder / "short.md"
    mid = "a" * 32
    initial = f"---\nmemory_id: {mid}\n---\nx"
    path.write_text(initial)
    limited = MemoryStore(store._vault, assign_ids=False)
    monkeypatch.setattr(memory, "_MAX_SCAN_BYTES", path.stat().st_size)
    with pytest.raises(VaultError, match="too_large"):
        limited.remove(mid, limited.get(mid)["sha256"])
    assert path.read_text() == initial


def test_limited_pages_do_not_expand_duplicate_diagnostics(store, folder, monkeypatch):
    record = store.add("pear", "global", title="Record")
    source = folder / record["path"]
    for i in range(3):
        (folder / f"copy-{i}.md").write_bytes(source.read_bytes())
    assert len(store.search()["issues"][0]["files"]) == 4

    def unexpected(*args):
        pytest.fail("restricted clients need only a summary")

    monkeypatch.setattr(memory, "_scoped_files", unexpected)
    restricted = MemoryStore(store._vault, assign_ids=False)
    for result in (restricted.search(), restricted.index(), restricted.optimize()):
        assert result["issues"] == [{"reason": "duplicate_id", "blocking": True}] * 4
    with pytest.raises(VaultError, match="conflict") as exc:
        restricted.get(record["memory_id"])
    assert not exc.value.details
