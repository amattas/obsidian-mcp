# Configuration

The server reads the environment, plus `.env` and `.env.local` in the working directory and in `src/` (existing environment variables win).

## Server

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

## Obsidian Sync

| Variable | Default | Description |
|---|---|---|
| `OBSIDIAN_SYNC_ENABLED` | `true` | `false` runs the server without `ob sync` |
| `OB_PATH` | `ob` | Path to the `ob` executable |
| `OBSIDIAN_VAULT` | unset | Remote vault name or id; required until the vault directory is linked |
| `OBSIDIAN_DEVICE_NAME` | `obsidian-mcp` | Device name shown in Obsidian Sync (`ob`'s own default is the hostname, which changes on every rollout) |
| `OBSIDIAN_EMAIL` | unset | Obsidian account email; required whenever a login is needed |
| `OBSIDIAN_PASSWORD` | unset | Obsidian account password; required whenever a login is needed |
| `OBSIDIAN_VAULT_PASSWORD` | unset | End-to-end encryption password of the remote vault (for the first link) |
| `OBSIDIAN_TOTP_SECRET` | unset | Base32 TOTP seed if the account uses 2FA; the server derives the current code |
| `XDG_CONFIG_HOME` | `$HOME/.config` | On Linux, `ob` keeps its state in `$XDG_CONFIG_HOME/obsidian-headless`; point it at persistent storage |

`OBSIDIAN_SYNC_ENABLED` accepts `1/true/yes/on` and `0/false/no/off`. Any other value, a missing `VAULT_PATH` with sync enabled, or an invalid TOTP seed puts sync in the `failed` state at startup.

The docker image defaults to `HOME=/data/home`, `XDG_CONFIG_HOME=/data/home/.config` and `VAULT_PATH=/data/vault`.

## Authentication

Use a separate [memory credential](hermes.md) for Hermes. Set `MCP_MEMORY_TOKEN` to expose `/mcp` with a limited set of tools and a default read-only role. Supply the token in the Authorization header using the Bearer scheme. The memory route rejects requests with a browser Origin, missing or duplicate credentials, and invalid credentials before opening the vault. The service expects a TLS-terminating gateway for remote traffic. Do not log authorization headers or request bodies.

The two credentials are independent. Setting only the memory token keeps the full-vault HTTP service disabled. Setting both preserves the existing full-vault route. MCP requests have a 30-second body deadline (408) and a configurable byte limit (413). The server accepts only one Content-Length header.

With `MCP_API_KEY`, full-vault clients use this path:

```text
https://your-domain.com/app/{MCP_API_KEY}/{HASH}/mcp
```

`HASH` is the hex **SHA-256** of `MD5_SALT + MCP_API_KEY`, or of the key alone when no salt is set. The variable is called `MD5_SALT` for compatibility with the sibling servers; no MD5 is involved.

- `/app/health` is public and returns only status, version, whether services are initialized, and the sync state.
- When the full-vault key is configured, any other path under `/app/` that does not start with the correct `/app/{MCP_API_KEY}/{HASH}/` prefix (wrong key or hash, missing parts, the bare prefix without a trailing path) is answered with an empty 404 after a 30-second delay. At most 64 delayed requests are held at once. Further misses get an immediate 404. This happens before, and independently of, vault initialization, so a wrong guess looks the same whether or not the vault is available. Failed attempts are logged with the source IP, never with the path.
- A request with the correct prefix but an unknown subpath (anything other than `.../mcp`) gets a plain 404 without the delay. Only authenticated requests to enabled routes initialize the vault services, and only they can get a 503 when that initialization fails.
- The key may contain only ASCII letters and digits, `-` and `_`, with at least one letter or digit (no other characters, no non-ASCII letters, no trailing newline). Any other key stops the server at startup; the message never repeats the key. Generate one with `openssl rand -hex 32`.
- With neither credential the full server runs unauthenticated at `/mcp`, and only on a loopback address: it refuses to start, with a message on stderr and exit status 1, unless `HOST` is `localhost`, an address in `127.0.0.0/8` or `::1` (surrounding whitespace, case and one pair of IPv6 brackets do not matter: `[::1]` binds `::1`; IPv4-mapped and zone-scoped forms such as `::ffff:127.0.0.1` or `::1%lo0`, and `[[::1]]`, are refused). Before logging endpoints or starting uvicorn the server test-binds every address `HOST` resolves to on `PORT`, and exits 1 with `Cannot listen on HOST=... PORT=...: <reason>` if one fails. The default `HOST` is `0.0.0.0`, so a keyless start needs `HOST=127.0.0.1` (or a key). In that mode every request, `/app/health` included, needs a loopback `Host` header (else 421) and, if it sends an `Origin`, a loopback one (else 403, `Origin: null` included). The check runs before the vault is initialized (DNS-rebinding protection). With a key, `/app/health` is public for any `Host`.
- Only `python -m src.server_remote` serves HTTP, and only it applies authentication and the bind check. `python -m src.server` is stdio-only, whatever `FASTMCP_TRANSPORT` says. Do not serve the `mcp` object from `src/server.py` over HTTP in any other way: it would have no authentication.

Calculate the endpoint URL with `scripts/verify_auth.py`. It redacts the key and hash unless you pass `--show-secrets`:

```bash
python scripts/verify_auth.py --domain your-domain.com   # supply the two values through the environment
python scripts/verify_auth.py --domain localhost:8080 --no-https   # reads MCP_API_KEY / MD5_SALT from the environment
```

## How sync works

When the HTTP server starts, a supervisor runs in the background. The server is healthy and serves the vault while it settles.

1. **Bootstrap** (before every start or restart, idempotent, local checks only):
    - `ob sync-list-local --json`: is `VAULT_PATH` already linked?
    - `ob sync-status`: is a login token stored?
    - If either is missing: `ob login --email ... [--mfa <code>]` with the password on stdin, then (if not linked) `ob sync-setup --vault $OBSIDIAN_VAULT --path $VAULT_PATH --device-name ...` with the vault password on stdin.
2. **Run** `ob sync --path $VAULT_PATH --continuous` as a child in its own process group, with an allow-listed environment (no `OBSIDIAN_*`, `MCP_*` or cloud credentials).
3. **Supervise**: transient failures back off from 2 s to 5 min. Credential or configuration failures (bad password, missing vault, expired subscription, missing native addon) go to `failed` and back off from 15 min to 6 h. A rejected token triggers one fresh login. All `ob` output is redacted before it is logged.
4. **Stop** on shutdown: SIGTERM to the group, SIGKILL after 20 s.

### Sync logging

`ob` prints a line per file with the note's vault-relative path, and its errors often contain paths too. Note names are private and logs usually leave the host, so `ob`'s own lines are logged at DEBUG only. At INFO and above the supervisor logs:

| Level | Record | When |
|---|---|---|
| INFO | `ob[<pid>]: sync activity: downloaded=N uploaded=N deleted=N` | At most once per 30 s while files move, and once when `ob` exits. Counts lines that start with `Downloading`, `Uploading` and `Deleting` / `Removing local-only` |
| INFO | `ob[<pid>]: <status>` | Only these exact `ob` lines: `Starting sync:`, `Waiting to connect to server`, `Connecting...`, `Connection successful. Detecting changes...`, `Disconnected from server`, `Fully synced`, `Received signal to shut down...` |
| WARNING | `ob[<pid>]: N lines of error output withheld; enable DEBUG to see them` | Same rate as the activity summary |
| WARNING | `Obsidian sync <state>: <reason> (retrying in Ns)[; ob output withheld, enable DEBUG to see it]` | Each back-off. The reason is the supervisor's own wording (exit code, expired subscription, rejected token, ...) |

Any other `ob` line, including `ob login` and `ob sync-setup` output, is DEBUG-only. `sync_status()` still returns the full `last_error`, `ob`'s detail included, to the authenticated client. The full per-file record stays in `sync.log` on the volume (below).

### Sync states

| State | Meaning |
|---|---|
| `disabled` | `OBSIDIAN_SYNC_ENABLED` is false |
| `starting` | Supervisor is starting |
| `bootstrapping` | Checking the link and login, or running `ob login` / `ob sync-setup` |
| `running` | `ob sync --continuous` is running |
| `backoff` | A transient failure; waiting to restart |
| `failed` | A credential or configuration problem; retries on the long back-off |
| `stopped` | Shut down |

`sync_status()` and `/app/health` report the state. `/app/health` stays 200 when sync is `failed`: a credentials problem is not a liveness failure.

### Where `ob` keeps state

On Linux `ob` uses `$XDG_CONFIG_HOME/obsidian-headless` (else `$HOME/.config/obsidian-headless`); on macOS and Windows, `$HOME/.obsidian-headless`. It holds:

- `auth_token`: the account login token
- `sync/<vaultId>/config.json`: the linked vault path and the **derived vault encryption key**
- `sync/<vaultId>/state.db`: the sync database
- `sync/<vaultId>/sync.log`: all `ob sync` output, appended and never rotated

In a container keep `XDG_CONFIG_HOME` on the persistent volume so the login and the vault link survive restarts. `ob` also writes `.obsidian/` and a lock directory `.obsidian/.sync.lock` inside the vault, and ignores every path with a component starting with `.`. Only one `ob sync` may run per vault.

## Docker

The `Dockerfile` builds a two-stage `python:3.14-slim` image with Node 22 and the pinned `ob` CLI. `ob` is installed with `npm ci` under the repository's `.npmrc` (install scripts off). The only install step that runs is `better-sqlite3`'s, and the build fails if the addon does not load. The image runs as uid/gid 1000 under `tini` (PID 1, reaps the `ob` processes), starts `python -m src.server_remote` on port 8080, and needs no writable path except `/data` and `/tmp`, so it runs with a read-only root filesystem.

`docker-compose.yml` runs it with a read-only root, `/tmp` as tmpfs, uid 1000, all capabilities dropped, a named volume at `/data` and a 45 s stop grace period. Set `MCP_MEMORY_TOKEN` for memory access or `MCP_API_KEY` and `MD5_SALT` for full access. For sync, put `OBSIDIAN_SYNC_ENABLED=true` plus the `OBSIDIAN_*` variables in a git-ignored `.env` next to it. Sync is off by default, and the published port is bound to 127.0.0.1 only. The container binds `0.0.0.0` internally and requires at least one credential.

A shutdown can take about 37 s (10 s uvicorn graceful shutdown, then up to 20 s for `ob` to stop, then SIGKILL and the reap). Give an orchestrated deployment a termination grace period of at least 40 s, and run the server under an init process (`tini`, `docker run --init`).

## Security notes

- **Secrets at rest**: the `ob` state directory holds the account token and the derived vault encryption key. Anyone who can read that volume can read the vault. Protect it like the passwords themselves.
- **Key in the URL**: the API key and its hash are part of the endpoint path. Use HTTPS only, keep access logs off, and make sure proxies in front do not log paths. The server disables uvicorn's access log. Redaction applies to every log record in the process as it is created (any logger, including FastMCP's and uvicorn's, and handlers added later); a record that cannot be redacted is replaced by a placeholder. If the access log is turned on anyway (or `--log-level trace`), a request target is printed only when it is exactly `/app/health`; every other target, including its query string, is shown as `[REDACTED]`, and the scope's query string, root path and headers are always hidden. Other log messages, arguments (including dicts with a `path` key), tracebacks and stack info only have the configured credential values of eight or more characters and the key hash masked (case-insensitively, also when percent-encoded), so vault paths stay readable. A key shorter than 8 characters is not masked (startup warns about it); its hash always is. Fields added with `extra=` and records built with `logging.makeLogRecord` bypass redaction; the server uses neither.
- **DEBUG logging is not for production**: with `DEBUG=true`, the vault service logs the paths it is given, the sync supervisor logs every `ob` output line (note paths included), and `sse_starlette` logs every response chunk, so anything a client puts into a tool argument, its own key included, can end up in the log. Without it, the sync supervisor and the link index log no note names (see [Sync logging](#sync-logging)); a traceback of an unexpected error can still contain one.
- **Credentials in the environment**: the account and vault passwords come from the environment and reach `ob` on stdin. Only the email and the short-lived TOTP code appear in the process list during login. Remove them once the volume is linked.
- **One sync client per device**: do not run the Obsidian desktop app's Sync and headless sync on the same device; they would sync the same files against each other.
- **Full-vault clients** have read/write access. Treat the path URL and the separate memory token as credentials. The memory route cannot invoke ordinary file or sync tools.

## Known limits

- Ranked recall and the memory route cap inventory at 32 MiB of readable Markdown under the entire memory root. The cap includes other projects. Use full-server tools for maintenance.

- Files larger than `MAX_FILE_BYTES` (2 MB by default) are not read, written or indexed.
- `ob` on Linux watches directories with inotify. A missed event (for example the inotify watch limit) is only recovered by restarting `ob sync`.
- Remote downloads are written in place by `ob`, so a reader can briefly see a partial file.
- `ob` matches the vault path lexically; always use the same spelling of `VAULT_PATH`.
- `sync.log` is never rotated by `ob`.
- Tested against `obsidian-headless` 0.0.14 on arm64; amd64 and a fresh Kubernetes volume are not covered by the recorded tests (see `DECISIONS.md`).
