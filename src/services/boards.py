"""Agent message boards (DECISIONS.md 24). All filesystem access goes through a
confined, boards-only Vault.

A board is a folder directly under `Agents/Boards/`; a thread is a Markdown
note directly in it whose filename stem is its title. The note has block YAML
properties (`board_status`, `board_created`), optional preamble text, then
messages, each a level-3 heading `### <author> · <time> ^<id>` followed by its
body. The server only ever appends a message at the end of the note or edits
the `board_status` line, so text a person writes in Obsidian is kept verbatim.
Text the parser does not recognize (a malformed heading, say) is body text of
the message above it, or preamble before the first message.

Message times are server UTC timestamps with microseconds, strictly increasing
within a thread, and the format sorts as text, so a reader's cursor is just the
last time it saw.
"""

import logging
import re
import secrets
import unicodedata
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from . import vault as vault_module
from .vault import BOARDS_ROOT, WAYPOINT_MARKER, Vault, VaultError, is_folder_note

logger = logging.getLogger(__name__)

STATUSES = ("open", "closed")
MAX_AUTHOR = 100
MAX_CONTENT = 16000
MAX_LIMIT = 500

_TIME_FORMAT = "%Y-%m-%dT%H:%M:%S.%fZ"
_TIME = r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{6}Z"
# Authors never contain the separator or the block-ID marker, so the first
# " · " ends the author and the last " ^" starts the ID.
_HEADING = re.compile(
    rf"### (?P<author>[^·^\r\n]+?)[ \t]* · (?P<time>{_TIME}) "
    r"\^(?P<id>[A-Za-z0-9-]+)[ \t]*"
)
# A top-level property line; indented lines and list items belong to the one above.
_PROPERTY = re.compile(r"([^\s#:-][^:]*):(?:[ \t]*(.*))?")
# Characters Vault accepts in names that break Obsidian [[links]] or headings.
_NAME_FORBIDDEN = frozenset("#^[]|")
_BOM = "\N{ZERO WIDTH NO-BREAK SPACE}"
_CLOSED = (
    "thread is closed; reopen it with set_thread_status(status='open') "
    "or start a new thread"
)


def _is_note(name: str) -> bool:
    return name.lower().endswith(".md")


def _stem(name: str) -> str:
    return name[:-3]


def _fold(name: str) -> str:
    return unicodedata.normalize("NFC", name).casefold()


def _now() -> datetime:
    return datetime.now(UTC)


def _format(moment: datetime) -> str:
    """Zero-padded on every platform (glibc strftime does not pad %Y < 1000)."""
    t = moment.astimezone(UTC)
    return (
        f"{t.year:04d}-{t.month:02d}-{t.day:02d}T"
        f"{t.hour:02d}:{t.minute:02d}:{t.second:02d}.{t.microsecond:06d}Z"
    )


def _parse_time(text: str) -> datetime | None:
    try:
        return datetime.strptime(text, _TIME_FORMAT).replace(tzinfo=UTC)
    except ValueError:
        return None


def _lines(text: str) -> list[str]:
    """The one line split that parsing and validation share: every break
    str.splitlines knows (LF, CR, CRLF, VT, FF, FS, GS, RS, NEL, LS, PS)."""
    return text.splitlines(keepends=True)


def _heading(line: str) -> re.Match[str] | None:
    """A message heading: the exact shape the server writes, with a real time."""
    match = _HEADING.fullmatch(line.rstrip("\r\n\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029"))
    if match is None or _parse_time(match["time"]) is None:
        return None
    return match


# --------------------------------------------------------------------------- #
# Validation
# --------------------------------------------------------------------------- #


def _name(value: object, kind: str) -> str:
    """A board or thread name: one Obsidian-friendly path segment. Vault checks
    the rest (dot prefix, reserved characters, length) when the path is used."""
    if not isinstance(value, str) or not value or value != value.strip():
        raise ValueError(f"{kind} must be a non-empty name without surrounding spaces")
    if not value.isprintable():
        raise ValueError(f"{kind} must be one line of printable text")
    if "/" in value or "%%" in value or _NAME_FORBIDDEN.intersection(value):
        raise ValueError(f"{kind} may not contain '/', '#', '^', '[', ']', '|' or '%%'")
    return value


def _author(value: object) -> str:
    author = value.strip() if isinstance(value, str) else ""
    if not author:
        raise ValueError("author is required: a string naming the agent tool posting")
    if len(author) > MAX_AUTHOR:
        raise ValueError(f"author is longer than {MAX_AUTHOR} characters")
    if not author.isprintable() or "·" in author or "^" in author or "%%" in author:
        raise ValueError(
            "author must be one line of printable text without '·', '^' or '%%'"
        )
    return author


def _trim_blank_lines(text: str) -> str:
    """Drop blank lines at both ends and trailing whitespace; keep the rest."""
    return re.sub(r"\A(?:[ \t]*\r?\n)+", "", text).rstrip()


def _content(value: object) -> str:
    if not isinstance(value, str) or len(value) > MAX_CONTENT:
        raise ValueError(
            f"content must be a string of at most {MAX_CONTENT} characters"
        )
    content = _trim_blank_lines(value.replace("\r\n", "\n").replace("\r", "\n"))
    if not content:
        raise ValueError("content must not be empty")
    lines = _lines(content)
    if any(line[-1] != "\n" for line in lines[:-1]):
        raise ValueError(
            "content may only break lines with newlines (no vertical tab, form "
            "feed, separator or NEL characters)"
        )
    for number, line in enumerate(lines, start=1):
        if _heading(line):
            raise ValueError(
                f"content line {number} has the form of a message heading; "
                "reword or indent it"
            )
    if WAYPOINT_MARKER.search(content):
        raise ValueError(
            "content may not contain a Waypoint or Landmark marker; reword it"
        )
    return content


def _status(value: object) -> str:
    if value not in STATUSES:
        raise ValueError("status must be 'open' or 'closed'")
    return str(value)


def _since(value: object) -> str | None:
    """A cursor normalized to the message time format (None: from the start)."""
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ValueError("since must be an ISO 8601 time string")
    try:
        moment = datetime.fromisoformat(value.strip())
    except ValueError:
        raise ValueError(
            "since must be an ISO 8601 time, e.g. a message time"
        ) from None
    if moment.tzinfo is None:
        raise ValueError("since needs a timezone (use the message time, ending in Z)")
    try:
        return _format(moment)
    except OverflowError:
        raise ValueError("since is out of range once converted to UTC") from None


def _page(limit: object, offset: object = 0) -> tuple[int, int]:
    if (
        isinstance(limit, bool)
        or not isinstance(limit, int)
        or not 1 <= limit <= MAX_LIMIT
    ):
        raise ValueError(f"limit must be an integer from 1 to {MAX_LIMIT}")
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
        raise ValueError("offset must be a non-negative integer")
    return limit, offset


# --------------------------------------------------------------------------- #
# Thread notes
# --------------------------------------------------------------------------- #


@dataclass(slots=True)
class _Message:
    id: str
    author: str
    time: str
    content: str

    def view(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "author": self.author,
            "time": self.time,
            "content": self.content,
        }


@dataclass(slots=True)
class _Frontmatter:
    """The property block: its lines (with endings) and where it ends."""

    lines: list[str]
    end: int  # offset just past the closing delimiter line
    newline: str


@dataclass(slots=True)
class _Thread:
    board: str
    title: str
    path: str
    text: str
    sha256: str
    properties: dict[str, str | None]
    preamble: str
    messages: list[_Message] = field(default_factory=list)

    @property
    def status(self) -> str:
        raw = (self.properties.get("board_status") or "").strip("'\" ")
        return "closed" if raw.casefold() == "closed" else "open"

    @property
    def created(self) -> str | None:
        raw = self.properties.get("board_created")
        return raw.strip("'\" ") if raw else None

    @property
    def last_time(self) -> str | None:
        return max((m.time for m in self.messages), default=None)

    def summary(self) -> dict[str, Any]:
        last = max(self.messages, key=lambda m: m.time, default=None)
        return {
            "title": self.title,
            "status": self.status,
            "created": self.created,
            "message_count": len(self.messages),
            "last_message_at": last.time if last else None,
            "last_author": last.author if last else None,
        }


class UnparsedProperties(ValueError):
    """A thread note opens a `---` properties block that never closes. Any
    later `---` line, even one in an appended message, would close it and turn
    the text before it into properties, so such a note is neither parsed nor
    written until a person repairs it."""

    def __init__(self) -> None:
        super().__init__(
            "the thread note's properties block (---) is not closed; "
            "repair the note in Obsidian"
        )


def _frontmatter(body: str) -> _Frontmatter | None:
    """The leading `---` block, or None without one. Fences may carry trailing
    spaces, as in Obsidian. UnparsedProperties if it never closes."""
    lines = _lines(body)
    if not lines or lines[0].rstrip() != "---":
        return None
    offset = len(lines[0])
    for index, line in enumerate(lines[1:], start=1):
        offset += len(line)
        if line.rstrip() == "---":
            newline = "\r\n" if lines[0].endswith("\r\n") else "\n"
            return _Frontmatter(lines[1:index], offset, newline)
    raise UnparsedProperties


def _properties(front: _Frontmatter | None) -> dict[str, str | None]:
    """Top-level keys with their inline values (None for block values)."""
    found: dict[str, str | None] = {}
    for line in front.lines if front else ():
        match = _PROPERTY.fullmatch(line.rstrip("\r\n"))
        if match:
            found[match[1].strip()] = match[2].strip() if match[2] else None
    return found


def _parse(board: str, title: str, path: str, text: str, sha: str) -> _Thread:
    body = text.removeprefix(_BOM)
    front = _frontmatter(body)
    rest = body[front.end :] if front else body
    preamble: list[str] = []
    messages: list[tuple[re.Match[str], list[str]]] = []
    for line in _lines(rest):
        match = _heading(line)
        if match:
            messages.append((match, []))
        elif messages:
            messages[-1][1].append(line)
        else:
            preamble.append(line)
    return _Thread(
        board=board,
        title=title,
        path=path,
        text=text,
        sha256=sha,
        properties=_properties(front),
        preamble=_trim_blank_lines("".join(preamble)),
        messages=[
            _Message(
                id=m["id"],
                author=m["author"].strip(),
                time=m["time"],
                content=_trim_blank_lines("".join(lines)),
            )
            for m, lines in messages
        ],
    )


def _with_status(text: str, status: str) -> str:
    """text with board_status set; every other byte is kept."""
    bom = _BOM if text.startswith(_BOM) else ""
    body = text.removeprefix(_BOM)
    front = _frontmatter(body)
    line = f"board_status: {status}"
    if front is None:
        crlf = body.count("\r\n")
        newline = "\r\n" if crlf > body.count("\n") - crlf else "\n"
        return f"{bom}---{newline}{line}{newline}---{newline}{body}"
    head = body[: front.end].splitlines(keepends=True)
    found = False
    for index, existing in enumerate(head[1:-1], start=1):
        match = _PROPERTY.fullmatch(existing.rstrip("\r\n"))
        if match and match[1].strip() == "board_status":
            ending = existing[len(existing.rstrip("\r\n")) :] or front.newline
            head[index] = line + ending
            found = True  # every copy: a reader takes the last one
    if not found:
        head.insert(len(head) - 1, line + front.newline)
    return bom + "".join(head) + body[front.end :]


def _appended(text: str, heading: str, content: str) -> str:
    """text, a blank line, then the new message: bytes added only at the end."""
    if text and not text.endswith("\n"):
        text += "\n"
    if text and not text.endswith("\n\n") and not text.endswith("\r\n\r\n"):
        text += "\n"
    return f"{text}{heading}\n{content}\n"


def _next_time(previous: str | None) -> str:
    """Now, or 1 µs after the thread's last message if the clock is not past it."""
    now = _now()
    last = _parse_time(previous) if previous else None
    if last is not None and now <= last:
        now = last + timedelta(microseconds=1)
    return _format(now)


def _new_id(taken: set[str]) -> str:
    while True:
        candidate = f"m-{secrets.token_hex(6)}"
        if candidate not in taken:
            return candidate


def _paged(
    items: list[dict[str, Any]], limit: int, offset: int = 0
) -> tuple[list[dict[str, Any]], bool]:
    """A page of time-ordered items that never ends inside a run of equal
    times, so a since cursor taken from the last item skips nothing."""
    end = offset + limit
    while 0 < end < len(items) and items[end]["time"] == items[end - 1]["time"]:
        end += 1
    return items[offset:end], end < len(items)


# --------------------------------------------------------------------------- #
# Store
# --------------------------------------------------------------------------- #


class BoardStore:
    """Message boards as readable notes under `Agents/Boards/`."""

    def __init__(self, vault: Vault) -> None:
        self._vault = vault

    # -- lookup ------------------------------------------------------------- #

    def _entries(self, folder: str, budget: list[int]) -> list[dict[str, Any]]:
        entries = self._vault.list_directory(folder)
        budget[0] -= len(entries)
        if budget[0] < 0:
            raise VaultError(
                "too_large",
                f"Boards exceed {vault_module.MAX_LIST_ENTRIES} entries",
            )
        return entries

    @staticmethod
    def _match(
        entries: list[dict[str, Any]], name: str, kind: str
    ) -> tuple[str, dict[str, Any]] | None:
        """(on-disk name, entry) for name: exact first, else the one equal
        ignoring case and Unicode form (several: ambiguous). A file's name is
        its stem, so a thread title matches `<title>.md`."""
        named = {
            _stem(e["name"]) if kind == "file" else e["name"]: e
            for e in entries
            if e["type"] == kind and (kind != "file" or _is_note(e["name"]))
        }
        if name in named:
            return name, named[name]
        key = _fold(name)
        found = [(n, e) for n, e in named.items() if _fold(n) == key]
        if len(found) > 1:
            raise VaultError("invalid_path", f"ambiguous name: {len(found)} matches")
        return found[0] if found else None

    def _board(self, board: str) -> str | None:
        """The board's on-disk folder name, or None if it does not exist."""
        entries = self._entries(BOARDS_ROOT, [vault_module.MAX_LIST_ENTRIES])
        found = self._match(entries, _name(board, "board"), "directory")
        return found[0] if found else None

    def _require_board(self, board: str) -> str:
        found = self._board(board)
        if found is None:
            raise VaultError("not_found", "board not found")
        return found

    def _thread(self, board: str, title: str) -> _Thread:
        folder = self._require_board(board)
        entries = self._entries(
            f"{BOARDS_ROOT}/{folder}", [vault_module.MAX_LIST_ENTRIES]
        )
        match = self._match(entries, _name(title, "thread"), "file")
        if match is None:
            raise VaultError("not_found", "thread not found")
        name, entry = match
        found = self._vault.read_text(entry["path"])
        if is_folder_note(found.path, found.text):
            raise VaultError("not_found", "thread not found")
        return _parse(folder, name, found.path, found.text, found.sha256)

    def _threads(
        self, folder: str, budget: list[int], issues: list[dict[str, Any]]
    ) -> list[_Thread]:
        """Every thread on a board, read without the lock (writes are renames).
        A note that cannot be read as a thread is added to issues, not hidden,
        so a reader knows its cursor may pass messages it never saw."""
        threads: list[_Thread] = []
        for entry in self._entries(f"{BOARDS_ROOT}/{folder}", budget):
            name = entry["name"]
            if entry["type"] != "file" or not _is_note(name):
                continue
            try:
                found = self._vault.read_text(entry["path"])
            except VaultError as exc:
                if exc.code == "not_found":  # renamed or removed since listed
                    continue
                if exc.code in ("not_text", "too_large"):
                    issues.append(
                        {"board": folder, "thread": _stem(name), "reason": exc.code}
                    )
                    continue
                raise
            if is_folder_note(found.path, found.text):
                continue
            try:
                thread = _parse(
                    folder, _stem(name), found.path, found.text, found.sha256
                )
            except UnparsedProperties:
                issues.append(
                    {
                        "board": folder,
                        "thread": _stem(name),
                        "reason": "unparsed_frontmatter",
                    }
                )
                continue
            threads.append(thread)
        return threads

    def _boards(self, budget: list[int]) -> list[str]:
        entries = self._entries(BOARDS_ROOT, budget)
        names = [e["name"] for e in entries if e["type"] == "directory"]
        return sorted(names, key=lambda n: (n.casefold(), n))

    # -- reads -------------------------------------------------------------- #

    def list_boards(self) -> dict[str, Any]:
        budget = [vault_module.MAX_LIST_ENTRIES]
        result = []
        issues: list[dict[str, Any]] = []
        for name in self._boards(budget):
            try:
                threads = self._threads(name, budget, issues)
            except VaultError as exc:
                if exc.code == "not_found":  # board removed since listed
                    continue
                raise
            times = [t.last_time for t in threads if t.last_time]
            result.append(
                {
                    "name": name,
                    "thread_count": len(threads),
                    "last_activity": max(times, default=None),
                }
            )
        return {"boards": result, "issues": issues}

    def list_threads(
        self,
        board: str,
        status: str | None = None,
        since: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> dict[str, Any]:
        wanted = None if status is None else _status(status)
        cursor = _since(since)
        limit, offset = _page(limit, offset)
        folder = self._require_board(board)
        issues: list[dict[str, Any]] = []
        summaries = [
            t.summary()
            for t in self._threads(folder, [vault_module.MAX_LIST_ENTRIES], issues)
            if (wanted is None or t.status == wanted)
            and (cursor is None or (t.last_time or "") > cursor)
        ]
        summaries.sort(key=lambda s: (s["title"].casefold(), s["title"]))
        summaries.sort(key=lambda s: s["last_message_at"] or "", reverse=True)
        return {
            "board": folder,
            "threads": summaries[offset : offset + limit],
            "total": len(summaries),
            "issues": issues,
        }

    def read_thread(
        self,
        board: str,
        thread: str,
        since: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> dict[str, Any]:
        cursor = _since(since)
        limit, offset = _page(limit, offset)
        found = self._thread(board, thread)
        ordered = sorted(
            (m for m in found.messages if cursor is None or m.time > cursor),
            key=lambda m: m.time,
        )
        page, more = _paged([m.view() for m in ordered], limit, offset)
        return {
            "board": found.board,
            "thread": found.title,
            "status": found.status,
            "created": found.created,
            "properties": found.properties,
            "preamble": found.preamble,
            "messages": page,
            "total": len(ordered),
            "has_more": more,
            "cursor": page[-1]["time"] if page else cursor,
        }

    def check_boards(
        self, since: str | None = None, board: str | None = None, limit: int = 100
    ) -> dict[str, Any]:
        cursor = _since(since)
        limit, _ = _page(limit)
        budget = [vault_module.MAX_LIST_ENTRIES]
        if board is None:
            folders = self._boards(budget)
        else:
            folders = [self._require_board(board)]
        found: list[tuple[str, str, str, int, _Message]] = []
        issues: list[dict[str, Any]] = []
        for folder in folders:
            try:
                threads = self._threads(folder, budget, issues)
            except VaultError as exc:
                if exc.code == "not_found" and board is None:
                    continue
                raise
            for thread in threads:
                for index, message in enumerate(thread.messages):
                    if cursor is None or message.time > cursor:
                        found.append(
                            (message.time, folder, thread.title, index, message)
                        )
        found.sort(key=lambda f: (f[0], f[1].casefold(), f[2].casefold(), f[3]))
        items = [
            {"board": folder, "thread": title, **message.view()}
            for _, folder, title, _, message in found
        ]
        page, more = _paged(items, limit)
        return {
            "messages": page,
            "latest": page[-1]["time"] if page else cursor,
            "has_more": more,
            "issues": issues,
        }

    # -- writes ------------------------------------------------------------- #

    def create_thread(
        self, board: str, title: str, author: str, content: str
    ) -> dict[str, Any]:
        board = _name(board, "board")
        title = _name(title, "thread")
        if _fold(title) == _fold(board):
            raise ValueError(
                "thread title may not equal the board name: that note is the "
                "board's folder note"
            )
        author = _author(author)
        content = _content(content)
        with self._vault.memory_write_lock():
            folder = self._board(board)
            if folder is None:
                folder = board  # created with the thread
            else:
                entries = self._entries(
                    f"{BOARDS_ROOT}/{folder}", [vault_module.MAX_LIST_ENTRIES]
                )
                if self._match(entries, title, "file") is not None:
                    raise VaultError(
                        "already_exists", "a thread with this title exists"
                    )
            moment = _next_time(None)
            message = _Message(_new_id(set()), author, moment, content)
            text = _appended(
                f"---\nboard_status: open\nboard_created: {moment}\n---\n",
                f"### {author} · {moment} ^{message.id}",
                content,
            )
            self._vault.create_file(f"{BOARDS_ROOT}/{folder}/{title}.md", text)
        logger.debug("board thread created")
        return {"board": folder, "thread": title, "message": message.view()}

    def reply(
        self, board: str, thread: str, author: str, content: str
    ) -> dict[str, Any]:
        author = _author(author)
        content = _content(content)
        with self._vault.memory_write_lock():
            for attempt in (1, 2):
                found = self._thread(board, thread)
                if found.status == "closed":
                    raise VaultError("conflict", _CLOSED)
                moment = _next_time(found.last_time)
                message = _Message(
                    _new_id({m.id for m in found.messages}), author, moment, content
                )
                text = _appended(
                    found.text, f"### {author} · {moment} ^{message.id}", content
                )
                try:
                    self._vault.write_file(
                        found.path, text, expected_sha256=found.sha256
                    )
                except VaultError as exc:
                    if exc.code != "conflict" or attempt == 2:
                        raise
                    logger.debug("board reply raced a sync change; retrying")
                    continue
                return {
                    "board": found.board,
                    "thread": found.title,
                    "message": message.view(),
                }
        raise VaultError("conflict", "thread changed while posting; try again")

    def set_status(self, board: str, thread: str, status: str) -> dict[str, Any]:
        status = _status(status)
        with self._vault.memory_write_lock():
            for attempt in (1, 2):
                found = self._thread(board, thread)
                result = {"board": found.board, "thread": found.title}
                if found.status == status:
                    return {**result, "status": status, "changed": False}
                text = _with_status(found.text, status)
                try:
                    self._vault.write_file(
                        found.path, text, expected_sha256=found.sha256
                    )
                except VaultError as exc:
                    if exc.code != "conflict" or attempt == 2:
                        raise
                    continue
                written = _parse(found.board, found.title, found.path, text, "")
                return {**result, "status": written.status, "changed": True}
        raise VaultError("conflict", "thread changed while updating; try again")
