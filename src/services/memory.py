"""Shared Markdown memories (DECISIONS.md 19 and 20). All filesystem access goes
through a confined, memory-only Vault.

Any `.md` note under `Agents/Memories/`, at any depth, is a memory whose title is
its filename stem; titles are unique outside `Deleted/`. Identity is the
`memory_id` property (a random UUID), so a rename or move in Obsidian keeps it.
The first regular scan stamps a fresh ID. Restricted scans skip unassigned notes. The
server never guesses identity; agents resolve issues through the tools. Our
other properties are namespaced (`memory_scope`, ...) so they never collide
with the user's own; `tags` and `categories` are the user's list properties,
rewritten only when a caller sets them.
"""

import json
import logging
import re
import unicodedata
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from typing import Any
from uuid import uuid4

from . import recall
from . import vault as vault_module
from .vault import MEMORY_ROOT, Vault, VaultError

_ID = re.compile("[0-9a-f]{32}")
_MAX_CONTENT = 16000
_MAX_CANDIDATES = 100
_MAX_TITLE_BYTES = 200
_MAX_INDEX = 500
_LISTS = ("tags", "categories")
_DELETED = "Deleted"
_ROOT_DEPTH = len(MEMORY_ROOT.split("/"))
_ROOT_NAME = MEMORY_ROOT.rsplit("/", 1)[-1]
_KEYS = ("memory_scope", "memory_project", "memory_updated", "memory_deleted")
# Records written before the properties were namespaced; read, never written.
_LEGACY = {
    "scope": "memory_scope",
    "project": "memory_project",
    "updated": "memory_updated",
    "deleted": "memory_deleted",
}
# A top-level property line; anything indented, a list item or blank belongs to
# the entry above it.
_PROPERTY = re.compile(r"([^\s#:-][^:]*):(?:[ \t]+(.*))?")
# Characters Obsidian refuses in note names or that break [[links]].
_TITLE_FORBIDDEN = frozenset('*"\\/<>:|?#^[]')
# Basenames Windows refuses, with or without an extension.
_RESERVED = re.compile(r"(con|prn|aux|nul|com[1-9]|lpt[1-9])(\..*)?", re.IGNORECASE)
# The Waypoint plugin keeps an index of a folder in a note named after it,
# marked with one of these (Landmark is its variant that also lists subfolders).
_WAYPOINT = re.compile(r"%% (?:Begin )?(?:Waypoint|Landmark) %%")
# Plain YAML scalars that a YAML 1.1 or 1.2 reader (Obsidian) would retype:
# numbers (also hex, octal, sexagesimal, .inf, .nan), dates and timestamps,
# booleans and null.
_NOT_TEXT = re.compile(
    r"[-+]?(?:[0-9][0-9._:+e-]*|\.[0-9]+|\.inf|0x[0-9a-f_]+|0o[0-7_]+)|\.nan"
    r"|[0-9]{4}-[0-9]{1,2}-[0-9]{1,2}(?:[t ].*)?"
    r"|true|false|null|yes|no|on|off|y|n|~",
    re.IGNORECASE,
)
# Characters that make a plain YAML scalar mean something else at its start.
_YAML_INDICATORS = frozenset("[]{}&*!|>%@`#'\",?:-")
# How many notes one request stamps; the rest are pending_id until a later call.
_MAX_STAMPS = 500
# Cumulative Markdown bytes per inventory in recall and the limited store.
_MAX_SCAN_BYTES = 32 * 1024 * 1024
type Record = dict[str, Any]
logger = logging.getLogger(__name__)


def _project(value: str | None) -> str | None:
    if value is None:
        return None
    key = value.strip().lower().rstrip("/").removesuffix(".git")
    if (
        key.endswith(".git")
        or len(key) > 255
        or any(not re.fullmatch(r"[a-z0-9_][a-z0-9_.-]*", p) for p in key.split("/"))
    ):
        raise ValueError(
            "Use a stable project key or host/owner/repo without transport or credentials"
        )
    return key


def _content(text: str) -> str:
    if (
        not isinstance(text, str)
        or not text.strip()
        or len(text) > _MAX_CONTENT
        or "\x00" in text
    ):
        raise ValueError(
            f"Memory must contain 1 to {_MAX_CONTENT} characters of nonblank text"
        )
    return text


def _fold(name: str) -> str:
    """Compare names the way a case- and normalization-insensitive disk does."""
    return unicodedata.normalize("NFC", unicodedata.normalize("NFC", name).casefold())


def _in_deleted(rel: str) -> bool:
    return "/" in rel and _fold(rel.split("/", 1)[0]) == _fold(_DELETED)


def _title(title: str | None, content: str) -> str:
    """A filename stem: the given title, else the first heading or nonblank line."""
    if title is not None:
        if not isinstance(title, str) or not title.strip():
            raise ValueError("title must be nonblank text")
        raw = title
    else:
        raw = next(
            (
                s
                for s in (ln.strip().lstrip("#").strip() for ln in content.splitlines())
                if s
            ),
            "",
        )
    clean = "".join(
        " "
        if ch in _TITLE_FORBIDDEN or unicodedata.category(ch) == "Cc"
        else ("" if unicodedata.category(ch) == "Cf" else ch)
        for ch in raw
    )
    clean = " ".join(clean.split()).strip(". ")
    while len(clean.encode()) > _MAX_TITLE_BYTES:
        clean = clean[:-1]
    clean = clean.rstrip(". ") or "Untitled"
    reserved = _RESERVED.fullmatch(clean)
    if reserved is not None:
        clean = f"{reserved[1]}_{reserved[2] or ''}"
    return clean


def _folder(folder: str | None) -> str:
    """The vault path of a folder for a new memory; Vault validates the names."""
    if folder is None or folder == "":
        return MEMORY_ROOT
    parts = folder.split("/") if isinstance(folder, str) else [""]
    if (
        any(not p or p.startswith(".") for p in parts)  # first: a non-str is [""]
        or "\\" in folder
        or _fold(parts[0]) == _fold(_DELETED)
    ):
        raise ValueError(
            "folder must be a relative folder under the memory root, outside Deleted"
        )
    return "/".join((MEMORY_ROOT, *parts))


def _scalar(raw: str) -> Any:
    """One YAML scalar as Obsidian's property editor writes it; nothing richer."""
    value = raw.strip()
    if value in ("", "null", "~"):
        return None
    if value in ("true", "false"):
        return value == "true"
    if value.startswith('"'):
        decoded = json.loads(value)
        if not isinstance(decoded, str):
            raise ValueError("Invalid memory metadata")
        return decoded
    if value.startswith("'"):
        if (
            len(value) < 2
            or not value.endswith("'")
            or "'" in value[1:-1].replace("''", "")
        ):
            raise ValueError("Invalid memory metadata")
        return value[1:-1].replace("''", "'")
    if value[0] in "[{&*!|>%@`#" or " #" in value:
        raise ValueError("Invalid memory metadata")
    return value


def _yaml(value: str) -> str:
    """A string as a YAML scalar that reads back as the same text: plain when
    that is unambiguous, else JSON-quoted (valid YAML)."""
    plain = (
        bool(value)
        and value == value.strip()
        and value[0] not in _YAML_INDICATORS
        and not _NOT_TEXT.fullmatch(value)
        and ": " not in value
        and " #" not in value
        and not value.endswith(":")
        and not any(unicodedata.category(ch) == "Cc" for ch in value)
    )
    return value if plain else json.dumps(value, ensure_ascii=False)


def _is_fence(line: str) -> bool:
    return line.rstrip(" \t") == "---"


def _split(text: str) -> tuple[list[str] | None, str]:
    """Frontmatter lines (None without a closed block) and the body. A leading
    byte order mark is dropped and fences may carry trailing spaces or tabs."""
    text = text.removeprefix("\ufeff").replace("\r\n", "\n")
    lines = text.split("\n")
    if _is_fence(lines[0]):
        for end in range(1, len(lines)):
            if _is_fence(lines[end]):
                return lines[1:end], "\n".join(lines[end + 1 :])
    return None, text


def _unparsed(text: str) -> bool:
    """Opens a frontmatter fence that never closes (with _split finding none):
    never rewrite it. Any other start, such as a `----` rule or a blank line,
    is plain text."""
    return _is_fence(text.removeprefix("\ufeff").replace("\r\n", "\n").split("\n")[0])


def _prop(line: str) -> tuple[str, str | None] | None:
    """A top-level property line as (name, raw value); a quoted name is unquoted."""
    if line[:1] in ("", " ", "\t", "-"):
        return None
    match = _PROPERTY.fullmatch(line)
    if match is None:
        return None
    name = match[1]
    if len(name) >= 2 and name[0] == name[-1] and name[0] in "\"'":
        name = name[1:-1]
    return name, match[2]


def _names(lines: list[str]) -> set[str]:
    """Top-level property names in a block."""
    return {found[0] for found in map(_prop, lines) if found is not None}


def _properties(lines: list[str]) -> tuple[dict[str, Any], list[str]]:
    """Our properties, parsed and keyed by their current names, and every other
    frontmatter line kept verbatim.

    Reads the block YAML Obsidian shows and, for records written before the
    names were namespaced, the one-line JSON form and Obsidian's block rewrite
    of it (`memory_id` with all of `scope`, `project`, `updated` and `deleted`;
    `memory_id` with only some of them is malformed).
    """
    if len(lines) == 1 and lines[0].startswith("{"):
        meta = json.loads(lines[0])
        if not isinstance(meta, dict) or set(meta) != {"memory_id", *_LEGACY}:
            raise ValueError("Invalid memory metadata")
        return {str(_LEGACY.get(k, k)): v for k, v in meta.items()}, []
    names = _names(lines)
    legacy = (
        "memory_id" in names and not names & set(_KEYS) and bool(names & set(_LEGACY))
    )
    if legacy and not set(_LEGACY) <= names:
        # Part of the old key set: never reinterpreted (as in 0.2.1).
        raise ValueError("Incomplete legacy memory metadata")
    ours_names = {"memory_id", *(_LEGACY if legacy else _KEYS)}
    ours: dict[str, Any] = {}
    kept: list[str] = []
    in_ours = False
    for line in lines:
        if not line.strip():
            kept.append(line)
        elif line[0] in " \t-":
            if in_ours:  # a list or block value for one of our scalars
                raise ValueError("Invalid memory metadata")
            kept.append(line)
        else:
            found = _prop(line)
            in_ours = found is not None and found[0] in ours_names
            if found is None or not in_ours:
                kept.append(line)
                continue
            name, raw = found
            key = _LEGACY.get(name, name) if legacy else name
            if key in ours:
                raise ValueError("Invalid memory metadata")
            ours[key] = _scalar(raw or "")
    return ours, kept


def _flow_items(raw: str) -> list[str]:
    """The items of a YAML flow list up to its closing bracket (a trailing
    comment is ignored), split on top-level commas; quoted text and nested
    [[links]] stay whole."""
    items: list[str] = []
    current: list[str] = []
    depth, quote, escaped = 0, "", False
    for ch in raw:
        if quote:
            if escaped:
                escaped = False
            elif ch == "\\" and quote == '"':
                escaped = True
            elif ch == quote:
                quote = ""
        elif ch in "\"'":
            quote = ch
        elif ch == "[":
            depth += 1
            if depth == 1:
                continue
        elif ch == "]":
            depth -= 1
            if depth == 0:
                break
        elif ch == "," and depth == 1:
            items.append("".join(current))
            current = []
            continue
        current.append(ch)
    items.append("".join(current))
    return [item.strip() for item in items if item.strip()]


def _uncomment(raw: str) -> str:
    """Drop a YAML comment: a # at the start or after whitespace, outside quotes."""
    quote = ""
    for at, ch in enumerate(raw):
        if quote:
            if ch == quote:
                quote = ""
        elif ch in "\"'" and (at == 0 or raw[at - 1] in " \t[,"):
            quote = ch
        elif ch == "#" and (at == 0 or raw[at - 1] in " \t"):
            return raw[:at].rstrip()
    return raw


def _item(raw: str) -> str | None:
    """One list value, read leniently: the user's own text is authoritative."""
    text = _uncomment(raw.strip())
    if not text:
        return None
    try:
        value = _scalar(text)
    except ValueError:
        return text  # such as an unquoted [[link]]
    if value is None:
        return None
    text = str(value).lower() if isinstance(value, bool) else str(value)
    return text.strip() or None


def _list_property(kept: list[str], name: str) -> list[str]:
    """A list property in the user's lines: a block list, a flow list or one value."""
    for at, line in enumerate(kept):
        found = _prop(line)
        if found is None or found[0] != name:
            continue
        raw = (found[1] or "").strip()
        if raw.startswith("["):
            items = _flow_items(raw)
        elif raw:
            items = [raw]
        else:
            items = []
            for entry in kept[at + 1 :]:
                if entry[:1] not in (" ", "\t", "-"):
                    break
                stripped = entry.strip()
                if stripped == "-" or stripped.startswith("- "):
                    items.append(stripped[1:].strip())
        return [v for v in (_item(i) for i in items) if v is not None]
    return []


def _without(kept: list[str], name: str) -> list[str]:
    """The user's lines minus one property and its list items."""
    out: list[str] = []
    skipping = False
    for line in kept:
        if line[:1] not in ("", " ", "\t", "-"):
            found = _prop(line)
            skipping = found is not None and found[0] == name
        elif not line.strip():
            skipping = False
        if not skipping:
            out.append(line)
    return out


def _block(name: str, values: list[str]) -> list[str]:
    return [f"{name}:", *(f"  - {_yaml(v)}" for v in values)] if values else []


def _tags(values: Any) -> list[str] | None:
    """Tags as Obsidian accepts them: no whitespace or commas, not just digits.
    Stored without the leading '#'."""
    if values is None:
        return None
    tags: list[str] = []
    for value in values if isinstance(values, list) else [None]:
        tag = value.removeprefix("#") if isinstance(value, str) else ""
        if (
            not tag
            or tag.isdigit()
            or any(
                ch.isspace() or ch == "," or unicodedata.category(ch)[0] == "C"
                for ch in tag
            )
        ):
            raise ValueError(
                "tags must be a list of names without spaces or commas, not only digits"
            )
        if tag not in tags:
            tags.append(tag)
    return tags


def _categories(values: Any) -> list[str] | None:
    if values is None:
        return None
    categories: list[str] = []
    for value in values if isinstance(values, list) else [None]:
        text = value.strip() if isinstance(value, str) else ""
        if not text or any(unicodedata.category(ch) == "Cc" for ch in text):
            raise ValueError("categories must be a list of nonblank single-line text")
        if text not in categories:
            categories.append(text)
    return categories


def _category_key(value: str) -> str:
    """Compare categories the way links resolve: [[Name|alias]] is Name."""
    text = value.strip()
    if text.startswith("[[") and text.endswith("]]"):
        text = text[2:-2].split("|", 1)[0]
    return _fold(text.strip())


def _updated(value: Any, modified: str) -> str:
    """Lenient: empty means the file's mtime; a date or a naive time is UTC."""
    if value is None:
        return modified
    when = datetime.fromisoformat(value) if isinstance(value, str) else None
    if when is None:  # a boolean or other non-text scalar
        raise ValueError("Invalid memory_updated")
    return value if when.tzinfo is not None else when.replace(tzinfo=UTC).isoformat()


def _stated_id(lines: list[str]) -> str | None:
    """The memory_id of an otherwise invalid block, so the issue can block it."""
    if len(lines) == 1 and lines[0].startswith("{"):
        try:
            meta = json.loads(lines[0])
        except ValueError:
            return None
        value = meta.get("memory_id") if isinstance(meta, dict) else None
        return value if isinstance(value, str) and _ID.fullmatch(value) else None
    for line in lines:
        found = _prop(line)
        if found is not None and found[0] == "memory_id":
            try:
                value = _scalar(found[1] or "")
            except ValueError:
                return None
            return value if isinstance(value, str) and _ID.fullmatch(value) else None
    return None


class _Unparsed(ValueError):
    """The note starts like frontmatter that cannot be read safely."""


def _stated_project(lines: list[str]) -> str | None:
    """The project of an otherwise invalid block, so its issue stays in scope;
    None when no valid project key can be read."""
    raw: Any = None
    if len(lines) == 1 and lines[0].startswith("{"):
        try:
            meta = json.loads(lines[0])
        except ValueError:
            return None
        raw = meta.get("project") if isinstance(meta, dict) else None
    else:
        for line in lines:
            found = _prop(line)
            if found is not None and found[0] == "memory_project":
                try:
                    raw = _scalar(found[1] or "")
                except ValueError:
                    return None
                break
    if not isinstance(raw, str):
        return None
    try:
        return _project(raw)
    except ValueError:
        return None


class _Malformed(ValueError):
    def __init__(self, memory_id: str | None, project: str | None) -> None:
        super().__init__("Invalid memory metadata")
        self.memory_id = memory_id
        self.project = project


@dataclass(frozen=True, slots=True)
class _Note:
    record: Record
    kept: list[str]  # the user's own frontmatter lines
    size: int  # bytes on disk


def _parse(rel: str, text: str, revision: str, modified: str) -> _Note:
    """Read one note. Missing properties take defaults (a global memory updated at
    its mtime; memory_id None until the scan stamps one); present ones must be
    valid."""
    lines, body = _split(text)
    if lines is None and _unparsed(text):
        raise _Unparsed(rel)
    mid = None
    try:
        meta, kept = ({}, []) if lines is None else _properties(lines)
        if "memory_id" in meta:
            if not isinstance(meta["memory_id"], str) or not _ID.fullmatch(
                meta["memory_id"]
            ):
                raise ValueError("Invalid memory ID")
            mid = meta["memory_id"]
        project = meta.get("memory_project")
        if project is not None and (
            not isinstance(project, str) or _project(project) != project
        ):
            raise ValueError("Invalid project")
        updated = _updated(meta.get("memory_updated"), modified)
        deleted = meta.get("memory_deleted", False)
        if (
            meta.get("memory_scope", "project" if project else "global")
            != ("project" if project else "global")
            or not isinstance(deleted, bool)
            or (deleted and (mid is None or body.strip()))
        ):
            raise ValueError("Invalid memory metadata")
    except (ValueError, RecursionError) as exc:
        raise _Malformed(
            mid or _stated_id(lines or []), _stated_project(lines or [])
        ) from exc
    return _Note(
        {
            "memory_id": mid,
            "scope": "project" if project else "global",
            "project": project,
            "updated": updated,
            "deleted": deleted,
            "title": _stem(rel),
            "path": rel,
            "tags": []
            if deleted
            else [t.removeprefix("#") for t in _list_property(kept, "tags")],
            "categories": [] if deleted else _list_property(kept, "categories"),
            "content": None if deleted else body,
            "sha256": revision,
        },
        kept,
        len(text.encode()),
    )


def _stem(rel: str) -> str:
    return rel.rsplit("/", 1)[-1][:-3]


def _is_folder_note(rel: str, text: str) -> bool:
    """An expected Waypoint index, not a memory. A folder note without a marker
    stays a memory so hand-written text is never hidden."""
    parts = rel.split("/")
    folder = parts[-2] if len(parts) > 1 else _ROOT_NAME
    return parts[-1] == folder + ".md" and _WAYPOINT.search(text) is not None


def _files(notes: list[_Note]) -> list[Record]:
    """Each copy of a duplicate_id, with what an agent needs to resolve it."""
    return [
        {
            "path": n.record["path"],
            "sha256": n.record["sha256"],
            "deleted": n.record["deleted"],
        }
        for n in notes
    ]


def _issue(
    file: str,
    reason: str,
    memory_id: str | None,
    files: list[Any] | None = None,
    *,
    blocking: bool | None = None,
    detail: str | None = None,
    project: str | None = None,
    file_projects: list[str | None] | None = None,
) -> Record:
    """An issue naming a memory_id blocks that ID unless blocking says otherwise.
    project (the note's stored project, None when global or unreadable) and
    file_projects (one per entry of files) scope it; see _in_scope."""
    issue: Record = {
        "file": file,
        "reason": reason,
        "memory_id": memory_id,
        "blocking": memory_id is not None if blocking is None else blocking,
    }
    if files is not None:
        issue["files"] = files
    if detail is not None:
        issue["detail"] = detail
    issue["_project"] = project
    if file_projects is not None:
        issue["_file_projects"] = file_projects
    return issue


def _scoped_files(
    files: list[Any], projects: list[str | None], key: str | None
) -> Record:
    """The files a caller in scope `key` may see, and a count of the rest."""
    keep = [f for f, owner in zip(files, projects, strict=True) if owner in (None, key)]
    hidden = len(files) - len(keep)
    return {"files": keep, **({"other_files": hidden} if hidden else {})}


def _in_scope(
    issues: list[Record], key: str | None, *, summary: bool = False
) -> list[Record]:
    """Issues as a caller in scope `key` sees them: none about another project's
    notes, and only a count of another project's files in a shared issue."""
    view: list[Record] = []
    for issue in issues:
        if issue["_project"] not in (None, key):
            continue
        if summary:
            # Do not expand one copy list per duplicate for limited clients.
            view.append(
                {k: issue[k] for k in ("reason", "blocking", "detail") if k in issue}
            )
            continue
        public = {k: v for k, v in issue.items() if not k.startswith("_")}
        if "_file_projects" in issue:
            public.update(_scoped_files(issue["files"], issue["_file_projects"], key))
        view.append(public)
    return view


@dataclass(slots=True)
class _Inventory:
    by_path: dict[str, _Note] = field(default_factory=dict)  # every usable note
    by_id: dict[str, _Note] = field(default_factory=dict)  # unique, unblocked
    copies: dict[str, list[_Note]] = field(default_factory=dict)  # duplicate_id
    # Folded title -> every note outside Deleted/ holding it (memory_id, path, sha256)
    titles: dict[str, list[Record]] = field(default_factory=dict)
    blocked: set[str] = field(default_factory=set)
    # Blocked ID -> projects of the notes its blocking issues concern
    blocked_in: dict[str, set[str | None]] = field(default_factory=dict)
    issues: list[Record] = field(default_factory=list)
    entries: int = 0
    unstamped: int = 0  # notes a read-only scan left without memory_id
    vanished: int = 0  # notes listed by the walk but gone when read
    remaining_bytes: int | None = None  # limited scans only

    def reserve(self, size: int) -> None:
        """A restricted write must also fit on the next scan."""
        if self.remaining_bytes is not None:
            if size > self.remaining_bytes:
                raise VaultError("too_large", "Memory scan exceeds byte limit")
            self.remaining_bytes -= size

    def listed(self) -> list[_Note]:
        """Notes the scanning tools return: every one no blocking issue names."""
        return [
            n
            for n in self.by_path.values()
            if n.record["memory_id"] not in self.blocked
        ]

    def hold(
        self,
        rel: str,
        memory_id: str | None,
        revision: str,
        project: str | None = None,
        *,
        addressable: bool = False,
        reported: bool = True,
    ) -> None:
        """Reserve a note's title. addressable: a valid record callers in its
        scope may update; reported: it can be part of a duplicate_title issue
        (not a Waypoint folder note)."""
        if not _in_deleted(rel):
            holder = {
                "memory_id": memory_id,
                "path": rel,
                "sha256": revision,
                "project": project,
                "addressable": addressable,
                "reported": reported,
            }
            self.titles.setdefault(_fold(_stem(rel)), []).append(holder)


def _candidates(records: list[Record]) -> list[Record]:
    """Bound the review list. Shared terms suggest related items, never a verdict."""
    cutoff = datetime.now(UTC) - timedelta(days=180)
    results: list[Record] = []
    by_path = {r["path"]: r for r in records}
    exact: dict[str, str] = {}
    terms: dict[str, set[str]] = defaultdict(set)

    def candidate(reason: str, paths: list[str]) -> Record:
        ids = [by_path[p]["memory_id"] for p in paths]
        return {"reason": reason, "memory_ids": ids, "paths": paths}

    for item in records:
        key = item["path"]
        normalized = " ".join(item["content"].casefold().split())
        if normalized in exact:
            results.append(candidate("duplicate", [exact[normalized], key]))
        else:
            exact[normalized] = key
            words = set(re.findall(r"\w{3,}", normalized))
            overlap: dict[str, int] = defaultdict(int)
            for word in sorted(words):
                for other in terms[word]:
                    overlap[other] += 1
                if len(terms[word]) < 16:
                    terms[word].add(key)
            if overlap and max(overlap.values()) >= 2:
                closest = max(sorted(overlap), key=overlap.__getitem__)
                results.append(
                    candidate(
                        "review_for_contradiction_or_consolidation", [closest, key]
                    )
                )
        if datetime.fromisoformat(item["updated"]) < cutoff:
            results.append(candidate("possibly_stale", [key]))
        if len(results) >= _MAX_CANDIDATES:
            break
    return results[:_MAX_CANDIDATES]


class MemoryStore:
    """Memories as readable notes. Removal leaves a content-free tombstone in Deleted/."""

    def __init__(self, vault: Vault, *, assign_ids: bool = True) -> None:
        self._vault = vault
        # Restricted clients may create new records but never modify unrelated
        # notes while scanning, even under the write lock or on a negative lookup.
        self._assign_ids = assign_ids

    # -- reading ------------------------------------------------------------ #

    def _walk(self) -> tuple[list[str], int, int]:
        """Every .md vault path under the root, listed one folder at a time so
        depth is unbounded while the total stays within MAX_LIST_ENTRIES, the
        entry count, and how many folders were gone when opened or changed
        while read (a rename then may be listed under neither name)."""
        files: list[str] = []
        count = vanished = 0
        pending = [MEMORY_ROOT]
        while pending:
            folder = pending.pop()
            try:
                entries, raced = self._vault.list_directory_raced(folder)
            except VaultError as exc:
                if exc.code != "not_found":
                    raise
                # A missing root just means no memories yet; any other folder
                # was renamed or removed since its parent was listed.
                vanished += folder != MEMORY_ROOT
                continue
            vanished += raced
            count += len(entries)
            if count > vault_module.MAX_LIST_ENTRIES:
                raise VaultError(
                    "too_large",
                    f"Memory folder exceeds {vault_module.MAX_LIST_ENTRIES} entries",
                )
            for entry in entries:
                if entry["type"] == "directory":
                    pending.append(entry["path"])
                elif entry["name"].lower().endswith(".md"):
                    files.append(entry["path"])
        return sorted(files), count, vanished

    def _scan(self) -> _Inventory:
        """An inventory for the scanning tools, read without a lock so readers
        never starve writers: every write is a rename, so each file is read
        whole. It takes the write lock (not reentrant; writers call _inventory
        directly under it) and scans again only to stamp notes that lack a
        memory_id, or to confirm what a rename racing the scan can fake: a note
        or folder listed but gone when read (the walk lists before it reads),
        or a duplicate_id (seen under both names when Vault.move has to fall
        back to link then unlink)."""
        inv = self._inventory(stamp=False)
        if (
            not inv.unstamped
            and not inv.vanished
            and not any(i["reason"] == "duplicate_id" for i in inv.issues)
        ):
            return inv
        return self._locked_inventory()

    def _locked_inventory(self) -> _Inventory:
        with self._vault.memory_write_lock():
            return self._inventory()

    def _inventory(self, *, stamp: bool = True) -> _Inventory:
        """Parse every note under the caller's lock (the write lock to stamp).
        A note without memory_id gets a fresh one, up to _MAX_STAMPS a call; the
        rest, and notes that changed since the read, are non-blocking pending_id
        issues. Two or more files storing one memory_id are a blocking
        duplicate_id; an issue naming a memory_id blocks that ID (not listed,
        not addressable by ID) unless it is a duplicate_title."""
        inv = _Inventory(remaining_bytes=None if self._assign_ids else _MAX_SCAN_BYTES)
        files, inv.entries, inv.vanished = self._walk()
        groups: dict[str, list[_Note]] = defaultdict(list)
        stamped = pending = 0
        for path in files:
            rel = path.split("/", _ROOT_DEPTH)[-1]
            try:
                found = self._vault.read_text(path)
            except VaultError as exc:
                if exc.code == "not_found":  # renamed or removed since listed
                    inv.vanished += 1
                else:
                    inv.issues.append(_issue(rel, exc.code, None))
                continue
            inv.reserve(found.size)
            if _is_folder_note(rel, found.text):
                inv.hold(rel, None, found.sha256, reported=False)
                continue
            try:
                note = _parse(rel, found.text, found.sha256, found.modified)
            except _Malformed as exc:
                inv.issues.append(
                    _issue(rel, "malformed", exc.memory_id, project=exc.project)
                )
                inv.hold(rel, exc.memory_id, found.sha256, exc.project)
                continue
            except _Unparsed:
                inv.issues.append(_issue(rel, "unparsed_frontmatter", None))
                inv.hold(rel, None, found.sha256)
                continue
            if _in_deleted(rel) and not note.record["deleted"]:
                inv.issues.append(_issue(rel, "foreign_file", None))
                continue
            if note.record["memory_id"] is None:
                if not self._assign_ids:
                    owner = note.record["project"]
                    inv.issues.append(
                        _issue(
                            rel,
                            "pending_id",
                            None,
                            project=owner,
                            detail="Run list_memories on the full server to assign IDs",
                        )
                    )
                    inv.hold(rel, None, found.sha256, owner)
                    continue
                if not stamp:
                    inv.unstamped += 1
                    continue
                fresh = None if stamped >= _MAX_STAMPS else self._stamp(path, note)
                if fresh is None:
                    pending += 1
                    inv.issues.append(
                        _issue(
                            rel,
                            "pending_id",
                            None,
                            detail=(
                                "too many notes to add IDs to in one call; call again"
                                if stamped >= _MAX_STAMPS
                                else "changed while its memory_id was being added; "
                                "call again"
                            ),
                        )
                    )
                    inv.hold(rel, None, found.sha256)
                    continue
                stamped += 1
                note = fresh
            inv.by_path[rel] = note
            record = note.record
            inv.hold(
                rel,
                record["memory_id"],
                record["sha256"],
                record["project"],
                addressable=True,
            )
            groups[record["memory_id"]].append(note)
        if stamped or pending:
            logger.info("memory IDs stamped: %d, pending: %d", stamped, pending)
        for mid, group in groups.items():
            if len(group) == 1:
                inv.by_id[mid] = group[0]
                continue
            inv.copies[mid] = group
            listed = _files(group)
            owners = [n.record["project"] for n in group]
            inv.issues.extend(
                _issue(
                    n.record["path"],
                    "duplicate_id",
                    mid,
                    listed,
                    project=n.record["project"],
                    file_projects=owners,
                )
                for n in group
            )
        for holders in inv.titles.values():
            reported = [h for h in holders if h["reported"]]
            if len(reported) > 1:
                paths = [h["path"] for h in reported]
                owners = [h["project"] for h in reported]
                inv.issues.extend(
                    _issue(
                        h["path"],
                        "duplicate_title",
                        h["memory_id"],
                        paths,
                        blocking=False,
                        project=h["project"],
                        file_projects=owners,
                    )
                    for h in reported
                )
        inv.issues.sort(key=lambda i: (i["file"], i["reason"]))
        inv.blocked = {i["memory_id"] for i in inv.issues if i["blocking"]}
        for issue in inv.issues:
            if issue["blocking"]:
                scopes = inv.blocked_in.setdefault(issue["memory_id"], set())
                scopes.add(issue["_project"])
        for mid in inv.blocked:
            inv.by_id.pop(mid, None)
        return inv

    def _stamp(self, path: str, note: _Note) -> _Note | None:
        """Give a note its memory_id, keeping the user's lines and its updated time.
        None when the note changed since it was read (or cannot be written)."""
        old = note.record
        try:
            text = self._render(
                uuid4().hex,
                old["project"],
                note.kept,
                old["content"],
                updated=old["updated"],
            )
            result = self._vault.write_file(path, text, expected_sha256=old["sha256"])
        except (VaultError, OSError) as exc:
            code = exc.code if isinstance(exc, VaultError) else type(exc).__name__
            logger.debug("memory ID not stamped on %s (%s)", old["path"], code)
            return None
        rel = result["path"].split("/", _ROOT_DEPTH)[-1]
        return _parse(rel, text, result["sha256"], result["modified"])

    def _rel(self, path: str) -> str:
        """The root-relative path Vault resolves a caller's path to: the exact name,
        else the one NFC-equal entry (several are invalid_path). Callers then look
        it up exactly, so a case variant never selects a different file."""
        if not isinstance(path, str) or not path:
            raise ValueError("path must be a note path relative to Agents/Memories/")
        found = self._vault.stat(f"{MEMORY_ROOT}/{path}")
        return str(found["path"]).split("/", _ROOT_DEPTH)[-1]

    @staticmethod
    def _at(inv: _Inventory, rel: str) -> _Note | None:
        """Vault's rule on the inventory: the exact path, else the one path equal
        under NFC (several are ambiguous). Case variants never match."""
        note = inv.by_path.get(rel)
        if note is not None:
            return note
        wanted = unicodedata.normalize("NFC", rel)
        matches = [
            n
            for k, n in inv.by_path.items()
            if unicodedata.normalize("NFC", k) == wanted
        ]
        if len(matches) > 1:
            raise VaultError(
                "invalid_path", "ambiguous path under Unicode normalization"
            )
        return matches[0] if matches else None

    def _find(
        self,
        inv: _Inventory,
        memory_id: str | None,
        path: str | None,
        key: str | None,
        *,
        allow_deleted: bool = False,
    ) -> _Note:
        """Address a note by exactly one of memory_id or path. A deletion
        marker is found only with allow_deleted (callers allow it by path)."""
        if (memory_id is None) == (path is None):
            raise ValueError("Name the memory by exactly one of memory_id or path")
        if memory_id is not None:
            if not isinstance(memory_id, str) or not _ID.fullmatch(memory_id):
                raise ValueError("Invalid memory ID")
            if memory_id in inv.blocked:
                if not inv.blocked_in[memory_id] & {None, key}:
                    # Another project's ID: as unknown as a missing one.
                    raise VaultError("not_found", "Memory not found")
                if not self._assign_ids:
                    raise VaultError(
                        "conflict", "Resolve this memory on the full server"
                    )
                copies = inv.copies.get(memory_id)
                shown = (
                    _scoped_files(
                        _files(copies), [n.record["project"] for n in copies], key
                    )
                    if copies
                    else {}
                )
                raise VaultError(
                    "conflict",
                    "Resolve the issue for this memory first"
                    + ("; address each copy by path" if copies else " in Obsidian"),
                    **shown,
                )
            note = inv.by_id.get(memory_id)
        else:
            try:
                rel = self._rel(str(path))
            except VaultError as exc:
                if exc.code != "not_found":
                    raise
                # The same answer as another project's note: no oracle.
                raise VaultError("not_found", "Memory not found") from None
            note = self._at(inv, rel)
        if (
            note is None
            or (note.record["deleted"] and not allow_deleted)
            or note.record["project"] not in (None, key)
        ):
            raise VaultError("not_found", "Memory not found")
        return note

    def _writable(
        self,
        inv: _Inventory,
        memory_id: str | None,
        path: str | None,
        project: str | None,
        *,
        allow_deleted: bool = False,
    ) -> _Note:
        key = _project(project)
        note = self._find(inv, memory_id, path, key, allow_deleted=path is not None)
        if path is not None and note.record["memory_id"] not in inv.copies:
            # Path addressing exists only to resolve a duplicate_id; a lone
            # note or marker is never written by path (no tombstone from a path).
            raise VaultError(
                "conflict",
                "This note is no longer a duplicate copy; refresh and use memory_id",
            )
        if note.record["deleted"] and not allow_deleted:
            raise VaultError("not_found", "Memory not found")
        if note.record["project"] != key:
            raise ValueError("Write global memories without a project")
        if (
            not self._assign_ids
            and len(note.record.get("content") or "") > _MAX_CONTENT
        ):
            raise VaultError("too_large", "Review oversized notes in Obsidian")
        return note

    @staticmethod
    def _revision(note: _Note, revision: str) -> None:
        if revision != note.record["sha256"]:
            raise VaultError(
                "conflict",
                "Refresh memory before editing",
                current_sha256=note.record["sha256"],
            )

    def _checked(
        self,
        inv: _Inventory,
        memory_id: str | None,
        path: str | None,
        project: str | None,
        revision: str,
    ) -> _Note:
        note = self._writable(inv, memory_id, path, project)
        self._revision(note, revision)
        return note

    @staticmethod
    def _matching(
        inv: _Inventory,
        project: str | None,
        include_deleted: bool,
        tag: str | None,
        category: str | None,
        folder: str | None = None,
    ) -> list[_Note]:
        """Listed notes in the scope (global plus the project's) passing the filters."""
        key = _project(project)
        wanted_tag = None
        if tag is not None:
            if not isinstance(tag, str) or not tag.strip().removeprefix("#"):
                raise ValueError("tag must be a tag name")
            wanted_tag = tag.strip().removeprefix("#").casefold()
        if category is not None and (
            not isinstance(category, str) or not category.strip()
        ):
            raise ValueError("category must be nonblank text")
        prefix = None
        if folder is not None:
            trimmed = folder.rstrip("/") if isinstance(folder, str) else ""
            _folder(trimmed or None)
            prefix = _fold(trimmed) + "/" if trimmed else None
        notes = []
        for note in inv.listed():
            r = note.record
            if (
                r["project"] not in (None, key)
                or (r["deleted"] and not include_deleted)
                or (prefix is not None and not _fold(r["path"]).startswith(prefix))
            ):
                continue
            if wanted_tag is not None and not any(
                t.casefold() == wanted_tag or t.casefold().startswith(wanted_tag + "/")
                for t in r["tags"]
            ):
                continue
            if category is not None and not any(
                _category_key(c) == _category_key(category) for c in r["categories"]
            ):
                continue
            notes.append(note)
        return notes

    def _page(
        self,
        records: list[Record],
        inv: _Inventory,
        project: str | None,
        offset: int,
        limit: int,
    ) -> Record:
        """One page of the caller's view; the snapshot covers that view only."""
        issues = _in_scope(inv.issues, _project(project), summary=not self._assign_ids)
        revisions = [(r["memory_id"], r["sha256"], r["path"]) for r in records]
        return {
            "snapshot_sha256": sha256(
                json.dumps([revisions, issues], sort_keys=True).encode()
            ).hexdigest(),
            "memories": records[offset : offset + limit],
            "total": len(records),
            "issues": issues,
        }

    def recall(
        self,
        query: str,
        project: str | None = None,
        limit: int = 4,
        max_chars: int = 3600,
    ) -> Record:
        """Rank only live, visible, unblocked records. Never assign missing IDs."""
        key = _project(project)
        terms = recall.terms(query, limit, max_chars)
        if not terms:
            return {"memories": [], "total": 0, "issues": {}}
        inv = MemoryStore(self._vault, assign_ids=False)._scan()
        records = (n.record for n in self._matching(inv, key, False, None, None))
        matches, total = recall.rank(records, terms, limit, max_chars)
        # Count visible issues without expanding file lists or exposing paths.
        counts = Counter(
            i["reason"] for i in inv.issues if i["_project"] in (None, key)
        )
        return {"memories": matches, "total": total, "issues": dict(counts)}

    def search(
        self,
        query: str = "",
        project: str | None = None,
        include_deleted: bool = False,
        offset: int = 0,
        limit: int = 50,
        tag: str | None = None,
        category: str | None = None,
    ) -> Record:
        if offset < 0 or not 1 <= limit <= 100:
            raise ValueError("offset must be nonnegative and limit between 1 and 100")
        needle = query.strip().casefold()
        inv = self._scan()
        records = [
            n.record
            for n in self._matching(inv, project, include_deleted, tag, category)
            if needle in n.record["title"].casefold()
            or needle in (n.record["content"] or "").casefold()
        ]
        records.sort(key=lambda r: r["path"])
        records.sort(key=lambda r: datetime.fromisoformat(r["updated"]), reverse=True)
        return self._page(records, inv, project, offset, limit)

    def index(
        self,
        query: str = "",
        project: str | None = None,
        include_deleted: bool = False,
        offset: int = 0,
        limit: int = 100,
        tag: str | None = None,
        category: str | None = None,
        folder: str | None = None,
    ) -> Record:
        """Metadata without content, by path: the cheap check before writing."""
        if offset < 0 or not 1 <= limit <= _MAX_INDEX:
            raise ValueError(
                f"offset must be nonnegative and limit between 1 and {_MAX_INDEX}"
            )
        needle = query.strip().casefold()
        inv = self._scan()
        records = [
            {
                **{k: v for k, v in n.record.items() if k != "content"},
                "size": n.size,
            }
            for n in self._matching(
                inv, project, include_deleted, tag, category, folder
            )
            if needle in n.record["title"].casefold()
        ]
        records.sort(key=lambda r: r["path"])
        return self._page(records, inv, project, offset, limit)

    def get(
        self,
        memory_id: str | None = None,
        project: str | None = None,
        path: str | None = None,
    ) -> Record:
        key = _project(project)
        deleted = path is not None
        try:
            return self._find(
                self._scan(), memory_id, path, key, allow_deleted=deleted
            ).record
        except VaultError as error:
            if error.code not in ("not_found", "conflict"):
                raise
        # A miss or a blocked ID may be a rename caught half done (Vault.move
        # links, then unlinks): agents read not_found by ID as deleted, so a
        # negative answer is only given from a locked view.
        return self._find(
            self._locked_inventory(), memory_id, path, key, allow_deleted=deleted
        ).record

    # -- writing ------------------------------------------------------------ #

    def _render(
        self,
        mid: str,
        project: str | None,
        kept: list[str],
        content: str | None,
        *,
        updated: str | None = None,
        tags: list[str] | None = None,
        categories: list[str] | None = None,
    ) -> str:
        """Block YAML properties (ours first, then the user's verbatim) and the body.
        Tags or categories given replace the user's lines for them as block lists
        (an empty list removes them). A tombstone (content None) keeps nothing but
        our properties."""
        now = updated or datetime.now(UTC).isoformat(timespec="microseconds")
        lines = [f"memory_id: {_yaml(mid)}"]
        lines.append(f"memory_scope: {'project' if project else 'global'}")
        if project:
            lines.append(f"memory_project: {_yaml(project)}")
        lines.append(f"memory_updated: {now}")  # an ISO timestamp, a date to YAML
        if content is None:
            lines.append("memory_deleted: true")
        else:
            for name, values in zip(_LISTS, (tags, categories), strict=True):
                if values is not None:
                    kept = _without(kept, name)
                    lines.extend(_block(name, values))
            lines.extend(kept)
        text = "---\n" + "\n".join(lines) + "\n---\n" + (content or "")
        if len(text.encode()) > self._vault.max_file_bytes:
            raise VaultError("too_large", "Serialized memory exceeds vault file limit")
        return text

    @staticmethod
    def _title_free(
        inv: _Inventory, title: str, key: str | None, own: str | None = None
    ) -> None:
        """Titles are unique outside Deleted/ (case and Unicode form ignored), so a
        [[link]] names one note. A taken one names its memory only when the
        caller could update it (a valid record, unblocked, global or the
        caller's project); otherwise nothing about it leaks."""
        holders = [h for h in inv.titles.get(_fold(title), []) if h["path"] != own]
        if not holders:
            return
        for h in holders:
            if (
                h["addressable"]
                and h["memory_id"] not in inv.blocked
                and h["project"] in (None, key)
            ):
                raise VaultError(
                    "already_exists",
                    "A memory with this title exists; update it instead",
                    addressable=True,
                    memory_id=h["memory_id"],
                    path=h["path"],
                    sha256=h["sha256"],
                )
        raise VaultError(
            "already_exists",
            "This title is taken; choose a different title",
            addressable=False,
        )

    def _record(self, result: Record, text: str) -> Record:
        rel = result["path"].split("/", _ROOT_DEPTH)[-1]
        return _parse(rel, text, result["sha256"], result["modified"]).record

    def _rewrite(
        self,
        inv: _Inventory,
        note: _Note,
        content: str | None,
        title: str | None,
        tags: list[str] | None = None,
        categories: list[str] | None = None,
    ) -> tuple[Record, bool | None]:
        """Write at the note's revision, then rename for a new title or move a
        tombstone to Deleted/.

        Returns the record and whether the rename or move happened (None when
        none was needed). Once the write succeeded, a failed rename or move
        leaves the note where it is and is reported, never raised: the change
        is committed and a retry would find a new revision.
        """
        old = note.record
        mid = old["memory_id"]
        path = f"{MEMORY_ROOT}/{old['path']}"
        text = self._render(
            mid, old["project"], note.kept, content, tags=tags, categories=categories
        )
        if not self._assign_ids:
            inv.reserve(len(text.encode()) - note.size)
        result = self._vault.write_file(path, text, expected_sha256=old["sha256"])
        relocate = (
            not _in_deleted(old["path"])
            if content is None
            else title is not None and title != old["title"]
        )
        if not relocate:
            return self._record(result, text), None
        try:
            folder = result["path"].rsplit("/", 1)[0]
            target = (
                f"{MEMORY_ROOT}/{_DELETED}/{mid}.md"
                if content is None
                else f"{folder}/{title}.md"
            )
            if target != result["path"]:
                result = {**result, "path": self._vault.move(path, target)["path"]}
        except (VaultError, OSError) as exc:
            code = exc.code if isinstance(exc, VaultError) else type(exc).__name__
            logger.warning("memory written but not moved or renamed (%s)", code)
            return self._record(result, text), False
        return self._record(result, text), True

    @staticmethod
    def _keep_last_marker(inv: _Inventory, note: _Note) -> None:
        """The last deletion marker of a deleted ID is never trashed while a
        copy remains, so a deleted ID never comes back."""
        others = [n for n in inv.copies[note.record["memory_id"]] if n is not note]
        if note.record["deleted"] and not any(n.record["deleted"] for n in others):
            raise VaultError(
                "conflict",
                "This deletion marker keeps the ID deleted; remove the other copies",
                **_scoped_files(
                    _files(others),
                    [n.record["project"] for n in others],
                    note.record["project"],
                ),
            )

    def _remove_copy(self, note: _Note) -> Record:
        """Trash one file of a duplicate_id. The ID lives on in the other copies,
        so no tombstone is written."""
        mid = note.record["memory_id"]
        path = f"{MEMORY_ROOT}/{note.record['path']}"
        if self._vault.read_text(path).sha256 != note.record["sha256"]:
            raise VaultError("conflict", "Refresh memory before editing")
        trashed = self._vault.delete(path)
        return {
            "memory_id": mid,
            "path": note.record["path"],
            "copy_removed": True,
            "trash_path": trashed["trash_path"],
        }

    def add(
        self,
        content: str,
        scope: str,
        project: str | None = None,
        title: str | None = None,
        folder: str | None = None,
        tags: list[str] | None = None,
        categories: list[str] | None = None,
    ) -> Record:
        key = _project(project)
        if scope != ("project" if key else "global"):
            raise ValueError(
                "Use global without a project, or project with a project key"
            )
        body = _content(content)
        name = _title(title, body)
        parent = _folder(folder)
        new_tags, new_categories = _tags(tags) or [], _categories(categories) or []
        with self._vault.memory_write_lock():
            inv = self._inventory()
            if inv.entries + self._new_entries(parent) > vault_module.MAX_LIST_ENTRIES:
                raise VaultError("too_large", "Memory directory at capacity")
            self._title_free(inv, name, key)
            text = self._render(
                uuid4().hex, key, [], body, tags=new_tags, categories=new_categories
            )
            if not self._assign_ids:
                inv.reserve(len(text.encode()))
            result = self._vault.create_file(f"{parent}/{name}.md", text)
            return self._record(result, text)

    def _new_entries(self, parent: str) -> int:
        """Listing entries a new note in parent adds: the note, plus for each
        missing folder its entry and the Waypoint folder note the vault seeds
        (the root itself is not listed, only its folder note)."""
        added = 1
        folder = parent
        while True:
            try:
                self._vault.stat(folder)
            except VaultError as exc:
                if exc.code != "not_found":
                    raise
            else:
                return added
            added += 1 if folder == MEMORY_ROOT else 2
            if folder == MEMORY_ROOT:
                return added
            folder = folder.rsplit("/", 1)[0]

    def update(
        self,
        memory_id: str | None,
        content: str,
        expected_sha256: str,
        project: str | None = None,
        title: str | None = None,
        path: str | None = None,
        tags: list[str] | None = None,
        categories: list[str] | None = None,
    ) -> Record:
        body = _content(content)
        name = None if title is None else _title(title, body)
        new_tags, new_categories = _tags(tags), _categories(categories)
        with self._vault.memory_write_lock():
            inv = self._inventory()
            note = self._checked(inv, memory_id, path, project, expected_sha256)
            if name is not None and name != note.record["title"]:
                self._title_free(
                    inv, name, note.record["project"], own=note.record["path"]
                )
            record, renamed = self._rewrite(
                inv, note, body, name, new_tags, new_categories
            )
        return record if renamed is None else {**record, "renamed": renamed}

    def remove(
        self,
        memory_id: str | None,
        expected_sha256: str,
        project: str | None = None,
        path: str | None = None,
    ) -> Record:
        with self._vault.memory_write_lock():
            inv = self._inventory()
            note = self._writable(
                inv, memory_id, path, project, allow_deleted=path is not None
            )
            if path is not None:  # _writable allows only duplicate copies
                self._keep_last_marker(inv, note)
                self._revision(note, expected_sha256)
                return self._remove_copy(note)
            self._revision(note, expected_sha256)
            record, moved = self._rewrite(inv, note, None, None)
        return {**record, "moved": moved is not False}

    def optimize(
        self,
        project: str | None = None,
        changes: list[Record] | None = None,
        apply: bool = False,
        preview_sha256: str | None = None,
    ) -> Record:
        """Review one scope. The digest binds approval to ordered edits and revisions."""
        key = _project(project)
        if changes is None and not apply:
            inv = self._scan()
            records = sorted(
                (
                    n.record
                    for n in inv.listed()
                    if n.record["project"] == key and not n.record["deleted"]
                ),
                key=lambda r: datetime.fromisoformat(r["updated"]),
                reverse=True,
            )
            return {
                "candidates": _candidates(records),
                "issues": _in_scope(inv.issues, key, summary=not self._assign_ids),
            }
        if not changes or len(changes) > 100:
            raise ValueError("Supply 1 to 100 proposed changes")
        with self._vault.memory_write_lock():
            inv = self._inventory()
            notes: dict[str, _Note] = {}
            preview = []
            for change in changes:
                if set(change) != {"memory_id", "expected_sha256", "content"}:
                    raise ValueError(
                        "Each change needs memory_id, expected_sha256 and content "
                        "(null to remove)"
                    )
                note = self._checked(
                    inv, change["memory_id"], None, project, change["expected_sha256"]
                )
                if note.record["memory_id"] in inv.copies:
                    raise ValueError(
                        "Resolve duplicate_id copies with update_memory/remove_memory"
                    )
                where = note.record["path"]
                if where in notes:
                    raise ValueError("Only one change per memory")
                notes[where] = note
                after = change["content"]
                if after is not None:
                    _content(after)
                self._render(note.record["memory_id"], key, note.kept, after)
                preview.append({"before": note.record, "after": after})
            # A failed consolidation must not remove the only copy of its source.
            preview.sort(key=lambda edit: edit["after"] is None)
            digest = sha256(json.dumps(preview, sort_keys=True).encode()).hexdigest()
            if not apply:
                return {"preview": preview, "preview_sha256": digest, "applied": False}
            if digest != preview_sha256:
                raise ValueError("Apply requires the matching preview_sha256")
            applied = []
            for edit in preview:
                where = edit["before"]["path"]
                try:
                    applied.append(
                        self._rewrite(inv, notes[where], edit["after"], None)[0]
                    )
                except (VaultError, OSError) as exc:
                    raise VaultError(
                        "conflict",
                        "Apply interrupted; refresh before retrying",
                        applied_ids=[m["memory_id"] for m in applied],
                        applied_paths=[m["path"] for m in applied],
                    ) from exc
            return {"applied": True, "memories": applied}
