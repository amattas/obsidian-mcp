"""Shared Markdown memories (DECISIONS.md 19). All filesystem access goes through a
confined, memory-only Vault.

Any `.md` note under `Agents/Memories/`, at any depth, is a memory whose title is
its filename stem. Identity is the `memory_id` property (a random UUID), so a
rename or move in Obsidian keeps it. A note without one is unadopted: it has no
ID and is addressed by path until an agent adopts it with a write. The server
never guesses identity; agents resolve issues through the tools. Our other
properties are namespaced (`memory_scope`, ...) so they never collide with the
user's own.
"""

import json
import logging
import re
import unicodedata
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from typing import Any
from uuid import uuid4

from . import vault as vault_module
from .vault import MEMORY_ROOT, Vault, VaultError

_ID = re.compile("[0-9a-f]{32}")
_MAX_CONTENT = 16000
_MAX_CANDIDATES = 100
_MAX_TITLE_BYTES = 200
_MAX_SUFFIX = 1000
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
# Plain YAML scalars that a YAML reader (Obsidian) would not read back as text.
_NOT_TEXT = re.compile(
    r"[0-9][0-9.e+-]*|true|false|null|yes|no|on|off|~", re.IGNORECASE
)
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
    return json.dumps(value) if _NOT_TEXT.fullmatch(value) else value


def _split(text: str) -> tuple[list[str] | None, str]:
    """Frontmatter lines (None without a closed block) and the body."""
    text = text.replace("\r\n", "\n")
    lines = text.split("\n")
    if lines[0] != "---" or "---" not in lines[1:]:
        return None, text
    end = lines.index("---", 1)
    return lines[1:end], "\n".join(lines[end + 1 :])


def _names(lines: list[str]) -> set[str]:
    """Top-level property names in a block."""
    names = set()
    for line in lines:
        if line.strip() and line[0] not in " \t-":
            match = _PROPERTY.fullmatch(line)
            if match is not None:
                names.add(match[1])
    return names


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
            match = _PROPERTY.fullmatch(line)
            in_ours = match is not None and match[1] in ours_names
            if match is None or not in_ours:
                kept.append(line)
                continue
            key = _LEGACY.get(match[1], match[1]) if legacy else match[1]
            if key in ours:
                raise ValueError("Invalid memory metadata")
            ours[key] = _scalar(match[2] or "")
    return ours, kept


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
        match = _PROPERTY.fullmatch(line)
        if match is not None and match[1] == "memory_id":
            try:
                value = _scalar(match[2] or "")
            except ValueError:
                return None
            return value if isinstance(value, str) and _ID.fullmatch(value) else None
    return None


class _Malformed(ValueError):
    def __init__(self, memory_id: str | None) -> None:
        super().__init__("Invalid memory metadata")
        self.memory_id = memory_id


@dataclass(frozen=True, slots=True)
class _Note:
    record: Record
    kept: list[str]  # the user's own frontmatter lines


def _parse(rel: str, text: str, revision: str, modified: str) -> _Note:
    """Read one note. Missing properties take defaults (a note without memory_id
    is an unadopted global memory updated at its mtime); present ones must be
    valid."""
    lines, body = _split(text)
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
        raise _Malformed(mid or _stated_id(lines or [])) from exc
    return _Note(
        {
            "memory_id": mid,
            "adopted": mid is not None,
            "scope": "project" if project else "global",
            "project": project,
            "updated": updated,
            "deleted": deleted,
            "title": rel.rsplit("/", 1)[-1][:-3],
            "path": rel,
            "content": None if deleted else body,
            "sha256": revision,
        },
        kept,
    )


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
    file: str, reason: str, memory_id: str | None, files: list[Record] | None = None
) -> Record:
    issue: Record = {
        "file": file,
        "reason": reason,
        "memory_id": memory_id,
        "blocking": memory_id is not None,
    }
    if files is not None:
        issue["files"] = files
    return issue


@dataclass(slots=True)
class _Inventory:
    by_path: dict[str, _Note] = field(default_factory=dict)  # every usable note
    by_id: dict[str, _Note] = field(default_factory=dict)  # unique adopted notes
    copies: dict[str, list[_Note]] = field(default_factory=dict)  # duplicate_id
    blocked: set[str] = field(default_factory=set)
    issues: list[Record] = field(default_factory=list)
    entries: int = 0

    def listed(self) -> list[Record]:
        """Records search returns: unique adopted ones and unadopted notes."""
        return [
            n.record
            for n in self.by_path.values()
            if n.record["memory_id"] is None
            or n.record["memory_id"] not in self.blocked
        ]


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

    def __init__(self, vault: Vault) -> None:
        self._vault = vault

    # -- reading ------------------------------------------------------------ #

    def _walk(self) -> tuple[list[str], int]:
        """Every .md vault path under the root, listed one folder at a time so
        depth is unbounded while the total stays within MAX_LIST_ENTRIES."""
        files: list[str] = []
        count = 0
        pending = [MEMORY_ROOT]
        while pending:
            try:
                entries = self._vault.list_directory(pending.pop())
            except VaultError as exc:
                if exc.code == "not_found":  # removed since its parent was listed
                    continue
                raise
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
        return sorted(files), count

    def _inventory(self) -> _Inventory:
        """Parse every note. A note without memory_id is unadopted and only
        addressable by path. Two or more files storing one memory_id are a
        blocking duplicate_id; an issue naming a memory_id blocks that ID (not
        listed, not addressable by ID); other issues never block."""
        inv = _Inventory()
        files, inv.entries = self._walk()
        groups: dict[str, list[_Note]] = defaultdict(list)
        for path in files:
            rel = path.split("/", _ROOT_DEPTH)[-1]
            try:
                found = self._vault.read_text(path)
            except VaultError as exc:
                if exc.code != "not_found":
                    inv.issues.append(_issue(rel, exc.code, None))
                continue
            if _is_folder_note(rel, found.text):
                continue
            try:
                note = _parse(rel, found.text, found.sha256, found.modified)
            except _Malformed as exc:
                inv.issues.append(_issue(rel, "malformed", exc.memory_id))
                continue
            if _in_deleted(rel) and not note.record["deleted"]:
                inv.issues.append(_issue(rel, "foreign_file", None))
                continue
            inv.by_path[rel] = note
            if note.record["memory_id"] is not None:
                groups[note.record["memory_id"]].append(note)
        for mid, group in groups.items():
            if len(group) == 1:
                inv.by_id[mid] = group[0]
                continue
            inv.copies[mid] = group
            listed = _files(group)
            inv.issues.extend(
                _issue(n.record["path"], "duplicate_id", mid, listed) for n in group
            )
        inv.issues.sort(key=lambda i: (i["file"], i["reason"]))
        inv.blocked = {i["memory_id"] for i in inv.issues if i["blocking"]}
        for mid in inv.blocked:
            inv.by_id.pop(mid, None)
        return inv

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
                copies = inv.copies.get(memory_id)
                raise VaultError(
                    "conflict",
                    "Resolve the issue for this memory first"
                    + ("; address each copy by path" if copies else " in Obsidian"),
                    **({"files": _files(copies)} if copies else {}),
                )
            note = inv.by_id.get(memory_id)
        else:
            note = self._at(inv, self._rel(str(path)))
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
        note = self._find(inv, memory_id, path, key, allow_deleted=allow_deleted)
        if note.record["project"] != key:
            raise ValueError("Write global memories without a project")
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

    def search(
        self,
        query: str = "",
        project: str | None = None,
        include_deleted: bool = False,
        offset: int = 0,
        limit: int = 50,
    ) -> Record:
        if offset < 0 or not 1 <= limit <= 100:
            raise ValueError("offset must be nonnegative and limit between 1 and 100")
        key = _project(project)
        needle = query.strip().casefold()
        inv = self._inventory()
        records = [
            r
            for r in inv.listed()
            if r["project"] in (None, key)
            and (include_deleted or not r["deleted"])
            and (
                needle in r["title"].casefold()
                or needle in (r["content"] or "").casefold()
            )
        ]
        records.sort(key=lambda r: r["path"])
        records.sort(key=lambda r: datetime.fromisoformat(r["updated"]), reverse=True)
        revisions = [(r["memory_id"], r["sha256"], r["path"]) for r in records]
        return {
            "snapshot_sha256": sha256(
                json.dumps([revisions, inv.issues], sort_keys=True).encode()
            ).hexdigest(),
            "memories": records[offset : offset + limit],
            "total": len(records),
            "issues": inv.issues,
        }

    def get(
        self,
        memory_id: str | None = None,
        project: str | None = None,
        path: str | None = None,
    ) -> Record:
        inv = self._inventory()
        key = _project(project)
        return self._find(
            inv, memory_id, path, key, allow_deleted=path is not None
        ).record

    # -- writing ------------------------------------------------------------ #

    def _render(
        self, mid: str, project: str | None, kept: list[str], content: str | None
    ) -> str:
        """Block YAML properties (ours first, then the user's verbatim) and the body.
        A tombstone (content None) keeps nothing but our properties."""
        now = datetime.now(UTC).isoformat(timespec="microseconds")
        lines = [f"memory_id: {_yaml(mid)}"]
        lines.append(f"memory_scope: {'project' if project else 'global'}")
        if project:
            lines.append(f"memory_project: {_yaml(project)}")
        lines.append(f"memory_updated: {now}")
        if content is None:
            lines.append("memory_deleted: true")
        else:
            lines.extend(kept)
        text = "---\n" + "\n".join(lines) + "\n---\n" + (content or "")
        if len(text.encode()) > self._vault.max_file_bytes:
            raise VaultError("too_large", "Serialized memory exceeds vault file limit")
        return text

    def _free_path(self, folder: str, title: str, own: str | None = None) -> str:
        """`title.md`, else `title (2).md`, ... in folder, ignoring the note itself."""
        try:
            taken = {_fold(e["name"]) for e in self._vault.list_directory(folder)}
        except VaultError as exc:
            if exc.code != "not_found":
                raise
            taken = set()
        if own is not None:
            taken.discard(_fold(own))
        for n in range(1, _MAX_SUFFIX + 1):
            name = f"{title}.md" if n == 1 else f"{title} ({n}).md"
            if _fold(name) not in taken:
                return f"{folder}/{name}"
        raise VaultError("conflict", "Too many memories with this title in the folder")

    def _record(self, result: Record, text: str) -> Record:
        rel = result["path"].split("/", _ROOT_DEPTH)[-1]
        return _parse(rel, text, result["sha256"], result["modified"]).record

    def _rewrite(
        self, note: _Note, content: str | None, title: str | None
    ) -> tuple[Record, bool | None]:
        """Write at the note's revision, then rename for a new title or move a
        tombstone to Deleted/. Writing an unadopted note adopts it: it gets a
        fresh random memory_id, so a stored ID never depends on a path.

        Returns the record and whether the rename or move happened (None when
        none was needed). Once the write succeeded, a failed rename or move
        leaves the note where it is and is reported, never raised: the change
        is committed and a retry would find a new revision.
        """
        old = note.record
        mid = old["memory_id"] or uuid4().hex
        path = f"{MEMORY_ROOT}/{old['path']}"
        text = self._render(mid, old["project"], note.kept, content)
        result = self._vault.write_file(path, text, expected_sha256=old["sha256"])
        relocate = (
            not _in_deleted(old["path"])
            if content is None
            else title is not None and title != old["title"]
        )
        if not relocate:
            return self._record(result, text), None
        try:
            folder, name = result["path"].rsplit("/", 1)
            target = (
                f"{MEMORY_ROOT}/{_DELETED}/{mid}.md"
                if content is None
                else self._free_path(folder, str(title), own=name)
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
                files=_files(others),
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
    ) -> Record:
        key = _project(project)
        if scope != ("project" if key else "global"):
            raise ValueError(
                "Use global without a project, or project with a project key"
            )
        body = _content(content)
        name = _title(title, body)
        parent = _folder(folder)
        with self._vault.memory_write_lock():
            if self._inventory().entries >= vault_module.MAX_LIST_ENTRIES:
                raise VaultError("too_large", "Memory directory at capacity")
            text = self._render(uuid4().hex, key, [], body)
            result = self._vault.create_file(self._free_path(parent, name), text)
            return self._record(result, text)

    def update(
        self,
        memory_id: str | None,
        content: str,
        expected_sha256: str,
        project: str | None = None,
        title: str | None = None,
        path: str | None = None,
    ) -> Record:
        body = _content(content)
        name = None if title is None else _title(title, body)
        with self._vault.memory_write_lock():
            inv = self._inventory()
            note = self._checked(inv, memory_id, path, project, expected_sha256)
            record, renamed = self._rewrite(note, body, name)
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
            copy = note.record["memory_id"] in inv.copies
            if copy:
                self._keep_last_marker(inv, note)
            elif note.record["deleted"]:
                raise VaultError("not_found", "Memory not found")
            self._revision(note, expected_sha256)
            if copy:
                return self._remove_copy(note)
            record, moved = self._rewrite(note, None, None)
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
            inv = self._inventory()
            records = sorted(
                (r for r in inv.listed() if r["project"] == key and not r["deleted"]),
                key=lambda r: datetime.fromisoformat(r["updated"]),
                reverse=True,
            )
            return {"candidates": _candidates(records), "issues": inv.issues}
        if not changes or len(changes) > 100:
            raise ValueError("Supply 1 to 100 proposed changes")
        with self._vault.memory_write_lock():
            inv = self._inventory()
            notes: dict[str, _Note] = {}
            preview = []
            for change in changes:
                if (
                    not {"expected_sha256", "content"}
                    <= set(change)
                    <= {
                        "memory_id",
                        "path",
                        "expected_sha256",
                        "content",
                    }
                ):
                    raise ValueError(
                        "Each change needs memory_id or path, expected_sha256 and "
                        "content (null to remove)"
                    )
                note = self._checked(
                    inv,
                    change.get("memory_id"),
                    change.get("path"),
                    project,
                    change["expected_sha256"],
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
                self._render(
                    note.record["memory_id"] or "0" * 32, key, note.kept, after
                )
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
                    applied.append(self._rewrite(notes[where], edit["after"], None)[0])
                except (VaultError, OSError) as exc:
                    raise VaultError(
                        "conflict",
                        "Apply interrupted; refresh before retrying",
                        applied_ids=[m["memory_id"] for m in applied],
                        applied_paths=[m["path"] for m in applied],
                    ) from exc
            return {"applied": True, "memories": applied}
