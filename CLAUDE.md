# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

An **MCP server for one Obsidian vault**. Tools browse the folder tree and link graph, read notes, edit them (whole file, line range, insert), create, move/rename with link repair, and soft-delete. The HTTP server also supervises `ob sync --continuous` (npm `obsidian-headless`, pinned in `package.json`) so the vault stays in sync with Obsidian Sync.

Recorded decisions are in [DECISIONS.md](DECISIONS.md) (treat as final; includes the `ob` CLI findings). User documentation: [README.md](README.md).

## Layout

```
src/
├── server.py           # FastMCP instance, service accessors, all MCP tools (stdio entry)
├── server_remote.py    # FastAPI HTTP entry: path auth, tarpit, health, sync lifespan
├── memory_endpoint.py # Independent tool registry for one restricted bearer credential
├── _version.py
└── services/
    ├── vault.py        # Confined, atomic, fd-relative filesystem access (VaultError codes)
    ├── links.py        # Parser, Obsidian link resolution, graph queries, move planning
    ├── memory.py       # Revision-checked Obsidian records and scoped inventories
    ├── boards.py       # Agent message boards (threads as notes under Agents/Boards)
    ├── recall.py       # Read-only ranking and excerpt selection
    └── sync.py         # ob login/setup bootstrap and `ob sync --continuous` supervisor
integrations/hermes/    # Standalone provider, see docs/hermes.md
tests/                  # test_<module>.py per module; test_tools.py covers the tool layer
tests/docs/             # contract tests for the docs publisher (canonical copy shared across repos)
scripts/verify_auth.py  # endpoint URL calculator
scripts/docs_versioning.py, scripts/publish_versioned_docs.py  # versioned docs (mike) publisher; canonical copies, only the config block in docs_versioning.py is repo-specific
docs/                   # Zensical site: index, getting-started, configuration, tools, api (mkdocstrings from src/)
zensical.toml           # docs site config; requirements-docs.txt pins the docs toolchain
LICENSE                 # Apache-2.0
package.json            # pinned ob CLI (npm, scripts disabled by .npmrc)
Dockerfile              # runtime image (only better-sqlite3's install step runs)
docker-compose.yml      # local run, hardened like the chart
```

`Dockerfile` (two-stage `python:3.14-slim`, Node 22 + `ob`, tini, uid 1000, read-only-root ready) and `docker-compose.yml` (local run) live at the repo root; the Helm chart is maintained separately.

## Commands

All Python runs in the conda env `obsidian-mcp` (Python 3.14):

```bash
conda run -n obsidian-mcp pytest -q              # full suite + coverage floor (80%)
conda run -n obsidian-mcp ruff check .
conda run -n obsidian-mcp ruff format --check .
conda run -n obsidian-mcp mypy src               # strict
conda run -n obsidian-mcp bandit -q -r src
conda run -n obsidian-mcp pip install -r requirements-docs.txt   # once
conda run -n obsidian-mcp zensical build --clean                 # site/ (git-ignored)
```

Run locally without sync: `VAULT_PATH=... OBSIDIAN_SYNC_ENABLED=false HOST=127.0.0.1 MCP_API_KEY="$(openssl rand -hex 32)" python -m src.server_remote` (never an example key; without either credential the server refuses any non-loopback HOST).

## Conventions

- **Tools** live in the `# MCP tools` section of `server.py`. Each tool is a plain function (`read_note`, ...) that tests call directly, plus a `*_tool` wrapper registered with `@mcp.tool(name=..., description=..., title=..., annotations={...})`. Descriptions are Markdown with `## Returns`, `## Use Cases`/`## Related Tools`, and the shared `_PATHS_NOTE`, `_EDIT_PROTOCOL`, `_ERRORS_NOTE` blocks.
- **Envelope**: tool bodies go through `_run()`, which returns `{"ok": True, **payload}` or `{"ok": False, "error": {"code", "message", ...}}`. `VaultError` codes pass through (`conflict` carries `current_sha256`), `NoteNotFoundError` -> `not_found`, `ValueError` -> `invalid_argument`, anything else -> logged exception type + generic `internal_error`. Tools never raise.
- **Annotations**: every tool sets `readOnlyHint`, `idempotentHint`, `openWorldHint: false`, and for writers `destructiveHint`. `test_every_tool_is_registered_with_annotations` pins them; update it when adding a tool.
- **Threading**: tools are plain `def`, so FastMCP runs them in its threadpool. Never make a vault tool `async` without moving the I/O to a thread.
- **Services** come from `get_vault()`, `get_link_index()`, `get_sync_supervisor()`; never construct them in tools. Tests call `server.reset_services()` around each test.
- **Paths** are vault-relative POSIX strings; `Vault` validates them and maps each existing component to its on-disk name (exact name first, else the one NFC-equal entry; several -> `invalid_path`), so a `Vault` result's `path` can differ in Unicode form from the caller's. `LinkIndex` is lenient (`.md` optional, case-insensitive lookup) and read-only; it never whitespace-trims a caller's path, and move planning uses the source's on-disk spelling and refuses an ambiguous one.
- **Writes** go through `Vault` only (dot-prefixed temp file + rename). Never write vault files any other way: `ob` uploads whatever it sees.
- **Tests**: TDD, `pytest.mark.parametrize` for variations, `tmp_path` vaults with `VAULT_PATH` set via `monkeypatch`. Test the wiring in `test_tools.py`; vault/link semantics belong in `test_vault.py`/`test_links.py`.
- **Secrets**: never log or return credentials, the API key or its hash; `sync.py` redacts `ob` output.
- **Note names are private** (DECISIONS.md 15): no note or folder name in a log record above DEBUG. `ob`'s own output is DEBUG-only; INFO gets per-verb counts and the exact `_STATUS_LINES` allowlist in `sync.py`. A failure's `ob` text goes in `_SyncFailure.detail` (kept in `last_error`, logged at DEBUG), never in `reason`, which is logged at WARNING.

## Gotchas

1. **Single-file pytest runs fail the coverage floor** (`--cov` and `fail_under = 80` come from `pyproject.toml`). Run the full suite, or add `--no-cov` for a quick focused run.
2. **`move_path` ordering**: link rewrites are planned with `LinkIndex.plan_link_updates_with_hashes` *before* `Vault.move`, then written with `expected_sha256` set to the planning-time hash, so a note that sync changed in between is skipped (`links_skipped`), not clobbered. Plan keys are post-move paths; `move_path` first maps the destination's existing folders to their on-disk names (`LinkIndex.destination_on_disk`) and passes that one string to both the plan and `Vault.move`.
3. **Dot paths are invisible**: `.obsidian`, `.trash` and the vault's temp files are refused by `Vault` and skipped by `LinkIndex`; `ob` ignores them too. `delete_path` is the only writer into `.trash`.
4. **`LinkIndex` rescans on every query** by `(mtime_ns, size)`; there is no watcher and no cache to invalidate. The scan is fd-relative (`O_DIRECTORY|O_NOFOLLOW` per component, like `Vault`) and skips symlinks; it holds at most 32 directory fds, reopening evicted folders the same way.
5. **`MD5_SALT` is a misnomer**: the auth hash is SHA-256 (`server_remote.compute_api_key_hash`, `scripts/verify_auth.py`).
6. **`ob sync` needs `better-sqlite3`'s native addon**, whose install script `.npmrc` disables. Do not re-enable scripts globally.
7. **npm**: no `npx`; `.npmrc` enforces a release-age cooldown and `ignore-scripts`. Never override them.
