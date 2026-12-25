"""Shared memory contract, including native cache reconciliation."""

import json
import logging
import os
import threading
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256

import pytest

from src.services.memory import _ID, MemoryStore
from src.services.vault import MEMORY_ROOT, Vault, VaultError


@pytest.fixture
def store(tmp_path):
    return MemoryStore(Vault(tmp_path, area=MEMORY_ROOT))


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
    restarted = MemoryStore(Vault(tmp_path, area=MEMORY_ROOT))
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
        (("x", "global"), {"tags": "infra"}),  # not a list
        (("x", "global"), {"tags": ["home lab"]}),
        (("x", "global"), {"tags": ["home,lab"]}),
        (("x", "global"), {"tags": ["2026"]}),  # purely numeric
        (("x", "global"), {"tags": ["#"]}),
        (("x", "global"), {"tags": [7]}),
        (("x", "global"), {"categories": [" "]}),
        (("x", "global"), {"categories": ["a\nb"]}),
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
            return MemoryStore(Vault(tmp_path, area=MEMORY_ROOT)).update(
                original["memory_id"], value, original["sha256"]
            )
        except VaultError as error:
            return error.code

    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(edit, ["A", "B"]))
    assert "conflict" in results
    assert store.get(original["memory_id"]) in results


def test_review(store, tmp_path):
    a, b = [store.add("Use npm", "global", title=t) for t in ("a", "b")]
    store.add("Use npm", "project", "other", title="c")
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
    a, b = [store.add("Use npm", "global", title=t) for t in ("a", "b")]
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


def test_notes_get_ids_on_first_sight(store, folder, monkeypatch, caplog):
    deep = "/".join(f"d{i}" for i in range(12)) + "/deep.md"  # past MAX_LIST_DEPTH
    user_props = (
        "tags:\n  - infra\n- lab\naliases: [lab]\n# kept comment\n"
        'updated: 2024-01-01\nproject: "[[Home Lab]]"\nscope:\ndeleted: maybe\n'
    )
    lab_path = put(
        folder, "areas/home-lab.md", f"---\n{user_props}---\n# Home lab\nUnraid"
    )
    os.utime(lab_path, (1577836800, 1577836800))  # 2020-01-01T00:00:00Z
    put(folder, "preferences.md", "Prefers conda")
    put(folder, deep, "deep note")
    put(folder, "notes.txt", "not markdown")
    write = store._vault.write_file

    def busy(path, *args, **kwargs):
        if path.endswith("preferences.md"):  # changed in Obsidian since the read
            raise VaultError("conflict", "changed")
        return write(path, *args, **kwargs)

    monkeypatch.setattr(store._vault, "write_file", busy)
    with caplog.at_level(logging.DEBUG, logger="src.services.memory"):
        result = store.search()
    assert result["issues"] == [
        {
            "file": "preferences.md",
            "reason": "pending_id",
            "memory_id": None,
            "blocking": False,
            "detail": "changed while its memory_id was being added; call again",
        }
    ]
    loud = [r.getMessage() for r in caplog.records if r.levelno > logging.DEBUG]
    assert not [m for m in loud if "home-lab" in m or "preferences" in m], loud
    by_path = {m["path"]: m for m in result["memories"]}
    assert set(by_path) == {"areas/home-lab.md", deep}
    lab = by_path["areas/home-lab.md"]
    mid = lab["memory_id"]
    assert _ID.fullmatch(mid) and "adopted" not in lab
    assert (lab["title"], lab["scope"], lab["project"], lab["deleted"]) == (
        "home-lab",
        "global",
        None,
        False,
    )
    assert (lab["tags"], lab["categories"]) == (["infra", "lab"], [])
    assert lab["updated"].startswith("2020-01-01T00:00:00")  # the mtime, kept
    assert lab["content"] == "# Home lab\nUnraid"
    text = lab_path.read_text()
    assert text.startswith(
        f"---\nmemory_id: {mid}\nmemory_scope: global\nmemory_updated: 2020-01-01"
    )
    assert user_props in text and text.endswith("---\n# Home lab\nUnraid")
    assert "memory_deleted" not in text and "memory_project" not in text
    rescanned = {m["path"]: m for m in store.search()["memories"]}
    assert store.get(mid) == lab == rescanned[lab["path"]]  # stamped once

    # The next scan stamps the note that changed.
    monkeypatch.undo()
    again = store.search()
    assert again["issues"] == [] and again["total"] == 3
    # A rename and move in Obsidian keeps the stored ID.
    lab_path.rename(folder / "Lab notes.md")
    assert store.get(mid)["path"] == "Lab notes.md"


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
        (None, "Theirs.md", VaultError),  # another project's note
        (None, "x.md", VaultError),  # writes by path are for duplicate copies only
    ],
)
def test_addressing_names_exactly_one_note(store, folder, memory_id, path, error):
    put(folder, "x.md", "lower")
    store.add("theirs", "project", "github.com/o/theirs", title="Theirs")
    gone = store.add("old", "global")
    removed = store.remove(gone["memory_id"], gone["sha256"])
    if path and path.startswith("Deleted/"):
        path = removed["path"]
    sha = store.get(path="x.md")["sha256"]
    assert sha == sha_of(folder / "x.md")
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
    elif path == "x.md":
        assert store.get(path=path)["sha256"] == sha
    else:
        calls.append(lambda: store.get(memory_id, path=path))
    for call in calls:
        with pytest.raises(error) as caught:
            call()
        if memory_id is None and path in ("x.md", removed["path"]):
            # Never a tombstone from a path: remove it by memory_id instead.
            assert caught.value.code == "conflict"
            assert "no longer a duplicate copy" in caught.value.message
    assert sha_of(folder / "x.md") == sha
    if path == "Theirs.md":  # exactly what a missing path gets: no oracle
        for call in (store.get, store.update, store.remove):
            args = {"get": (), "update": ("new", sha), "remove": (sha,)}[call.__name__]
            errors = []
            for where in ("Theirs.md", "missing.md"):
                with pytest.raises(VaultError) as caught:
                    call(None, *args, path=where)
                errors.append(caught.value.to_dict())
            assert (
                errors[0]
                == errors[1]
                == {
                    "code": "not_found",
                    "message": "Memory not found",
                }
            )


@pytest.mark.parametrize(
    "race",
    [
        "moved_away",
        "seen_twice",
        "vanished_on_read",
        "folder_vanished",
        "listing_raced",
    ],
)
def test_unlocked_misreads_are_confirmed_under_the_lock(
    store, folder, monkeypatch, race
):
    """An unlocked scan can catch a rename half done (listed under the old name,
    gone when read; or, without an atomic rename, under both names or neither):
    negative answers, absences and duplicate_id come only from a locked rescan."""
    sub = "Area" if race == "folder_vanished" else None
    a = store.add("alpha", "global", title="Alpha", folder=sub)
    rel = f"{sub}/Alpha.md" if sub else "Alpha.md"
    path = folder / rel
    real = store._inventory

    def racing(*, stamp=True):
        if stamp:  # the locked view is settled
            return real()
        if race == "listing_raced":  # readdir missed it under both names
            listing = store._vault.list_directory_raced

            def raced(where):
                entries, _ = listing(where)
                return [e for e in entries if e["name"] != "Alpha.md"], True

            with monkeypatch.context() as m:
                m.setattr(store._vault, "list_directory_raced", raced)
                return real(stamp=False)
        if race in ("vanished_on_read", "folder_vanished"):
            method = (
                "read_text" if race == "vanished_on_read" else "list_directory_raced"
            )
            original = getattr(store._vault, method)
            gone = f"/{rel}" if race == "vanished_on_read" else f"/{sub}"

            def renamed_meanwhile(where, *args, **kwargs):
                if where.endswith(gone):
                    raise VaultError("not_found", "renamed since listed")
                return original(where, *args, **kwargs)

            with monkeypatch.context() as m:
                m.setattr(store._vault, method, renamed_meanwhile)
                return real(stamp=False)
        saved = path.read_bytes()
        if race == "moved_away":
            path.unlink()
        else:
            (folder / "Alpha moving.md").write_bytes(saved)
        try:
            return real(stamp=False)
        finally:
            if race == "moved_away":
                path.write_bytes(saved)
            else:
                (folder / "Alpha moving.md").unlink()

    store._inventory = racing
    assert store.get(a["memory_id"]) == a
    assert store.get(path=rel) == a
    if race != "moved_away":
        for result in (store.search(), store.index(), store.optimize()):
            assert result["issues"] == [], result
        assert store.search()["memories"] == [a]
        assert [r["memory_id"] for r in store.index()["memories"]] == [a["memory_id"]]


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
def test_titles_name_notes_and_are_unique(
    store, folder, content, title, where, expected
):
    first = store.add(content, "global", title=title, folder=where)
    assert first["path"] == expected
    assert first["title"] == expected.rsplit("/", 1)[-1][:-3]
    assert first["content"] == content  # no heading injected
    assert (folder / expected).exists()
    # Unique across folders, ignoring case and Unicode normalization.
    clash = first["title"].upper()
    if len(clash.encode()) <= 100:  # NFD of the longest title would be truncated
        clash = unicodedata.normalize("NFD", clash)
    with pytest.raises(VaultError, match="already_exists") as taken:
        store.add("other", "global", title=clash, folder="elsewhere")
    assert taken.value.details == {
        "addressable": True,
        "memory_id": first["memory_id"],
        "path": first["path"],
        "sha256": first["sha256"],
    }
    assert not (folder / "elsewhere").exists()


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
    with pytest.raises(VaultError, match="already_exists") as clash:
        store.update(b["memory_id"], "y2", b["sha256"], title="gamma")
    assert clash.value.details["memory_id"] == a["memory_id"]
    assert store.get(b["memory_id"]) == b  # nothing written
    recased = store.update(a["memory_id"], "x4", renamed["sha256"], title="GAMMA")
    assert recased["path"] == "areas/GAMMA.md"
    assert store.get(a["memory_id"]) == plain(recased)
    # A removed memory's marker in Deleted/ frees its title.
    store.remove(a["memory_id"], recased["sha256"])
    moved = store.update(b["memory_id"], "y2", b["sha256"], title="gamma")
    assert moved["path"] == "areas/gamma.md"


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


@pytest.mark.parametrize("history", ["renamed", "removed"])
def test_a_reused_path_gets_a_new_id(store, folder, history):
    put(folder, "areas/home.md", "home lab notes")
    old = store.get(path="areas/home.md")
    mid = old["memory_id"]
    if history == "removed":
        gone = store.remove(mid, old["sha256"])
        assert (gone["path"], gone["moved"]) == (f"Deleted/{mid}.md", True)
    else:
        (folder / "areas/home.md").rename(folder / "areas/Home lab.md")
    put(folder, "areas/home.md", "a brand new note")
    assert store.search(include_deleted=True)["issues"] == []
    fresh = store.get(path="areas/home.md")
    assert fresh["memory_id"] != mid and fresh["content"] == "a brand new note"
    if history == "removed":
        # The user empties Deleted/: the removed ID still never comes back.
        for marker in (folder / "Deleted").iterdir():
            marker.unlink()
        assert store.get(path="areas/home.md")["memory_id"] == fresh["memory_id"]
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
    put(folder, "areas/B.md", "the user's own note titled b")
    result = store.search(include_deleted=True)
    user_b = store.get(path="areas/B.md")["memory_id"]

    def files(*paths, deleted=False):
        return [
            {"path": p, "sha256": sha_of(folder / p), "deleted": deleted} for p in paths
        ]

    copies = {
        a["memory_id"]: files("a 1.md", "a.md"),
        c["memory_id"]: files(marker_copy, removed["path"], deleted=True),
    }
    for issue in result["issues"]:
        if issue["reason"] == "duplicate_title":
            assert issue["files"] == ["areas/B.md", "b.md"]
        else:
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
        ("areas/B.md", "duplicate_title", user_b, False),
        ("b.md", "duplicate_title", b["memory_id"], False),
        ("bad.md", "malformed", bad_id, True),
        ("no-id.md", "malformed", None, False),
    ]
    # Records no blocking issue names are still listed and editable.
    assert {m["memory_id"] for m in result["memories"]} == {b["memory_id"], user_b}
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
        "duplicate_title",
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
        (f'"memory_id": "{_MID}"\n', "a quoted key", None, False, None),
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
    monkeypatch.setattr("src.services.vault.MAX_LIST_ENTRIES", 1)
    with pytest.raises(VaultError, match="too_large"):  # note + Memories.md
        store.add("first", "global")
    assert not (tmp_path / "Agents/Memories").exists()
    monkeypatch.setattr("src.services.vault.MAX_LIST_ENTRIES", 3)
    with pytest.raises(VaultError, match="too_large"):  # + repos/ + repos/repos.md
        store.add("first", "global", folder="repos")
    assert not (tmp_path / "Agents/Memories").exists()
    monkeypatch.setattr("src.services.vault.MAX_LIST_ENTRIES", 2)
    a = store.add("x", "global")
    assert (tmp_path / "Agents/Memories/Memories.md").is_file()
    with pytest.raises(VaultError, match="too_large"):
        store.add("y", "global")
    assert store.search()["memories"] == [a]
    store.remove(a["memory_id"], a["sha256"])
    with pytest.raises(VaultError, match="too_large"):  # Deleted/ is a third entry
        store.search()


def test_preflight_merge_and_preserve_sources_on_failure(tmp_path, monkeypatch):
    vault = Vault(tmp_path, max_file_bytes=300, area=MEMORY_ROOT)
    store = MemoryStore(vault)
    a, b = [store.add("old", "global", title=t) for t in ("a", "b")]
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


@pytest.mark.parametrize(
    ("props", "tags", "categories"),
    [
        (
            "tags:\n  - infra\n  - '#home/lab'\ncategories:\n  - \"[[People]]\"\n",
            ["infra", "home/lab"],
            ["[[People]]"],
        ),
        (
            'tags: [infra, "#home/lab"]\ncategories: ["[[People]]", Work]\n',
            ["infra", "home/lab"],
            ["[[People]]", "Work"],
        ),
        ("tags: infra\ncategories: Work\n", ["infra"], ["Work"]),
        ('tags: "#infra"\ncategories:\n  - [[People]]\n', ["infra"], ["[[People]]"]),
        ("tags:\ncategories: []\n", [], []),
        ("aliases: [x]\n", [], []),
        ('tags: [a, "b c", [[x]]]  # c\n', ["a", "b c", "[[x]]"], []),
        ("tags: infra # c\n'categories': [Work]\n", ["infra"], ["Work"]),
    ],
)
def test_tags_and_categories_are_read(store, folder, props, tags, categories):
    put(folder, "n.md", f"---\n{props}---\nbody")
    [item] = store.search()["memories"]
    assert (item["tags"], item["categories"]) == (tags, categories)
    assert props in (folder / "n.md").read_text()  # stamping keeps the user's lines


def test_tags_and_categories_are_written_as_block_lists(store, folder):
    added = store.add(
        "x",
        "global",
        title="Lab",
        tags=["#infra", "home/lab"],
        categories=["[[People]]"],
    )
    assert (added["tags"], added["categories"]) == (
        ["infra", "home/lab"],
        ["[[People]]"],
    )
    assert (
        'tags:\n  - infra\n  - home/lab\ncategories:\n  - "[[People]]"\n'
        in (folder / "Lab.md").read_text()
    )
    user = 'aliases: [lab]\n"tags": [old]\n# note\ncategories:\n  - Work\ncssclasses: wide\n'
    path = put(folder, "Mine.md", f"---\n{user}---\nbody")
    mine = store.get(path="Mine.md")
    retagged = store.update(mine["memory_id"], "body", mine["sha256"], tags=["new"])
    assert (retagged["tags"], retagged["categories"]) == (["new"], ["Work"])
    text = path.read_text()
    assert '"tags"' not in text and text.count("tags:") == 1
    assert "tags:\n  - new\n" in text
    for line in (
        "aliases: [lab]\n",
        "# note\n",
        "categories:\n  - Work\n",
        "cssclasses: wide\n",
    ):
        assert line in text
    cleared = store.update(mine["memory_id"], "body", retagged["sha256"], categories=[])
    assert (cleared["tags"], cleared["categories"]) == (["new"], [])
    assert "categories" not in path.read_text()
    removed = store.remove(mine["memory_id"], cleared["sha256"])
    assert (removed["tags"], removed["categories"]) == ([], [])
    marker = (folder / removed["path"]).read_text()
    assert "tags" not in marker and "aliases" not in marker
    # Values a YAML reader would retype are quoted, so they read back as text.
    odd = [".inf", ".NaN", "~", "null", "Yes", "off", "12", "0x1F", "2026-01-01"]
    odd += ["a: b", "#x", "[[L|alias]]", "- dash", "trailing:"]
    written = store.add("odd", "global", title="Odd", categories=odd)
    assert written["categories"] == odd == store.get(written["memory_id"])["categories"]


@pytest.mark.parametrize(
    "raw",
    [
        "\ufeff---\ntags:\n  - home\naliases: [Box]\n---\nbody",
        "--- \ntags:\n  - home\naliases: [Box]\n---\t\nbody",
        "---\r\ntags:\r\n  - home\r\naliases: [Box]\r\n---  \r\nbody",
    ],
)
def test_frontmatter_variants_are_kept_when_stamped(store, folder, raw):
    path = folder / "n.md"
    path.write_bytes(raw.encode())
    [item] = store.search()["memories"]
    assert (item["tags"], item["content"]) == (["home"], "body")
    text = path.read_bytes().decode()
    assert text.startswith(f"---\nmemory_id: {item['memory_id']}\n")  # no BOM
    assert "aliases: [Box]\n" in text and text.endswith("---\nbody")


@pytest.mark.parametrize(
    ("raw", "unparsed"),
    [
        ("---\ntags: [a]\nno closing line", True),
        ("\ufeff--- \t\nno closing line", True),
        ("----\nrule", False),
        ("--- Meeting notes ---\ntext", False),
        ("\n---\nfoo", False),  # a blank line first: not frontmatter
        ("\ufeff\n  ---\nx", False),
    ],
)
def test_only_unclosed_frontmatter_is_never_rewritten(store, folder, raw, unparsed):
    path = folder / "Odd.md"
    path.write_bytes(raw.encode())
    result = store.search(include_deleted=True)
    if not unparsed:  # a plain note: our properties go above its text
        [note] = result["memories"]
        assert (result["issues"], note["content"]) == ([], raw.removeprefix("\ufeff"))
        text = path.read_text()
        assert text.startswith("---\nmemory_id: ")
        assert text.endswith("\n---\n" + note["content"])
        return
    assert result["memories"] == []
    assert result["issues"] == [
        {
            "file": "Odd.md",
            "reason": "unparsed_frontmatter",
            "memory_id": None,
            "blocking": False,
        }
    ]
    assert path.read_bytes() == raw.encode()
    with pytest.raises(VaultError, match="already_exists") as taken:
        store.add("x", "global", title="odd")
    assert taken.value.details == {"addressable": False}


def test_taken_titles_name_only_what_the_caller_can_update(store, folder):
    shared = store.add("x", "global", title="Shared")
    secret = store.add("steps", "project", "github.com/a/secret", title="Deploy")
    put(folder, "Broken.md", "---\nmemory_id: 123\n---\nb")
    put(folder, "areas/areas.md", "%% Begin Waypoint %%\n%% End Waypoint %%")
    visible = {
        "addressable": True,
        "memory_id": secret["memory_id"],
        "path": secret["path"],
        "sha256": secret["sha256"],
    }
    for title, project, details in [
        (
            "shared",
            None,
            {**visible, **{k: shared[k] for k in ("memory_id", "path", "sha256")}},
        ),
        (
            "SHARED",
            "github.com/b/other",
            {**visible, **{k: shared[k] for k in ("memory_id", "path", "sha256")}},
        ),
        ("deploy", "github.com/a/secret", visible),
        ("deploy", None, {"addressable": False}),
        ("Deploy", "github.com/b/other", {"addressable": False}),
        ("broken", None, {"addressable": False}),
        ("areas", None, {"addressable": False}),  # a Waypoint folder note
    ]:
        with pytest.raises(VaultError, match="already_exists") as taken:
            store.add("y", "project" if project else "global", project, title=title)
        assert taken.value.details == details, title
    issues = store.search()["issues"]
    assert [(i["file"], i["reason"]) for i in issues] == [("Broken.md", "malformed")]

    # Issues are scoped like records: another project's notes never show up,
    # except as a count in a duplicate_title the caller shares.
    secret_project = "github.com/a/secret"
    runbook = store.add("ops", "project", secret_project, title="Runbook")
    put(folder, "ops/runbook.md", "the user's global runbook")
    put(
        folder, "Bad.md", f"---\nmemory_id: 1\nmemory_project: {secret_project}\n---\nb"
    )
    put(folder, "Deploy copy.md", (folder / secret["path"]).read_text())
    unscoped = [("Broken.md", "malformed", None)]
    shared_title = [("ops/runbook.md", "duplicate_title", ["ops/runbook.md"], 1)]

    def view(**scope):
        return [
            (i["file"], i["reason"], i.get("files"), i.get("other_files"))
            if i["reason"] == "duplicate_title"
            else (i["file"], i["reason"], None)
            for i in store.search(**scope)["issues"]
        ]

    for scope in ({}, {"project": "github.com/b/other"}):
        assert view(**scope) == [unscoped[0], *shared_title], scope
        assert store.index(**scope)["issues"] == store.search(**scope)["issues"]
    both = ["Runbook.md", "ops/runbook.md"]
    assert view(project=secret_project) == [
        ("Bad.md", "malformed", None),
        unscoped[0],
        ("Deploy copy.md", "duplicate_id", None),
        ("Deploy.md", "duplicate_id", None),
        ("Runbook.md", "duplicate_title", both, None),
        ("ops/runbook.md", "duplicate_title", both, None),
    ]
    assert store.optimize()["issues"] == store.search()["issues"]
    # Another project's duplicated ID is not_found, like an unknown one; its own
    # scope gets the conflict listing the copies.
    for scope in (None, "github.com/b/other"):
        for call in (
            lambda mid, scope=scope: store.get(mid, scope),
            lambda mid, scope=scope: store.update(mid, "x", "0" * 64, scope),
            lambda mid, scope=scope: store.remove(mid, "0" * 64, scope),
        ):
            for mid in (secret["memory_id"], "f" * 32):
                with pytest.raises(VaultError) as caught:
                    call(mid)
                assert caught.value.to_dict() == {
                    "code": "not_found",
                    "message": "Memory not found",
                }
    with pytest.raises(VaultError, match="conflict") as blocked:
        store.get(secret["memory_id"], secret_project)
    assert [f["path"] for f in blocked.value.details["files"]] == [
        "Deploy copy.md",
        "Deploy.md",
    ]
    # The snapshot covers the caller's view only.
    before = {
        k: store.search(project=k)["snapshot_sha256"] for k in (None, secret_project)
    }
    store.update(runbook["memory_id"], "ops v2", runbook["sha256"], secret_project)
    after = {
        k: store.search(project=k)["snapshot_sha256"] for k in (None, secret_project)
    }
    assert (
        before[None] == after[None] and before[secret_project] != after[secret_project]
    )


def test_stamping_is_capped_and_scans_never_block_writers(store, folder, monkeypatch):
    monkeypatch.setattr("src.services.memory._MAX_STAMPS", 2)
    for name in ("a", "b", "c"):
        put(folder, f"{name}.md", name)
    first = store.search()
    assert first["total"] == 2
    [pending] = first["issues"]
    assert (pending["reason"], pending["blocking"]) == ("pending_id", False)
    assert "call again" in pending["detail"]
    second = store.search()
    assert (second["total"], second["issues"]) == (3, [])

    def exclusive():
        raise AssertionError("a scan with nothing to stamp took the write lock")

    monkeypatch.setattr(store._vault, "memory_write_lock", exclusive)
    assert store.search()["total"] == 3 and store.index()["total"] == 3
    assert store.get(second["memories"][0]["memory_id"])
    monkeypatch.undo()

    # Readers looping without pause never starve a writer.
    stop = threading.Event()

    def read():
        while not stop.is_set():
            store.search()

    readers = [threading.Thread(target=read, daemon=True) for _ in range(4)]
    for reader in readers:
        reader.start()
    writer = ThreadPoolExecutor(1)
    try:
        added = writer.submit(store.add, "w", "global", title="W")
        assert added.result(timeout=5)["path"] == "W.md"
    finally:
        stop.set()
        writer.shutdown(wait=False)
        for reader in readers:
            reader.join(5)


def test_index_lists_metadata_with_filters(store, folder):
    npm = store.add(
        "Use npm",
        "global",
        title="npm",
        folder="areas/dev",
        tags=["dev/js"],
        categories=["[[Tools]]"],
    )
    store.add("lint", "project", "github.com/o/r", title="Lint", tags=["dev"])
    lab = store.add(
        "Unraid",
        "global",
        title="Home lab",
        folder="areas",
        tags=["home"],
        categories=["Places"],
    )
    old = store.add("old", "global", title="Old")
    gone = store.remove(old["memory_id"], old["sha256"])
    full = store.index()
    assert (full["total"], full["issues"]) == (2, [])
    assert "snapshot_sha256" in full
    entry, _ = full["memories"]
    assert entry == {
        "memory_id": lab["memory_id"],
        "title": "Home lab",
        "path": "areas/Home lab.md",
        "tags": ["home"],
        "categories": ["Places"],
        "scope": "global",
        "project": None,
        "updated": lab["updated"],
        "deleted": False,
        "sha256": lab["sha256"],
        "size": len((folder / "areas/Home lab.md").read_bytes()),
    }

    def paths(**filters):
        return [m["path"] for m in store.index(**filters)["memories"]]

    assert paths(tag="dev") == ["areas/dev/npm.md"]  # nested child tag
    assert paths(tag="#DEV", project="github.com/o/r") == [
        "Lint.md",
        "areas/dev/npm.md",
    ]
    assert paths(tag="de") == []
    assert paths(category="tools") == ["areas/dev/npm.md"]  # [[ ]] and case ignored
    assert paths(folder="Areas/dev/") == ["areas/dev/npm.md"]
    assert paths(folder="area") == []
    assert paths(query="LAB") == ["areas/Home lab.md"]
    assert paths(query="unraid") == []  # titles only
    assert gone["path"] in paths(include_deleted=True)
    assert store.search(tag="home")["memories"] == [lab]
    assert store.search(category="places")["memories"] == [lab]
    assert store.search(tag="dev")["memories"] == [npm]
    for bad in ({"limit": 0}, {"offset": -1}, {"folder": "../x"}):
        with pytest.raises(ValueError):
            store.index(**bad)
