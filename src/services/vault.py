"""Confined, atomic filesystem access to an Obsidian vault.

Every path handled here comes from an untrusted remote MCP caller, and the vault
directory is watched (and written) by `ob sync --continuous`, which uploads
whatever it sees. Two properties follow and are enforced by this module:

Confinement
    Paths are vault-relative POSIX strings. They are checked lexically first
    (`_segments`): no absolute paths, drive letters, backslashes, control
    characters, empty segments, over-long names, characters Obsidian Sync cannot
    carry (``* " \\ / < > : | ?``), trailing dots/spaces, or segments starting
    with ``.`` (which blocks ``..``, ``.obsidian/``, ``.trash/``, ``.git/``;
    `Vault.delete` is the only writer into ``.trash``). `Vault.resolve` then
    walks the existing components fd-relative without following symlinks,
    refuses symlinks, maps each component to its on-disk name, and checks that
    the real path is inside the real root.

    On-disk names: the exact name always wins; if it is missing, the single
    directory entry whose NFC form equals the requested component's NFC form is
    used (a vault synced from macOS holds NFD names, and Linux filesystems
    compare bytes). That entry must pass the same segment checks (no dot prefix
    etc.); several matches are refused as ambiguous. Returned paths use the
    on-disk names; components that do not exist yet keep the caller's spelling.

    The operations themselves never use that resolved path. They re-walk from
    the root with ``openat(O_DIRECTORY | O_NOFOLLOW)`` one component at a time
    and act on the final name relative to the parent directory fd
    (``fstatat``/``openat``/``renameat``/``linkat``/``mkdirat`` with no symlink
    following). A symlink swapped into any component after validation therefore
    makes the operation fail instead of being followed: there is no
    check-then-use gap on the path itself.

Atomic writes
    Content is written to a temp file ``.obsidian-mcp-<16 hex>.tmp`` in the same
    directory, fsynced, then published with ``rename`` (overwrite) or ``link``
    (create, which fails if the name exists), and the directory is fsynced. The
    temp file is removed on any failure. The sync watcher never sees a partially
    written note.

    ``ob`` never tracks or syncs a path with a component starting with ``.``
    (verified in the obsidian-headless 0.0.14 source; DECISIONS.md, "ob CLI
    findings" 5), so the temp files are never uploaded. A same-directory rename
    raises an inotify ``IN_MOVED_TO`` for the target, which ``ob`` re-stats and
    syncs; that is read from the source and still to be confirmed live on Linux.

Residual races (accepted; only this process and ``ob`` write to the vault):
    * A directory fd held mid-operation follows that directory if another process
      renames it, so a write can land in the directory's new location. ``ob``
      does not move vault directories outside the vault.
    * ``ob`` does not take our locks. A sync download that lands between our read
      and our rename of the same file is overwritten (lost update against a remote
      edit). The window is the duration of one read-modify-write; callers that
      care pass ``expected_sha256``, which narrows but cannot close it.
    * Moves and deletes into the trash use the kernel's atomic no-replace rename
      (``renameat2(RENAME_NOREPLACE)`` on Linux, ``renameatx_np(RENAME_EXCL)`` on
      macOS), so a renamed note is never absent under both names and an existing
      target is never replaced. Where that call is unsupported, file moves fall
      back to ``link(2)`` then ``unlink(2)`` (no-replace, but briefly both names
      exist) and directories, or files on filesystems without hard links, to
      check-then-rename. ``rename(2)`` refuses non-empty target directories, so
      the worst case there is replacing an empty directory created by ``ob`` in
      that instant. Creates publish with ``link(2)``, which refuses an existing
      target atomically.
    * Hard links are not detected: a vault file hard-linked to an inode outside
      the vault would be readable and writable (writes replace the vault name, not
      the outside inode). Creating such a link needs shell access to the vault;
      this module only creates transient same-directory links.
    * On-disk names are mapped once per operation, before its walk. An entry
      renamed in between makes the operation fail with ``not_found``; the walk
      still never follows a symlink.
"""

import ctypes
import errno
import fcntl
import hashlib
import logging
import os
import re
import secrets
import stat as st
import sys
import threading
import unicodedata
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

logger = logging.getLogger(__name__)

ErrorCode = Literal[
    "invalid_path",
    "invalid_range",
    "not_found",
    "already_exists",
    "conflict",
    "too_large",
    "not_text",
    "not_a_directory",
    "is_a_directory",
]

TRASH_DIR = ".trash"
MAX_PATH_BYTES = 1024
MAX_SEGMENT_BYTES = 255
MAX_LIST_DEPTH = 10
MAX_LIST_ENTRIES = 10_000
MAX_TRASH_SUFFIX = 10_000
FORBIDDEN_CHARS = frozenset('*"\\/<>:|?')

_TEMP_PREFIX = ".obsidian-mcp-"
_TEMP_SUFFIX = ".tmp"
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
# O_NONBLOCK: a FIFO swapped in after the lstat check must not hang the open;
# fstat then rejects it as not a regular file.
_READ_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
_TEMP_FLAGS = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
# O_NOFOLLOW on a symlink: ELOOP on Linux/macOS, EMLINK on FreeBSD.
_SYMLINK_ERRNOS = frozenset({errno.ELOOP, errno.EMLINK})
# link(2) unsupported by the filesystem: fall back to check-then-rename.
_NO_LINK_ERRNOS = frozenset(
    {errno.EPERM, errno.ENOTSUP, errno.EOPNOTSUPP, errno.ENOSYS}
)
# Atomic no-replace rename unsupported (kernel, libc or filesystem), or denied
# by a seccomp profile that answers unknown syscalls with EPERM: fall back. The
# fallback never replaces a target, and a genuine permission error recurs there.
_NO_RENAME_NOREPLACE_ERRNOS = frozenset(
    {errno.ENOSYS, errno.EINVAL, errno.ENOTSUP, errno.EOPNOTSUPP, errno.EPERM}
)
_NO_DIR_FSYNC_ERRNOS = frozenset({errno.EINVAL, errno.ENOTSUP, errno.EOPNOTSUPP})
_BOM = "\N{ZERO WIDTH NO-BREAK SPACE}"  # U+FEFF byte-order mark
_READ_CHUNK = 1 << 20


class VaultError(Exception):
    """A caller-facing vault failure with a stable machine-readable code."""

    def __init__(self, code: ErrorCode, message: str, **details: Any) -> None:
        super().__init__(f"{code}: {message}")
        self.code: ErrorCode = code
        self.message = message
        self.details: dict[str, Any] = details

    def to_dict(self) -> dict[str, Any]:
        return {"code": self.code, "message": self.message, **self.details}


@dataclass(frozen=True, slots=True)
class FileContent:
    path: str
    text: str
    sha256: str
    line_count: int
    size: int
    modified: str


# --------------------------------------------------------------------------- #
# Path validation
# --------------------------------------------------------------------------- #


def _show(rel: str) -> str:
    """Render a caller-supplied path safely for an error message."""
    shown = repr(rel)
    return shown if len(shown) <= 120 else shown[:117] + "..."


def _segment_problem(segment: str) -> str | None:
    if not segment:
        return "empty path segment"
    if any(unicodedata.category(ch) == "Cc" for ch in segment):
        return "control characters are not allowed"
    if segment.startswith("."):
        return "segments starting with '.' are not allowed"
    if any(ch in FORBIDDEN_CHARS for ch in segment):
        return 'characters * " \\ / < > : | ? are not allowed'
    if segment[-1] in ". ":
        return "names may not end with a dot or space"
    try:
        encoded = segment.encode("utf-8")
    except UnicodeEncodeError:
        return "path is not valid Unicode"
    if len(encoded) > MAX_SEGMENT_BYTES:
        return f"path segment longer than {MAX_SEGMENT_BYTES} bytes"
    return None


def _segments(rel_path: str, *, allow_root: bool) -> tuple[str, ...]:
    """Lexically validate a vault-relative path and split it into segments."""
    if not isinstance(rel_path, str):
        raise VaultError("invalid_path", "path must be a string")
    if rel_path == "":
        if allow_root:
            return ()
        raise VaultError("invalid_path", "a path inside the vault is required")
    try:
        size = len(rel_path.encode("utf-8"))
    except UnicodeEncodeError:
        raise VaultError("invalid_path", "path is not valid Unicode") from None
    if size > MAX_PATH_BYTES:
        raise VaultError("invalid_path", f"path longer than {MAX_PATH_BYTES} bytes")
    if rel_path.startswith("/"):
        raise VaultError(
            "invalid_path", f"absolute paths are not allowed: {_show(rel_path)}"
        )
    if "\\" in rel_path:
        raise VaultError(
            "invalid_path", f"backslashes are not allowed: {_show(rel_path)}"
        )
    segments = tuple(rel_path.split("/"))
    for segment in segments:
        problem = _segment_problem(segment)
        if problem:
            raise VaultError("invalid_path", f"{problem}: {_show(rel_path)}")
    return segments


def _lock_key(segments: tuple[str, ...]) -> str:
    # Conservative on case-/normalisation-insensitive filesystems (APFS): two
    # spellings of one file share a lock.
    return unicodedata.normalize("NFC", "/".join(segments)).casefold()


# --------------------------------------------------------------------------- #
# Text and line model
# --------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class _Doc:
    bom: bool
    lines: list[tuple[str, str]]  # (text, eol); only the last line may have eol ""
    newline: str  # dominant newline, used for inserted lines


def _parse(text: str) -> _Doc:
    bom = text.startswith(_BOM)
    body = text[1:] if bom else text
    lines: list[tuple[str, str]] = []
    crlf = lf = 0
    if body:
        pieces = body.split("\n")
        last = pieces.pop()
        for piece in pieces:
            if piece.endswith("\r"):
                lines.append((piece[:-1], "\r\n"))
                crlf += 1
            else:
                lines.append((piece, "\n"))
                lf += 1
        if last:
            lines.append((last, ""))
    return _Doc(bom=bom, lines=lines, newline="\r\n" if crlf > lf else "\n")


def _content_lines(content: str) -> tuple[list[str], bool]:
    """Split edit content into lines; return (lines, content ended with a newline)."""
    normalised = content.replace("\r\n", "\n")
    if not normalised:
        return [], False
    ends_with_newline = normalised.endswith("\n")
    parts = normalised.split("\n")
    if ends_with_newline:
        parts.pop()
    return parts, ends_with_newline


def _splice(
    doc: _Doc, start: int, stop: int, content: str, *, touches_end: bool
) -> tuple[str, int]:
    """Replace doc.lines[start:stop] with content; return (new text, lines inserted).

    No two lines are ever glued together. The trailing-newline state is kept,
    except that an edit reaching the end of the file whose content ends with a
    newline makes the file end with one.
    """
    new_texts, content_ends = _content_lines(content)
    had_trailing = bool(doc.lines) and doc.lines[-1][1] != ""
    trailing = True if (touches_end and content_ends) else had_trailing
    lines = [
        *doc.lines[:start],
        *((t, doc.newline) for t in new_texts),
        *doc.lines[stop:],
    ]
    out: list[str] = [_BOM] if doc.bom else []
    for index, (text, eol) in enumerate(lines):
        if index < len(lines) - 1:
            out.append(text + (eol or doc.newline))
        else:
            out.append(text + ((eol or doc.newline) if trailing else ""))
    return "".join(out), len(new_texts)


def _decode(data: bytes, rel: str) -> str:
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        raise VaultError("not_text", f"file is not UTF-8 text: {_show(rel)}") from None


def _encode(content: str, rel: str, limit: int) -> bytes:
    if not isinstance(content, str):
        raise VaultError("not_text", "content must be a string")
    try:
        data = content.encode("utf-8")
    except UnicodeEncodeError:
        raise VaultError("not_text", "content is not encodable as UTF-8") from None
    if len(data) > limit:
        raise VaultError(
            "too_large", f"resulting file would exceed {limit} bytes: {_show(rel)}"
        )
    return data


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _iso(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp, tz=UTC).isoformat()


def _require_line_numbers(*values: int | None) -> None:
    for value in values:
        if value is not None and (
            isinstance(value, bool) or not isinstance(value, int)
        ):
            raise VaultError("invalid_range", "line numbers must be integers")


# --------------------------------------------------------------------------- #
# Low-level fd-relative operations
# --------------------------------------------------------------------------- #


def _lstat_at(dir_fd: int, name: str) -> os.stat_result | None:
    try:
        return os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        return None


def _open_dir_at(dir_fd: int, name: str, rel: str) -> int:
    """Open a child directory without following a symlink at that name."""
    try:
        return os.open(name, _DIR_FLAGS, dir_fd=dir_fd)
    except FileNotFoundError:
        raise VaultError("not_found", f"no such directory: {_show(rel)}") from None
    except OSError as exc:
        if exc.errno in _SYMLINK_ERRNOS:
            raise VaultError(
                "invalid_path", f"symlinks are not allowed: {_show(rel)}"
            ) from None
        if exc.errno == errno.ENOTDIR:
            found = _lstat_at(dir_fd, name)
            if found is not None and st.S_ISLNK(found.st_mode):
                raise VaultError(
                    "invalid_path", f"symlinks are not allowed: {_show(rel)}"
                ) from None
            raise VaultError(
                "not_a_directory", f"not a directory: {_show(rel)}"
            ) from None
        raise


def _match_at(dir_fd: int, segment: str, rel: str) -> tuple[str, os.stat_result] | None:
    """Find segment in dir_fd: (on-disk name, lstat) or None if it is missing.

    The exact name always wins. Otherwise the single entry whose NFC form equals
    segment's is used: a vault synced from macOS can hold NFD names that a caller
    spells in NFC (or the reverse), and Linux filesystems compare names bytewise.
    The candidate must itself be an addressable name (no dot prefix etc.), and
    several candidates are refused rather than guessed between.
    """
    info = _lstat_at(dir_fd, segment)
    if info is not None:
        return segment, info
    wanted = unicodedata.normalize("NFC", segment)
    with os.scandir(dir_fd) as entries:
        matches = [
            entry.name
            for entry in entries
            if unicodedata.normalize("NFC", entry.name) == wanted
            and _segment_problem(entry.name) is None
        ]
    if len(matches) > 1:
        raise VaultError(
            "invalid_path",
            f"ambiguous name: {len(matches)} entries match {_show(rel)} "
            "under Unicode normalization",
        )
    if not matches:
        return None
    info = _lstat_at(dir_fd, matches[0])
    return None if info is None else (matches[0], info)


def _try_open_dir(dir_fd: int, name: str) -> int | None:
    """Open a child directory without following a symlink; None if a non-directory
    (symlink included) holds the name. FileNotFoundError propagates."""
    try:
        return os.open(name, _DIR_FLAGS, dir_fd=dir_fd)
    except OSError as exc:
        if exc.errno == errno.ENOTDIR or exc.errno in _SYMLINK_ERRNOS:
            return None
        raise


def _make_dir_at(dir_fd: int, name: str) -> int | None:
    """Open the child directory name, creating it if missing (see _try_open_dir)."""
    try:
        return _try_open_dir(dir_fd, name)
    except FileNotFoundError:
        pass
    try:
        os.mkdir(name, 0o777, dir_fd=dir_fd)
    except FileExistsError:
        pass  # created meanwhile; the open below checks what it is
    else:
        _fsync_dir(dir_fd)
    return _try_open_dir(dir_fd, name)


def _suffixed(name: str, n: int) -> str:
    """name with " n" before its extension ("a.md" -> "a 1.md").

    The stem is cut on a UTF-8 character boundary so the result fits
    MAX_SEGMENT_BYTES (NAME_MAX); an extension too long to keep is treated as
    part of the stem. Names here are validated, so they encode as UTF-8.
    """
    stem, dot, ext = name.rpartition(".")
    if not dot or not stem:
        stem, ext = name, ""
    tail = f" {n}.{ext}" if ext else f" {n}"
    budget = MAX_SEGMENT_BYTES - len(tail.encode())
    if budget < 1:
        stem, tail = name, f" {n}"
        budget = MAX_SEGMENT_BYTES - len(tail.encode())
    return stem.encode()[:budget].decode("utf-8", "ignore") + tail


def _trash_candidates(name: str) -> Iterator[str]:
    """name, then "name 1", "name 2", ... up to MAX_TRASH_SUFFIX."""
    yield name
    for n in range(1, MAX_TRASH_SUFFIX + 1):
        yield _suffixed(name, n)


def _fsync_dir(dir_fd: int) -> None:
    try:
        os.fsync(dir_fd)
    except OSError as exc:
        if exc.errno not in _NO_DIR_FSYNC_ERRNOS:
            raise
        logger.debug("directory fsync unsupported here (errno %s)", exc.errno)


def _load_rename_noreplace() -> Callable[[int, str, int, str], None] | None:
    """The platform's atomic, fd-relative, no-replace rename, or None.

    Python's os module has no such call, so it is taken from the C library that
    is already loaded (``CDLL(None)``: no library is searched for or loaded from
    a path). Linux (glibc 2.28+, musl 1.2.2+) has ``renameat2`` with
    ``RENAME_NOREPLACE`` (1); macOS has ``renameatx_np`` with ``RENAME_EXCL``
    (0x4). Both take the directory fds Vault already opened with O_NOFOLLOW and
    single path components, so confinement is unchanged, and both fail with
    EEXIST when the target exists. The wrapper raises OSError from ctypes'
    saved errno; a missing symbol or other platform yields None, and callers
    treat ENOSYS/EINVAL/ENOTSUP from older kernels or filesystems, and EPERM
    from a seccomp profile that denies the syscall, the same way.
    """
    if sys.platform.startswith("linux"):
        symbol, flag = "renameat2", 1
    elif sys.platform == "darwin":
        symbol, flag = "renameatx_np", 0x4
    else:
        return None
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        function = getattr(libc, symbol)
    except OSError, AttributeError:
        return None
    function.argtypes = [
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_uint,
    ]
    function.restype = ctypes.c_int

    def rename(src_fd: int, src: str, dst_fd: int, dst: str) -> None:
        if function(src_fd, os.fsencode(src), dst_fd, os.fsencode(dst), flag):
            code = ctypes.get_errno()
            raise OSError(code, os.strerror(code), src, None, dst)

    return rename


_rename_noreplace_syscall = _load_rename_noreplace()


def _link_noreplace(src_fd: int, src: str, dst_fd: int, dst: str, rel: str) -> bool:
    """Atomically give src the additional name dst, failing if dst exists.

    Returns False if the filesystem does not support hard links.
    """
    try:
        os.link(src, dst, src_dir_fd=src_fd, dst_dir_fd=dst_fd, follow_symlinks=False)
    except FileExistsError:
        raise VaultError("already_exists", f"already exists: {_show(rel)}") from None
    except OSError as exc:
        if exc.errno in _NO_LINK_ERRNOS:
            return False
        raise
    return True


def _rename_noreplace(src_fd: int, src: str, dst_fd: int, dst: str, rel: str) -> None:
    """Rename src to dst without replacing an existing dst (see module docstring)."""
    atomic = _rename_noreplace_syscall
    if atomic is not None:
        try:
            atomic(src_fd, src, dst_fd, dst)
        except FileExistsError:
            raise VaultError(
                "already_exists", f"already exists: {_show(rel)}"
            ) from None
        except OSError as exc:
            if exc.errno not in _NO_RENAME_NOREPLACE_ERRNOS:
                raise
            logger.debug("atomic no-replace rename unsupported (errno %s)", exc.errno)
        else:
            return
    source = os.stat(src, dir_fd=src_fd, follow_symlinks=False)
    if st.S_ISREG(source.st_mode) and _link_noreplace(src_fd, src, dst_fd, dst, rel):
        os.unlink(src, dir_fd=src_fd)
        return
    if _lstat_at(dst_fd, dst) is not None:
        raise VaultError("already_exists", f"already exists: {_show(rel)}")
    try:
        os.rename(src, dst, src_dir_fd=src_fd, dst_dir_fd=dst_fd)
    except OSError as exc:
        if exc.errno in (errno.EEXIST, errno.ENOTEMPTY, errno.EISDIR, errno.ENOTDIR):
            raise VaultError(
                "already_exists", f"already exists: {_show(rel)}"
            ) from None
        raise


def _atomic_write(
    dir_fd: int,
    name: str,
    data: bytes,
    mode: int | None,
    *,
    replace: bool,
    rel: str,
    require_noreplace: bool = False,
) -> None:
    """Publish data at name in dir_fd via a fsynced dot-prefixed temp file."""
    tmp = f"{_TEMP_PREFIX}{secrets.token_hex(8)}{_TEMP_SUFFIX}"
    fd = os.open(tmp, _TEMP_FLAGS, 0o666, dir_fd=dir_fd)
    tmp_exists = True
    try:
        try:
            if mode is not None:
                os.fchmod(fd, mode)
            view = memoryview(data)
            while view:
                written = os.write(fd, view)
                view = view[written:]
            os.fsync(fd)
        finally:
            os.close(fd)
        if replace:
            os.replace(tmp, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
            tmp_exists = False
        elif not _link_noreplace(dir_fd, tmp, dir_fd, name, rel):
            if require_noreplace:
                raise OSError(errno.ENOTSUP, "atomic create unavailable")
            if _lstat_at(dir_fd, name) is not None:
                raise VaultError("already_exists", f"already exists: {_show(rel)}")
            os.rename(tmp, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
            tmp_exists = False
        _fsync_dir(dir_fd)
    finally:
        if tmp_exists:
            try:
                os.unlink(tmp, dir_fd=dir_fd)
            except FileNotFoundError:
                pass


class _PathLocks:
    """Per-path mutexes, acquired in sorted order, dropped when unused."""

    def __init__(self) -> None:
        self._guard = threading.Lock()
        self._entries: dict[str, tuple[threading.Lock, int]] = {}

    def _checkout(self, key: str) -> threading.Lock:
        with self._guard:
            lock, users = self._entries.get(key, (threading.Lock(), 0))
            self._entries[key] = (lock, users + 1)
            return lock

    def _checkin(self, key: str) -> None:
        with self._guard:
            lock, users = self._entries[key]
            if users == 1:
                del self._entries[key]
            else:
                self._entries[key] = (lock, users - 1)

    @contextmanager
    def hold(self, *keys: str) -> Iterator[None]:
        ordered = sorted(set(keys))
        locks = [self._checkout(key) for key in ordered]
        held: list[threading.Lock] = []
        try:
            for lock in locks:
                lock.acquire()
                held.append(lock)
            yield
        finally:
            for lock in reversed(held):
                lock.release()
            for key in ordered:
                self._checkin(key)


# --------------------------------------------------------------------------- #
# Vault
# --------------------------------------------------------------------------- #


def _kind(mode: int) -> Literal["file", "directory"] | None:
    if st.S_ISREG(mode):
        return "file"
    if st.S_ISDIR(mode):
        return "directory"
    return None


def _entry(rel: str, name: str, info: os.stat_result) -> dict[str, Any]:
    kind = _kind(info.st_mode)
    return {
        "path": rel,
        "name": name,
        "type": kind,
        "size": info.st_size if kind == "file" else None,
        "modified": _iso(info.st_mtime),
    }


def _join(*parts: str) -> str:
    return "/".join(p for p in parts if p)


def waypoint_path(folder: str) -> str | None:
    """Folder-note path for a visible vault directory, if addressable."""
    if not folder:
        return None
    parts = folder.split("/")
    if any(part.startswith(".") or part.casefold() == "_attachments" for part in parts):
        return None
    name = f"{parts[-1]}.md"
    path = _join(folder, name)
    if _segment_problem(name) or len(path.encode()) > MAX_PATH_BYTES:
        return None
    return path


# The Waypoint plugin keeps an index of a folder in a note named after it,
# marked with one of these (Landmark is its variant that also lists subfolders).
WAYPOINT_MARKER = re.compile(r"%% (?:Begin )?(?:Waypoint|Landmark) %%")


def is_folder_note(path: str, text: str) -> bool:
    """A Waypoint index: a note named after its folder that holds the marker. A
    folder note without a marker is ordinary text, so it is never hidden."""
    parts = path.split("/")
    return (
        len(parts) > 1
        and parts[-1] == parts[-2] + ".md"
        and WAYPOINT_MARKER.search(text) is not None
    )


MEMORY_ROOT = "Agents/Memories"
# Notes left by the agent boards feature removed in 0.5.0 (DECISIONS.md 25). No
# tool serves them; the root stays reserved so general tools still skip them.
BOARDS_ROOT = "Agents/Boards"
# Subtrees the general vault refuses and hides (DECISIONS.md 16 and 25); all
# share the parent folder, which no Vault may relocate.
RESERVED_ROOTS = (MEMORY_ROOT, BOARDS_ROOT)
_RESERVED_KEYS = {root.casefold(): root for root in RESERVED_ROOTS}
_RESERVED_PARENT = MEMORY_ROOT.split("/")[0]


def reserved_root(parts: tuple[str, ...]) -> str | None:
    """The reserved root holding parts, matched the same way on case-sensitive
    and insensitive vaults, or None."""
    if len(parts) < 2:
        return None
    return _RESERVED_KEYS.get(_lock_key(parts[:2]))


class Vault:
    """Synchronous, thread-safe, confined access to one vault directory."""

    def __init__(
        self, root: Path, max_file_bytes: int = 2_000_000, *, area: str | None = None
    ) -> None:
        """area: None for the general vault (every reserved root refused and
        hidden), or one of RESERVED_ROOTS to serve only that subtree."""
        if max_file_bytes < 1:
            raise ValueError("max_file_bytes must be positive")
        if area is not None and area not in RESERVED_ROOTS:
            raise ValueError("area must be None or a reserved root")
        real = os.path.realpath(root)
        try:
            info = os.stat(real)
        except FileNotFoundError:
            raise VaultError("not_found", "vault root does not exist") from None
        if not st.S_ISDIR(info.st_mode):
            raise VaultError("not_a_directory", "vault root is not a directory")
        self._root = Path(real)
        self._area = area
        self._area_parts = tuple(area.split("/")) if area else ()
        self._max_file_bytes = max_file_bytes
        self._locks = _PathLocks()
        self._trash_lock = threading.Lock()

    @property
    def root(self) -> Path:
        return self._root

    @property
    def max_file_bytes(self) -> int:
        return self._max_file_bytes

    @contextmanager
    def memory_write_lock(self) -> Iterator[None]:
        """Serialize cooperating writers on this vault across threads and processes.

        Each acquisition needs its own open file description, so the lock is not
        reentrant: a holder that takes it again deadlocks. Closing it releases the
        advisory lock, including on exception. Readers and sync do not take it.
        """
        fd = os.open(self._root, _DIR_FLAGS)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)

    # -- path checks -------------------------------------------------------- #

    def resolve(self, rel_path: str, *, allow_root: bool = False) -> Path:
        """Validate rel_path and return its real absolute path inside the vault,
        spelled with the on-disk names of its existing components.

        The result reflects the filesystem at call time only; vault operations
        re-check every component with no-follow fd-relative calls.
        """
        segments = self._locate(_segments(rel_path, allow_root=allow_root), rel_path)
        real = Path(os.path.realpath(self._root.joinpath(*segments)))
        if not real.is_relative_to(self._root):
            raise VaultError(
                "invalid_path", f"path escapes the vault: {_show(rel_path)}"
            )
        return real

    def _check_scope(self, segments: tuple[str, ...]) -> None:
        if reserved_root(segments) != self._area:
            raise VaultError("invalid_path", "path outside this tool's scope")

    def _locate(self, segments: tuple[str, ...], rel_path: str) -> tuple[str, ...]:
        """Map validated segments to on-disk names (see `_match_at`).

        Walks from the root with no-follow fd-relative calls and refuses a symlink
        at any existing component. Components from the first missing one on keep
        the caller's spelling, so new files are created with the name as given.
        """
        self._check_scope(segments)
        names = list(segments)
        fd = os.open(self._root, _DIR_FLAGS)
        try:
            for depth, segment in enumerate(segments):
                found = _match_at(fd, segment, rel_path)
                if found is None:
                    break
                names[depth], info = found
                if st.S_ISLNK(info.st_mode):
                    raise VaultError(
                        "invalid_path", f"symlinks are not allowed: {_show(rel_path)}"
                    )
                if depth == len(segments) - 1:
                    break
                if not st.S_ISDIR(info.st_mode):
                    raise VaultError(
                        "not_a_directory",
                        f"a parent is not a directory: {_show(rel_path)}",
                    )
                child = _open_dir_at(fd, names[depth], _join(*names[: depth + 1]))
                os.close(fd)
                fd = child
        finally:
            os.close(fd)
        located = tuple(names)
        self._check_scope(located)
        return located

    def _prepare(self, rel_path: str, *, allow_root: bool = False) -> tuple[str, ...]:
        """Validate rel_path; return its segments with on-disk names."""
        segments = self._locate(_segments(rel_path, allow_root=allow_root), rel_path)
        self.resolve(rel_path, allow_root=allow_root)
        return segments

    def _seed_waypoint(self, fd: int, folder: str, reserved: str = "") -> None:
        """Publish only if no explicit path or existing entry owns the name."""
        path = waypoint_path(folder)
        if path is None:
            return
        name = path.rsplit("/", 1)[1]
        key = _lock_key((name,))
        if _lock_key((reserved,)) == key:
            return
        with os.scandir(fd) as entries:
            if any(_lock_key((entry.name,)) == key for entry in entries):
                return
        data = _encode("%% Waypoint %%\n", path, self._max_file_bytes)
        try:
            _atomic_write(
                fd, name, data, None, replace=False, rel=path, require_noreplace=True
            )
        except VaultError as exc:
            if exc.code != "already_exists":  # another writer supplied the note
                raise

    def _seed_child(self, parent: int, name: str, rel: str) -> None:
        child = _open_dir_at(parent, name, rel)
        try:
            self._seed_waypoint(child, rel)
        finally:
            os.close(child)

    @contextmanager
    def _parent_dir(self, segments: tuple[str, ...], *, create: bool) -> Iterator[int]:
        """Yield an fd for the directory holding segments[-1], walked without
        following symlinks; missing directories are created when create=True."""
        fd = os.open(self._root, _DIR_FLAGS)
        try:
            for depth, name in enumerate(segments[:-1], start=1):
                rel = _join(*segments[:depth])
                created = False
                try:
                    child = _open_dir_at(fd, name, rel)
                except VaultError as exc:
                    if exc.code != "not_found" or not create:
                        raise
                    try:
                        os.mkdir(name, 0o777, dir_fd=fd)
                    except FileExistsError:
                        pass
                    else:
                        _fsync_dir(fd)
                        created = True
                    child = _open_dir_at(fd, name, rel)
                os.close(fd)
                fd = child
                if created:
                    self._seed_waypoint(fd, rel, segments[depth])
            yield fd
        finally:
            os.close(fd)

    def _existing(
        self, dir_fd: int, name: str, rel: str
    ) -> tuple[os.stat_result, Literal["file", "directory"]]:
        info = _lstat_at(dir_fd, name)
        if info is None:
            raise VaultError("not_found", f"not found: {_show(rel)}")
        if st.S_ISLNK(info.st_mode):
            raise VaultError("invalid_path", f"symlinks are not allowed: {_show(rel)}")
        kind = _kind(info.st_mode)
        if kind is None:
            raise VaultError(
                "invalid_path", f"not a regular file or directory: {_show(rel)}"
            )
        return info, kind

    def _read_at(
        self, dir_fd: int, name: str, rel: str
    ) -> tuple[bytes, os.stat_result]:
        _, kind = self._existing(dir_fd, name, rel)
        if kind == "directory":
            raise VaultError("is_a_directory", f"is a directory: {_show(rel)}")
        try:
            fd = os.open(name, _READ_FLAGS, dir_fd=dir_fd)
        except FileNotFoundError:
            raise VaultError("not_found", f"not found: {_show(rel)}") from None
        except OSError as exc:
            if exc.errno in _SYMLINK_ERRNOS:
                raise VaultError(
                    "invalid_path", f"symlinks are not allowed: {_show(rel)}"
                ) from None
            raise
        try:
            info = os.fstat(fd)
            if not st.S_ISREG(info.st_mode):
                raise VaultError("invalid_path", f"not a regular file: {_show(rel)}")
            limit = self._max_file_bytes
            if info.st_size > limit:
                raise VaultError(
                    "too_large", f"file exceeds {limit} bytes: {_show(rel)}"
                )
            chunks: list[bytes] = []
            remaining = limit + 1
            while remaining > 0:
                chunk = os.read(fd, min(remaining, _READ_CHUNK))
                if not chunk:
                    break
                chunks.append(chunk)
                remaining -= len(chunk)
            data = b"".join(chunks)
            if len(data) > limit:
                raise VaultError(
                    "too_large", f"file exceeds {limit} bytes: {_show(rel)}"
                )
            return data, info
        finally:
            os.close(fd)

    def _result(self, dir_fd: int, name: str, rel: str, data: bytes) -> dict[str, Any]:
        info = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
        return {
            "path": rel,
            "sha256": _sha256(data),
            "line_count": len(_parse(data.decode("utf-8")).lines),
            "size": len(data),
            "modified": _iso(info.st_mtime),
        }

    @staticmethod
    def _check_expected(expected: str | None, current: bytes) -> None:
        if expected is None:
            return
        actual = _sha256(current)
        if expected.strip().lower() != actual:
            raise VaultError(
                "conflict",
                "file changed since it was read; re-read and retry",
                current_sha256=actual,
            )

    # -- reads -------------------------------------------------------------- #

    def list_directory(self, path: str = "", depth: int = 1) -> list[dict[str, Any]]:
        segments = self._prepare(path, allow_root=True)
        if isinstance(depth, bool) or not isinstance(depth, int) or depth < 1:
            raise VaultError("invalid_range", "depth must be an integer >= 1")
        depth = min(depth, MAX_LIST_DEPTH)
        return self._listing(segments, depth, None)

    def list_directory_raced(self, path: str) -> tuple[list[dict[str, Any]], bool]:
        """One level of ``list_directory``, plus whether the folder changed while
        it was read: its ``st_mtime_ns`` or ``st_ctime_ns``, taken by ``fstat`` on
        the listed fd before and after, differ. ``readdir`` is not atomic against
        a concurrent rename, so a raced listing may lack an entry under both its
        old and new names. Internal to the memory store; not a tool."""
        raced = [False]
        entries = self._listing(self._prepare(path, allow_root=True), 1, raced)
        return entries, raced[0]

    def _listing(
        self, segments: tuple[str, ...], depth: int, raced: list[bool] | None
    ) -> list[dict[str, Any]]:
        rel = _join(*segments)
        logger.debug("vault list %s depth=%d", rel, depth)
        try:
            return self._list_directory(segments, rel, depth, raced)
        except VaultError as exc:
            if (
                self._area is not None
                and segments == self._area_parts
                and exc.code == "not_found"
            ):
                return []
            raise

    def _list_directory(
        self,
        segments: tuple[str, ...],
        rel: str,
        depth: int,
        raced: list[bool] | None = None,
    ) -> list[dict[str, Any]]:
        if not segments:
            fd = os.open(self._root, _DIR_FLAGS)
        else:
            with self._parent_dir(segments, create=False) as parent:
                _, kind = self._existing(parent, segments[-1], rel)
                if kind != "directory":
                    raise VaultError(
                        "not_a_directory", f"not a directory: {_show(rel)}"
                    )
                fd = _open_dir_at(parent, segments[-1], rel)
        try:
            before = os.fstat(fd)
            entries = self._list_fd(fd, rel, depth, [MAX_LIST_ENTRIES])
            if raced is not None:
                after = os.fstat(fd)
                raced[0] = (before.st_mtime_ns, before.st_ctime_ns) != (
                    after.st_mtime_ns,
                    after.st_ctime_ns,
                )
            return entries
        finally:
            os.close(fd)

    def _list_fd(
        self, fd: int, prefix: str, depth: int, budget: list[int]
    ) -> list[dict[str, Any]]:
        with os.scandir(fd) as iterator:
            dir_entries = list(iterator)
        results: list[dict[str, Any]] = []
        for dir_entry in dir_entries:
            name = dir_entry.name
            if _segment_problem(name) is not None:
                continue  # dot entries and names the vault cannot address
            rel = _join(prefix, name)
            if self._area is None and reserved_root(tuple(rel.split("/"))):
                continue
            try:
                info = dir_entry.stat(follow_symlinks=False)
            except FileNotFoundError:
                continue
            kind = _kind(info.st_mode)  # None for symlinks, FIFOs, sockets, devices
            if kind is None:
                continue
            budget[0] -= 1
            if budget[0] < 0:
                raise VaultError(
                    "too_large",
                    f"listing exceeds {MAX_LIST_ENTRIES} entries; use a smaller depth",
                )
            item = _entry(rel, name, info)
            if kind == "directory" and depth > 1:
                try:
                    child = os.open(name, _DIR_FLAGS, dir_fd=fd)
                except OSError:
                    continue  # removed or replaced by a symlink since scandir
                try:
                    item["children"] = self._list_fd(child, rel, depth - 1, budget)
                finally:
                    os.close(child)
            results.append(item)
        results.sort(
            key=lambda e: (e["type"] != "directory", e["name"].casefold(), e["name"])
        )
        return results

    def stat(self, path: str) -> dict[str, Any]:
        segments = self._prepare(path)
        rel = _join(*segments)
        with self._parent_dir(segments, create=False) as parent:
            info, _ = self._existing(parent, segments[-1], rel)
        return _entry(rel, segments[-1], info)

    def read_text(self, path: str) -> FileContent:
        segments = self._prepare(path)
        rel = _join(*segments)
        logger.debug("vault read %s", rel)
        with self._parent_dir(segments, create=False) as parent:
            data, info = self._read_at(parent, segments[-1], rel)
        text = _decode(data, rel)
        return FileContent(
            path=rel,
            text=text,
            sha256=_sha256(data),
            line_count=len(_parse(text).lines),
            size=len(data),
            modified=_iso(info.st_mtime),
        )

    def read_lines(
        self, path: str, start_line: int, end_line: int | None
    ) -> dict[str, Any]:
        _require_line_numbers(start_line, end_line)
        content = self.read_text(path)
        doc = _parse(content.text)
        count = len(doc.lines)
        end = count if end_line is None else min(end_line, count)
        if not 1 <= start_line <= count or end < start_line:
            raise VaultError(
                "invalid_range",
                f"need 1 <= start_line <= end_line and start_line <= {count}",
                line_count=count,
            )
        text = "".join(t + e for t, e in doc.lines[start_line - 1 : end])
        return {
            "path": content.path,
            "start_line": start_line,
            "end_line": end,
            "text": text,
            "sha256": content.sha256,
            "line_count": count,
        }

    # -- writes ------------------------------------------------------------- #

    def create_file(
        self, path: str, content: str, *, overwrite: bool = False
    ) -> dict[str, Any]:
        segments = self._prepare(path)
        rel = _join(*segments)
        data = _encode(content, rel, self._max_file_bytes)
        name = segments[-1]
        logger.debug("vault create %s overwrite=%s", rel, overwrite)
        with (
            self._locks.hold(_lock_key(segments)),
            self._parent_dir(segments, create=True) as parent,
        ):
            existing = _lstat_at(parent, name)
            if existing is None:
                _atomic_write(parent, name, data, None, replace=False, rel=rel)
                created = True
            else:
                if not overwrite:
                    if st.S_ISLNK(existing.st_mode):
                        raise VaultError(
                            "invalid_path", f"symlinks are not allowed: {_show(rel)}"
                        )
                    raise VaultError("already_exists", f"already exists: {_show(rel)}")
                old, info = self._read_at(parent, name, rel)
                _decode(old, rel)  # never clobber a binary attachment
                mode = st.S_IMODE(info.st_mode) & 0o777
                _atomic_write(parent, name, data, mode, replace=True, rel=rel)
                created = False
            return {**self._result(parent, name, rel, data), "created": created}

    def write_file(
        self, path: str, content: str, *, expected_sha256: str | None = None
    ) -> dict[str, Any]:
        segments = self._prepare(path)
        rel = _join(*segments)
        data = _encode(content, rel, self._max_file_bytes)
        logger.debug("vault write %s", rel)
        with (
            self._locks.hold(_lock_key(segments)),
            self._parent_dir(segments, create=False) as parent,
        ):
            old, info = self._read_at(parent, segments[-1], rel)
            _decode(old, rel)  # never clobber a binary attachment
            self._check_expected(expected_sha256, old)
            mode = st.S_IMODE(info.st_mode) & 0o777
            _atomic_write(parent, segments[-1], data, mode, replace=True, rel=rel)
            return self._result(parent, segments[-1], rel, data)

    def _edit_lines(
        self, path: str, expected_sha256: str | None, plan: _EditPlan
    ) -> dict[str, Any]:
        segments = self._prepare(path)
        rel = _join(*segments)
        name = segments[-1]
        logger.debug("vault edit lines %s", rel)
        with (
            self._locks.hold(_lock_key(segments)),
            self._parent_dir(segments, create=False) as parent,
        ):
            old, info = self._read_at(parent, name, rel)
            doc = _parse(_decode(old, rel))
            self._check_expected(expected_sha256, old)
            start, stop, touches_end = plan.bounds(len(doc.lines))
            text, inserted = _splice(
                doc, start, stop, plan.content, touches_end=touches_end
            )
            data = _encode(text, rel, self._max_file_bytes)
            mode = st.S_IMODE(info.st_mode) & 0o777
            _atomic_write(parent, name, data, mode, replace=True, rel=rel)
            result = self._result(parent, name, rel, data)
        return {**result, "start_line": start + 1, "end_line": start + inserted}

    def replace_lines(
        self,
        path: str,
        start_line: int,
        end_line: int,
        content: str,
        *,
        expected_sha256: str | None = None,
    ) -> dict[str, Any]:
        return self._edit_lines(
            path, expected_sha256, _EditPlan(start_line, end_line, content)
        )

    def insert_lines(
        self,
        path: str,
        before_line: int,
        content: str,
        *,
        expected_sha256: str | None = None,
    ) -> dict[str, Any]:
        return self._edit_lines(
            path, expected_sha256, _EditPlan(before_line, None, content)
        )

    def create_directory(self, path: str) -> dict[str, Any]:
        segments = self._prepare(path)
        rel = _join(*segments)
        name = segments[-1]
        logger.debug("vault mkdir %s", rel)
        with (
            self._locks.hold(_lock_key(segments)),
            self._parent_dir(segments, create=True) as parent,
        ):
            existing = _lstat_at(parent, name)
            if existing is None:
                try:
                    os.mkdir(name, 0o777, dir_fd=parent)
                except FileExistsError:
                    existing = _lstat_at(parent, name)
                else:
                    _fsync_dir(parent)
                    self._seed_child(parent, name, rel)
                    return {"path": rel, "created": True}
            if existing is not None and st.S_ISDIR(existing.st_mode):
                self._seed_child(parent, name, rel)
                return {"path": rel, "created": False}
            if existing is not None and st.S_ISLNK(existing.st_mode):
                raise VaultError(
                    "invalid_path", f"symlinks are not allowed: {_show(rel)}"
                )
            raise VaultError("already_exists", f"a file already exists: {_show(rel)}")

    @staticmethod
    def _check_relocation(parts: tuple[str, ...]) -> None:
        # A rename of Agents would expose every reserved area at the destination.
        if _lock_key(parts) == _RESERVED_PARENT.casefold() or (
            len(parts) == 2 and reserved_root(parts)
        ):
            raise VaultError("invalid_path", "cannot relocate a reserved directory")

    def move(self, source: str, destination: str) -> dict[str, Any]:
        src = self._prepare(source)
        dst = self._prepare(destination)
        self._check_relocation(src)
        self._check_relocation(dst)
        src_rel, dst_rel = _join(*src), _join(*dst)
        src_key, dst_key = _lock_key(src), _lock_key(dst)
        if src == dst:
            raise VaultError("invalid_path", "source and destination are the same")
        if dst_key.startswith(src_key + "/"):
            raise VaultError("invalid_path", "cannot move a directory into itself")
        logger.debug("vault move %s -> %s", src_rel, dst_rel)
        with (
            self._locks.hold(src_key, dst_key),
            self._parent_dir(src, create=False) as src_parent,
        ):
            info, kind = self._existing(src_parent, src[-1], src_rel)
            with self._parent_dir(dst, create=True) as dst_parent:
                target = _lstat_at(dst_parent, dst[-1])
                if (
                    target is not None
                    and src_key == dst_key
                    and os.path.samestat(info, target)
                ):
                    # Case-only rename on a case-insensitive filesystem.
                    os.rename(
                        src[-1], dst[-1], src_dir_fd=src_parent, dst_dir_fd=dst_parent
                    )
                else:
                    _rename_noreplace(src_parent, src[-1], dst_parent, dst[-1], dst_rel)
                _fsync_dir(dst_parent)
                result = {"path": dst_rel, "previous_path": src_rel, "type": kind}
                if kind == "directory":
                    # The rename is committed. Report seed failure separately
                    # so link repair runs and callers do not retry the move.
                    try:
                        self._seed_child(dst_parent, dst[-1], dst_rel)
                    except VaultError as exc:
                        result["waypoint_error"] = exc.code
                    except OSError:
                        result["waypoint_error"] = "internal_error"
            _fsync_dir(src_parent)
        return result

    def delete(self, path: str) -> dict[str, Any]:
        segments = self._prepare(path)
        self._check_relocation(segments)
        rel = _join(*segments)
        name = segments[-1]
        logger.debug("vault delete %s", rel)
        # Lock order: path locks, then the trash lock (move never takes it).
        with (
            self._locks.hold(_lock_key(segments)),
            self._trash_lock,
            self._parent_dir(segments, create=False) as parent,
        ):
            _, kind = self._existing(parent, name, rel)
            with self._trash_dir(segments[:-1]) as (trash_parent, trash_dirs):
                trash_name = self._free_trash_name(trash_parent, name)
                trash_rel = _join(TRASH_DIR, *trash_dirs, trash_name)
                _rename_noreplace(parent, name, trash_parent, trash_name, trash_rel)
                _fsync_dir(trash_parent)
            _fsync_dir(parent)
        return {"path": rel, "trash_path": trash_rel, "type": kind}

    @contextmanager
    def _trash_dir(self, dirs: tuple[str, ...]) -> Iterator[tuple[int, list[str]]]:
        """Yield an fd for .trash/<dirs>, created as needed, and the names used.

        A component already held by a non-directory (an earlier deleted file, a
        symlink, which is never followed) is replaced by its first sibling from
        `_trash_candidates` that is a directory or free, so a delete is never
        blocked by what is already in the trash.
        """
        fd = os.open(self._root, _DIR_FLAGS)
        try:
            trash = _make_dir_at(fd, TRASH_DIR)
            if trash is None:
                raise VaultError("not_a_directory", f"not a directory: {TRASH_DIR!r}")
            os.close(fd)
            fd = trash
            used: list[str] = []
            for name in dirs:
                for candidate in _trash_candidates(name):
                    child = _make_dir_at(fd, candidate)
                    if child is not None:
                        break
                else:
                    raise VaultError(
                        "conflict", "too many items with this name in the trash"
                    )
                os.close(fd)
                fd = child
                used.append(candidate)
            yield fd, used
        finally:
            os.close(fd)

    @staticmethod
    def _free_trash_name(trash_fd: int, name: str) -> str:
        for candidate in _trash_candidates(name):
            if _lstat_at(trash_fd, candidate) is None:
                return candidate
        raise VaultError("conflict", "too many items with this name in the trash")


@dataclass(frozen=True, slots=True)
class _EditPlan:
    """A replace (start, end) or insert (before, None) request on a line range."""

    first: int
    last: int | None
    content: str

    def bounds(self, count: int) -> tuple[int, int, bool]:
        """Return (start index, stop index, edit reaches end of file) or raise."""
        _require_line_numbers(self.first, self.last)
        if self.last is None:
            if not 1 <= self.first <= count + 1:
                raise VaultError(
                    "invalid_range",
                    f"before_line must be between 1 and {count + 1}",
                    line_count=count,
                )
            return self.first - 1, self.first - 1, self.first == count + 1
        if not 1 <= self.first <= self.last <= count:
            raise VaultError(
                "invalid_range",
                f"need 1 <= start_line <= end_line <= {count}",
                line_count=count,
            )
        return self.first - 1, self.last, self.last == count
