"""Link graph over an Obsidian vault: parsing, resolution, graph queries, move planning.

The index is read-only over the vault directory. Another process (headless sync)
may modify files at any time, so every query rescans the tree by
``(mtime_ns, size)`` and reparses only what changed.
"""

import hashlib
import logging
import os
import posixpath
import re
import threading
import unicodedata
from bisect import bisect_right
from collections import deque
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from datetime import date, datetime, time
from pathlib import Path
from typing import Any, Literal
from urllib.parse import quote, unquote

import yaml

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
class _Entry:
    mtime_ns: int
    size: int
    text: str | None  # None: indexed by name only
    note: ParsedNote


def _clean_path(path: str) -> str:
    """Normalise a caller-supplied vault-relative path; reject escapes and dot-paths."""
    stripped = path.strip().replace("\\", "/").strip("/")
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
        self._root = Path(root)
        self._max_file_size = max_file_size
        self._lock = threading.RLock()
        self._entries: dict[str, _Entry] = {}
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

    def _walk(self) -> Iterator[tuple[str, int, int]]:
        stack: list[tuple[str, Path]] = [("", self._root)]
        while stack:
            prefix, directory = stack.pop()
            try:
                with os.scandir(directory) as it:
                    entries = list(it)
            except FileNotFoundError:
                continue  # removed by sync between listing and scanning
            except OSError as exc:
                logger.warning("cannot scan %s: %s", directory, exc)
                continue
            for entry in entries:
                if entry.name.startswith("."):
                    continue
                try:
                    if entry.is_symlink():
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        stack.append((f"{prefix}{entry.name}/", Path(entry.path)))
                        continue
                    if not entry.is_file(follow_symlinks=False):
                        continue
                    st = entry.stat(follow_symlinks=False)
                except FileNotFoundError:
                    continue
                yield f"{prefix}{entry.name}", st.st_mtime_ns, st.st_size

    def _scan(self) -> bool:
        seen: dict[str, tuple[int, int]] = {
            rel: (mt, sz) for rel, mt, sz in self._walk()
        }
        changed = False
        for rel in [r for r in self._entries if r not in seen]:
            del self._entries[rel]
            changed = True
        for rel, (mtime_ns, size) in seen.items():
            current = self._entries.get(rel)
            if current and (current.mtime_ns, current.size) == (mtime_ns, size):
                continue
            loaded = self._load(rel, mtime_ns, size)
            if loaded is None:
                self._entries.pop(rel, None)
            else:
                self._entries[rel] = loaded
            changed = True
        return changed

    def _load(self, rel: str, mtime_ns: int, size: int) -> _Entry | None:
        name_only = _Entry(mtime_ns, size, None, _EMPTY_NOTE)
        if not rel.lower().endswith(".md") or size > self._max_file_size:
            return name_only
        try:
            fd = os.open(self._root / rel, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        except FileNotFoundError:
            return None
        except OSError as exc:
            logger.warning("cannot read %s: %s", rel, exc)
            return name_only
        with os.fdopen(fd, "rb") as handle:
            st = os.fstat(handle.fileno())
            data = handle.read(self._max_file_size + 1)
        if len(data) > self._max_file_size:
            return _Entry(st.st_mtime_ns, st.st_size, None, _EMPTY_NOTE)
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            return _Entry(st.st_mtime_ns, st.st_size, None, _EMPTY_NOTE)
        return _Entry(st.st_mtime_ns, st.st_size, text, parse_note(text))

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
        cleaned = path.strip().replace("\\", "/").strip("/")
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
            source = source_path.strip().replace("\\", "/").strip("/")
            path = target.split("#", 1)[0].strip()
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
        old = _clean_path(old_path)
        new = _clean_path(new_path)
        with self._lock:
            self.refresh()
            moves = self._plan_moves(old, new)
            if not moves:
                return {}
            post = _Resolver(moves.get(p, p) for p in self._entries)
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
            return result

    def plan_link_updates_with_hashes(
        self, old_path: str, new_path: str
    ) -> tuple[dict[str, str], dict[str, str]]:
        """``plan_link_updates`` plus the SHA-256 of each planned note's source text.

        The second mapping has the same keys (paths after the move) and holds the
        hash of the text each rewrite was computed from, so a caller can skip a note
        that changed on disk between planning and writing.
        """
        with self._lock:  # no refresh can happen between the plan and the hashes
            plan = self.plan_link_updates(old_path, new_path)
            if not plan:
                return plan, {}
            moves = self._plan_moves(_clean_path(old_path), _clean_path(new_path))
            before = {post: pre for pre, post in moves.items()}
            hashes = {
                path: hashlib.sha256(
                    (self._entries[before.get(path, path)].text or "").encode("utf-8")
                ).hexdigest()
                for path in plan
            }
            return plan, hashes

    def _plan_moves(self, old: str, new: str) -> dict[str, str]:
        if old == new:
            if old in self._entries or any(
                p.startswith(old + "/") for p in self._entries
            ):
                return {}
            raise NoteNotFoundError(f"not in vault index: {old}")
        if old in self._entries:
            moves = {old: new}
        else:
            prefix = old + "/"
            members = [p for p in self._entries if p.startswith(prefix)]
            if not members:
                raise NoteNotFoundError(f"not in vault index: {old}")
            if new.startswith(prefix):
                raise ValueError("cannot move a directory into itself")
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
