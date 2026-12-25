import hashlib
import logging
import os
import unicodedata
from pathlib import Path

import pytest

from src.services import links
from src.services.links import LinkIndex, NoteNotFoundError, parse_note


def make_vault(root: Path, files: dict[str, str | bytes]) -> Path:
    for rel, content in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            path.write_bytes(content)
        else:
            path.write_text(content, encoding="utf-8")
    return root


def nfc(text: str) -> str:
    return unicodedata.normalize("NFC", text)


def case_insensitive(directory: Path) -> bool:
    """Runtime probe: does this filesystem treat names case-insensitively (APFS)?"""
    probe = directory / "case-probe"
    probe.touch()
    try:
        return (directory / "CASE-PROBE").exists()
    finally:
        probe.unlink()


def link_tuples(text: str) -> list[tuple[object, ...]]:
    return [
        (lk.kind, lk.target, lk.subpath, lk.alias, lk.embed, lk.line)
        for lk in parse_note(text).links
    ]


# --------------------------------------------------------------------------- parsing


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("[[note]]", [("wikilink", "note", None, None, False, 1)]),
        ("[[note|Shown]]", [("wikilink", "note", None, "Shown", False, 1)]),
        ("[[note#Heading]]", [("wikilink", "note", "Heading", None, False, 1)]),
        ("[[note#^blk1]]", [("wikilink", "note", "^blk1", None, False, 1)]),
        ("[[#Local]]", [("wikilink", "", "Local", None, False, 1)]),
        ("![[img.png]]", [("wikilink", "img.png", None, None, True, 1)]),
        ("| ![[n#S\\|a]] |", [("wikilink", "n", "S", "a", True, 1)]),
        ("x\n[t](path.md)", [("markdown", "path.md", None, "t", False, 2)]),
        (
            "[t](<path with spaces.md>)",
            [("markdown", "path with spaces.md", None, "t", False, 1)],
        ),
        (
            "[t](dir/my%20note.md#Sec%20A 'title')",
            [("markdown", "dir/my note.md", "Sec A", "t", False, 1)],
        ),
        ("![alt](img.png)", [("markdown", "img.png", None, "alt", True, 1)]),
        ("[t](#Here)", [("markdown", "", "Here", "t", False, 1)]),
        (
            "[![i](a.png)](b.md)",
            [
                ("markdown", "b.md", None, "![i](a.png)", False, 1),
                ("markdown", "a.png", None, "i", True, 1),
            ],
        ),
        (
            "[w](https://ex.com/a#b) [m](mailto:a@b.c)",
            [
                ("external", "https://ex.com/a#b", None, "w", False, 1),
                ("external", "mailto:a@b.c", None, "m", False, 1),
            ],
        ),
        (
            '---\nup: "[[parent]]"\n---\nbody',
            [("wikilink", "parent", None, None, False, 2)],
        ),
        ("```\n[[a]]\n```\n[[b]]", [("wikilink", "b", None, None, False, 4)]),
        (
            "````md\n```\n[[a]]\n```\n````\n[[b]]",
            [("wikilink", "b", None, None, False, 6)],
        ),
        ("~~~\n[[a]]\n[x](y.md)", []),
        ("`[[a]]` ``[b](c.md)`` [[d]]", [("wikilink", "d", None, None, False, 1)]),
        ("%% [[a]] %% [[b]]\n%%\n[[c]]\n%%", [("wikilink", "b", None, None, False, 1)]),
        ("<!-- [[a]]\n[[b]] -->[[c]]", [("wikilink", "c", None, None, False, 2)]),
    ],
)
def test_parse_links(text, expected):
    assert link_tuples(text) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("#tag", ("tag",)),
        ("text #a/b and #c-d_e.", ("a/b", "c-d_e")),
        ("#1984 #y1984", ("y1984",)),
        ("# Heading\n## Sub", ()),
        ("see http://x.com/p#frag and a#b", ()),
        ("`#code` #real", ("real",)),
        ("```\n#incode\n```\n%% #hidden %% <!-- #gone -->", ()),
        ("[[n#h]] [t](n.md#h)", ()),
        ("---\ntags: [x, '#y']\n---\n#z #X", ("x", "y", "z")),
        ("---\ntag: solo\n---\n", ("solo",)),
        ("---\ntags: a, b c\n---\n", ("a", "b", "c")),
    ],
)
def test_parse_tags(text, expected):
    assert parse_note(text).tags == expected


@pytest.mark.parametrize(
    ("text", "frontmatter", "aliases"),
    [
        ("---\naliases: [A, B]\n---\n", {"aliases": ["A", "B"]}, ("A", "B")),
        ("---\nalias: One, Two\n---\n", {"alias": "One, Two"}, ("One", "Two")),
        ("---\nkey: [unclosed\n---\n[[still]]", {}, ()),
        ("---\na: &x [1]\nb: *x\n---\n", {}, ()),
        ("---\nkey: 1\nno closing fence", {}, ()),
    ],
)
def test_parse_frontmatter_never_raises(text, frontmatter, aliases):
    note = parse_note(text)
    assert (note.frontmatter, note.aliases) == (frontmatter, aliases)


def test_parse_headings_skip_code():
    text = "# One\ntext\n```\n# not\n```\n### Three ###\n#notheading\n"
    assert [(h.level, h.text, h.line) for h in parse_note(text).headings] == [
        (1, "One", 1),
        (3, "Three", 6),
    ]


# --------------------------------------------------------------------------- index

RESOLVE_VAULT: dict[str, str | bytes] = {
    "root.md": "",
    "a/x.md": "",
    "a/note.md": "",
    "b/note.md": "",
    "deep/er/note.md": "",
    "deep/er/Unique.md": "",
    "assets/img.png": b"\x89PNG",
    "dotted.name.md": "",
    " d/y.md": "",
}


@pytest.mark.parametrize(
    ("target", "source", "expected"),
    [
        ("root", "a/x.md", "root.md"),
        ("b/note.md", "a/x.md", "b/note.md"),
        ("/b/note", "a/x.md", "b/note.md"),
        ("note", "a/x.md", "a/note.md"),
        ("../b/note.md", "a/x.md", "b/note.md"),
        ("./note", "b/y.md", "b/note.md"),
        ("note", "root.md", "a/note.md"),
        ("er/note", "root.md", "deep/er/note.md"),
        ("UNIQUE", "root.md", "deep/er/Unique.md"),
        ("img.png", "root.md", "assets/img.png"),
        ("dotted.name", "root.md", "dotted.name.md"),
        ("", "a/x.md", "a/x.md"),
        ("missing", "root.md", None),
        ("./root", "a/x.md", None),
        ("./y", " d/x.md", " d/y.md"),  # the source path is used as given
    ],
)
def test_resolve(tmp_path, target, source, expected):
    index = LinkIndex(make_vault(tmp_path, RESOLVE_VAULT))
    assert index.resolve(target, source) == expected


GRAPH = {
    "a.md": "[[b]] [[c]]\nsee [[c#Top|C]]",
    "b.md": "[[c]]",
    "c.md": "[[a]]",
    "d.md": "line one\nback to [[c]] here",
    "e.md": "[[d]]",
    "lone.md": "",
}


def test_backlinks_report_source_line_and_context(tmp_path):
    index = LinkIndex(make_vault(tmp_path, GRAPH))
    assert index.backlinks("c.md") == [
        {"source": "a.md", "line": 1, "raw": "[[c]]", "context": "[[b]] [[c]]"},
        {
            "source": "a.md",
            "line": 2,
            "raw": "[[c#Top|C]]",
            "context": "see [[c#Top|C]]",
        },
        {"source": "b.md", "line": 1, "raw": "[[c]]", "context": "[[c]]"},
        {"source": "d.md", "line": 2, "raw": "[[c]]", "context": "back to [[c]] here"},
    ]
    with pytest.raises(NoteNotFoundError):
        index.backlinks("nope.md")


@pytest.mark.parametrize(
    ("root", "depth", "limit", "nodes", "truncated"),
    [
        ("a.md", 1, 200, {"a.md": 0, "b.md": 1, "c.md": 1}, False),
        ("a.md", 2, 200, {"a.md": 0, "b.md": 1, "c.md": 1, "d.md": 2}, False),
        (
            "e.md",
            9,
            200,
            {"e.md": 0, "d.md": 1, "c.md": 2, "a.md": 3, "b.md": 3},
            False,
        ),
        ("a.md", 2, 3, {"a.md": 0, "b.md": 1, "c.md": 1}, True),
        ("lone.md", 3, 200, {"lone.md": 0}, False),
    ],
)
def test_neighborhood(tmp_path, root, depth, limit, nodes, truncated):
    index = LinkIndex(make_vault(tmp_path, GRAPH))
    result = index.neighborhood(root, depth=depth, limit=limit)
    assert {n["path"]: n["distance"] for n in result["nodes"]} == nodes
    assert result["truncated"] is truncated
    assert result["nodes"] == sorted(
        result["nodes"], key=lambda n: (n["distance"], n["path"])
    )
    assert all(e["source"] in nodes and e["target"] in nodes for e in result["edges"])


def test_neighborhood_edges_direction_and_depth_cap(tmp_path):
    chain = {f"n{i}.md": f"[[n{i + 1}]]" for i in range(8)}
    index = LinkIndex(make_vault(tmp_path, chain | GRAPH))
    capped = index.neighborhood("n0.md", depth=50)
    assert capped["depth"] == 5
    assert max(n["distance"] for n in capped["nodes"]) == 5
    result = index.neighborhood("c.md", depth=1)
    assert result["edges"] == [
        {"source": "a.md", "target": "b.md"},
        {"source": "a.md", "target": "c.md"},
        {"source": "b.md", "target": "c.md"},
        {"source": "c.md", "target": "a.md"},
        {"source": "d.md", "target": "c.md"},
    ]
    directions = {n["path"]: n["direction"] for n in result["nodes"]}
    assert directions == {"c.md": None, "a.md": "both", "b.md": "in", "d.md": "in"}


def test_outgoing_and_unresolved(tmp_path):
    vault = {
        "src.md": "[[dst#^b1|alias]]\n![[ghost]]\n[web](https://x.y)\n[[#Self]]",
        "dst.md": "",
    }
    index = LinkIndex(make_vault(tmp_path, vault))
    out = index.outgoing("src")
    assert out[0] == {
        "target": "dst.md",
        "link": "dst",
        "raw": "[[dst#^b1|alias]]",
        "heading": None,
        "block": "b1",
        "alias": "alias",
        "embed": False,
        "kind": "wikilink",
        "line": 1,
        "resolved": True,
    }
    assert [(o["target"], o["embed"], o["kind"], o["resolved"]) for o in out[1:]] == [
        (None, True, "wikilink", False),
        (None, False, "external", False),
        ("src.md", False, "wikilink", True),
    ]
    assert index.unresolved() == [
        {"source": "src.md", "link": "ghost", "raw": "![[ghost]]", "line": 2}
    ]


def test_index_skips_hidden_symlinked_oversized_and_binary(tmp_path):
    outside = tmp_path / "outside.md"
    outside.write_text("[[target]]")
    vault = make_vault(
        tmp_path / "vault",
        {
            "target.md": "",
            ".obsidian/workspace.md": "[[target]]",
            ".trash/old.md": "[[target]]",
            "Agents/Memories/hidden.md": "[[target]] #private",
            "Agents/Memories.md": "ordinary",
            "Agents/Boards/board/thread.md": "[[target]] #boardtag",
            ".sync.tmp.md": "[[target]]",
            "big.md": "[[target]]" + "x" * 100,
            "latin1.md": "[[target]] caf\xe9".encode("latin-1"),
        },
    )
    (vault / "link.md").symlink_to(outside)
    (vault / "linkdir").symlink_to(tmp_path)
    index = LinkIndex(vault, max_file_size=50)
    assert index.backlinks("target.md") == []
    assert index.resolve("hidden", "target.md") is None
    assert index.search("private", "tag") == []
    assert index.search("boardtag", "tag") == []
    assert index.resolve("thread", "target.md") is None
    assert index.resolve("Memories", "target.md") == "Agents/Memories.md"
    assert index.resolve("big", "target.md") == "big.md"
    assert index.resolve("latin1", "target.md") == "latin1.md"
    assert index.resolve("link", "target.md") is None
    assert index.resolve("linkdir/outside", "target.md") is None
    assert index.metadata("big.md")["content_indexed"] is False


def private_names_above_debug(caplog, *names: str) -> list[str]:
    return [
        r.getMessage()
        for r in caplog.records
        if r.levelno >= logging.INFO and any(n in r.getMessage() for n in names)
    ]


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores file permissions")
@pytest.mark.parametrize("unreadable", ["Private/Secret Note.md", "Private"])
def test_index_reports_unreadable_entries_without_their_names(
    tmp_path, caplog, unreadable
):
    # Note names are private and logs leave the host: the name is DEBUG-only.
    vault = make_vault(tmp_path / "vault", {"Private/Secret Note.md": "", "x.md": ""})
    (vault / unreadable).chmod(0)
    try:
        with caplog.at_level(logging.DEBUG, logger=links.logger.name):
            LinkIndex(vault).backlinks("x.md")
    finally:
        (vault / unreadable).chmod(0o700)
    assert [r for r in caplog.records if r.levelno == logging.WARNING]
    assert private_names_above_debug(caplog, "Private", "Secret") == []
    assert [r for r in caplog.records if unreadable in r.getMessage()]  # DEBUG


class _Listing(list):
    """An already-read os.scandir result, usable as a context manager."""

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return None


@pytest.mark.parametrize("swap_after", ["listing", "walk", "eviction"])
def test_index_never_follows_a_directory_swapped_for_a_symlink(
    tmp_path, monkeypatch, caplog, swap_after
):
    caplog.set_level(logging.DEBUG, logger=links.logger.name)
    # The parent directory of an indexed note becomes a symlink to an outside
    # directory after it was listed: right after the vault root was listed
    # ("listing"), after the walk reached the note, before it is read ("walk"), or
    # while its fd was evicted, before it is reopened to visit "z" ("eviction").
    secret = "OUTSIDE_SECRET #leak"
    outside = make_vault(tmp_path / "outside", {"note.md": secret, "z/note.md": secret})
    vault = make_vault(
        tmp_path / "vault",
        {"sub/note.md": "inside", "sub/a/x.md": "", "sub/z/note.md": "inside"},
    )
    swapped: list[bool] = []

    def swap() -> None:
        if not swapped:
            swapped.append(True)
            (vault / "sub").rename(tmp_path / "moved-away")
            (vault / "sub").symlink_to(outside, target_is_directory=True)

    if swap_after == "listing":
        real_scandir = os.scandir

        def scandir_then_swap(path):
            with real_scandir(path) as it:
                listing = _Listing(it)
            swap()
            return listing

        monkeypatch.setattr(os, "scandir", scandir_then_swap)
    elif swap_after == "eviction":
        # Root + sub + a exceeds 2, so sub's fd is evicted while "a" is scanned.
        monkeypatch.setattr(links, "_MAX_DIR_FDS", 2)
        real_reopen = LinkIndex._reopen

        def swap_then_reopen(self, path):
            if path[-1].fd is None:
                swap()
            return real_reopen(self, path)

        monkeypatch.setattr(LinkIndex, "_reopen", swap_then_reopen)
    else:
        real_load = LinkIndex._load

        def swap_then_load(self, *args, **kwargs):
            if "sub/note.md" in args:
                swap()
            return real_load(self, *args, **kwargs)

        monkeypatch.setattr(LinkIndex, "_load", swap_then_load)

    index = LinkIndex(vault)
    for _ in range(2):  # the racing scan, then a rescan that sees the symlink
        assert index.search("OUTSIDE_SECRET", "content") == []
        assert index.tags() == []
    assert swapped
    assert private_names_above_debug(caplog, "sub") == []


def test_scan_holds_a_bounded_number_of_directory_fds(tmp_path, monkeypatch):
    # One fd per directory level would hit RLIMIT_NOFILE on a deep folder chain and
    # silently drop its notes. A sibling "s" after "d" at every level makes the scan
    # come back to evicted ancestors and reopen them.
    files = {"/".join(["d"] * level + ["s", "n.md"]): "#deep" for level in range(40)}
    index = LinkIndex(make_vault(tmp_path, files))
    monkeypatch.setattr(links, "_MAX_DIR_FDS", 4)
    held: set[int] = set()
    peak = [0]
    real_open, real_close = os.open, os.close

    def tracking_open(path, flags, *args, **kwargs):
        fd = real_open(path, flags, *args, **kwargs)
        if flags & os.O_DIRECTORY:
            held.add(fd)
            peak[0] = max(peak[0], len(held))
        return fd

    def tracking_close(fd):
        held.discard(fd)
        real_close(fd)

    monkeypatch.setattr(os, "open", tracking_open)
    monkeypatch.setattr(os, "close", tracking_close)
    assert index.notes_with_tag("deep") == sorted(files)
    assert peak[0] <= 4 + 2  # the cap, plus two transient opens while reopening
    assert not held


def test_refresh_is_incremental(tmp_path, monkeypatch):
    vault = make_vault(tmp_path, {"a.md": "[[b]]", "b.md": "", "c.md": "[[b]]"})
    index = LinkIndex(vault)
    assert [b["source"] for b in index.backlinks("b.md")] == ["a.md", "c.md"]

    parsed: list[str] = []
    real_parse = links.parse_note

    def counting_parse(text: str) -> links.ParsedNote:
        parsed.append(text)
        return real_parse(text)

    monkeypatch.setattr(links, "parse_note", counting_parse)
    index.refresh()
    assert parsed == []

    stat = (vault / "a.md").stat()
    (vault / "a.md").write_text("no links")
    os.utime(vault / "a.md", ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000_000))
    (vault / "new.md").write_text("[[b]]")
    (vault / "c.md").unlink()
    assert [b["source"] for b in index.backlinks("b.md")] == ["new.md"]
    assert sorted(parsed) == ["[[b]]", "no links"]
    with pytest.raises(NoteNotFoundError):
        index.outgoing("c.md")


def test_tags_and_nesting(tmp_path):
    vault = {
        "a.md": "#project/alpha #Misc",
        "b.md": "---\ntags: project\n---\n#misc",
        "c.md": "#projects",
        "d.md": "#project/beta/x",
    }
    index = LinkIndex(make_vault(tmp_path, vault))
    assert index.tags() == [
        {"tag": "Misc", "count": 2},
        {"tag": "project", "count": 1},
        {"tag": "project/alpha", "count": 1},
        {"tag": "project/beta/x", "count": 1},
        {"tag": "projects", "count": 1},
    ]
    assert index.notes_with_tag("#Project") == ["a.md", "b.md", "d.md"]
    assert index.notes_with_tag("project/beta") == ["d.md"]


SEARCH_VAULT: dict[str, str | bytes] = {
    "Recipes/Pasta.md": "---\naliases: [Spaghetti]\ntags: [food/italian]\n---\nBoil water.\n"
    + "x" * 300
    + " boil again",
    "Notes/daily.md": "Nothing to BOIL here? yes boil.",
    "pasta.png": b"img",
}


@pytest.mark.parametrize(
    ("query", "scope", "expected"),
    [
        (
            "pasta",
            "name",
            [
                {"path": "Recipes/Pasta.md", "match": "path"},
                {"path": "pasta.png", "match": "path"},
            ],
        ),
        (
            "spag",
            "name",
            [{"path": "Recipes/Pasta.md", "match": "alias", "alias": "Spaghetti"}],
        ),
        ("ITAL", "tag", [{"path": "Recipes/Pasta.md", "tag": "food/italian"}]),
        (
            "boil",
            "content",
            [
                {
                    "path": "Notes/daily.md",
                    "line": 1,
                    "snippet": "Nothing to BOIL here? yes boil.",
                },
                {"path": "Recipes/Pasta.md", "line": 5, "snippet": "Boil water."},
                {
                    "path": "Recipes/Pasta.md",
                    "line": 6,
                    "snippet": "…" + "x" * 59 + " boil again",
                },
            ],
        ),
    ],
)
def test_search_scopes(tmp_path, query, scope, expected):
    index = LinkIndex(make_vault(tmp_path, SEARCH_VAULT))
    assert index.search(query, scope) == expected
    assert index.search(query, scope, limit=1) == expected[:1]


def test_metadata(tmp_path):
    vault = {
        "n.md": "---\ncreated: 2024-01-02\naliases: Nick\n---\n# Title\n[[o]] #t",
        "o.md": "[[n]]",
    }
    index = LinkIndex(make_vault(tmp_path, vault))
    assert index.metadata("n") == {
        "path": "n.md",
        "frontmatter": {"created": "2024-01-02", "aliases": "Nick"},
        "aliases": ["Nick"],
        "tags": ["t"],
        "headings": [{"level": 1, "text": "Title", "line": 5}],
        "outgoing_count": 1,
        "backlink_count": 1,
        "content_indexed": True,
    }


def test_caller_paths_are_not_whitespace_trimmed(tmp_path):
    # Vault accepts a leading space, so " a.md" and "a.md" are different notes.
    # Link targets are trimmed (Obsidian), so only path-qualified links reach " a.md".
    vault = {"a.md": "", " a.md": "", "n.md": "[[a]] [[ a]] [[./ a]]"}
    index = LinkIndex(make_vault(tmp_path, vault))
    assert index.metadata(" a.md")["path"] == " a.md"
    assert [b["raw"] for b in index.backlinks(" a.md")] == ["[[./ a]]"]
    assert [b["raw"] for b in index.backlinks("a.md")] == ["[[a]]", "[[ a]]"]


# --------------------------------------------------------------------------- moves


@pytest.mark.parametrize(
    ("files", "old", "new", "expected"),
    [
        pytest.param(
            {"a.md": "[[b]] [[b.md|B]] ![[b#H]] [[b#^k]]", "b.md": ""},
            "b.md",
            "c.md",
            {"a.md": "[[c]] [[c.md|B]] ![[c#H]] [[c#^k]]"},
            id="rename-in-place",
        ),
        pytest.param(
            {"a.md": "[[b]] [[dir/b|x]]", "dir/b.md": ""},
            "dir/b.md",
            "other/b.md",
            {"a.md": "[[b]] [[other/b|x]]"},
            id="move-folder-keeps-basename",
        ),
        pytest.param(
            {"a.md": "[[other]] [[note]]", "f1/note.md": "", "f2/other.md": ""},
            "f2/other.md",
            "f2/note.md",
            {"a.md": "[[f2/note]] [[f1/note]]"},
            id="basename-becomes-ambiguous",
        ),
        pytest.param(
            {"a.md": "[t](b.md) [u](<b.md#Sec>) [v](./b.md#x 'T')", "b.md": ""},
            "b.md",
            "new name (1).md",
            {
                "a.md": "[t](new%20name%20%281%29.md) [u](<new name (1).md#Sec>) "
                "[v](./new%20name%20%281%29.md#x 'T')"
            },
            id="markdown-encoding",
        ),
        pytest.param(
            {"x/a.md": "[t](../b.md)", "b.md": ""},
            "b.md",
            "y/b.md",
            {"x/a.md": "[t](../y/b.md)"},
            id="markdown-relative",
        ),
        pytest.param(
            {"a.md": "```\n[[b]]\n```\n`[[b]]` %%[[b]]%% [[b]]\n", "b.md": ""},
            "b.md",
            "c.md",
            {"a.md": "```\n[[b]]\n```\n`[[b]]` %%[[b]]%% [[c]]\n"},
            id="code-untouched",
        ),
        pytest.param(
            {"a.md": "![[img.png]] ![i](img.png)", "img.png": b"\x89PNG"},
            "img.png",
            "pic.png",
            {"a.md": "![[pic.png]] ![i](pic.png)"},
            id="attachment",
        ),
        pytest.param(
            {
                "a.md": "[[d/one]] [[two]]",
                "d/one.md": "[[two]] [r](two.md)",
                "d/two.md": "",
            },
            "d",
            "e/f",
            {"a.md": "[[e/f/one]] [[two]]"},
            id="directory-move",
        ),
        pytest.param(
            {
                "notes/a.md": "[t](../b.md) [[b]] [s](sib.md)",
                "b.md": "",
                "notes/sib.md": "",
            },
            "notes/a.md",
            "deep/er/a.md",
            {"deep/er/a.md": "[t](../../b.md) [[b]] [s](../../notes/sib.md)"},
            id="moved-note-own-links",
        ),
        pytest.param(
            {"a.md": "[[Done]]", "other/Done.md": ""},
            "a.md",
            "Done/a.md",
            {"Done/a.md": "[[other/Done]]"},
            id="implicit-folder-note-shadows-wikilink",
        ),
        pytest.param(
            {"a.md": "[[Done]]", "other/Done.md": "", "d/n.md": ""},
            "d",
            "Done",
            {"a.md": "[[other/Done]]"},
            id="renamed-folder-note-shadows-wikilink",
        ),
        pytest.param(
            {"a.md": "[[Done]]", "other/Done.md": "", "src/Done.md/n.md": ""},
            "src",
            "Done",
            {},
            id="moved-child-directory-reserves-marker-name",
        ),
        pytest.param(
            {"a.md": "[[Done]]", "other/Done.md": ""},
            "a.md",
            "Done/Done.md/a.md",
            {},
            id="nested-folder-reserves-marker-name",
        ),
        pytest.param({"a.md": "[[b]]", "b.md": ""}, "b.md", "b.md", {}, id="no-op"),
        pytest.param(
            {"a.md": "", " a.md": "", "n.md": "[[a]] [[ a]] [[./ a]] [t](./%20a.md)"},
            " a.md",
            "b.md",
            {"n.md": "[[a]] [[ a]] [[./b]] [t](./b.md)"},
            id="leading-space-is-another-file",
        ),
        pytest.param(
            {"Note.md": "", "n.md": "[[Note]]"},
            "NOTE.md",
            "renamed.md",
            {"n.md": "[[renamed]]"},
            id="source-case-differs",
        ),
        pytest.param(
            {"Proj/a.md": "", "n.md": "[[Proj/a]]"},
            "proj",
            "Done",
            {"n.md": "[[Done/a]]"},
            id="directory-case-differs",
        ),
        pytest.param(
            {"café.md": "", "n.md": "[[café]]"},
            "café.md",
            "x.md",
            {"n.md": "[[x]]"},
            id="nfd-on-disk-nfc-argument",
        ),
        pytest.param(
            {
                "résumé/sib.md": "[t](../top.md)",
                "top.md": "[s](./résumé/sib.md)",
            },
            "top.md",
            "résumé/top.md",  # NFC; the existing folder is NFD on disk
            {
                "résumé/sib.md": "[t](top.md)",
                "résumé/top.md": "[s](./sib.md)",
            },
            id="destination-folder-nfd-on-disk",
        ),
    ],
)
def test_plan_link_updates(tmp_path, files, old, new, expected):
    index = LinkIndex(make_vault(tmp_path, files))
    assert index.plan_link_updates(old, new) == expected

    # The hashed variant returns the same plan plus, per planned note, the SHA-256 of
    # the text the rewrite was computed from (moved notes: their pre-move text).
    # Plan keys use on-disk names, so compare with `new` segment-wise, up to NFC.
    def pre_move(path: str) -> str:
        depth = new.count("/") + 1
        parts = path.split("/")
        if nfc("/".join(parts[:depth])) == nfc(new):
            return "/".join([old, *parts[depth:]])
        return path

    plan, hashes = index.plan_link_updates_with_hashes(old, new)
    assert plan == expected
    assert hashes == {
        path: hashlib.sha256(files[pre_move(path)].encode()).hexdigest()
        for path in expected
    }


@pytest.mark.parametrize(
    ("old", "new", "error"),
    [
        ("missing.md", "x.md", NoteNotFoundError),
        ("a.md", "B.md", ValueError),
        ("a.md", "../out.md", ValueError),
        ("a.md", ".trash/a.md", ValueError),
        ("d", "d/sub", ValueError),
    ],
)
def test_plan_link_updates_rejects_invalid_moves(tmp_path, old, new, error):
    index = LinkIndex(make_vault(tmp_path, {"a.md": "", "b.md": "", "d/x.md": ""}))
    with pytest.raises(error):
        index.plan_link_updates(old, new)


def test_plan_link_updates_on_a_case_sensitive_filesystem(tmp_path):
    if case_insensitive(tmp_path):
        pytest.skip("needs a case-sensitive filesystem")
    files = {
        "Note.md": "",
        "note.md": "[[Note]]",
        "Docs/sib.md": "[t](../top.md)",
        "top.md": "",
    }
    index = LinkIndex(make_vault(tmp_path, files))
    with pytest.raises(ValueError, match="ambiguous"):
        index.plan_link_updates("NOTE.md", "x.md")
    assert index.plan_link_updates("Note.md", "x.md") == {"note.md": "[[x]]"}
    # "DOCS" is a new folder here, not "Docs": the destination is not case-folded.
    assert index.plan_link_updates("top.md", "DOCS/top.md") == {
        "Docs/sib.md": "[t](../DOCS/top.md)"
    }
