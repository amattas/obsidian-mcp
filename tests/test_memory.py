"""Shared memory contract, including native cache reconciliation."""

import json
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256

import pytest

from src.services.memory import MemoryStore
from src.services.vault import Vault, VaultError


@pytest.fixture
def store(tmp_path):
    return MemoryStore(Vault(tmp_path, memory_only=True))


@pytest.fixture
def folder(tmp_path):
    path = tmp_path / "Agents/Memories"
    path.mkdir(parents=True)
    return path


def put(folder, rel, text):
    path = folder / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


def sha_of(path):
    return sha256(path.read_bytes()).hexdigest()


def plain(record):
    """The record without the write result's moved/renamed flag."""
    return {k: v for k, v in record.items() if k not in ("moved", "renamed")}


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
    folder = tmp_path / "Agents/Memories"
    assert (removed["path"], removed["moved"]) == (f"Deleted/{p['memory_id']}.md", True)
    assert not (folder / p["path"]).exists()
    assert "npm run lint" not in (folder / removed["path"]).read_text()
    restarted = MemoryStore(Vault(tmp_path, memory_only=True))
    assert restarted.search(project=p["project"])["memories"] == [g]
    assert (
        plain(removed)
        in restarted.search(project=p["project"], include_deleted=True)["memories"]
    )
    with pytest.raises(VaultError, match="not_found"):
        restarted.update(p["memory_id"], "restore", removed["sha256"], p["project"])


@pytest.mark.parametrize(
    ("args", "kwargs"),
    [
        (("", "global"), {}),
        (("x", "project"), {}),
        (("x", "global", "repo"), {}),
        (("x", "project", "../foo"), {}),
        (("x", "project", "host/repo.git.git"), {}),
        (("x", "project", "https://user@github.com/a/b"), {}),
        (("x", "global"), {"title": "  "}),
        (("x", "global"), {"folder": "../outside"}),
        (("x", "global"), {"folder": "a/../b"}),
        (("x", "global"), {"folder": ".hidden"}),
        (("x", "global"), {"folder": "a//b"}),
        (("x", "global"), {"folder": "/areas"}),
        (("x", "global"), {"folder": "Deleted"}),
        (("x", "global"), {"folder": "deleted/sub"}),
        (("x", "global"), {"folder": "a\\b"}),
    ],
)
def test_invalid_memory(store, tmp_path, args, kwargs):
    with pytest.raises(ValueError):
        store.add(*args, **kwargs)
    assert not (tmp_path / "Agents").exists()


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
    assert (tmp_path / "Agents/Memories/Deleted" / f"{b['memory_id']}.md").exists()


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


def test_unadopted_notes_are_read_by_path_and_adopted_explicitly(store, folder):
    deep = "/".join(f"d{i}" for i in range(12)) + "/deep.md"  # past MAX_LIST_DEPTH
    user_props = (
        "tags:\n  - infra\n- lab\naliases: [lab]\n# kept comment\n"
        'updated: 2024-01-01\nproject: "[[Home Lab]]"\nscope:\ndeleted: maybe\n'
    )
    put(folder, "areas/home-lab.md", f"---\n{user_props}---\n# Home lab\nUnraid")
    put(folder, "preferences.md", "Prefers conda")
    put(folder, deep, "deep note")
    put(folder, "notes.txt", "not markdown")
    result = store.search()
    assert result["issues"] == []
    by_path = {m["path"]: m for m in result["memories"]}
    assert set(by_path) == {"areas/home-lab.md", "preferences.md", deep}
    lab = by_path["areas/home-lab.md"]
    assert (lab["memory_id"], lab["adopted"], lab["title"], lab["scope"]) == (
        None,
        False,
        "home-lab",
        "global",
    )
    assert (lab["project"], lab["deleted"]) == (None, False)
    assert lab["content"] == "# Home lab\nUnraid"
    assert store.get(path="areas/home-lab.md") == lab
    assert store.search("HOME-LAB")["memories"] == [lab]  # title match
    assert store.search("unraid")["memories"] == [lab]  # content match

    # Adoption is an explicit write by path: a fresh random ID, user lines kept.
    adopted = store.update(None, lab["content"], lab["sha256"], path=lab["path"])
    mid = adopted["memory_id"]
    assert adopted["adopted"] and mid is not None
    text = (folder / "areas/home-lab.md").read_text()
    assert text.startswith(
        f"---\nmemory_id: {mid}\nmemory_scope: global\nmemory_updated: "
    )
    assert user_props in text and text.endswith("---\n# Home lab\nUnraid")
    assert "memory_deleted" not in text and "memory_project" not in text
    assert store.get(mid) == adopted == store.get(path="areas/home-lab.md")

    # A rename and move in Obsidian keeps the stored ID.
    (folder / "areas/home-lab.md").rename(folder / "Lab notes.md")
    assert store.get(mid)["path"] == "Lab notes.md"

    # An unadopted note has no identity beyond its path.
    (folder / "preferences.md").rename(folder / "prefs.md")
    with pytest.raises(VaultError, match="not_found"):
        store.get(path="preferences.md")
    assert store.get(path="prefs.md")["content"] == "Prefers conda"

    # optimize can adopt by path too.
    deep_note = store.get(path=deep)
    change = {"path": deep, "expected_sha256": deep_note["sha256"], "content": "deep"}
    preview = store.optimize(changes=[change])
    [done] = store.optimize(
        changes=[change], apply=True, preview_sha256=preview["preview_sha256"]
    )["memories"]
    assert done["adopted"] and store.get(done["memory_id"])["content"] == "deep"


@pytest.mark.parametrize(
    ("memory_id", "path", "error"),
    [
        (None, None, ValueError),
        ("a" * 32, "x.md", ValueError),
        (None, "", ValueError),
        ("nope", None, ValueError),
        (None, "../x.md", VaultError),
        (None, "missing.md", VaultError),
        (None, "X.md", VaultError),  # another file's case variant, never it
        (None, "Deleted/" + "e" * 32 + ".md", VaultError),  # deleted
    ],
)
def test_addressing_names_exactly_one_note(store, folder, memory_id, path, error):
    put(folder, "x.md", "lower")
    gone = store.add("old", "global")
    removed = store.remove(gone["memory_id"], gone["sha256"])
    if path and path.startswith("Deleted/"):
        path = removed["path"]
    sha = store.get(path="x.md")["sha256"]
    calls = [
        lambda: store.update(memory_id, "new", sha, path=path),
        lambda: store.remove(memory_id, sha, path=path),
    ]
    if path == removed["path"]:  # a deletion marker is readable by path only
        marker = store.get(path=path)
        assert (marker["memory_id"], marker["deleted"], marker["content"]) == (
            gone["memory_id"],
            True,
            None,
        )
        with pytest.raises(VaultError, match="not_found"):
            store.get(gone["memory_id"])
    else:
        calls.append(lambda: store.get(memory_id, path=path))
    for call in calls:
        with pytest.raises(error):
            call()
    assert (folder / "x.md").read_text() == "lower"


def test_nfc_path_selects_the_nfd_note(store, folder):
    import unicodedata

    put(folder, unicodedata.normalize("NFD", "Café.md"), "coffee")
    note = store.get(path=unicodedata.normalize("NFC", "Café.md"))
    assert note["content"] == "coffee"


@pytest.mark.parametrize(
    ("content", "title", "where", "expected"),
    [
        ("# Use npm\nbody", None, None, "Use npm.md"),
        ("\n\n  Prefer conda  \nmore", None, None, "Prefer conda.md"),
        ("x", 'a/b: "c"? #d [e] ^f|g*', None, "a b c d e f g.md"),
        ("x", " ..dotted.. ", "areas/sub", "areas/sub/dotted.md"),
        ("#\n***", None, "areas", "areas/Untitled.md"),
        ("x", "?:/", None, "Untitled.md"),
        ("x", "\u200b\u200e", None, "Untitled.md"),  # format characters only
        ("x", "Read\u200bme\u202e", None, "Readme.md"),
        ("x", "con", None, "con_.md"),
        ("# AUX", None, None, "AUX_.md"),
        ("x", "LPT1.notes", None, "LPT1_.notes.md"),
        ("x", "Console", None, "Console.md"),
        ("x", "é" * 150, None, "é" * 100 + ".md"),
    ],
)
def test_titles_name_notes_and_collide(store, folder, content, title, where, expected):
    first = store.add(content, "global", title=title, folder=where)
    assert first["path"] == expected
    assert first["title"] == expected.rsplit("/", 1)[-1][:-3]
    assert first["content"] == content  # no heading injected
    assert (folder / expected).exists()
    second = store.add(content, "global", title=title, folder=where)
    assert second["path"] == expected[:-3] + " (2).md"
    assert store.get(second["memory_id"]) == second


def test_update_title_renames_in_place(store, folder):
    a = store.add("x", "global", title="Alpha", folder="areas")
    b = store.add("y", "global", title="Beta", folder="areas")
    same = store.update(a["memory_id"], "x2", a["sha256"])
    assert same["path"] == "areas/Alpha.md"  # no title: the name stays
    assert "renamed" not in same
    renamed = store.update(a["memory_id"], "x3", same["sha256"], title="Gamma")
    assert (renamed["memory_id"], renamed["path"], renamed["renamed"]) == (
        a["memory_id"],
        "areas/Gamma.md",
        True,
    )
    assert not (folder / "areas/Alpha.md").exists()
    clash = store.update(b["memory_id"], "y2", b["sha256"], title="gamma")
    assert clash["path"] == "areas/gamma (2).md"
    recased = store.update(a["memory_id"], "x4", renamed["sha256"], title="GAMMA")
    assert recased["path"] == "areas/GAMMA.md"
    assert store.get(a["memory_id"]) == plain(recased)


def test_written_notes_survive_a_failed_move(store, folder, monkeypatch):
    """Once the note is written, a failed rename or move is reported, not raised."""
    a = store.add("x", "global", title="Alpha")
    b = store.add("y", "global", title="Beta")
    put(folder, "Deleted", "a file where the folder should be")
    removed = store.remove(a["memory_id"], a["sha256"])
    assert (removed["path"], removed["moved"], removed["deleted"]) == (
        "Alpha.md",
        False,
        True,
    )
    listed = store.search(include_deleted=True)["memories"]
    assert plain(removed) in listed
    with pytest.raises(VaultError, match="not_found"):
        store.get(a["memory_id"])

    def fail(*args, **kwargs):
        raise OSError("device busy")

    monkeypatch.setattr(store._vault, "move", fail)
    kept = store.update(b["memory_id"], "y2", b["sha256"], title="Gamma")
    assert (kept["path"], kept["renamed"], kept["content"]) == ("Beta.md", False, "y2")
    assert store.get(b["memory_id"]) == plain(kept)


@pytest.mark.parametrize("history", ["adopted_then_renamed", "removed"])
def test_a_reused_path_is_a_new_unadopted_note(store, folder, history):
    put(folder, "areas/home.md", "home lab notes")
    old = store.get(path="areas/home.md")
    if history == "removed":
        gone = store.remove(None, old["sha256"], path="areas/home.md")
        mid = gone["memory_id"]
        assert (gone["path"], gone["moved"]) == (f"Deleted/{mid}.md", True)
    else:
        mid = store.update(None, "v2", old["sha256"], path="areas/home.md")["memory_id"]
        (folder / "areas/home.md").rename(folder / "areas/Home lab.md")
    put(folder, "areas/home.md", "a brand new note")
    result = store.search(include_deleted=True)
    assert result["issues"] == []
    fresh = store.get(path="areas/home.md")
    assert (fresh["memory_id"], fresh["content"]) == (None, "a brand new note")
    if history == "removed":
        # The user empties Deleted/: the removed ID still never comes back.
        for marker in (folder / "Deleted").iterdir():
            marker.unlink()
        assert store.get(path="areas/home.md")["memory_id"] is None
        with pytest.raises(VaultError, match="not_found"):
            store.get(mid)
    else:
        assert store.get(mid)["path"] == "areas/Home lab.md"


def test_issues_block_only_the_ids_they_name(store, folder):
    a = store.add("x", "global", title="a")
    b = store.add("y", "global", title="b")
    c = store.add("z", "global", title="c")
    removed = store.remove(c["memory_id"], c["sha256"])
    put(folder, "a 1.md", (folder / "a.md").read_text())  # a sync copy
    marker_copy = f"Deleted/{c['memory_id']} 1.md"  # a sync conflict copy
    put(folder, marker_copy, (folder / removed["path"]).read_text())
    bad_id = "d" * 32
    put(folder, "bad.md", f"---\nmemory_id: {bad_id}\nmemory_deleted: maybe\n---\nbody")
    put(folder, "no-id.md", "---\nmemory_id: nope\n---\nbody")
    put(folder, "Deleted/old notes.md", "hand written")
    result = store.search(include_deleted=True)

    def files(*paths, deleted=False):
        return [
            {"path": p, "sha256": sha_of(folder / p), "deleted": deleted} for p in paths
        ]

    copies = {
        a["memory_id"]: files("a 1.md", "a.md"),
        c["memory_id"]: files(marker_copy, removed["path"], deleted=True),
    }
    for issue in result["issues"]:
        assert issue.get("files") == copies.get(issue["memory_id"])
    assert [
        (i["file"], i["reason"], i["memory_id"], i["blocking"])
        for i in result["issues"]
    ] == [
        (marker_copy, "duplicate_id", c["memory_id"], True),
        (removed["path"], "duplicate_id", c["memory_id"], True),
        ("Deleted/old notes.md", "foreign_file", None, False),
        ("a 1.md", "duplicate_id", a["memory_id"], True),
        ("a.md", "duplicate_id", a["memory_id"], True),
        ("bad.md", "malformed", bad_id, True),
        ("no-id.md", "malformed", None, False),
    ]
    # Records no blocking issue names are still listed and editable.
    assert [m["memory_id"] for m in result["memories"]] == [b["memory_id"]]
    store.update(b["memory_id"], "z", b["sha256"])
    for mid in (a["memory_id"], bad_id):
        with pytest.raises(VaultError, match="conflict"):
            store.get(mid)
    with pytest.raises(VaultError, match="conflict") as blocked:
        store.remove(a["memory_id"], a["sha256"])
    assert blocked.value.details["files"] == copies[a["memory_id"]]

    # Agents resolve duplicates by path: merge into one copy, trash the other.
    keep = store.get(path="a.md")
    store.update(None, "x merged", keep["sha256"], path="a.md")
    copy = store.get(path="a 1.md")
    dropped = store.remove(None, copy["sha256"], path="a 1.md")
    assert dropped["copy_removed"] and dropped["trash_path"].startswith(".trash/")
    assert store.get(a["memory_id"])["content"] == "x merged"

    # A deleted ID stays deleted: extra markers can go, the last one cannot.
    marker = store.get(path=marker_copy)
    assert (marker["deleted"], marker["content"]) == (True, None)
    extra = store.remove(None, marker["sha256"], path=marker_copy)
    assert extra["copy_removed"]
    assert {i["reason"] for i in store.search()["issues"]} == {
        "malformed",
        "foreign_file",
    }
    put(folder, "revived.md", f"---\nmemory_id: {c['memory_id']}\n---\nrevived")
    with pytest.raises(VaultError, match="deletion marker") as last:
        store.remove(None, "0" * 64, path=removed["path"])  # stale revision too
    assert last.value.details["files"] == files("revived.md")
    store.remove(None, sha_of(folder / "revived.md"), path="revived.md")
    with pytest.raises(VaultError, match="not_found"):
        store.get(c["memory_id"])


_LEGACY_META = (
    "memory_id: {mid}\nscope: {scope}\nproject: {project}\n"
    "updated: {updated}\ndeleted: {deleted}\n"
)
_META = (
    "memory_id: {mid}\nmemory_scope: {scope}\nmemory_project: {project}\n"
    "memory_updated: {updated}\nmemory_deleted: {deleted}\n"
)
_MID = "b" * 32


def _meta(template, **values):
    defaults = {
        "mid": _MID,
        "scope": "global",
        "project": "",
        "updated": "2026-12-21T19:00:00Z",
        "deleted": "false",
    }
    text = template
    for name, value in {**defaults, **values}.items():
        text = text.replace("{" + name + "}", value)
    return text


def _legacy(project, deleted):
    meta = {
        "memory_id": _MID,
        "scope": "project" if project else "global",
        "project": project,
        "updated": "2026-12-21T19:00:00.000000+00:00",
        "deleted": deleted,
    }
    return json.dumps(meta) + "\n"


@pytest.mark.parametrize(
    ("meta", "body", "expected_project", "deleted", "updated"),
    [
        (_meta(_META), "Use npm", None, False, "2026-12-21T19:00:00Z"),
        (
            _meta(_META, project="~", updated="'2026-12-21T19:00:00+00:00'"),
            "Use npm",
            None,
            False,
            "2026-12-21T19:00:00+00:00",
        ),
        (
            _meta(_META, mid=f'"{_MID}"', scope="project", project='"github.com/o/r"'),
            "x\n",
            "github.com/o/r",
            False,
            "2026-12-21T19:00:00Z",
        ),
        (_meta(_META, deleted="true"), "", None, True, "2026-12-21T19:00:00Z"),
        # Obsidian's Date and Date & time property types, and a cleared value.
        (
            _meta(_META, updated="2024-01-01"),
            "x",
            None,
            False,
            "2024-01-01T00:00:00+00:00",
        ),
        (
            _meta(_META, updated="2024-01-01T09:30"),
            "x",
            None,
            False,
            "2024-01-01T09:30:00+00:00",
        ),
        (_meta(_META, updated=""), "x", None, False, None),
        (f"memory_id: {_MID}\n", "only an ID", None, False, None),
        # The user's own properties with names we once used are only data.
        (
            (
                f"memory_id: {_MID}\nmemory_scope: global\n"
                'updated: soon\nproject: "[[Lab]]"\nscope:\ndeleted: x\n'
            ),
            "x",
            None,
            False,
            None,
        ),
        # Legacy block form (Obsidian's rewrite of the one-line JSON).
        (_meta(_LEGACY_META), "Use npm", None, False, "2026-12-21T19:00:00Z"),
        (
            _meta(_LEGACY_META, project="null", updated="'2026-12-21T19:00:00+00:00'"),
            "Use npm",
            None,
            False,
            "2026-12-21T19:00:00+00:00",
        ),
        (
            _meta(_LEGACY_META, scope="project", project="github.com/o/r"),
            "x",
            "github.com/o/r",
            False,
            "2026-12-21T19:00:00Z",
        ),
        (_meta(_LEGACY_META, deleted="true"), "", None, True, "2026-12-21T19:00:00Z"),
        (
            _legacy(None, False),
            "Use npm",
            None,
            False,
            "2026-12-21T19:00:00.000000+00:00",
        ),
        (
            _legacy("github.com/o/r", False),
            "x",
            "github.com/o/r",
            False,
            "2026-12-21T19:00:00.000000+00:00",
        ),
        (_legacy(None, True), "", None, True, "2026-12-21T19:00:00.000000+00:00"),
    ],
)
def test_written_or_legacy_frontmatter_is_read(
    store, folder, meta, body, expected_project, deleted, updated
):
    path = put(folder, "Old record.md", f"---\n{meta}---\n{body}")
    result = store.search(project=expected_project, include_deleted=True)
    assert result["issues"] == []
    [item] = result["memories"]
    assert (item["memory_id"], item["project"], item["deleted"]) == (
        _MID,
        expected_project,
        deleted,
    )
    assert item["updated"] == (updated or store.get(_MID)["updated"])
    assert item["content"] == (None if deleted else body)
    if not deleted:
        # The next write uses the namespaced block form; legacy keys go away.
        new = store.update(_MID, "fixed", item["sha256"], expected_project)
        assert store.get(_MID, expected_project) == new
        text = path.read_text()
        assert "{" not in text and "memory_deleted" not in text
        assert "memory_scope: " in text and "\nscope: global" not in text
        assert ("memory_project: github.com/o/r\n" in text) == bool(expected_project)
        assert "\nupdated: 2026" not in text


@pytest.mark.parametrize(
    ("meta", "blocks"),
    [
        (_meta(_META, deleted="yes"), True),
        (
            _meta(_META.replace("memory_scope: {scope}", "memory_scope:\n  - global")),
            True,
        ),
        (_meta(_META, scope="project"), True),
        (_meta(_META, scope="team"), True),
        (_meta(_META, updated="soon"), True),
        (_meta(_META) + "memory_deleted: false\n", True),  # duplicate key
        (_meta(_META, deleted="true"), True),  # a tombstone with a body
        (_meta(_LEGACY_META, updated="soon"), True),
        # Part of the old key set is never reinterpreted.
        (_meta(_LEGACY_META).replace("project: \n", ""), True),
        (_meta(_LEGACY_META).replace("deleted: false\n", ""), True),
        (f"memory_id: {_MID}\nupdated: 2026-01-01T00:00:00Z\n", True),
        ('{"memory_id": "' + _MID + '", "scope": "global", "deleted": false}\n', True),
        (_meta(_META, mid="B" * 32), False),
        ("memory_deleted: true\n", False),  # a tombstone needs an ID
        ('{"memory_id": "' + _MID + '", "tags": []}\n', True),
    ],
)
def test_invalid_properties_are_malformed(store, folder, meta, blocks):
    put(folder, "m.md", f"---\n{meta}---\nbody")
    [issue] = store.search()["issues"]
    assert issue["reason"] == "malformed"
    assert issue["memory_id"] == (_MID if blocks else None)


def test_capacity_preserves_access(store, tmp_path, monkeypatch):
    monkeypatch.setattr("src.services.vault.MAX_LIST_ENTRIES", 2)
    a = store.add("x", "global")
    (tmp_path / "Agents/Memories/readme.txt").write_text("manual")
    with pytest.raises(VaultError, match="too_large"):
        store.add("y", "global")
    assert store.search()["memories"] == [a]
    store.remove(a["memory_id"], a["sha256"])
    with pytest.raises(VaultError, match="too_large"):  # Deleted/ is a third entry
        store.search()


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
        if path.endswith(b["path"]):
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
    path = tmp_path / "Agents/Memories" / a["path"]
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
    ("rel", "text", "skipped"),
    [
        ("Memories.md", "%% Waypoint %%\n", True),
        (
            "Memories.md",
            "Index\n%% Begin Waypoint %%\n- [[x]]\n%% End Waypoint %%\n",
            True,
        ),
        ("Memories.md", "%% Begin Landmark %%\n%% End Landmark %%", True),
        ("areas/areas.md", "%% Waypoint %%", True),
        ("a/b/b.md", "%% Begin Landmark %%", True),
        ("memories.md", "%% Waypoint %%", False),  # not the folder's name
        ("Memories.md", "hand-written notes", False),
        ("Other.md", "%% Waypoint %%", False),
        ("areas/Memories.md", "%% Waypoint %%", False),
    ],
)
def test_waypoint_folder_notes_are_skipped(store, folder, rel, text, skipped):
    record = store.add("x", "global")
    put(folder, rel, text)
    result = store.search()
    assert result["issues"] == []
    expected = (
        [record]
        if skipped
        else sorted([record, store.get(path=rel)], key=lambda r: r["path"])
    )
    assert sorted(result["memories"], key=lambda r: r["path"]) == expected
