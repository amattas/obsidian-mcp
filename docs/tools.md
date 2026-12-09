# MCP Tools

The server exposes 17 tools. Every tool returns a JSON object with `"ok": true` plus its payload, or `"ok": false` with `"error": {"code", "message", ...}`; a tool body never raises.

Arguments that do not match a tool's input schema (for example `scope="bogus"` or `start_line="x"`) are rejected by FastMCP's validation before the tool runs. They come back as an MCP error result (`isError: true`) instead of this envelope.

All tools are annotated `openWorldHint: false`. Read-only tools are also marked idempotent.

## Navigation and search

| Tool | Purpose | Annotations |
|---|---|---|
| `list_directory(path="", depth=1)` | Files and folders in one folder (depth is capped at 10) | read-only |
| `get_vault_tree(depth=3)` | Compact text tree of the whole vault, with directory and file counts | read-only |
| `search_notes(query, scope="name", limit=50)` | Substring search; `scope` is `name` (file name or alias), `content` or `tag`; `limit` is capped at 200 | read-only |

Listings over 10,000 entries fail with `too_large`; use a smaller depth or list one folder at a time.

## Notes and links

| Tool | Purpose | Annotations |
|---|---|---|
| `get_note_metadata(path)` | Frontmatter, aliases, tags, headings with line numbers, link counts, size, modified, `sha256`, `line_count` | read-only |
| `get_outgoing_links(path)` | Links written in a note, resolved | read-only |
| `get_backlinks(path)` | Notes linking to a note, with line and context | read-only |
| `get_graph_neighborhood(path, depth=1, limit=200)` | Nodes and edges around a note; `depth` is capped at 5, `limit` at 1000 | read-only |
| `list_tags()` | Every tag with its note count | read-only |
| `read_note(path, start_line=None, end_line=None, line_numbers=False)` | Whole note or a 1-based inclusive line range | read-only |

Links are resolved the way Obsidian resolves them. Path lookup in the link index is lenient: `.md` is optional and matching is case-insensitive.

## Writing

| Tool | Purpose | Annotations |
|---|---|---|
| `create_note(path, content, overwrite=False)` | New note; `overwrite=true` replaces an existing one | destructive, idempotent |
| `update_note(path, content, expected_sha256=None)` | Replace a note's whole text | destructive, idempotent |
| `replace_lines(path, start_line, end_line, content, expected_sha256=None)` | Replace a line range; empty `content` deletes it | destructive |
| `insert_lines(path, before_line, content, expected_sha256=None)` | Insert before a line; `line_count + 1` appends | additive |
| `create_directory(path)` | Folder and missing parents | additive, idempotent |
| `move_path(source, destination, update_links=True)` | Move or rename a file or folder, repairing links | destructive, idempotent |
| `delete_path(path)` | Move to `.trash/` | destructive, idempotent |

## Sync

| Tool | Purpose | Annotations |
|---|---|---|
| `sync_status()` | State of the `ob sync` supervisor: `state`, `pid`, `restarts`, `last_exit_code`, `last_started`, `last_output_at`, `last_error` (redacted) | read-only |

`state` is one of `disabled`, `starting`, `bootstrapping`, `running`, `backoff`, `failed` or `stopped`; see [Configuration](configuration.md#how-sync-works). Edits are written to the vault immediately and uploaded when sync is `running`; in other states they are uploaded once it recovers.

## Editing protocol

1. `read_note(path, line_numbers=True)` returns the text with `"<n>| "` prefixes, plus the whole file's `sha256` and `line_count` (also for ranges).
2. Call `replace_lines`, `insert_lines` or `update_note` with that `sha256` as `expected_sha256`.
3. Each successful edit returns the new `sha256` for the next edit.
4. On `conflict` (the error carries `current_sha256`), the file changed in between, usually because Obsidian Sync downloaded a remote edit. Re-read, re-apply, retry.

Lines are 1-based and ranges inclusive. For long notes, call `get_note_metadata` first (it lists headings with line numbers) and read ranges instead of the whole file.

## Move and link repair

`move_path` takes the full new path as `destination`, not a folder to move into: to move `Inbox/Idea.md` into `Projects`, pass `Projects/Idea.md`. The destination must not exist; missing parent folders are created.

With `update_links=true` (the default), the server plans the link rewrites before moving, performs the move, then writes each rewrite only if that note still has the content the plan was computed from (the sync process can change files at any time). Notes that changed are returned in `links_skipped` with a reason; the move itself is never rolled back for that. If the move fails, nothing is rewritten. The result carries `path`, `previous_path`, `type`, `links_updated` and `links_skipped`.

## Soft delete

`delete_path` moves a file or folder to the vault's `.trash/` and returns `trash_path` (a number is appended if the name is taken). Restore it from `.trash` in Obsidian; this server cannot read `.trash`. Links to a deleted note are left as they are and become unresolved.

## Unicode in paths

A file or folder synced from macOS can have a name in Unicode NFD form while the client sends NFC (or the reverse); on Linux these are different names. Each path component is matched exactly first. If no entry has that exact name, the one entry with the same NFC form is used, and results report the name as it is on disk. If several entries match that way, the call fails with `invalid_path`. New files and folders are created with the name as given.

## Error codes

`invalid_path`, `invalid_range`, `invalid_argument`, `not_found`, `already_exists`, `conflict`, `too_large`, `not_text`, `not_a_directory`, `is_a_directory`, `internal_error`.

Unexpected failures are logged with a traceback and returned as `internal_error` with a generic message; no server paths or exception text reach the client.
