"""Stateless lexical ranking of already-scoped Obsidian records."""

import re
import unicodedata
from collections.abc import Iterable, Iterator
from itertools import pairwise
from typing import Any

type Record = dict[str, Any]

# Tokenize the original text so offsets survive case folding and normalization.
_WORD = re.compile(r"[^\W_](?:[^\W_]|[\u0300-\u036f])*")
_FILLER = """
    about all am an and any are as at be been but by can could did do does for
    from get give had has have help here how in into is it its just know like
    me more my need now of on or our out please recall remember should some
    tell that the their them then there these they this to us use was we were
    what when where which who why will with would you your
"""
_STOP = frozenset(_FILLER.split())
_MAX_TERMS = 24


def _words(text: str) -> Iterator[tuple[str, int]]:
    for match in _WORD.finditer(text):
        word = unicodedata.normalize("NFC", match[0].casefold())
        if len(word) >= 2 and word not in _STOP:
            yield word, match.start()


def terms(query: str, limit: int, max_chars: int) -> tuple[str, ...]:
    """Validate all caller-controlled bounds before opening the vault."""
    if (
        not isinstance(query, str)
        or len(query) > 1024
        or not query.strip()
        or "\x00" in query
    ):
        raise ValueError("query must contain 1 to 1024 characters of nonblank text")
    if type(limit) is not int or not 1 <= limit <= 20:
        raise ValueError("limit must be an integer between 1 and 20")
    if type(max_chars) is not int or not 128 <= max_chars <= 16000:
        raise ValueError("max_chars must be an integer between 128 and 16000")
    return tuple(dict.fromkeys(word for word, _ in _words(query)))[:_MAX_TERMS]


def _score(
    record: Record,
    wanted: set[str],
    prefixes: tuple[str, ...],
    pairs: set[tuple[str, str]],
) -> tuple[int, int]:
    """Count each query term and adjacent pair once. Return score and body offset."""
    weights: dict[str, int] = {}
    adjacent = set()
    anchor = best = 0

    def field(text: str, boost: int) -> None:
        nonlocal anchor, best
        previous = ""
        for word, offset in _words(text):
            if word in wanted:
                term, strength = word, 2
            elif word.startswith(prefixes):
                term = next(p for p in prefixes if word.startswith(p))
                strength = 1
            else:
                previous = ""
                continue
            weights[term] = max(weights.get(term, 0), boost * strength)
            pair = (previous, term)
            if pair in pairs:
                adjacent.add(pair)
                strength += 2
            if boost == 1 and strength > best:
                best, anchor = strength, offset
            previous = term

    field(record["title"], 3)
    for key in ("tags", "categories"):
        for label in record[key]:
            field(label, 2)
    field(record["content"], 1)
    return 8 * len(weights) + sum(weights.values()) + 4 * len(adjacent), anchor


def rank(
    records: Iterable[Record], query: tuple[str, ...], limit: int, max_chars: int
) -> tuple[list[Record], int]:
    """Budget title and body text together. IDs and revisions are always complete."""
    wanted = set(query)
    prefixes = tuple(sorted((t for t in query if len(t) >= 4), key=len, reverse=True))
    pairs = set(pairwise(query))
    hits = []
    for record in records:
        score, anchor = _score(record, wanted, prefixes, pairs)
        if score:
            hits.append((score, anchor, record))
    # Stable across edits and traversal order. A local note wins a relevance tie.
    hits.sort(key=lambda m: (-m[0], m[2]["project"] is None, m[2]["memory_id"]))
    selected = hits[:limit]
    result = []
    remaining = max_chars
    for i, (_, anchor, record) in enumerate(selected):
        if remaining < 128:
            break
        share = max(128, remaining // (len(selected) - i))
        title = record["title"][: share // 2]
        body = record["content"]
        width = share - len(title)
        start = max(0, min(anchor - width // 3, len(body) - width))
        excerpt = body[start : start + width]
        result.append(
            {
                "memory_id": record["memory_id"],
                "sha256": record["sha256"],
                "scope": record["scope"],
                "project": record["project"],
                "title": title,
                "excerpt": excerpt,
                "truncated": len(excerpt) < len(body) or title != record["title"],
            }
        )
        remaining -= len(title) + len(excerpt)
    return result, len(hits)
