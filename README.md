# Obsidian MCP Server

A Model Context Protocol (MCP) server that gives an LLM client access to an Obsidian vault: browse the folder tree and the link graph, read notes, make whole-file, line-range and insert edits, create notes and folders, move or rename with link repair, and soft-delete. The server also supervises `ob sync --continuous` (Obsidian's headless sync CLI, npm package `obsidian-headless`), so the vault on disk stays in sync with Obsidian Sync and the user's other devices.

The container image is built from the `Dockerfile` in this repository (see [Run with Docker](#run-with-docker)). The Helm chart (GKE, 5Gi RWO volume at `/data`, single replica) is maintained separately.

## Features

- **Shared agent memory** keeps global preferences and project knowledge as readable notes in `Agents/Memories/` (any subfolder; notes you write there yourself are memories too and get a `memory_id` property on the first full-server enrollment scan; titles are unique, and `tags` and `categories` are searchable). Ordinary note tools skip this folder.
- **Agent boards** give agent tools sharing the vault a message board: threads are readable notes in `Agents/Boards/<board>/`, each post a `### author · time` heading, and `check_boards(since=...)` returns everything newer than an agent's last-seen time. Ordinary note tools skip this folder; the memory-only route has no board tools.
- **Navigation**: folder listings, a compact tree of the whole vault, search by name/alias, content or tag
- **Link graph**: outgoing links and backlinks resolved the way Obsidian resolves them, graph neighborhoods, tag counts
- **Safe editing**: every read returns the file's SHA-256; edits accept it as `expected_sha256` and fail with `conflict` instead of overwriting a change made by sync
- **Atomic writes**: temp file in the same folder, fsync, rename; the sync watcher never sees a half-written note
- **Move with link repair**: wikilinks and Markdown links in other notes (and relative links inside moved notes) are rewritten
- **Soft delete**: deleted items go to the vault's `.trash/`, recoverable in Obsidian
- **Confinement**: paths are vault-relative; `..`, absolute paths, symlinks and dot-folders (`.obsidian`, `.trash`) are refused
- **[Hermes memory provider](docs/hermes.md)** with ranked recall, an independent memory token and optional revision-checked writes
- **HTTP API** with separate full-vault and memory-only routes

## Full-vault MCP tools

Every tool returns a JSON object with `"ok": true` plus its payload, or `"ok": false` with `"error": {"code", "message", ...}`; a tool body never raises. Arguments that do not match the tool's input schema (for example `scope="bogus"` or `start_line="x"`) are rejected by FastMCP's validation before the tool runs, so they come back as an MCP error result (`isError: true`) instead of this envelope. All tools are annotated `openWorldHint: false`.

| Tool | Purpose | Annotations |
|---|---|---|
| `list_directory(path="", depth=1)` | Files and folders in one folder | read-only |
| `get_vault_tree(depth=3)` | Compact text tree of the whole vault | read-only |
| `search_notes(query, scope="name", limit=50)` | Substring search; `scope` is `name`, `content` or `tag` | read-only |
| `get_note_metadata(path)` | Frontmatter, aliases, tags, headings, link counts, size, modified, sha256, line_count | read-only |
| `get_outgoing_links(path)` | Links written in a note, resolved | read-only |
| `get_backlinks(path)` | Notes linking to a note, with line and context | read-only |
| `get_graph_neighborhood(path, depth=1, limit=200)` | Nodes and edges around a note | read-only |
| `list_tags()` | Every tag with its note count | read-only |
| `read_note(path, start_line=None, end_line=None, line_numbers=False)` | Whole note or a 1-based inclusive line range | read-only |
| `create_note(path, content, overwrite=False)` | New note; `overwrite=true` replaces an existing one | destructive, idempotent |
| `update_note(path, content, expected_sha256=None)` | Replace a note's whole text | destructive, idempotent |
| `replace_lines(path, start_line, end_line, content, expected_sha256=None)` | Replace (or, with empty `content`, delete) a line range | destructive |
| `insert_lines(path, before_line, content, expected_sha256=None)` | Insert before a line; `line_count + 1` appends | additive |
| `create_directory(path)` | Folder and missing parents | additive, idempotent |
| `move_path(source, destination, update_links=True)` | Move or rename a file or folder, repairing links | destructive, idempotent |
| `delete_path(path)` | Move to `.trash/` | destructive, idempotent |
| `install_memory` | Get setup instructions for Hermes, Codex, Claude Code or a generic client | read-only |
| `list_memories` | List memory metadata (titles, tags, categories, revisions) without content | may add IDs |
| `recall_memories` | Rank live excerpts by terms, tags and title without stamping IDs | read-only |
| `search_memories` | Search global and selected project memories | may add IDs |
| `get_memory` | Read one memory and its current revision | may add IDs |
| `add_memory` | Save a global or project memory | additive |
| `update_memory` | Replace a memory at a known revision | destructive |
| `remove_memory` | Clear content and retain a deletion marker | destructive |
| `optimize_memories` | Find candidates, preview proposed changes or apply an approved preview | destructive on apply |
| `list_boards()` | Boards with thread counts and latest activity | read-only |
| `list_threads(board, status=None, since=None, limit=100, offset=0)` | Threads on a board, most recently active first | read-only |
| `read_thread(board, thread, since=None, limit=100, offset=0)` | A thread's messages, oldest first | read-only |
| `check_boards(since=None, board=None, limit=100)` | Every message newer than `since`, across boards | read-only |
| `create_thread(board, title, author, content)` | Start a thread (and board) with its first message | additive |
| `reply_to_thread(board, thread, author, content)` | Append a message | additive |
| `set_thread_status(board, thread, status)` | Close or reopen a thread | idempotent |
| `sync_status()` | State of the `ob sync` supervisor | read-only |

Read-only tools are also marked idempotent.

### Shared agent memory

For Hermes, follow [the provider setup](docs/hermes.md) or request `install_memory(client="hermes")` on the full server. For other clients, ask the connected agent to call `install_memory` with `client="codex"`, `"claude-code"` or `"generic"`. Review the proposed change to the client's instructions. The tool returns setup text and leaves local files untouched.

[Memory tools and examples](docs/tools.md#shared-agent-memory) covers how two clients share a project, reconcile changes and review proposed merges. The full-vault credential permits every project. The memory-only credential enforces its project and role on the server.

### Agent boards

[Agent boards](docs/tools.md#agent-boards) covers the thread note format and how agents poll with a `since` cursor.

### Editing protocol

1. `read_note(path, line_numbers=True)` returns the text with `"<n>| "` prefixes, plus the whole file's `sha256` and `line_count` (also for ranges).
2. Call `replace_lines`, `insert_lines` or `update_note` with that `sha256` as `expected_sha256`.
3. Each successful edit returns the new `sha256` for the next edit.
4. On `conflict` (the error carries `current_sha256`), the file changed in between, usually because Obsidian Sync downloaded a remote edit: re-read, re-apply, retry.

Lines are 1-based and ranges inclusive. For long notes, call `get_note_metadata` first (it lists headings with line numbers) and read ranges instead of the whole file.

### Error codes

`invalid_path`, `invalid_range`, `invalid_argument`, `not_found`, `already_exists`, `conflict`, `too_large`, `not_text`, `not_a_directory`, `is_a_directory`, `internal_error`. Unexpected failures are logged with a traceback and returned as `internal_error` with a generic message; no server paths or exception text reach the client. Listings over 10,000 entries fail with `too_large`; use a smaller depth or list one folder at a time.

### Unicode in paths

A file or folder synced from macOS can have a name in Unicode NFD form while the client sends NFC (or the reverse); on Linux these are different names. Each path component is matched exactly first; if no entry has that exact name, the one entry with the same NFC form is used, and results report the name as it is on disk. If several entries match that way, the call fails with `invalid_path`. New files and folders are created with the name as given.

### Move and link repair

`move_path` plans the link rewrites before moving, performs the move, then writes each rewrite only if that note still has the content the plan was computed from (the sync process can change files at any time). Notes that changed are returned in `links_skipped` with a reason; the move itself is never rolled back for that. If the move fails, nothing is rewritten.

## Authentication

Use a separate [memory credential](docs/hermes.md) for Hermes. Set `MCP_MEMORY_TOKEN` to expose `/mcp` with a limited set of tools and a default read-only role. Supply the token in the Authorization header using the Bearer scheme. The memory route rejects requests with a browser Origin, missing or duplicate credentials, and invalid credentials before opening the vault. The service expects a TLS-terminating gateway for remote traffic. Do not log authorization headers or request bodies.

The two credentials are independent. Setting only the memory token keeps the full-vault HTTP service disabled. Setting both preserves the existing full-vault route. MCP requests have a 30-second body deadline (408) and a configurable byte limit (413). The server accepts only one Content-Length header.

With `MCP_API_KEY`, full-vault clients use this path:

```
https://your-domain.com/app/{MCP_API_KEY}/{HASH}/mcp
```

`HASH` is the hex **SHA-256** of `MD5_SALT + MCP_API_KEY` (or of the key alone when no salt is set). The variable is called `MD5_SALT` for compatibility with the sibling servers; no MD5 is involved.

- `/app/health` is public and returns only status, version, whether services are initialized, and the sync state.
- When the full-vault key is configured, any other path under `/app/` that does not start with the correct `/app/{MCP_API_KEY}/{HASH}/` prefix (wrong key or hash, missing parts, the bare prefix without a trailing path) is answered with an empty 404 after a 30-second delay. At most 64 delayed requests are held at once. Further misses get an immediate 404. This happens before, and independently of, vault initialization, so a wrong guess looks the same whether or not the vault is available. Failed attempts are logged with the source IP, never with the path.
- A request with the correct prefix but an unknown subpath (anything other than `.../mcp`) gets a plain 404 without the delay. Only authenticated requests to enabled routes initialize the vault services, and only they can get a 503 when that initialization fails.
- The key may contain only ASCII letters and digits, `-` and `_`, with at least one letter or digit (no other characters, no non-ASCII letters, no trailing newline). Any other key stops the server at startup; the message never repeats the key. Generate one with `openssl rand -hex 32`.
- With neither credential the full server runs unauthenticated at `/mcp`, and only on a loopback address: it refuses to start, with a message on stderr and exit status 1, unless `HOST` is `localhost`, an address in `127.0.0.0/8` or `::1` (surrounding whitespace, case and one pair of IPv6 brackets do not matter: `[::1]` binds `::1`; IPv4-mapped and zone-scoped forms such as `::ffff:127.0.0.1` or `::1%lo0`, and `[[::1]]`, are refused). Before logging endpoints or starting uvicorn the server test-binds every address `HOST` resolves to on `PORT`, and exits 1 with `Cannot listen on HOST=... PORT=...: <reason>` if one fails. The default `HOST` is `0.0.0.0`, so a keyless start needs `HOST=127.0.0.1` (or a key). In that mode every request, `/app/health` included, needs a loopback `Host` header (else 421) and, if it sends an `Origin`, a loopback one (else 403, `Origin: null` included). The check runs before the vault is initialized (DNS-rebinding protection). With a key, `/app/health` is public for any `Host`.
- Only `python -m src.server_remote` serves HTTP, and only it applies authentication and the bind check. `python -m src.server` is stdio-only, whatever `FASTMCP_TRANSPORT` says. Do not serve the `mcp` object from `src/server.py` over HTTP in any other way: it would have no authentication.

Calculate the endpoint URL with `scripts/verify_auth.py` (it redacts the key and hash unless you pass `--show-secrets`):

```bash
python scripts/verify_auth.py --domain your-domain.com   # supply the two values through the environment
python scripts/verify_auth.py --domain localhost:8080 --no-https   # reads MCP_API_KEY / MD5_SALT from the environment
```

## Configuration

The server reads the environment, plus `.env` and `.env.local` in the working directory and in `src/` (existing environment variables win).

### Server

| Variable | Default | Description |
|---|---|---|
| `MCP_API_KEY` | unset | Enable the full-vault path endpoint |
| `MCP_MEMORY_TOKEN` | unset | Independent bearer credential for `/mcp`. Use 32–256 URL-safe ASCII letters, digits, underscores or hyphens with at least one letter or digit |
| `MCP_MEMORY_ACCESS` | `read` | `read` allows lookup, `edit` adds create and update, `manage` also permits removal |
| `MCP_MEMORY_PROJECT` | unset | Restrict the memory route to global reads and writes by default. With a key, allow global plus that project for reads and only that project for writes |
| `MCP_MAX_REQUEST_BYTES` | `4194304` | Positive byte limit for both MCP routes, applied before vault initialization |
| `MD5_SALT` | empty | Salt prepended to the key before SHA-256 hashing |
| `HOST` | `0.0.0.0` | Bind address. Surrounding whitespace is trimmed, case is ignored and one pair of IPv6 brackets is dropped (`[::1]` binds `::1`); that one value is checked, bound and logged. With neither credential only `localhost`, `127.0.0.0/8` and `::1` are accepted (not `::ffff:127.0.0.1`, `::1%lo0` or `[[::1]]`). Exits 1 with one line on stderr if there is no credential and `HOST` is not loopback, or if `HOST`/`PORT` cannot be bound (address not configured, port in use, name not resolvable or encodable) |
| `PORT` | `8080` | Listen port, an integer from 1 to 65535 (surrounding whitespace allowed); anything else exits 1 with a message on stderr |
| `DEBUG` | `false` | `true` enables debug logging |
| `VAULT_PATH` | required | Vault directory; created (mode 0700) if missing |
| `MAX_FILE_BYTES` | `2000000` | Largest file read, written or indexed, in bytes |

### Obsidian Sync

| Variable | Default | Description |
|---|---|---|
| `OBSIDIAN_SYNC_ENABLED` | `true` | `false` runs the server without `ob sync` |
| `OB_PATH` | `ob` | Path to the `ob` executable |
| `OBSIDIAN_VAULT` | unset | Remote vault name or id; required until the vault directory is linked |
| `OBSIDIAN_DEVICE_NAME` | `obsidian-mcp` | Device name shown in Obsidian Sync (ob's own default is the hostname, which changes on every rollout) |
| `OBSIDIAN_EMAIL` | unset | Obsidian account email; required whenever a login is needed |
| `OBSIDIAN_PASSWORD` | unset | Obsidian account password; required whenever a login is needed |
| `OBSIDIAN_VAULT_PASSWORD` | unset | End-to-end encryption password of the remote vault (for the first link) |
| `OBSIDIAN_TOTP_SECRET` | unset | Base32 TOTP seed if the account uses 2FA; the server derives the current code |
| `XDG_CONFIG_HOME` | `$HOME/.config` | On Linux, `ob` keeps its state in `$XDG_CONFIG_HOME/obsidian-headless`; point it at persistent storage |

`OBSIDIAN_SYNC_ENABLED` accepts `1/true/yes/on` and `0/false/no/off`; any other value, a missing `VAULT_PATH` with sync enabled, or an invalid TOTP seed puts sync in the `failed` state at startup.

## How sync works

When the HTTP server starts, a supervisor runs in the background (the server is healthy and serves the vault while it settles):

1. **Bootstrap** (before every start or restart, idempotent, local checks only):
   - `ob sync-list-local --json`: is `VAULT_PATH` already linked?
   - `ob sync-status`: is a login token stored?
   - If either is missing: `ob login --email ... [--mfa <code>]` with the password on stdin, then (if not linked) `ob sync-setup --vault $OBSIDIAN_VAULT --path $VAULT_PATH --device-name ...` with the vault password on stdin. Passwords never go on the command line; only the email and the 30-second TOTP code do.
2. **Run** `ob sync --path $VAULT_PATH --continuous` as a child in its own process group, with an allow-listed environment (no `OBSIDIAN_*`, `MCP_*` or cloud credentials).
3. **Supervise**: transient failures back off from 2 s to 5 min; credential or configuration failures (bad password, missing vault, expired subscription, missing native addon) go to `failed` and back off from 15 min to 6 h. A rejected token triggers one fresh login. All `ob` output is redacted before it is logged, and `ob`'s own lines (per-file paths, errors, login and setup output) are logged at DEBUG only, because note names are private (DECISIONS.md 15). At INFO the log shows `ob[<pid>]: sync activity: downloaded=N uploaded=N deleted=N` at most every 30 s while files move, a fixed set of path-free status lines (`Connecting...`, `Fully synced`, ...), a WARNING with the number of withheld error lines, and each back-off with the supervisor's own reason. `sync_status()` still returns the full `last_error`. See [Sync logging](docs/configuration.md#sync-logging).
4. **Stop** on shutdown: SIGTERM to the group, SIGKILL after 20 s. With uvicorn's 10 s graceful shutdown in front, a shutdown can take about 37 s, so give the pod a `terminationGracePeriodSeconds` of at least 40, and run the server under an init process (`tini`, `docker run --init`) so the killed `ob` processes are reaped (see DECISIONS.md 8 and 9).

`sync_status()` and `/app/health` report the state: `disabled`, `starting`, `bootstrapping`, `running`, `backoff`, `failed` or `stopped`.

### Where `ob` keeps state

On Linux `ob` uses `$XDG_CONFIG_HOME/obsidian-headless` (else `$HOME/.config/obsidian-headless`); on macOS and Windows, `$HOME/.obsidian-headless`. It holds:

- `auth_token`: the account login token
- `sync/<vaultId>/config.json`: the linked vault path and the **derived vault encryption key**
- `sync/<vaultId>/state.db`: the sync database
- `sync/<vaultId>/sync.log`: all `ob sync` output, appended and never rotated

In a container keep `XDG_CONFIG_HOME` on the persistent volume (the image and the chart use `/data/home/.config`) so the login and the vault link survive restarts. `ob` matches `--path` against the stored path lexically, so always use the same spelling of `VAULT_PATH`.

`ob` also writes `.obsidian/` and a lock directory `.obsidian/.sync.lock` inside the vault, and ignores every path with a component starting with `.`. Only one `ob sync` may run per vault.

## Local development

Requirements: conda (Miniforge), Python 3.14, Node.js 22 or later (only to run sync).

```bash
conda create -n obsidian-mcp -c conda-forge python=3.14
conda activate obsidian-mcp
pip install -e ".[dev]"

# Run the tests (coverage floor 80%) and the lint gate
pytest -q
ruff check . && ruff format --check . && mypy src && bandit -q -r src
```

Run the HTTP server against a scratch vault without sync, on loopback only, with a freshly generated key (never reuse a key copied from an example):

```bash
export MCP_API_KEY="$(openssl rand -hex 32)" MD5_SALT="$(openssl rand -hex 16)"
VAULT_PATH=$PWD/scratch-vault OBSIDIAN_SYNC_ENABLED=false HOST=127.0.0.1 \
  python -m src.server_remote
python scripts/verify_auth.py --domain localhost:8080 --no-https --show-secrets   # reads MCP_API_KEY / MD5_SALT
```

`python -m src.server` serves the same tools over stdio only (it ignores `FASTMCP_TRANSPORT`), without the sync supervisor.

To run sync locally, install the pinned CLI with `npm ci` (the repository's `.npmrc` disables install scripts and enforces a release-age cooldown) and set `OB_PATH=$PWD/node_modules/.bin/ob`. `ob sync` also needs the `better-sqlite3` native addon, whose install script is disabled by that `.npmrc`; build that one package explicitly (`npm rebuild better-sqlite3`) after reviewing it. Without it the supervisor reports `failed` with a clear reason.

## Run with Docker

The `Dockerfile` builds a two-stage `python:3.14-slim` image with Node 22 (the `node` binary from `node:22-slim`) and the pinned `ob` CLI. `ob` is installed with `npm ci` under the repository's `.npmrc` (install scripts off); the only install step that runs is `better-sqlite3`'s (`npm rebuild better-sqlite3 --ignore-scripts=false`, which downloads its prebuilt addon), and the build fails if the addon does not load. The image runs as uid/gid 1000 (`mcp`) under `tini` (PID 1, reaps the `ob` processes), starts `python -m src.server_remote` on port 8080, and needs no writable path except `/data` and `/tmp`, so it runs with a read-only root filesystem. Defaults: `HOME=/data/home`, `XDG_CONFIG_HOME=/data/home/.config`, `VAULT_PATH=/data/vault`; `ob` is on `PATH`.

```bash
docker build -t obsidian-mcp:dev .
docker compose up -d      # builds if needed; health at http://127.0.0.1:8080/app/health
docker compose down       # add -v to delete the data volume (vault and ob state)
```

`docker-compose.yml` mirrors the chart's hardening (read-only root, `/tmp` tmpfs, uid 1000, all capabilities dropped, named volume at `/data`, 45 s stop grace period). Set `MCP_MEMORY_TOKEN` for memory access or `MCP_API_KEY` and `MD5_SALT` for full access. For sync, put `OBSIDIAN_SYNC_ENABLED=true` plus the `OBSIDIAN_*` variables in a git-ignored `.env` next to it; sync is off by default and the published port is bound to 127.0.0.1 only. The container binds `0.0.0.0` internally and requires at least one credential.

## Security notes

- **Secrets at rest**: the `ob` state directory holds the account token and the derived vault encryption key. On the deployment they live on the `/data` volume; anyone who can read that volume can read the vault. Protect it like the passwords themselves.
- **Key in the URL**: the API key and its hash are part of the endpoint path. Use HTTPS only, keep access logs off, and make sure proxies in front do not log paths. The server disables uvicorn's access log. Redaction applies to every log record in the process as it is created (any logger, including FastMCP's and uvicorn's, and handlers added later); a record that cannot be redacted is replaced by a placeholder. If the access log is turned on anyway (or `--log-level trace`), a request target is printed only when it is exactly `/app/health`; every other target, including its query string, is shown as `[REDACTED]`, and the scope's query string, root path and headers are always hidden. Other log messages, arguments (including dicts with a `path` key), tracebacks and stack info only have the configured credential values of eight or more characters and the key hash masked (case-insensitively, also when percent-encoded), so vault paths stay readable. A key shorter than 8 characters is not masked (startup warns about it); its hash always is. Fields added with `extra=` and records built with `logging.makeLogRecord` bypass redaction; the server uses neither.
- **DEBUG logging is not for production**: with `DEBUG=true`, the vault service logs the paths it is given, the sync supervisor logs every `ob` output line (note paths included), and `sse_starlette` logs every response chunk, so anything a client puts into a tool argument, its own key included, can end up in the log. Without it, the sync supervisor and the link index log no note names; a traceback of an unexpected error can still contain one (DECISIONS.md 10).
- **Credentials in the pod**: the account and vault passwords come from the environment (on GKE: 1Password, then GCP Secret Manager, then an ExternalSecret) and reach `ob` on stdin. Only the email and the short-lived TOTP code appear in the process list during login.
- **One sync client per device**: do not run the Obsidian desktop app's Sync and headless sync on the same device; they would sync the same files against each other.
- **Full-vault clients** have read/write access. Treat the path URL and the separate memory token as credentials. The memory route cannot invoke ordinary file or sync tools.

## Out of scope

Binary attachment upload and editing, Obsidian Publish, and editing `.obsidian` configuration.
