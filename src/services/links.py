"""Link graph over an Obsidian vault: parsing, resolution, graph queries, move planning.

The index is read-only over the vault directory. Another process (headless sync)
may modify files at any time, so every query rescans the tree by
``(mtime_ns, size)`` and reparses only what changed.

Confinement: the scan never resolves a path string. It opens the vault root once
and opens every directory relative to an open ancestor's fd with
``openat(O_DIRECTORY | O_NOFOLLOW)``, one component at a time, lists it through
its fd, and reads each note with ``openat(O_NOFOLLOW)`` relative to the fd of the
directory it was listed in. A directory or file replaced by a symlink at any
point is skipped, never followed, so content from outside the vault cannot enter
the index. At most ``_MAX_DIR_FDS`` (+2 transient) directory fds are open,
whatever the depth. As in ``vault.py``, a directory fd held while it is renamed
follows the directory; ``ob`` does not move vault directories outside the vault.
"""

import errno
import hashlib
import logging
import os
import posixpath
import re
import stat
import threading
import unicodedata
from bisect import bisect_right
from collections import deque
from collections.abc import Callable, Generator, Iterable, Iterator
from contextlib import closing
from dataclasses import dataclass, field
from datetime import date, datetime, time
from pathlib import Path
from typing import Any, Literal
from urllib.parse import quote, unquote

import yaml

from .vault import is_memory_path, waypoint_path

logger = logging.getLogger(__name__)

LinkKind = Literal["wikilink", "markdown", "external"]
SearchScope = Literal["name", "content", "tag"]
_Stage = Literal["exact", "relative", "unique", "ambiguous"]

DEFAULT_MAX_FILE_SIZE = 2_000_000
MAX_DEPTH = 5
MAX_NEIGHBORHOOD_LIMIT = 1000
MAX_SEARCH_LIMIT = 200
_CONTEXT_CHARS = 200
_SNIPPET_RADIUS = 60
_SNIPPET_MAX = 160
# Characters left unencoded in markdown link destinations (encodeURI-like, minus
# the parentheses, '#' and '?', which would change how the destination parses).
_MD_SAFE = "/!$&'*+,;=:@"
# Same open flags as vault.py: no symlink is followed at any opened component.
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
# O_NONBLOCK: a FIFO swapped in after listing must not hang the open.
_READ_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
# Directory fds a scan keeps open on its current path (deeper trees reopen).
_MAX_DIR_FDS = 32
# A symlink (or a non-directory) where a directory or file was listed.
_REPLACED_ERRNOS = frozenset({errno.ELOOP, errno.EMLINK, errno.ENOTDIR})


def _log_skipped(level: int, what: str, rel: str, why: str | None) -> None:
    """Log a scan problem at ``level`` without the entry's name, which is DEBUG-only:
    note and folder names are private and logs leave the host (DECISIONS.md 15)."""
    where = "a vault entry" if rel else "the vault root"
    logger.log(level, "%s %s: %s", what, where, why)
    if rel:
        logger.debug("%s %s: %s", what, rel, why)


class NoteNotFoundError(LookupError):
    """The requested path is not in the index."""


# --------------------------------------------------------------------------- model


@dataclass(frozen=True, slots=True)
class Heading:
    level: int
    text: str
    line: int


@dataclass(frozen=True, slots=True)
class Link:
    """One link occurrence. Offsets index into the parsed text."""

    raw: str
    target: str  # decoded path as written; "" for same-note; full URL for external
    subpath: str | None  # heading text or "^block", without the leading '#'
    alias: str | None  # wikilink alias or markdown link text
    embed: bool
    kind: LinkKind
    line: int  # 1-based
    start: int
    end: int
    target_start: int  # span of the path as written (still URL-encoded)
    target_end: int

    @property
    def heading(self) -> str | None:
        if self.subpath is None or self.subpath.startswith("^"):
            return None
        return self.subpath

    @property
    def block(self) -> str | None:
        if self.subpath is None or not self.subpath.startswith("^"):
            return None
        return self.subpath[1:]


@dataclass(frozen=True, slots=True)
class ParsedNote:
    frontmatter: dict[str, Any] = field(default_factory=dict)
    aliases: tuple[str, ...] = ()
    tags: tuple[str, ...] = ()  # frontmatter tags then inline tags, deduped
    headings: tuple[Heading, ...] = ()
    links: tuple[Link, ...] = ()


_EMPTY_NOTE = ParsedNote()

# --------------------------------------------------------------------------- parsing

_FM_OPEN_RE = re.compile(r"﻿?---[ \t]*\r?\n")
_FM_CLOSE_RE = re.compile(r"^---[ \t]*\r?$", re.MULTILINE)
_FENCE_RE = re.compile(r" {0,3}(`{3,}|~{3,})(.*)")
_INLINE_MASK_RE = re.compile(
    r"(?<!`)(?P<ticks>`+)(?!`)[^\n]*?(?<!`)(?P=ticks)(?!`)"
    r"|%%.*?(?:%%|\Z)"
    r"|<!--.*?(?:-->|\Z)",
    re.DOTALL,
)
_NON_NEWLINE_RE = re.compile(r"[^\n]")
_WIKILINK_RE = re.compile(r"(?P<embed>!)?\[\[(?P<inner>[^\[\]\n]+?)\]\]")
_MD_LINK_RE = re.compile(
    r"(?P<embed>!)?\[(?P<text>(?:[^\[\]\n]|\[[^\[\]\n]*\])*)\]"
    r"\([ \t]*(?:<(?P<angle>[^<>\n]*)>|(?P<bare>(?:[^()\s]|\([^()\s]*\))+))"
    r"(?:[ \t]+(?:\"[^\"\n]*\"|'[^'\n]*'))?[ \t]*\)"
)
_EXTERNAL_RE = re.compile(r"[A-Za-z][A-Za-z0-9+.-]+:")
_TAG_RE = re.compile(r"(?<!\S)#([\w/-]+)")
_HEADING_RE = re.compile(r"^ {0,3}(#{1,6})(?:[ \t]+([^\n]*))?$", re.MULTILINE)
_CLOSING_HASHES_RE = re.compile(r"(?:^|[ \t]+)#+[ \t]*$")
_TAG_SPLIT_RE = re.compile(r"[,\s]+")


class _NoAliasLoader(yaml.SafeLoader):
    """SafeLoader that rejects YAML aliases (no exponential 'billion laughs')."""

    def compose_node(self, parent: yaml.Node | None, index: int) -> yaml.Node | None:
        if self.check_event(yaml.AliasEvent):  # type: ignore[no-untyped-call]
            raise yaml.YAMLError("aliases are not supported in frontmatter")
        return super().compose_node(parent, index)


def _blank(segment: str) -> str:
    return _NON_NEWLINE_RE.sub(" ", segment)


def _apply_mask(text: str, spans: Iterable[tuple[int, int]]) -> str:
    """Replace every non-newline char inside ``spans`` with a space (same length)."""
    parts: list[str] = []
    pos = 0
    for start, end in sorted(spans):
        if end <= pos:
            continue
        start = max(start, pos)
        parts.append(text[pos:start])
        parts.append(_blank(text[start:end]))
        pos = end
    parts.append(text[pos:])
    return "".join(parts)


def _iter_lines(text: str, begin: int = 0) -> Iterator[tuple[int, str, int]]:
    """Yield ``(start, line_without_eol, next_start)`` for lines from ``begin``."""
    pos = begin
    size = len(text)
    while pos < size:
        nl = text.find("\n", pos)
        nxt = size if nl < 0 else nl + 1
        yield pos, text[pos : nxt if nl < 0 else nl].rstrip("\r"), nxt
        pos = nxt


def _split_frontmatter(text: str) -> tuple[int, dict[str, Any]]:
    """Return (end offset of the frontmatter block, parsed mapping)."""
    opened = _FM_OPEN_RE.match(text)
    if not opened:
        return 0, {}
    closed = _FM_CLOSE_RE.search(text, opened.end())
    if not closed:
        return 0, {}
    end = closed.end()
    if text.startswith("\n", end):
        end += 1
    source = text[opened.end() : closed.start()]
    try:
        # _NoAliasLoader subclasses SafeLoader: no arbitrary object construction.
        data = yaml.load(source, Loader=_NoAliasLoader)  # nosec B506
    except Exception:  # malformed frontmatter must never break indexing
        return end, {}
    if not isinstance(data, dict):
        return end, {}
    return end, {str(k): v for k, v in data.items()}


def _fenced_code_spans(text: str, begin: int) -> list[tuple[int, int]]:
    spans: list[tuple[int, int]] = []
    fence_char = ""
    fence_len = 0
    block_start = 0
    for start, line, nxt in _iter_lines(text, begin):
        m = _FENCE_RE.fullmatch(line)
        if not fence_char:
            if m and not (m.group(1)[0] == "`" and "`" in m.group(2)):
                fence_char, fence_len, block_start = (
                    m.group(1)[0],
                    len(m.group(1)),
                    start,
                )
        elif (
            m
            and m.group(1)[0] == fence_char
            and len(m.group(1)) >= fence_len
            and not m.group(2).strip()
        ):
            spans.append((block_start, nxt))
            fence_char = ""
    if fence_char:
        spans.append((block_start, len(text)))
    return spans


def _frontmatter_values(fm: dict[str, Any], keys: tuple[str, ...]) -> list[Any]:
    values: list[Any] = []
    for key, value in fm.items():
        if key.lower() in keys and value is not None:
            values.extend(value if isinstance(value, list) else [value])
    return values


def _frontmatter_tags(fm: dict[str, Any]) -> list[str]:
    tags: list[str] = []
    for value in _frontmatter_values(fm, ("tags", "tag")):
        if value is None:
            continue
        tags.extend(t.lstrip("#") for t in _TAG_SPLIT_RE.split(str(value)))
    return [t for t in tags if t]


def _frontmatter_aliases(fm: dict[str, Any]) -> tuple[str, ...]:
    aliases: list[str] = []
    for key, value in fm.items():
        if key.lower() not in ("aliases", "alias") or value is None:
            continue
        if isinstance(value, list):
            aliases.extend(str(v).strip() for v in value if v is not None)
        else:
            aliases.extend(a.strip() for a in str(value).split(","))
    return tuple(_dedupe(a for a in aliases if a))


def _dedupe(items: Iterable[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        if item.lower() not in seen:
            seen.add(item.lower())
            out.append(item)
    return out


def _valid_tag(tag: str) -> bool:
    return not tag.startswith("/") and re.search(r"[^\d/]", tag) is not None


def _wikilink(
    m: re.Match[str], text: str, line_of: Callable[[int], int]
) -> Link | None:
    inner = m.group("inner")
    inner_start = m.start("inner")
    pipe = inner.find("|")
    target_part = inner if pipe < 0 else inner[:pipe]
    alias = None if pipe < 0 else inner[pipe + 1 :]
    target_part = target_part.removesuffix("\\")  # `\|` escapes the pipe in tables
    hash_at = target_part.find("#")
    path_part = target_part if hash_at < 0 else target_part[:hash_at]
    subpath = None if hash_at < 0 else target_part[hash_at + 1 :].strip()
    target = path_part.strip()
    if not target and not subpath:
        return None
    t_start = inner_start + len(path_part) - len(path_part.lstrip())
    return Link(
        raw=text[m.start() : m.end()],
        target=target,
        subpath=subpath or None,
        alias=alias,
        embed=bool(m.group("embed")),
        kind="wikilink",
        line=line_of(m.start()),
        start=m.start(),
        end=m.end(),
        target_start=t_start,
        target_end=t_start + len(target),
    )


def _markdown_links(
    masked: str, text: str, line_of: Callable[[int], int], pos: int, endpos: int
) -> Iterator[Link]:
    for m in _MD_LINK_RE.finditer(masked, pos, endpos):
        group = "angle" if m.group("angle") is not None else "bare"
        dest = m.group(group)
        dest_start = m.start(group)
        label = m.group("text")
        if _EXTERNAL_RE.match(dest):
            target, subpath, raw_path = dest, None, dest
            kind: LinkKind = "external"
        else:
            hash_at = dest.find("#")
            raw_path = dest if hash_at < 0 else dest[:hash_at]
            subpath = None if hash_at < 0 else unquote(dest[hash_at + 1 :]) or None
            target = unquote(raw_path).strip()
            kind = "markdown"
        if target or subpath:
            yield Link(
                raw=text[m.start() : m.end()],
                target=target,
                subpath=subpath,
                alias=text[m.start("text") : m.end("text")] or None,
                embed=bool(m.group("embed")),
                kind=kind,
                line=line_of(m.start()),
                start=m.start(),
                end=m.end(),
                target_start=dest_start,
                target_end=dest_start + len(raw_path),
            )
        if label:  # images nested in link text: [![alt](img.png)](note.md)
            yield from _markdown_links(
                masked, text, line_of, m.start("text"), m.end("text")
            )


def parse_note(text: str) -> ParsedNote:
    """Parse frontmatter, aliases, tags, headings and links from note text."""
    line_starts = [0] + [m.end() for m in re.finditer("\n", text)]

    def line_of(offset: int) -> int:
        return bisect_right(line_starts, offset)

    fm_end, frontmatter = _split_frontmatter(text)
    code_masked = _apply_mask(text, _fenced_code_spans(text, fm_end))
    code_masked = _apply_mask(
        code_masked, (m.span() for m in _INLINE_MASK_RE.finditer(code_masked, fm_end))
    )

    links: list[Link] = []
    wiki_spans: list[tuple[int, int]] = []
    for m in _WIKILINK_RE.finditer(code_masked):  # frontmatter included (properties)
        wiki_spans.append(m.span())
        link = _wikilink(m, text, line_of)
        if link is not None:
            links.append(link)

    body_masked = _apply_mask(code_masked, [(0, fm_end)])
    md_masked = _apply_mask(body_masked, wiki_spans)
    md_links = list(_markdown_links(md_masked, text, line_of, 0, len(md_masked)))
    links.extend(md_links)
    links.sort(key=lambda lk: lk.start)

    tag_masked = _apply_mask(md_masked, [(lk.start, lk.end) for lk in md_links])
    inline_tags = [
        m.group(1).rstrip("/")
        for m in _TAG_RE.finditer(tag_masked)
        if _valid_tag(m.group(1).rstrip("/"))
    ]

    headings: list[Heading] = []
    for m in _HEADING_RE.finditer(body_masked):
        raw = text[m.start(2) : m.end(2)] if m.group(2) is not None else ""
        heading = _CLOSING_HASHES_RE.sub("", raw.strip()).strip()
        if heading:
            headings.append(Heading(len(m.group(1)), heading, line_of(m.start())))

    return ParsedNote(
        frontmatter=frontmatter,
        aliases=_frontmatter_aliases(frontmatter),
        tags=tuple(_dedupe([*_frontmatter_tags(frontmatter), *inline_tags])),
        headings=tuple(headings),
        links=tuple(links),
    )


# --------------------------------------------------------------------------- resolution


def _key(path: str) -> str:
    return unicodedata.normalize("NFC", path).lower()


def _rank(path: str) -> tuple[int, int, str]:
    return (path.count("/"), len(path), path)


class _Resolver:
    """Obsidian-style link resolution over a fixed set of vault paths."""

    def __init__(self, paths: Iterable[str]) -> None:
        self._by_key: dict[str, list[str]] = {}
        self._by_name: dict[str, list[tuple[str, str]]] = {}
        for path in paths:
            key = _key(path)
            self._by_key.setdefault(key, []).append(path)
            self._by_name.setdefault(key.rsplit("/", 1)[-1], []).append((key, path))

    def lookup(self, path: str) -> str | None:
        hits = self._by_key.get(_key(path))
        if not hits:
            return None
        return path if path in hits else min(hits)

    def resolve(self, target: str, source: str) -> tuple[str, _Stage] | None:
        written = target.strip()
        if not written:
            return None
        relative_only = written.startswith(("./", "../"))
        written = written.lstrip("/")
        names = (
            [written] if written.lower().endswith(".md") else [f"{written}.md", written]
        )
        if not relative_only:
            for name in names:
                hit = self.lookup(posixpath.normpath(name))
                if hit:
                    return hit, "exact"
        folder = posixpath.dirname(source)
        for name in names:
            joined = posixpath.normpath(posixpath.join(folder, name))
            if joined == ".." or joined.startswith("../"):
                continue
            hit = self.lookup(joined)
            if hit:
                return hit, "relative"
        if relative_only:
            return None
        for name in names:
            key = _key(name)
            suffix = "/" + key
            candidates = [
                path
                for cand_key, path in self._by_name.get(key.rsplit("/", 1)[-1], [])
                if cand_key == key or cand_key.endswith(suffix)
            ]
            if len(candidates) == 1:
                return candidates[0], "unique"
            if candidates:
                return min(candidates, key=_rank), "ambiguous"
        return None


# --------------------------------------------------------------------------- index


@dataclass(slots=True)
class _Folder:
    """A folder on the scan's current path; ``fd`` is None once evicted."""

    parts: tuple[str, ...]
    fd: int | None
    subfolders: list[str] = field(default_factory=list)


@dataclass(slots=True)
class _Entry:
    mtime_ns: int
    size: int
    text: str | None  # None: indexed by name only
    note: ParsedNote


def _slashes(path: str) -> str:
    """Caller path to index form: '/' separators, no outer slashes.

    Whitespace is significant: Vault accepts ' a.md', which is not 'a.md'.
    """
    return path.replace("\\", "/").strip("/")


def _clean_path(path: str) -> str:
    """Normalise a caller-supplied vault-relative path; reject escapes and dot-paths."""
    stripped = _slashes(path)
    norm = posixpath.normpath(stripped) if stripped else ""
    parts = norm.split("/")
    if (
        not stripped
        or norm == "."
        or ".." in parts
        or any(p.startswith(".") for p in parts)
    ):
        raise ValueError(f"invalid vault path: {path!r}")
    return norm


def _nfc(path: str) -> str:
    return unicodedata.normalize("NFC", path)


def _folded(path: str) -> str:
    # Matches Vault's lock key: one key for every spelling APFS treats as equal.
    return unicodedata.normalize("NFC", path).casefold()


def _disk_name(dir_fd: int, part: str, listing: list[str], path: str) -> str | None:
    """The entry of ``listing`` (names in ``dir_fd``) that ``part`` opens.

    Exact, else the single NFC-equal entry (Vault's rule for NFD names synced
    from macOS). Else, only when the filesystem itself resolves ``part`` (a
    case-insensitive volume such as APFS), the single entry equal up to NFC and
    case; on a case-sensitive filesystem ``Docs`` is not ``DOCS``. None if
    ``part`` does not exist. ValueError if several entries match.
    """
    if part in listing:
        return part
    matches = [n for n in listing if _nfc(n) == _nfc(part)]
    if not matches:
        try:
            os.stat(part, dir_fd=dir_fd, follow_symlinks=False)
        except OSError:
            return None
        matches = [n for n in listing if _folded(n) == _folded(part)]
    if len(matches) > 1:
        raise ValueError(
            f"ambiguous path {path!r}: several names match {part!r}: "
            + ", ".join(repr(m) for m in sorted(matches))
        )
    return matches[0] if matches else None


def _jsonable(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [_jsonable(v) for v in value]
    if isinstance(value, datetime | date | time):
        return value.isoformat()
    if value is None or isinstance(value, str | int | float | bool):
        return value
    return str(value)


def _line_text(text: str, offset: int) -> str:
    start = text.rfind("\n", 0, offset) + 1
    end = text.find("\n", offset)
    line = text[start : len(text) if end < 0 else end].strip()
    return line[:_CONTEXT_CHARS]


def _snippet(line: str, at: int, length: int) -> str:
    if len(line) <= _SNIPPET_MAX:
        return line.strip()
    start = max(0, at - _SNIPPET_RADIUS)
    end = min(len(line), at + length + _SNIPPET_RADIUS)
    return ("…" if start else "") + line[start:end] + ("…" if end < len(line) else "")


def _apply_edits(text: str, edits: list[tuple[int, int, str]]) -> str:
    parts: list[str] = []
    pos = 0
    for start, end, replacement in sorted(edits):
        parts.append(text[pos:start])
        parts.append(replacement)
        pos = end
    parts.append(text[pos:])
    return "".join(parts)


class LinkIndex:
    """Incrementally refreshed link/tag index over a vault directory."""

    def __init__(self, root: Path, max_file_size: int = DEFAULT_MAX_FILE_SIZE) -> None:
        # Resolved once, like Vault: the root itself is trusted configuration.
        self._root = Path(os.path.realpath(root))
        self._max_file_size = max_file_size
        self._lock = threading.RLock()
        self._entries: dict[str, _Entry] = {}
        self._directories: set[str] = set()
        self._resolver = _Resolver(())
        self._out: dict[str, list[tuple[Link, str | None]]] = {}
        self._in: dict[str, list[tuple[str, Link]]] = {}
        self._out_adj: dict[str, set[str]] = {}
        self._in_adj: dict[str, set[str]] = {}

    # ----------------------------------------------------------------- refresh

    def refresh(self) -> None:
        """Rescan the vault; reparse changed files, drop deleted ones."""
        with self._lock:
            if self._scan():
                self._rebuild()

    @staticmethod
    def _list(fd: int, rel: str) -> list[os.DirEntry[str]]:
        """Non-dot entries of the open directory ``fd``; [] if it cannot be read."""
        try:
            with os.scandir(fd) as it:
                return [e for e in it if not e.name.startswith(".")]
        except OSError as exc:
            _log_skipped(logging.WARNING, "cannot list", rel, exc.strerror)
            return []

    @staticmethod
    def _open_dir(parent: int, name: str, rel: str) -> int | None:
        """Open a listed subdirectory; None if it is gone or no longer a directory."""
        try:
            return os.open(name, _DIR_FLAGS, dir_fd=parent)
        except FileNotFoundError:
            return None
        except OSError as exc:
            if exc.errno in _REPLACED_ERRNOS:
                _log_skipped(
                    logging.INFO, "skipping", rel, "replaced since it was listed"
                )
            else:
                _log_skipped(logging.WARNING, "cannot open", rel, exc.strerror)
            return None

    def _files(self, folder: _Folder) -> Iterator[tuple[int, str, str, os.stat_result]]:
        """List ``folder`` through its fd: queue its subfolders, yield its files."""
        fd = folder.fd
        if fd is None:
            return
        prefix = "".join(f"{p}/" for p in folder.parts)
        for entry in self._list(fd, prefix.rstrip("/")):
            name = entry.name
            if is_memory_path((*folder.parts, name)):
                continue
            rel = prefix + name
            try:
                # d_type only: the O_NOFOLLOW open of the subfolder is the check.
                if entry.is_dir(follow_symlinks=False):
                    self._directories.add(rel)
                    folder.subfolders.append(name)
                    continue
                info = entry.stat(follow_symlinks=False)  # fstatat, no follow
            except FileNotFoundError:
                continue  # removed by sync since the listing
            except OSError as exc:
                _log_skipped(logging.WARNING, "cannot stat", rel, exc.strerror)
                continue
            if stat.S_ISREG(info.st_mode):  # not symlinks, FIFOs, sockets
                yield fd, name, rel, info
        folder.subfolders.sort(reverse=True)  # popped in name order: deterministic

    def _reopen(self, path: list[_Folder]) -> int | None:
        """The fd of ``path[-1]``, reopened from the nearest open ancestor (one
        no-follow open per component) if it was evicted; None if it is gone.

        The folders reopened on the way keep their fds (within the cap), so the
        next folders the scan climbs back to are usually still open.
        """
        top = path[-1]
        if top.fd is not None:
            return top.fd
        # The root fd is never evicted, so an open ancestor always exists.
        anchor = max(i for i, f in enumerate(path) if f.fd is not None)
        fd = path[anchor].fd
        for folder in path[anchor + 1 :]:
            if fd is None:
                return None
            fd = self._open_dir(fd, folder.parts[-1], "/".join(folder.parts))
            folder.fd = fd
            self._evict(path)  # never closes the folder just opened
        return fd

    @staticmethod
    def _evict(path: list[_Folder]) -> None:
        """Close the shallowest fds (never the root's or the newest) over the cap."""
        open_count = sum(f.fd is not None for f in path)
        for folder in path[1:-1]:
            if open_count <= _MAX_DIR_FDS:
                return
            if folder.fd is not None:
                os.close(folder.fd)
                folder.fd = None
                open_count -= 1

    def _walk(self) -> Generator[tuple[int, str, str, os.stat_result]]:
        """Yield ``(dir_fd, name, rel, lstat)`` for each regular file in the vault.

        Depth-first from the root fd. Every folder is opened relative to an open
        ancestor with one ``O_DIRECTORY | O_NOFOLLOW`` open per component, so no
        component is ever a followed symlink. Folders on the current path keep
        their fds up to ``_MAX_DIR_FDS``; deeper trees evict the shallowest and
        reopen an evicted folder only to visit its next subfolder, so a deep tree
        cannot exhaust RLIMIT_NOFILE. ``dir_fd`` is the folder the file was listed
        in; it is valid until the generator is advanced.
        """
        try:
            root_fd = os.open(self._root, _DIR_FLAGS)
        except OSError as exc:
            if not isinstance(exc, FileNotFoundError):
                logger.warning("cannot open the vault root: %s", exc.strerror)
            return
        path = [_Folder((), root_fd)]
        try:
            yield from self._files(path[0])
            while path:
                top = path[-1]
                if not top.subfolders:
                    path.pop()
                    if top.fd is not None and top.fd != root_fd:
                        os.close(top.fd)
                    continue
                name = top.subfolders.pop()
                parent = self._reopen(path)
                if parent is None:
                    top.subfolders.clear()  # replaced or removed: skip its subtree
                    continue
                parts = (*top.parts, name)
                fd = self._open_dir(parent, name, "/".join(parts))
                if fd is None:
                    continue
                path.append(_Folder(parts, fd))
                self._evict(path)
                yield from self._files(path[-1])
        finally:
            for folder in path:
                if folder.fd is not None and folder.fd != root_fd:
                    os.close(folder.fd)
            os.close(root_fd)

    def _scan(self) -> bool:
        self._directories.clear()
        seen: set[str] = set()
        changed = False
        with closing(self._walk()) as files:
            for dir_fd, name, rel, info in files:
                seen.add(rel)
                current = self._entries.get(rel)
                if current and (current.mtime_ns, current.size) == (
                    info.st_mtime_ns,
                    info.st_size,
                ):
                    continue
                loaded = self._load(dir_fd, name, rel, info.st_mtime_ns, info.st_size)
                if loaded is None:
                    self._entries.pop(rel, None)
                else:
                    self._entries[rel] = loaded
                changed = True
        for rel in [r for r in self._entries if r not in seen]:
            del self._entries[rel]
            changed = True
        return changed

    def _load(
        self, dir_fd: int, name: str, rel: str, mtime_ns: int, size: int
    ) -> _Entry | None:
        """Index ``name`` in the open directory ``dir_fd``; None drops it."""
        name_only = _Entry(mtime_ns, size, None, _EMPTY_NOTE)
        if not rel.lower().endswith(".md") or size > self._max_file_size:
            return name_only
        try:
            fd = os.open(name, _READ_FLAGS, dir_fd=dir_fd)
        except FileNotFoundError:
            return None
        except OSError as exc:
            if exc.errno in _REPLACED_ERRNOS:
                return None  # replaced by a symlink since it was listed
            _log_skipped(logging.WARNING, "cannot read", rel, exc.strerror)
            return name_only
        with os.fdopen(fd, "rb") as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode):
                return None  # replaced by a FIFO/device since it was listed
            data = handle.read(self._max_file_size + 1)
        if len(data) > self._max_file_size:
            return _Entry(info.st_mtime_ns, info.st_size, None, _EMPTY_NOTE)
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            return _Entry(info.st_mtime_ns, info.st_size, None, _EMPTY_NOTE)
        return _Entry(info.st_mtime_ns, info.st_size, text, parse_note(text))

    def _rebuild(self) -> None:
        resolver = _Resolver(self._entries)
        out: dict[str, list[tuple[Link, str | None]]] = {}
        incoming: dict[str, list[tuple[str, Link]]] = {}
        out_adj: dict[str, set[str]] = {}
        in_adj: dict[str, set[str]] = {}
        for src in sorted(self._entries):
            resolved: list[tuple[Link, str | None]] = []
            for link in self._entries[src].note.links:
                dest: str | None
                if link.kind == "external":
                    dest = None
                elif not link.target:
                    dest = src
                else:
                    hit = resolver.resolve(link.target, src)
                    dest = hit[0] if hit else None
                resolved.append((link, dest))
                if dest is not None and link.target:
                    incoming.setdefault(dest, []).append((src, link))
                    if dest != src:
                        out_adj.setdefault(src, set()).add(dest)
                        in_adj.setdefault(dest, set()).add(src)
            if resolved:
                out[src] = resolved
        self._resolver = resolver
        self._out, self._in = out, incoming
        self._out_adj, self._in_adj = out_adj, in_adj

    def _require(self, path: str) -> str:
        cleaned = _slashes(path)
        if cleaned in self._entries:
            return cleaned
        hit = self._resolver.lookup(cleaned) or self._resolver.lookup(f"{cleaned}.md")
        if hit is None:
            raise NoteNotFoundError(f"not in vault index: {path}")
        return hit

    # ----------------------------------------------------------------- queries

    def resolve(self, target: str, source_path: str) -> str | None:
        """Resolve a link target (path part only) as written in ``source_path``."""
        with self._lock:
            self.refresh()
            source = _slashes(source_path)
            path = target.split("#", 1)[0].strip()  # link text: trimmed, as Obsidian
            if not path:
                return self._resolver.lookup(source)
            hit = self._resolver.resolve(path, source)
            return hit[0] if hit else None

    def outgoing(self, path: str) -> list[dict[str, Any]]:
        with self._lock:
            self.refresh()
            src = self._require(path)
            return [
                {
                    "target": dest,
                    "link": link.target,
                    "raw": link.raw,
                    "heading": link.heading,
                    "block": link.block,
                    "alias": link.alias,
                    "embed": link.embed,
                    "kind": link.kind,
                    "line": link.line,
                    "resolved": dest is not None,
                }
                for link, dest in self._out.get(src, [])
            ]

    def backlinks(self, path: str) -> list[dict[str, Any]]:
        with self._lock:
            self.refresh()
            dest = self._require(path)
            result: list[dict[str, Any]] = []
            for src, link in sorted(
                self._in.get(dest, []), key=lambda i: (i[0], i[1].start)
            ):
                text = self._entries[src].text or ""
                result.append(
                    {
                        "source": src,
                        "line": link.line,
                        "raw": link.raw,
                        "context": _line_text(text, link.start),
                    }
                )
            return result

    def neighborhood(
        self, path: str, depth: int = 1, limit: int = 200
    ) -> dict[str, Any]:
        """BFS over links in both directions around ``path``."""
        depth = max(1, min(depth, MAX_DEPTH))
        limit = max(1, min(limit, MAX_NEIGHBORHOOD_LIMIT))
        with self._lock:
            self.refresh()
            root = self._require(path)
            distance = {root: 0}
            info: dict[str, tuple[str | None, str | None]] = {root: (None, None)}
            queue = deque([root])
            truncated = False
            while queue and not truncated:
                current = queue.popleft()
                if distance[current] >= depth:
                    continue
                outs = self._out_adj.get(current, set())
                ins = self._in_adj.get(current, set())
                for node in sorted(outs | ins):
                    if node in distance:
                        continue
                    if len(distance) >= limit:
                        truncated = True
                        break
                    distance[node] = distance[current] + 1
                    direction = (
                        "both"
                        if node in outs and node in ins
                        else ("out" if node in outs else "in")
                    )
                    info[node] = (current, direction)
                    queue.append(node)
            edges = sorted(
                (src, dst)
                for src in distance
                for dst in self._out_adj.get(src, set())
                if dst in distance
            )
            return {
                "root": root,
                "depth": depth,
                "nodes": [
                    {
                        "path": p,
                        "distance": d,
                        "via": info[p][0],
                        "direction": info[p][1],
                    }
                    for p, d in sorted(distance.items(), key=lambda i: (i[1], i[0]))
                ],
                "edges": [{"source": s, "target": t} for s, t in edges],
                "truncated": truncated,
            }

    def tags(self) -> list[dict[str, Any]]:
        with self._lock:
            self.refresh()
            counts: dict[str, list[Any]] = {}
            for path in sorted(self._entries):
                for tag in self._entries[path].note.tags:
                    counts.setdefault(tag.lower(), [tag, 0])[1] += 1
            return [
                {"tag": counts[k][0], "count": counts[k][1]} for k in sorted(counts)
            ]

    def notes_with_tag(self, tag: str) -> list[str]:
        """Notes carrying ``tag`` or any nested child tag (``a`` matches ``a/b``)."""
        wanted = tag.strip().lstrip("#").rstrip("/").lower()
        if not wanted:
            raise ValueError("tag must not be empty")
        with self._lock:
            self.refresh()
            return [
                path
                for path in sorted(self._entries)
                if any(
                    t.lower() == wanted or t.lower().startswith(wanted + "/")
                    for t in self._entries[path].note.tags
                )
            ]

    def metadata(self, path: str) -> dict[str, Any]:
        with self._lock:
            self.refresh()
            p = self._require(path)
            entry = self._entries[p]
            note = entry.note
            return {
                "path": p,
                "frontmatter": _jsonable(note.frontmatter),
                "aliases": list(note.aliases),
                "tags": list(note.tags),
                "headings": [
                    {"level": h.level, "text": h.text, "line": h.line}
                    for h in note.headings
                ],
                "outgoing_count": len(self._out.get(p, [])),
                "backlink_count": len(self._in.get(p, [])),
                "content_indexed": entry.text is not None,
            }

    def search(
        self, query: str, scope: SearchScope, limit: int = 50
    ) -> list[dict[str, Any]]:
        """Case-insensitive substring search over names/aliases, content or tags."""
        needle = query.strip().lower()
        if not needle:
            raise ValueError("query must not be empty")
        limit = max(1, min(limit, MAX_SEARCH_LIMIT))
        with self._lock:
            self.refresh()
            hits: list[dict[str, Any]] = []
            for path in sorted(self._entries):
                entry = self._entries[path]
                if scope == "name":
                    if needle in path.lower():
                        hits.append({"path": path, "match": "path"})
                    else:
                        alias = next(
                            (a for a in entry.note.aliases if needle in a.lower()), None
                        )
                        if alias is not None:
                            hits.append(
                                {"path": path, "match": "alias", "alias": alias}
                            )
                elif scope == "tag":
                    tag = next(
                        (t for t in entry.note.tags if needle in t.lower()), None
                    )
                    if tag is not None:
                        hits.append({"path": path, "tag": tag})
                elif scope == "content":
                    if entry.text is None:
                        continue
                    for number, (_, line, _) in enumerate(_iter_lines(entry.text), 1):
                        at = line.lower().find(needle)
                        if at >= 0:
                            hits.append(
                                {
                                    "path": path,
                                    "line": number,
                                    "snippet": _snippet(line, at, len(needle)),
                                }
                            )
                            if len(hits) >= limit:
                                break
                else:
                    raise ValueError(f"unknown search scope: {scope!r}")
                if len(hits) >= limit:
                    break
            return hits[:limit]

    def unresolved(self) -> list[dict[str, Any]]:
        with self._lock:
            self.refresh()
            return [
                {"source": src, "link": link.target, "raw": link.raw, "line": link.line}
                for src in sorted(self._out)
                for link, dest in self._out[src]
                if dest is None and link.kind != "external"
            ]

    # ----------------------------------------------------------------- moves

    def plan_link_updates(self, old_path: str, new_path: str) -> dict[str, str]:
        """Plan text rewrites so every link keeps resolving after a move/rename.

        ``old_path`` is a file or a directory prefix. Returns ``{note path after
        the move: new full text}`` for each note whose text must change. Nothing
        is written; the caller performs the move and the writes.
        """
        with self._lock:
            return self._plan(old_path, new_path)[1]

    def plan_link_updates_with_hashes(
        self, old_path: str, new_path: str
    ) -> tuple[dict[str, str], dict[str, str]]:
        """``plan_link_updates`` plus the SHA-256 of each planned note's source text.

        The second mapping has the same keys (paths after the move) and holds the
        hash of the text each rewrite was computed from, so a caller can skip a note
        that changed on disk between planning and writing.
        """
        with self._lock:  # no refresh can happen between the plan and the hashes
            moves, plan = self._plan(old_path, new_path)
            before = {post: pre for pre, post in moves.items()}
            hashes = {
                path: hashlib.sha256(
                    (self._entries[before.get(path, path)].text or "").encode("utf-8")
                ).hexdigest()
                for path in plan
            }
            return plan, hashes

    def destination_on_disk(self, path: str) -> str:
        """``path`` spelled as a move will create it on disk.

        Existing parent folders take their on-disk names (see ``_disk_name``); the
        first missing folder and everything after it, and the final name, keep the
        caller's spelling (the final name stays as given so that a case-only
        rename still renames). Planning against this spelling keeps plan keys
        equal to the moved path and links inside one folder free of ``../``
        detours. Raises ValueError for an invalid or ambiguous path.
        """
        parts = _clean_path(path).split("/")
        names = parts[:-1]
        if not names:
            return parts[-1]
        try:
            fd = os.open(self._root, _DIR_FLAGS)
        except OSError:
            return "/".join(parts)  # Vault reports the problem when it moves
        try:
            for depth, part in enumerate(parts[:-1]):
                rel = "/".join(names[:depth])
                listing = [e.name for e in self._list(fd, rel)]
                name = _disk_name(fd, part, listing, path)
                if name is None:
                    break
                names[depth] = name
                child = self._open_dir(fd, name, "/".join(names[: depth + 1]))
                if child is None:
                    break
                os.close(fd)
                fd = child
        finally:
            os.close(fd)
        return "/".join([*names, parts[-1]])

    def _plan(
        self, old_path: str, new_path: str
    ) -> tuple[dict[str, str], dict[str, str]]:
        """(moves, plan) for ``plan_link_updates``; the caller holds the lock."""
        old = _clean_path(old_path)
        new = self.destination_on_disk(new_path)
        self.refresh()
        old = self._on_disk(old)
        if old == new:
            return {}, {}
        moves = self._plan_moves(old, new)

        # A new folder note can shadow a short link, even in an unrelated
        # note or when the source directory contains no indexed files.
        paths = {moves.get(p, p) for p in self._entries}
        parts = new.split("/")
        for depth in range(1, len(parts)):
            folder = "/".join(parts[:depth])
            if folder in self._directories:
                continue
            marker = waypoint_path(folder)
            # The next path component may itself reserve the marker name.
            if marker and _folded(marker) != _folded(f"{folder}/{parts[depth]}"):
                paths.add(marker)
        if old in self._directories and (marker := waypoint_path(new)):
            # A carried file or directory takes precedence over a new note.
            reserved = _folded(f"{old}/{posixpath.basename(marker)}")
            if not any(
                _folded(p) == reserved for p in self._entries.keys() | self._directories
            ):
                paths.add(marker)
        post = _Resolver(paths)
        result: dict[str, str] = {}
        for src, entry in self._entries.items():
            if entry.text is None:
                continue
            src_post = moves.get(src, src)
            edits = [
                (link.target_start, link.target_end, replacement)
                for link in entry.note.links
                if (
                    replacement := self._replacement(
                        link, src, src_post, moves, post, entry.text
                    )
                )
                is not None
            ]
            if edits:
                updated = _apply_edits(entry.text, edits)
                if updated != entry.text:
                    result[src_post] = updated
        return moves, result

    def _on_disk(self, path: str) -> str:
        """The indexed (on-disk) spelling of a file or directory ``path``.

        Exact first, then equal up to Unicode normalisation, then also up to case:
        on APFS Vault opens ``NOTE.md`` for ``note.md`` and NFC for NFD names, and
        links must be planned against the name the index knows. Raises
        NoteNotFoundError for an unknown path and ValueError if several
        indexed spellings match equally well.
        """
        heads = self._entries.keys() | self._directories
        if path in heads:
            return path
        for fold in (_nfc, _folded):
            wanted = fold(path)
            found = sorted(h for h in heads if fold(h) == wanted)
            if len(found) == 1:
                return found[0]
            if found:
                raise ValueError(
                    f"ambiguous path {path!r}: several indexed names match: "
                    + ", ".join(repr(f) for f in found)
                )
        raise NoteNotFoundError(f"not in vault index: {path}")

    def _plan_moves(self, old: str, new: str) -> dict[str, str]:
        if old in self._entries:
            moves = {old: new}
        else:
            prefix = old + "/"
            if _folded(new).startswith(_folded(prefix)):  # as Vault.move checks it
                raise ValueError("cannot move a directory into itself")
            members = [p for p in self._entries if p.startswith(prefix)]
            moves = {p: f"{new}/{p[len(prefix) :]}" for p in members}
        staying = {_key(p) for p in self._entries if p not in moves}
        clash = sorted(dst for dst in moves.values() if _key(dst) in staying)
        if clash:
            raise ValueError(f"destination already exists: {clash[0]}")
        return moves

    def _replacement(
        self,
        link: Link,
        src: str,
        src_post: str,
        moves: dict[str, str],
        post: _Resolver,
        text: str,
    ) -> str | None:
        """New text for the link's path span, or None if it still resolves."""
        if link.kind == "external" or not link.target:
            return None
        before = self._resolver.resolve(link.target, src)
        if before is None:
            return None
        dest, stage = before
        dest_post = moves.get(dest, dest)
        after = post.resolve(link.target, src_post)
        path_stages = ("exact", "relative")
        if (
            after is not None
            and after[0] == dest_post
            and (after[1] != "ambiguous" or stage == "ambiguous")
            and not (
                link.kind == "markdown"
                and stage in path_stages
                and after[1] not in path_stages
            )
        ):
            return None

        written = link.target
        keep_md = written.lower().endswith(".md") or not dest_post.lower().endswith(
            ".md"
        )

        def fmt(path: str) -> str:
            return path if keep_md else path[:-3]

        def resolves(candidate: str) -> bool:
            hit = post.resolve(candidate, src_post)
            return hit is not None and hit[0] == dest_post and hit[1] != "ambiguous"

        vault_form = ("/" if written.startswith("/") else "") + fmt(dest_post)
        candidate = vault_form
        if written.startswith(("./", "../")) or (
            stage == "relative" and (link.kind == "markdown" or "/" in written)
        ):
            rel = posixpath.relpath(dest_post, posixpath.dirname(src_post) or ".")
            options = (
                [fmt(rel)] if rel.startswith("../") else [fmt("./" + rel), fmt(rel)]
            )
            if not written.startswith("./"):
                options.reverse()
            candidate = next((o for o in options if resolves(o)), vault_form)
        elif "/" not in written:
            base = fmt(posixpath.basename(dest_post))
            if resolves(base):
                candidate = base

        if (
            link.kind == "markdown"
            and text[link.target_start - 1 : link.target_start] != "<"
        ):
            candidate = quote(candidate, safe=_MD_SAFE)
        return candidate
