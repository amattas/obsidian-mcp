"""Shared Markdown memories. All filesystem operations go through a confined Vault."""

import json
import re
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from typing import Any
from uuid import uuid4

from . import vault as vault_module
from .vault import MEMORY_ROOT, Vault, VaultError

_ID = re.compile("[0-9a-f]{32}")
_MAX_CONTENT = 16000
_MAX_CANDIDATES = 100
_META_KEYS = {"memory_id", "scope", "project", "updated", "deleted"}
_YAML_LINE = re.compile(r"([a-z_]+):(?: (.*))?")
# The Waypoint plugin keeps an index of the folder in a note named after it,
# marked with one of these (Landmark is its variant that also lists subfolders).
_FOLDER_NOTE = MEMORY_ROOT.rsplit("/", 1)[-1] + ".md"
_WAYPOINT = re.compile(r"%% (?:Begin )?(?:Waypoint|Landmark) %%")
type Record = dict[str, Any]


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


def _path(memory_id: str) -> str:
    if not isinstance(memory_id, str) or not _ID.fullmatch(memory_id):
        raise ValueError("Invalid memory ID")
    return f"{MEMORY_ROOT}/{memory_id}.md"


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


def _frontmatter(lines: list[str]) -> Any:
    """Our one-line JSON form, or the block form Obsidian writes after an edit."""
    if len(lines) == 1 and lines[0].startswith("{"):
        return json.loads(lines[0])
    meta: dict[str, Any] = {}
    for line in lines:
        match = _YAML_LINE.fullmatch(line)
        if match is None or match[1] in meta:
            raise ValueError("Invalid memory metadata")
        meta[match[1]] = _scalar(match[2] or "")
    return meta


def _decode(memory_id: str, text: str, revision: str) -> Record:
    # Accept only the exact metadata schema we write, leaving the Markdown body
    # entirely uninterpreted.
    lines = text.replace("\r\n", "\n").split("\n")
    if lines[0] != "---" or "---" not in lines[1:]:
        raise ValueError("Invalid memory metadata")
    end = lines.index("---", 1)
    meta = _frontmatter(lines[1:end])
    body = "\n".join(lines[end + 1 :])
    if (
        not isinstance(meta, dict)
        or set(meta) != _META_KEYS
        or meta["memory_id"] != memory_id
        or not isinstance(meta["updated"], str)
        or datetime.fromisoformat(meta["updated"]).tzinfo is None
        or not isinstance(meta["deleted"], bool)
        or (meta["deleted"] and body)
        or (meta["project"] is not None and not isinstance(meta["project"], str))
        or _project(meta["project"]) != meta["project"]
        or meta["scope"] != ("project" if meta["project"] else "global")
    ):
        raise ValueError("Invalid memory metadata")
    return {
        **meta,
        "content": None if meta["deleted"] else _content(body),
        "sha256": revision,
    }


def _candidates(records: list[Record]) -> list[Record]:
    """Bound the review list. Shared terms suggest related items, never a verdict."""
    cutoff = datetime.now(UTC) - timedelta(days=180)
    results: list[Record] = []
    exact: dict[str, str] = {}
    terms: dict[str, set[str]] = defaultdict(set)
    for item in records:
        mid = item["memory_id"]
        normalized = " ".join(item["content"].casefold().split())
        if normalized in exact:
            results.append(
                {"reason": "duplicate", "memory_ids": [exact[normalized], mid]}
            )
        else:
            exact[normalized] = mid
            words = set(re.findall(r"\w{3,}", normalized))
            overlap: dict[str, int] = defaultdict(int)
            for word in sorted(words):
                for other in terms[word]:
                    overlap[other] += 1
                if len(terms[word]) < 16:
                    terms[word].add(mid)
            if overlap and max(overlap.values()) >= 2:
                closest = max(sorted(overlap), key=overlap.__getitem__)
                results.append(
                    {
                        "reason": "review_for_contradiction_or_consolidation",
                        "memory_ids": [closest, mid],
                    }
                )
        if datetime.fromisoformat(item["updated"]) < cutoff:
            results.append({"reason": "possibly_stale", "memory_ids": [mid]})
        if len(results) >= _MAX_CANDIDATES:
            break
    return results[:_MAX_CANDIDATES]


def _issue(file: str, reason: str, memory_id: str | None) -> Record:
    return {
        "file": file,
        "reason": reason,
        "memory_id": memory_id,
        "blocking": memory_id is not None,
    }


def _foreign_path(file: str) -> str:
    if (
        not isinstance(file, str)
        or "/" in file
        or "\\" in file
        or file.startswith(".")
        or not file.lower().endswith(".md")
        # Same test as _inventory: a record, its upper-case spelling (the record
        # itself on a case-insensitive filesystem) or a sync copy.
        or _ID.fullmatch(file[:32].lower())
    ):
        raise ValueError("Name one foreign_file listed in search_memories issues")
    return f"{MEMORY_ROOT}/{file}"


class MemoryStore:
    """One Markdown file per stable ID. Removal replaces the body with a tombstone."""

    def __init__(self, vault: Vault) -> None:
        self._vault = vault

    def _serialize(
        self, mid: str, project: str | None, content: str | None
    ) -> tuple[Record, str]:
        meta = {
            "memory_id": mid,
            "scope": "project" if project else "global",
            "project": project,
            "updated": datetime.now(UTC).isoformat(timespec="microseconds"),
            "deleted": content is None,
        }
        text = f"---\n{json.dumps(meta)}\n---\n{content or ''}"
        if len(text.encode()) > self._vault.max_file_bytes:
            raise VaultError("too_large", "Serialized memory exceeds vault file limit")
        return meta, text

    def _save(
        self, mid: str, project: str | None, content: str | None, revision: str | None
    ) -> Record:
        meta, text = self._serialize(mid, project, content)
        path = _path(mid)
        result = (
            self._vault.create_file(path, text)
            if revision is None
            else self._vault.write_file(path, text, expected_sha256=revision)
        )
        return {**meta, "content": content, "sha256": result["sha256"]}

    def add(self, content: str, scope: str, project: str | None = None) -> Record:
        key = _project(project)
        if scope != ("project" if key else "global"):
            raise ValueError(
                "Use global without a project, or project with a project key"
            )
        with self._vault.memory_write_lock():
            if (
                len(self._vault.list_directory(MEMORY_ROOT))
                >= vault_module.MAX_LIST_ENTRIES
            ):
                raise VaultError("too_large", "Memory directory at capacity")
            return self._save(uuid4().hex, key, _content(content), None)

    def import_file(
        self,
        file: str,
        scope: str,
        project: str | None = None,
        expected_sha256: str | None = None,
    ) -> Record:
        """Adopt a foreign file as a new record; without a revision, only preview.

        The record is written before the original moves to the trash, so a
        failure can leave a duplicate to review but never loses the text.
        """
        path = _foreign_path(file)
        key = _project(project)
        if scope != ("project" if key else "global"):
            raise ValueError(
                "Use global without a project, or project with a project key"
            )
        _, issues = self._inventory()
        if not any(i["file"] == file and i["reason"] == "foreign_file" for i in issues):
            raise ValueError("Name one foreign_file listed in search_memories issues")
        if expected_sha256 is None:
            found = self._vault.read_text(path)
            _content(found.text)
            return {
                "file": file,
                "content": found.text,
                "sha256": found.sha256,
                "imported": False,
            }
        with self._vault.memory_write_lock():
            found = self._vault.read_text(path)
            if found.sha256 != expected_sha256:
                raise VaultError(
                    "conflict",
                    "File changed; preview it again before importing",
                    current_sha256=found.sha256,
                )
            if (
                len(self._vault.list_directory(MEMORY_ROOT))
                >= vault_module.MAX_LIST_ENTRIES
            ):
                raise VaultError("too_large", "Memory directory at capacity")
            record = self._save(uuid4().hex, key, _content(found.text), None)
            try:
                moved = self._vault.delete(path)
            except (VaultError, OSError) as exc:
                raise VaultError(
                    "conflict",
                    "Imported, but the original was not moved; delete it in Obsidian",
                    memory_id=record["memory_id"],
                ) from exc
        return {"imported": True, "memory": record, "trash_path": moved["trash_path"]}

    def _read(self, mid: str) -> Record:
        file = self._vault.read_text(_path(mid))
        try:
            return _decode(mid, file.text, file.sha256)
        except (ValueError, RecursionError) as exc:
            raise VaultError(
                "conflict", "Malformed memory; review in Obsidian"
            ) from exc

    def _inventory(self) -> tuple[list[str], list[Record]]:
        """Split the folder into record IDs and issues.

        A blocking issue names the one record it makes unsafe to reconcile or
        edit; a foreign file (hand-written, or made by an Obsidian plugin) is
        reported but never blocks, and import_file can adopt it.
        """
        ids = []
        issues = []
        for entry in self._vault.list_directory(MEMORY_ROOT):
            name = entry["name"]
            if entry["type"] != "file" or not name.lower().endswith(".md"):
                continue
            if _ID.fullmatch(name[:-3]) and name.endswith(".md"):
                ids.append(name[:-3])
            elif name == _FOLDER_NOTE and self._is_waypoint(name):
                continue
            elif _ID.fullmatch(name[:32].lower()):
                issues.append(_issue(name, "sync_copy", name[:32].lower()))
            else:
                issues.append(_issue(name, "foreign_file", None))
        return ids, issues

    def _is_waypoint(self, name: str) -> bool:
        """An expected Waypoint index, not a memory. Any other content in the
        folder note stays a foreign_file so hand-written text is never hidden."""
        try:
            text = self._vault.read_text(f"{MEMORY_ROOT}/{name}").text
        except VaultError:
            return False
        return _WAYPOINT.search(text) is not None

    def _scan(
        self, key: str | None, include_deleted: bool, query: str = ""
    ) -> tuple[list[Record], list[Record]]:
        ids, issues = self._inventory()
        records = []
        for mid in ids:
            try:
                item = self._read(mid)
            except VaultError as exc:
                reason = "malformed" if exc.code == "conflict" else exc.code
                issues.append(_issue(mid + ".md", reason, mid))
                continue
            if item["project"] not in (None, key) or (
                item["deleted"] and not include_deleted
            ):
                continue
            if query.casefold() in (item["content"] or "").casefold():
                records.append(item)
        records.sort(key=lambda r: datetime.fromisoformat(r["updated"]), reverse=True)
        return records, issues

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
        records, issues = self._scan(_project(project), include_deleted, query.strip())
        revisions = [(r["memory_id"], r["sha256"]) for r in records]
        return {
            "snapshot_sha256": sha256(
                json.dumps([revisions, issues], sort_keys=True).encode()
            ).hexdigest(),
            "memories": records[offset : offset + limit],
            "total": len(records),
            "issues": issues,
        }

    def get(self, memory_id: str, project: str | None = None) -> Record:
        key = _project(project)
        item = self._read(memory_id)
        if item["deleted"] or item["project"] not in (None, key):
            raise VaultError("not_found", "Memory not found")
        return item

    def _checked(self, mid: str, project: str | None, revision: str) -> Record:
        item = self.get(mid, project)
        if item["project"] != _project(project):
            raise ValueError("Write global memories without a project")
        if revision != item["sha256"]:
            raise VaultError(
                "conflict",
                "Refresh memory before editing",
                current_sha256=item["sha256"],
            )
        return item

    def _check_copies(self, ids: set[str]) -> None:
        _, issues = self._inventory()
        if any(issue["memory_id"] in ids for issue in issues):
            raise VaultError(
                "conflict", "Resolve possible sync copies in Obsidian before editing"
            )

    def update(
        self,
        memory_id: str,
        content: str,
        expected_sha256: str,
        project: str | None = None,
    ) -> Record:
        with self._vault.memory_write_lock():
            item = self._checked(memory_id, project, expected_sha256)
            self._check_copies({memory_id})
            return self._save(
                memory_id, item["project"], _content(content), expected_sha256
            )

    def remove(
        self, memory_id: str, expected_sha256: str, project: str | None = None
    ) -> Record:
        with self._vault.memory_write_lock():
            item = self._checked(memory_id, project, expected_sha256)
            self._check_copies({memory_id})
            return self._save(memory_id, item["project"], None, expected_sha256)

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
            records, issues = self._scan(key, False)
            return {
                "candidates": _candidates([r for r in records if r["project"] == key]),
                "issues": issues,
            }
        if not changes or len(changes) > 100:
            raise ValueError("Supply 1 to 100 proposed changes")
        with self._vault.memory_write_lock():
            seen: set[str] = set()
            preview = []
            for change in changes:
                if set(change) != {"memory_id", "expected_sha256", "content"}:
                    raise ValueError(
                        "Each change needs memory_id, expected_sha256 and content (null to remove)"
                    )
                mid = change["memory_id"]
                before = self._checked(mid, key, change["expected_sha256"])
                if mid in seen:
                    raise ValueError("Only one change per memory")
                seen.add(mid)
                after = change["content"]
                if after is not None:
                    _content(after)
                self._serialize(mid, key, after)
                preview.append({"before": before, "after": after})
            # A failed consolidation must not remove the only copy of its source.
            preview.sort(key=lambda edit: edit["after"] is None)
            self._check_copies(seen)
            digest = sha256(json.dumps(preview, sort_keys=True).encode()).hexdigest()
            if not apply:
                return {"preview": preview, "preview_sha256": digest, "applied": False}
            if digest != preview_sha256:
                raise ValueError("Apply requires the matching preview_sha256")
            applied = []
            for edit in preview:
                old = edit["before"]
                try:
                    applied.append(
                        self._save(old["memory_id"], key, edit["after"], old["sha256"])
                    )
                except (VaultError, OSError) as exc:
                    raise VaultError(
                        "conflict",
                        "Apply interrupted; refresh before retrying",
                        applied_ids=[m["memory_id"] for m in applied],
                    ) from exc
            return {"applied": True, "memories": applied}
