"""Tests for the confined, atomic vault filesystem layer."""

import errno
import fcntl
import hashlib
import multiprocessing
import os
import stat
import threading
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ProcessPoolExecutor
from contextlib import contextmanager
from pathlib import Path

import pytest

from src.services import vault as vault_mod
from src.services.vault import Vault, VaultError


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@contextmanager
def raises_code(code: str) -> Iterator[pytest.ExceptionInfo[VaultError]]:
    with pytest.raises(VaultError) as excinfo:
        yield excinfo
    assert excinfo.value.code == code, excinfo.value.message


def snapshot(base: Path) -> dict[str, bytes | None]:
    """Every entry under base (dot entries included), files mapped to bytes."""
    result: dict[str, bytes | None] = {}
    for dirpath, dirnames, filenames in os.walk(base):
        for name in dirnames + filenames:
            full = Path(dirpath) / name
            rel = full.relative_to(base).as_posix()
            is_file = full.is_file() and not full.is_symlink()
            result[rel] = full.read_bytes() if is_file else None
    return result


@pytest.fixture
def root(tmp_path: Path) -> Path:
    vault_root = tmp_path / "vault"
    vault_root.mkdir()
    (vault_root / "note.md").write_bytes(b"one\ntwo\nthree\n")
    return vault_root


@pytest.fixture
def outside(tmp_path: Path) -> Path:
    out = tmp_path / "outside"
    out.mkdir()
    (out / "secret.md").write_bytes(b"SECRET\n")
    return out


@pytest.fixture
def vault(root: Path) -> Vault:
    return Vault(root)


# Every public entry point that takes a path, driven with that path.
PATH_OPS = {
    "resolve": lambda v, p: v.resolve(p),
    "stat": lambda v, p: v.stat(p),
    "list_directory": lambda v, p: v.list_directory(p),
    "read_text": lambda v, p: v.read_text(p),
    "read_lines": lambda v, p: v.read_lines(p, 1, None),
    "create_file": lambda v, p: v.create_file(p, "x", overwrite=True),
    "write_file": lambda v, p: v.write_file(p, "x"),
    "replace_lines": lambda v, p: v.replace_lines(p, 1, 1, "x"),
    "insert_lines": lambda v, p: v.insert_lines(p, 1, "x"),
    "create_directory": lambda v, p: v.create_directory(p),
    "move_source": lambda v, p: v.move(p, "moved.md"),
    "move_destination": lambda v, p: v.move("note.md", p),
    "delete": lambda v, p: v.delete(p),
}

BAD_PATHS = [
    "",
    "../x",
    "/etc/passwd",
    "a/../../x",
    "a/./b",
    "a//b",
    "a/",
    ".obsidian/app.json",
    ".trash/x",
    "Agents/Memories",
    "aGENTS/mEMORIES/private.md",
    "Agents/Boards",
    "agents/BOARDS/board/thread.md",
    ".hidden.md",
    "a\\b",
    "a\x00b",
    "a\nb",
    "a\x7fb",
    "a\x85b",
    "C:/x",
    "a:b",
    "a*b",
    'a"b',
    "a<b",
    "a>b",
    "a|b",
    "a?b",
    "a.",
    "a ",
    "dir./x.md",
    "x" * 256,
    "a/" * 600 + "b",
    "\udcff.md",
]


@pytest.mark.parametrize("op", PATH_OPS)
@pytest.mark.parametrize("bad", BAD_PATHS)
def test_lexically_invalid_paths_rejected_everywhere(
    vault: Vault, tmp_path: Path, op: str, bad: str
) -> None:
    if op == "list_directory" and bad == "":
        pytest.skip("the empty path is the vault root for listing")
    before = snapshot(tmp_path)
    with raises_code("invalid_path"):
        PATH_OPS[op](vault, bad)
    assert snapshot(tmp_path) == before


AREAS = [
    (vault_mod.MEMORY_ROOT, vault_mod.BOARDS_ROOT),
    (vault_mod.BOARDS_ROOT, vault_mod.MEMORY_ROOT),
]


@pytest.mark.parametrize("area", vault_mod.RESERVED_ROOTS)
@pytest.mark.parametrize("op", ["move_source", "move_destination", "delete"])
def test_reserved_parent_cannot_be_relocated(
    vault: Vault, root: Path, op: str, area: str
) -> None:
    (root / area).mkdir(parents=True)
    scoped = Vault(root, area=area)
    before = snapshot(root)
    with raises_code("invalid_path"):
        PATH_OPS[op](vault, "Agents")
    with raises_code("invalid_path"):
        scoped.move(area, f"{area}/moved") if op != "delete" else scoped.delete(area)
    assert snapshot(root) == before


def test_area_must_be_reserved_root(root: Path) -> None:
    with pytest.raises(ValueError, match="area"):
        Vault(root, area="Agents")


@pytest.mark.parametrize(("area", "other"), AREAS)
def test_reserved_view_is_disjoint_from_notes(
    root: Path, vault: Vault, area: str, other: str
) -> None:
    scoped = Vault(root, area=area)
    leaf = area.rsplit("/", 1)[1]
    path = f"{area}/item.md"
    assert scoped.list_directory(area) == []
    assert not (root / "Agents").exists()
    scoped.create_file(path, "old")
    scoped.write_file(path, "new", expected_sha256=scoped.read_text(path).sha256)
    assert (root / path).read_text() == "new"
    assert sorted(entry["path"] for entry in scoped.list_directory(area)) == sorted(
        [path, f"{area}/{leaf}.md"]
    )
    assert (root / f"{area}/{leaf}.md").read_bytes() == b"%% Waypoint %%\n"
    with raises_code("invalid_path"):
        scoped.list_directory()
    with raises_code("invalid_path"):
        scoped.read_text("note.md")
    with raises_code("invalid_path"):
        scoped.move(path, "other.md")
    (root / other).mkdir()
    (root / other / "x.md").write_text("private")
    for op in ("stat", "read_text", "create_file", "write_file", "delete"):
        with raises_code("invalid_path"):
            PATH_OPS[op](scoped, f"{other}/x.md")
    with raises_code("invalid_path"):
        scoped.move(path, f"{other}/item.md")
    vault.create_file(f"{area}.md", "ordinary")
    agents = vault.list_directory("", depth=3)[0]
    assert [item["name"] for item in agents["children"]] == ["Agents.md", f"{leaf}.md"]


def _can_lock_vault(root: Path) -> bool:
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except BlockingIOError:
        return False
    finally:
        os.close(fd)


def test_memory_write_lock_serializes_stdio_processes(root: Path) -> None:
    memory = Vault(root, area=vault_mod.MEMORY_ROOT)
    with ProcessPoolExecutor(
        1, mp_context=multiprocessing.get_context("spawn")
    ) as client:
        with memory.memory_write_lock():
            assert not client.submit(_can_lock_vault, root).result(timeout=10)
        assert client.submit(_can_lock_vault, root).result(timeout=10)


def _link_file_outside(root: Path, outside: Path) -> None:
    (root / "link.md").symlink_to(outside / "secret.md")


def _link_dir_outside(root: Path, outside: Path) -> None:
    (root / "linkdir").symlink_to(outside, target_is_directory=True)


def _link_file_inside(root: Path, outside: Path) -> None:
    (root / "inner.md").symlink_to(root / "note.md")


def _link_dir_inside(root: Path, outside: Path) -> None:
    (root / "real").mkdir()
    (root / "real" / "secret.md").write_bytes(b"INSIDE\n")
    (root / "innerdir").symlink_to(root / "real", target_is_directory=True)


# name -> (setup, a path that goes through the link, the link itself)
SYMLINK_CASES = {
    "file_to_outside": (_link_file_outside, "link.md", "link.md"),
    "dir_to_outside": (_link_dir_outside, "linkdir/secret.md", "linkdir"),
    "file_inside": (_link_file_inside, "inner.md", "inner.md"),
    "dir_inside": (_link_dir_inside, "innerdir/secret.md", "innerdir"),
}

SYMLINK_OPS = {
    **{name: PATH_OPS[name] for name in PATH_OPS if name != "list_directory"},
    "list_link": None,  # list_directory on the link itself
    "delete_link": None,  # delete the link itself
}


@pytest.mark.parametrize("op", SYMLINK_OPS)
@pytest.mark.parametrize("case", SYMLINK_CASES)
def test_symlinks_are_never_followed(
    root: Path, outside: Path, tmp_path: Path, case: str, op: str
) -> None:
    setup, through, link = SYMLINK_CASES[case]
    setup(root, outside)
    vault = Vault(root)
    before = snapshot(tmp_path)
    with raises_code("invalid_path"):
        if op == "list_link":
            vault.list_directory(link)
        elif op == "delete_link":
            vault.delete(link)
        else:
            PATH_OPS[op](vault, through)
    assert snapshot(tmp_path) == before


@pytest.mark.parametrize(
    "op",
    [
        lambda v: v.read_text("sub/secret.md"),
        lambda v: v.write_file("sub/secret.md", "pwned"),
        lambda v: v.create_file("sub/new.md", "pwned"),
        lambda v: v.delete("sub/secret.md"),
        lambda v: v.list_directory("sub"),
        lambda v: v.move("sub/secret.md", "stolen.md"),
    ],
    ids=["read", "write", "create", "delete", "list", "move"],
)
def test_symlink_swapped_in_after_validation_is_refused(
    root: Path, outside: Path, monkeypatch: pytest.MonkeyPatch, op
) -> None:
    (root / "sub").mkdir()
    (root / "sub" / "secret.md").write_bytes(b"INSIDE\n")
    vault = Vault(root)
    original_resolve = vault.resolve
    swapped = False

    def resolve_then_swap(rel_path: str, *, allow_root: bool = False) -> Path:
        nonlocal swapped
        result = original_resolve(rel_path, allow_root=allow_root)
        if not swapped:
            swapped = True
            (root / "sub").rename(root / "sub_moved")
            (root / "sub").symlink_to(outside, target_is_directory=True)
        return result

    monkeypatch.setattr(vault, "resolve", resolve_then_swap)
    outside_before = snapshot(outside)
    with raises_code("invalid_path"):
        op(vault)
    assert snapshot(outside) == outside_before
    assert not (root / "stolen.md").exists()


def test_resolve_returns_real_path_inside_root(vault: Vault, root: Path) -> None:
    real_root = Path(os.path.realpath(root))
    assert vault.resolve("", allow_root=True) == real_root
    assert vault.resolve("a/b.md") == real_root / "a" / "b.md"


NFC_DIR, NFD_DIR = "Café", "Café"
NFC_NAME, NFD_NAME = "Résumé.md", "Résumé.md"
NFC_PATH, NFD_PATH = f"{NFC_DIR}/{NFC_NAME}", f"{NFD_DIR}/{NFD_NAME}"


@pytest.fixture
def exact_names(root: Path) -> Path:
    """Skip on filesystems that already treat NFC and NFD names as one (APFS)."""
    (root / NFD_NAME).write_bytes(b"")
    normalizing = (root / NFC_NAME).exists()
    (root / NFD_NAME).unlink()
    if normalizing:
        pytest.skip("filesystem is normalization-insensitive; nothing to fall back on")
    return root


@pytest.mark.parametrize(
    ("op", "expected"),
    [
        (lambda v: v.read_text(NFC_PATH).path, NFD_PATH),
        (lambda v: v.stat(NFC_PATH)["path"], NFD_PATH),
        (lambda v: v.list_directory(NFC_DIR)[0]["path"], NFD_PATH),
        (lambda v: v.write_file(NFC_PATH, "new\n")["path"], NFD_PATH),
        (lambda v: v.move(NFC_PATH, "moved.md")["previous_path"], NFD_PATH),
        (lambda v: v.delete(NFC_PATH)["trash_path"], f".trash/{NFD_PATH}"),
        (
            lambda v: v.create_file(f"{NFC_DIR}/new.md", "x")["path"],
            f"{NFD_DIR}/new.md",
        ),
    ],
    ids=["read", "stat", "list", "write", "move", "delete", "create_in_dir"],
)
def test_nfc_path_finds_nfd_name_on_disk(exact_names: Path, op, expected: str) -> None:
    root = exact_names
    (root / NFD_DIR).mkdir()
    (root / NFD_DIR / NFD_NAME).write_bytes(b"old\n")
    assert op(Vault(root)) == expected
    # nothing was created under the caller's spelling next to the on-disk one
    assert NFC_DIR not in os.listdir(root)
    assert NFC_NAME not in os.listdir(root / NFD_DIR)


@pytest.mark.parametrize(
    ("on_disk", "requested", "found"),
    [
        (["Å.md", "Å.md"], "Å.md", "Å.md"),  # exact NFC wins
        (["Å.md", "Å.md"], "Å.md", "Å.md"),  # exact NFD wins
        (["Å.md", "Å.md"], "Å.md", None),  # NFD and ANGSTROM SIGN
        (["Å.md"], "Å.md", "Å.md"),  # NFD request, NFC on disk
    ],
    ids=["exact_nfc", "exact_nfd", "ambiguous", "nfd_request"],
)
def test_normalization_fallback_prefers_exact_and_refuses_ambiguity(
    exact_names: Path, on_disk: list[str], requested: str, found: str | None
) -> None:
    root = exact_names
    for name in on_disk:
        (root / name).write_bytes(name.encode())
    vault = Vault(root)
    if found is None:
        with raises_code("invalid_path"):
            vault.read_text(requested)
        return
    content = vault.read_text(requested)
    assert (content.path, content.text) == (found, found)


@pytest.mark.parametrize(
    ("make_root", "code"),
    [
        (lambda tmp: tmp / "missing", "not_found"),
        (
            lambda tmp: (tmp / "file").write_bytes(b"") or tmp / "file",
            "not_a_directory",
        ),
    ],
    ids=["missing", "file"],
)
def test_vault_root_must_be_an_existing_directory(
    tmp_path: Path, make_root, code: str
) -> None:
    with raises_code(code):
        Vault(make_root(tmp_path))


def test_list_directory_shape_order_and_filtering(
    root: Path, outside: Path, vault: Vault
) -> None:
    (root / "b.md").write_bytes(b"bb")
    (root / "A.md").write_bytes(b"a")
    (root / "zdir").mkdir()
    (root / "Adir").mkdir()
    (root / "Adir" / "child.md").write_bytes(b"c")
    (root / "Adir" / "deeper").mkdir()
    (root / ".obsidian").mkdir()
    (root / ".trash").mkdir()
    (root / ".hidden.md").write_bytes(b"h")
    (root / "out.md").symlink_to(outside / "secret.md")
    (root / "outdir").symlink_to(outside, target_is_directory=True)
    os.mkfifo(root / "fifo.md")

    shallow = vault.list_directory("")
    assert [e["name"] for e in shallow] == ["Adir", "zdir", "A.md", "b.md", "note.md"]
    assert all("children" not in e for e in shallow)
    b_entry = shallow[3]
    assert b_entry["path"] == "b.md"
    assert b_entry["type"] == "file"
    assert b_entry["size"] == 2
    assert b_entry["modified"].endswith("+00:00")
    assert shallow[0]["type"] == "directory"

    deep = vault.list_directory("", depth=2)
    adir = deep[0]
    assert [c["path"] for c in adir["children"]] == ["Adir/deeper", "Adir/child.md"]
    assert "children" not in adir["children"][0]

    assert [e["path"] for e in vault.list_directory("Adir")] == [
        "Adir/deeper",
        "Adir/child.md",
    ]


@pytest.mark.parametrize(
    ("change", "raced"),
    [
        (None, False),
        (lambda r: (r / "note.md").rename(r / "renamed.md"), True),
        (lambda r: (r / "new.md").write_bytes(b"n"), True),
        (lambda r: (r / "note.md").write_bytes(b"edited"), False),  # not the folder
    ],
    ids=["quiet", "renamed", "created", "file_edited"],
)
def test_list_directory_raced_reports_a_folder_changed_while_read(
    root: Path, vault: Vault, monkeypatch: pytest.MonkeyPatch, change, raced
) -> None:
    """A folder whose mtime or ctime moved while it was read may have been
    listed without an entry that was renamed mid-read (readdir is not atomic)."""
    quiet = vault.list_directory("")
    scandir = vault_mod.os.scandir

    def changing(fd):
        if change is not None:
            change(root)
        return scandir(fd)

    monkeypatch.setattr(vault_mod.os, "scandir", changing)
    entries, was_raced = vault.list_directory_raced("")
    assert was_raced is raced
    if change is None:
        assert entries == quiet
    memory_only = Vault(root, area=vault_mod.MEMORY_ROOT)  # no memory folder yet
    monkeypatch.undo()
    assert memory_only.list_directory_raced("Agents/Memories") == ([], False)


def test_list_directory_depth_is_capped(root: Path, vault: Vault) -> None:
    (root / "/".join(f"d{i}" for i in range(15))).mkdir(parents=True)
    entries = vault.list_directory("", depth=1000)
    levels = 0
    while entries:
        dirs = [e for e in entries if e["type"] == "directory"]
        if not dirs:
            break
        levels += 1
        entries = dirs[0].get("children", [])
    assert levels == vault_mod.MAX_LIST_DEPTH


@pytest.mark.parametrize(
    ("path", "depth", "max_entries", "code"),
    [
        ("note.md", 1, None, "not_a_directory"),
        ("missing", 1, None, "not_found"),
        ("", 0, None, "invalid_range"),
        ("", 1, 0, "too_large"),
    ],
)
def test_list_directory_errors(
    vault: Vault,
    monkeypatch: pytest.MonkeyPatch,
    path: str,
    depth: int,
    max_entries: int | None,
    code: str,
) -> None:
    if max_entries is not None:
        monkeypatch.setattr(vault_mod, "MAX_LIST_ENTRIES", max_entries)
    with raises_code(code):
        vault.list_directory(path, depth=depth)


def test_stat_reports_files_and_directories(root: Path, vault: Vault) -> None:
    (root / "d").mkdir()
    assert vault.stat("note.md")["type"] == "file"
    assert vault.stat("note.md")["size"] == len(b"one\ntwo\nthree\n")
    assert vault.stat("d")["type"] == "directory"
    with raises_code("not_found"):
        vault.stat("nope.md")


@pytest.mark.parametrize(
    ("raw", "line_count"),
    [
        (b"", 0),
        (b"a", 1),
        (b"a\n", 1),
        (b"a\nb", 2),
        (b"\n", 1),
        (b"a\r\nb\r\n", 2),
        ("\ufeffa\n".encode(), 1),
    ],
)
def test_read_text_round_trips_exact_content(
    root: Path, vault: Vault, raw: bytes, line_count: int
) -> None:
    (root / "f.md").write_bytes(raw)
    content = vault.read_text("f.md")
    assert content.path == "f.md"
    assert content.text.encode() == raw
    assert content.sha256 == sha(raw)
    assert content.line_count == line_count
    assert content.size == len(raw)


@pytest.mark.parametrize(
    ("setup", "op", "code"),
    [
        (lambda r: (r / "f.md").write_bytes(b"\xff\xfe"), "read", "not_text"),
        (lambda r: (r / "f.md").write_bytes(b"\xff\xfe"), "write", "not_text"),
        (lambda r: (r / "f.md").write_bytes(b"x" * 101), "read", "too_large"),
        (lambda r: (r / "f.md").write_bytes(b"x"), "write_big", "too_large"),
        (lambda r: (r / "f.md").write_bytes(b"x" * 100), "append", "too_large"),
        (lambda r: None, "create_big", "too_large"),
        (lambda r: None, "create_surrogate", "not_text"),
        (lambda r: (r / "f.md").mkdir(), "read", "is_a_directory"),
        (lambda r: (r / "f.md").mkdir(), "write", "is_a_directory"),
        (lambda r: None, "read", "not_found"),
        (lambda r: None, "write", "not_found"),
        (lambda r: (r / "f.md").mkdir(), "create", "is_a_directory"),
        (
            lambda r: (r / "f.md").write_bytes(b"x"),
            "create_no_overwrite",
            "already_exists",
        ),
        (lambda r: (r / "f").write_bytes(b"x"), "create_under_file", "not_a_directory"),
    ],
)
def test_content_and_type_errors_leave_vault_unchanged(
    root: Path, setup, op: str, code: str
) -> None:
    setup(root)
    vault = Vault(root, max_file_bytes=100)
    ops = {
        "read": lambda: vault.read_text("f.md"),
        "write": lambda: vault.write_file("f.md", "new"),
        "write_big": lambda: vault.write_file("f.md", "y" * (vault.max_file_bytes + 1)),
        "append": lambda: vault.insert_lines("f.md", 2, "z"),
        "create": lambda: vault.create_file("f.md", "new", overwrite=True),
        "create_big": lambda: vault.create_file(
            "f.md", "y" * (vault.max_file_bytes + 1)
        ),
        "create_surrogate": lambda: vault.create_file("f.md", "bad \udcff"),
        "create_no_overwrite": lambda: vault.create_file("f.md", "new"),
        "create_under_file": lambda: vault.create_file("f/g.md", "new"),
    }
    before = snapshot(root)
    with raises_code(code):
        ops[op]()
    assert snapshot(root) == before


@pytest.mark.parametrize(
    ("raw", "start", "end", "text", "end_line"),
    [
        (b"a\nb\nc\n", 1, 1, "a\n", 1),
        (b"a\nb\nc\n", 2, None, "b\nc\n", 3),
        (b"a\nb\nc", 2, 3, "b\nc", 3),
        (b"a\r\nb\r\n", 1, 2, "a\r\nb\r\n", 2),
        (b"a\nb\n", 2, 99, "b\n", 2),
        ("\ufeffa\nb\n".encode(), 1, 1, "a\n", 1),
    ],
)
def test_read_lines_slices(
    root: Path,
    vault: Vault,
    raw: bytes,
    start: int,
    end: int | None,
    text: str,
    end_line: int,
) -> None:
    (root / "f.md").write_bytes(raw)
    result = vault.read_lines("f.md", start, end)
    assert result["text"] == text
    assert (result["start_line"], result["end_line"]) == (start, end_line)
    assert result["sha256"] == sha(raw)
    assert result["line_count"] == vault.read_text("f.md").line_count


@pytest.mark.parametrize(
    ("raw", "start", "end"),
    [
        (b"a\nb\n", 0, 1),
        (b"a\nb\n", 3, None),
        (b"a\nb\n", 2, 1),
        (b"", 1, None),
        (b"a\nb\n", "1", None),
        (b"a\nb\n", 1, True),
    ],
)
def test_read_lines_rejects_bad_ranges(
    root: Path, vault: Vault, raw: bytes, start: int, end: int | None
) -> None:
    (root / "f.md").write_bytes(raw)
    with raises_code("invalid_range"):
        vault.read_lines("f.md", start, end)


# (initial, op, args, expected bytes, (start_line, end_line) of the new content)
LINE_EDITS = [
    ("first", b"a\nb\nc\n", "replace", (1, 1, "X"), b"X\nb\nc\n", (1, 1)),
    ("middle_multi", b"a\nb\nc\n", "replace", (2, 2, "X\nY"), b"a\nX\nY\nc\n", (2, 3)),
    ("range_to_one", b"a\nb\nc\nd\n", "replace", (2, 3, "X"), b"a\nX\nd\n", (2, 2)),
    ("last_no_eol", b"a\nb", "replace", (2, 2, "X"), b"a\nX", (2, 2)),
    ("last_adds_eol", b"a\nb", "replace", (2, 2, "X\n"), b"a\nX\n", (2, 2)),
    ("last_keeps_eol", b"a\nb\n", "replace", (2, 2, "X"), b"a\nX\n", (2, 2)),
    ("middle_no_glue", b"a\nb\nc", "replace", (2, 2, "X\n"), b"a\nX\nc", (2, 2)),
    ("delete_line", b"a\nb\nc\n", "replace", (2, 2, ""), b"a\nc\n", (2, 1)),
    ("delete_last", b"a\nb", "replace", (2, 2, ""), b"a", (2, 1)),
    ("delete_all", b"a\nb\n", "replace", (1, 2, ""), b"", (1, 0)),
    ("blank_line", b"a\nb\n", "replace", (1, 1, "\n"), b"\nb\n", (1, 1)),
    (
        "crlf_file",
        b"a\r\nb\r\nc\r\n",
        "replace",
        (2, 2, "X\nY"),
        b"a\r\nX\r\nY\r\nc\r\n",
        (2, 3),
    ),
    ("crlf_no_eol", b"a\r\nb", "replace", (2, 2, "X"), b"a\r\nX", (2, 2)),
    ("crlf_content", b"a\nb\n", "replace", (1, 1, "X\r\nY"), b"X\nY\nb\n", (1, 2)),
    ("mixed_kept", b"a\r\nb\nc\n", "replace", (3, 3, "X"), b"a\r\nb\nX\n", (3, 3)),
    (
        "bom_kept",
        "\ufeffa\nb\n".encode(),
        "replace",
        (1, 1, "X"),
        "\ufeffX\nb\n".encode(),
        (1, 1),
    ),
    ("insert_first", b"a\nb\n", "insert", (1, "X"), b"X\na\nb\n", (1, 1)),
    ("insert_middle", b"a\nb\n", "insert", (2, "X\nY\n"), b"a\nX\nY\nb\n", (2, 3)),
    ("append_no_eol", b"a", "insert", (2, "b"), b"a\nb", (2, 2)),
    ("append_adds_eol", b"a", "insert", (2, "b\n"), b"a\nb\n", (2, 2)),
    ("append_keeps_eol", b"a\n", "insert", (2, "b"), b"a\nb\n", (2, 2)),
    ("append_crlf", b"a\r\n", "insert", (2, "b"), b"a\r\nb\r\n", (2, 2)),
    ("empty_file", b"", "insert", (1, "x"), b"x", (1, 1)),
    ("empty_file_eol", b"", "insert", (1, "x\n"), b"x\n", (1, 1)),
    (
        "bom_insert_first",
        "\ufeffa\n".encode(),
        "insert",
        (1, "X"),
        "\ufeffX\na\n".encode(),
        (1, 1),
    ),
]


@pytest.mark.parametrize(
    ("initial", "op", "args", "expected", "new_range"),
    [case[1:] for case in LINE_EDITS],
    ids=[case[0] for case in LINE_EDITS],
)
def test_line_edits(
    root: Path,
    vault: Vault,
    initial: bytes,
    op: str,
    args: tuple,
    expected: bytes,
    new_range: tuple[int, int],
) -> None:
    (root / "f.md").write_bytes(initial)
    edit = vault.replace_lines if op == "replace" else vault.insert_lines
    result = edit("f.md", *args, expected_sha256=sha(initial))
    assert (root / "f.md").read_bytes() == expected
    assert result["path"] == "f.md"
    assert result["sha256"] == sha(expected)
    assert result["line_count"] == vault.read_text("f.md").line_count
    assert (result["start_line"], result["end_line"]) == new_range


@pytest.mark.parametrize(
    ("raw", "op", "args"),
    [
        (b"a\nb\nc\n", "replace", (0, 1)),
        (b"a\nb\nc\n", "replace", (2, 1)),
        (b"a\nb\nc\n", "replace", (1, 4)),
        (b"", "replace", (1, 1)),
        (b"a\nb\nc\n", "insert", (0,)),
        (b"a\nb\nc\n", "insert", (5,)),
        (b"", "insert", (2,)),
        (b"a\nb\nc\n", "replace", (1, 2.0)),
        (b"a\nb\nc\n", "insert", (True,)),
    ],
)
def test_line_edits_reject_bad_ranges(
    root: Path, vault: Vault, raw: bytes, op: str, args: tuple
) -> None:
    (root / "f.md").write_bytes(raw)
    with raises_code("invalid_range"):
        if op == "replace":
            vault.replace_lines("f.md", *args, "X")
        else:
            vault.insert_lines("f.md", *args, "X")
    assert (root / "f.md").read_bytes() == raw


@pytest.mark.parametrize(
    "edit",
    [
        lambda v, h: v.write_file("note.md", "new\n", expected_sha256=h),
        lambda v, h: v.replace_lines("note.md", 1, 1, "X", expected_sha256=h),
        lambda v, h: v.insert_lines("note.md", 1, "X", expected_sha256=h),
    ],
    ids=["write_file", "replace_lines", "insert_lines"],
)
def test_stale_expected_sha256_conflicts_and_chaining_works(
    root: Path, vault: Vault, edit
) -> None:
    original = (root / "note.md").read_bytes()
    with raises_code("conflict") as excinfo:
        edit(vault, sha(b"stale"))
    assert excinfo.value.details["current_sha256"] == sha(original)
    assert (root / "note.md").read_bytes() == original

    first = edit(vault, sha(original))
    second = edit(vault, first["sha256"])
    assert second["sha256"] == sha((root / "note.md").read_bytes())


def test_create_and_write_results_and_mode(root: Path, vault: Vault) -> None:
    created = vault.create_file("a/b/new.md", "hello\nworld")
    assert (root / "a/a.md").read_bytes() == b"%% Waypoint %%\n"
    assert (root / "a/b/b.md").read_bytes() == b"%% Waypoint %%\n"
    assert (root / "a" / "b" / "new.md").read_bytes() == b"hello\nworld"
    assert created["path"] == "a/b/new.md"
    assert created["created"] is True
    assert (created["sha256"], created["line_count"], created["size"]) == (
        sha(b"hello\nworld"),
        2,
        11,
    )

    (root / "note.md").chmod(0o640)
    overwritten = vault.create_file("note.md", "x\n", overwrite=True)
    assert overwritten["created"] is False
    written = vault.write_file("note.md", "y\n")
    assert (root / "note.md").read_bytes() == b"y\n"
    assert written["sha256"] == sha(b"y\n")
    assert stat.S_IMODE((root / "note.md").stat().st_mode) == 0o640


def _fail_on_first_call(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    real = getattr(os, name)
    calls = 0

    def failing(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise OSError(5, "simulated I/O failure")
        return real(*args, **kwargs)

    monkeypatch.setattr(vault_mod.os, name, failing)


@pytest.mark.parametrize(
    ("op", "failing"),
    [
        ("write_file", "write"),
        ("write_file", "fsync"),
        ("write_file", "replace"),
        ("replace_lines", "replace"),
        ("create_new", "write"),
        ("create_new", "link"),
    ],
)
def test_failed_write_leaves_original_and_no_temp_file(
    root: Path, vault: Vault, monkeypatch: pytest.MonkeyPatch, op: str, failing: str
) -> None:
    (root / "d").mkdir()
    (root / "d" / "f.md").write_bytes(b"original\n")
    before = snapshot(root)
    ops = {
        "write_file": lambda: vault.write_file("d/f.md", "changed\n"),
        "replace_lines": lambda: vault.replace_lines("d/f.md", 1, 1, "changed"),
        "create_new": lambda: vault.create_file("d/g.md", "new\n"),
    }
    _fail_on_first_call(monkeypatch, failing)
    with pytest.raises(OSError, match="simulated"):
        ops[op]()
    assert snapshot(root) == before


def _rename_mode(mode: str, monkeypatch: pytest.MonkeyPatch) -> list[tuple]:
    """Route Vault's no-replace renames through a spy.

    atomic: the platform's renameat2/renameatx_np, with link(2) banned except
    to publish a new file's temp file, so a move is one rename and never a moment where neither name exists.
    fallback-<ERRNO>: the syscall fails with that errno (ENOSYS: no kernel or
    libc support; EPERM: a seccomp profile that denies unknown syscalls), so
    link+unlink (or check-then-rename) is used as on systems without it.
    """
    real = vault_mod._rename_noreplace_syscall
    calls: list[tuple] = []
    if mode == "atomic":
        if real is None:
            pytest.skip("no atomic no-replace rename on this platform")

        real_link = vault_mod.os.link

        def banned(src, *args, **kwargs):
            # A new file (a seeded folder note) is still published by linking
            # its temp file; only a move must never go through link(2).
            if not str(src).startswith(vault_mod._TEMP_PREFIX):
                raise AssertionError("link(2) used while the atomic rename works")
            real_link(src, *args, **kwargs)

        monkeypatch.setattr(vault_mod.os, "link", banned)

        def spy(*args):
            calls.append(args)
            real(*args)
    else:

        def spy(*args):
            calls.append(args)
            code = getattr(errno, mode.removeprefix("fallback-"))
            raise OSError(code, "renameat2 unsupported")

    monkeypatch.setattr(vault_mod, "_rename_noreplace_syscall", spy)
    return calls


RENAME_MODES = pytest.mark.parametrize(
    "mode", ["atomic", "fallback-ENOSYS", "fallback-EPERM"]
)


@RENAME_MODES
@pytest.mark.parametrize(
    ("setup", "source", "destination", "code"),
    [
        (lambda r: (r / "x.md").write_bytes(b"x"), "note.md", "x.md", "already_exists"),
        (lambda r: (r / "d").mkdir(), "note.md", "d", "already_exists"),
        (lambda r: (r / "d").mkdir(), "d", "note.md", "already_exists"),
        (lambda r: None, "missing.md", "x.md", "not_found"),
        (lambda r: (r / "d").mkdir(), "d", "d/sub", "invalid_path"),
        (lambda r: (r / "d").mkdir(), "d", "D/sub/deeper", "invalid_path"),
        (lambda r: None, "note.md", "note.md", "invalid_path"),
    ],
    ids=[
        "file_exists",
        "dir_exists",
        "dir_onto_file",
        "missing",
        "into_self",
        "into_self_case",
        "same",
    ],
)
def test_move_refusals(
    root: Path,
    vault: Vault,
    monkeypatch: pytest.MonkeyPatch,
    mode,
    setup,
    source,
    destination,
    code,
) -> None:
    setup(root)
    calls = _rename_mode(mode, monkeypatch)
    before = snapshot(root)
    with raises_code(code):
        vault.move(source, destination)
    assert snapshot(root) == before  # both names intact
    assert len(calls) == (code == "already_exists")


@pytest.mark.parametrize(
    ("setup", "source", "destination", "kind"),
    [
        (lambda r: None, "note.md", "new/place/renamed.md", "file"),
        (lambda r: None, "note.md", "Note.md", "file"),
        (lambda r: (r / "d" / "e").mkdir(parents=True), "d", "x/y", "directory"),
        (
            lambda r: (r / "_attachments/d").mkdir(parents=True),
            "_attachments/d",
            "visible/d",
            "directory",
        ),
    ],
    ids=[
        "file_new_parents",
        "case_only",
        "directory",
        "same_basename_from_attachments",
    ],
)
@RENAME_MODES
def test_move_succeeds(
    root: Path,
    vault: Vault,
    monkeypatch: pytest.MonkeyPatch,
    mode,
    setup,
    source,
    destination,
    kind,
) -> None:
    setup(root)
    calls = _rename_mode(mode, monkeypatch)
    before = snapshot(root)
    result = vault.move(source, destination)
    if source.casefold() != destination.casefold():
        # One call publishes the new name and retires the old together.
        assert len(calls) == 1
    assert result == {"path": destination, "previous_path": source, "type": kind}
    after = snapshot(root)
    moved = {
        k.replace(source, destination, 1): v
        for k, v in before.items()
        if k == source or k.startswith(source + "/")
    }
    for key, value in moved.items():
        assert after[key] == value
    assert source not in after or source.casefold() == destination.casefold()
    names = os.listdir(root / Path(destination).parent)
    assert Path(destination).name in names
    folder = Path(destination) if kind == "directory" else Path(destination).parent
    while folder.parts:
        assert after[str(folder / f"{folder.name}.md")] == b"%% Waypoint %%\n"
        folder = folder.parent


def test_move_reports_waypoint_failure_after_rename(
    root: Path, vault: Vault, monkeypatch: pytest.MonkeyPatch
) -> None:
    (root / "old").mkdir()
    _fail_on_first_call(monkeypatch, "write")
    result = vault.move("old", "new")
    assert result["waypoint_error"] == "internal_error"
    assert (root / "new").is_dir() and not (root / "old").exists()


@pytest.mark.parametrize(
    ("op", "code"),
    [
        (lambda v: v.create_file("new.md", "x"), None),
        (lambda v: v.create_file("note.md", "x"), "already_exists"),
        (lambda v: v.move("note.md", "moved.md"), None),
        (lambda v: v.move("note.md", "other.md"), "already_exists"),
        (lambda v: v.delete("note.md"), None),
    ],
    ids=["create", "create_exists", "move", "move_exists", "delete"],
)
def test_without_hard_links_publishing_still_never_clobbers(
    root: Path, vault: Vault, monkeypatch: pytest.MonkeyPatch, op, code: str | None
) -> None:
    (root / "other.md").write_bytes(b"other\n")

    def no_link(*args, **kwargs):
        raise OSError(errno.EPERM, "hard links unsupported")

    monkeypatch.setattr(vault_mod.os, "link", no_link)
    _rename_mode("fallback-ENOSYS", monkeypatch)
    before = snapshot(root)
    if code is not None:
        with raises_code(code):
            op(vault)
        assert snapshot(root) == before
        return
    result = op(vault)
    assert (root / result.get("trash_path", result["path"])).is_file()
    assert not [p for p in snapshot(root) if Path(p).name.startswith(".obsidian-mcp-")]


def _file(rel: str) -> Callable[[Path], None]:
    def make(r: Path) -> None:
        (r / rel).parent.mkdir(parents=True, exist_ok=True)
        (r / rel).write_bytes(b"n")

    return make


def _dir_to_file(r: Path) -> None:
    (r / "sub").rmdir()  # left empty by the previous delete
    (r / "sub").write_bytes(b"n")


def _trash_symlink_then_file(r: Path) -> None:
    (r / ".trash").mkdir()
    (r / ".trash" / "sub").symlink_to(r.parent / "outside", target_is_directory=True)
    _file("sub/a.md")(r)


LONG = "x" * 252 + ".md"  # 255 bytes: NAME_MAX
MULTI = "a" + "é" * 125 + ".md"  # 254 bytes; a " 1" suffix lands inside an é

# Steps of (prepare the vault, path to delete, expected path inside .trash).
TRASH_SEQUENCES = {
    "file": [
        (_file("a/n.md"), "a/n.md", name) for name in ("a/n.md", "a/n 1.md", "a/n 2.md")
    ],
    "directory": [(_file("d/e/f.md"), "d", name) for name in ("d", "d 1", "d 2")],
    "name_max": [
        (_file(LONG), LONG, LONG),
        (_file(LONG), LONG, "x" * 250 + " 1.md"),
    ],
    "name_max_utf8": [
        (_file(MULTI), MULTI, MULTI),
        (_file(MULTI), MULTI, "a" + "é" * 124 + " 1.md"),
    ],
    "file_occupies_trash_parent": [
        (_file("sub"), "sub", "sub"),
        (_file("sub/a.md"), "sub/a.md", "sub 1/a.md"),
        (_file("sub/a.md"), "sub/a.md", "sub 1/a 1.md"),
    ],
    "directory_occupies_trash_name": [
        (_file("sub/a.md"), "sub/a.md", "sub/a.md"),
        (_dir_to_file, "sub", "sub 1"),
    ],
    "symlink_occupies_trash_parent": [
        (_trash_symlink_then_file, "sub/a.md", "sub 1/a.md"),
    ],
}


@pytest.mark.parametrize("steps", TRASH_SEQUENCES.values(), ids=TRASH_SEQUENCES)
def test_delete_moves_to_trash_with_numeric_suffix(
    root: Path, outside: Path, vault: Vault, steps
) -> None:
    for make, path, expected in steps:
        make(root)
        result = vault.delete(path)
        assert result["path"] == path
        assert result["trash_path"] == f".trash/{expected}"
        assert (root / ".trash" / expected).exists()
        assert not (root / path).exists()
    assert ".trash" not in [e["name"] for e in vault.list_directory("")]
    assert snapshot(outside) == {"secret.md": b"SECRET\n"}  # no symlink followed
    with raises_code("not_found"):
        vault.delete(path)


def test_create_directory(root: Path, vault: Vault) -> None:
    (root / "x").mkdir()
    assert vault.create_directory("x/y/z") == {"path": "x/y/z", "created": True}
    assert (root / "x/y/z/z.md").read_bytes() == b"%% Waypoint %%\n"
    assert not (root / "x/x.md").exists()
    assert vault.create_directory("x") == {"path": "x", "created": False}
    assert (root / "x/x.md").read_bytes() == b"%% Waypoint %%\n"
    (root / "x/y/y.md").write_text("custom")
    assert vault.create_directory("x/y") == {"path": "x/y", "created": False}
    assert (root / "x/y/y.md").read_text() == "custom"
    with raises_code("already_exists"):
        vault.create_directory("note.md")


@pytest.mark.parametrize(
    "path", ["F/F.md", "F/f.MD", "É/e\u0301.md", "_attachments/F/f.txt", "F/F.md/x.md"]
)
def test_waypoint_respects_explicit_names_and_exclusions(
    root: Path, vault: Vault, path: str
) -> None:
    vault.create_file(path, "explicit")
    assert (root / path).read_text() == "explicit"
    assert len(list((root / path.split("/")[0]).iterdir())) == 1
    if path.startswith("_attachments/"):
        assert len(list((root / "_attachments/F").iterdir())) == 1


def test_folder_note_repair_never_follows_symlink(root: Path, vault: Vault) -> None:
    (root / "x").mkdir()
    target = root / "missing"
    (root / "x/x.md").symlink_to(target)
    vault.create_directory("x")
    assert (root / "x/x.md").is_symlink() and not target.exists()


def test_concurrent_line_edits_on_one_file_serialise(
    root: Path, vault: Vault, monkeypatch: pytest.MonkeyPatch
) -> None:
    (root / "f.md").write_bytes(b"a\nb\n")
    first_writing = threading.Event()
    real_write = vault_mod._atomic_write

    def slow_first_write(*args, **kwargs):
        if not first_writing.is_set():
            first_writing.set()
            time.sleep(0.3)  # without the lock, the second edit reads stale content now
        return real_write(*args, **kwargs)

    monkeypatch.setattr(vault_mod, "_atomic_write", slow_first_write)
    errors: list[BaseException] = []

    def run(fn) -> None:
        try:
            fn()
        except BaseException as exc:  # surfaced via the assertion below
            errors.append(exc)

    t1 = threading.Thread(
        target=run, args=(lambda: vault.replace_lines("f.md", 1, 1, "A"),), daemon=True
    )
    t1.start()
    assert first_writing.wait(5)
    t2 = threading.Thread(
        target=run, args=(lambda: vault.replace_lines("f.md", 2, 2, "B"),), daemon=True
    )
    t2.start()
    t1.join(10)
    t2.join(10)
    assert not t1.is_alive() and not t2.is_alive()
    assert not errors
    assert (root / "f.md").read_bytes() == b"A\nB\n"


class _SlowLock:
    """Pauses before acquiring so inconsistent lock ordering reliably deadlocks."""

    def __init__(self, inner: threading.Lock) -> None:
        self.inner = inner

    def acquire(self) -> bool:
        time.sleep(0.005)
        return self.inner.acquire()

    def release(self) -> None:
        self.inner.release()


def test_opposing_moves_do_not_deadlock(
    root: Path, vault: Vault, monkeypatch: pytest.MonkeyPatch
) -> None:
    (root / "p").mkdir()
    (root / "q").mkdir()
    (root / "p" / "a.md").write_bytes(b"a")
    real_checkout = vault_mod._PathLocks._checkout
    monkeypatch.setattr(
        vault_mod._PathLocks,
        "_checkout",
        lambda self, key: _SlowLock(real_checkout(self, key)),
    )
    unexpected: list[BaseException] = []

    def shuttle(src: str, dst: str) -> None:
        for _ in range(40):
            try:
                vault.move(src, dst)
            except VaultError as exc:
                if exc.code not in {"not_found", "already_exists"}:
                    unexpected.append(exc)
            except BaseException as exc:  # surfaced via the assertion below
                unexpected.append(exc)

    # daemon: a lock-ordering regression must fail this test, not hang the run
    threads = [
        threading.Thread(target=shuttle, args=("p/a.md", "q/a.md"), daemon=True),
        threading.Thread(target=shuttle, args=("q/a.md", "p/a.md"), daemon=True),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(5)
    assert not any(t.is_alive() for t in threads)
    assert not unexpected
    assert [(root / d / "a.md").exists() for d in "pq"].count(True) == 1
