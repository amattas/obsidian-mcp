# Getting Started

This guide shows how to run the Obsidian MCP server, link it to your Obsidian Sync vault and connect an MCP client.

For a memory-only client, follow the [Hermes installation guide](hermes.md). The instructions below enable full vault access.

## Quick start with Docker

```bash
# Create .env next to docker-compose.yml with MCP_API_KEY and MD5_SALT
# Use MCP_MEMORY_TOKEN instead for memory-only access.

docker compose up -d      # builds the image if needed
docker compose logs -f    # watch startup; Ctrl-C to leave
```

The container serves on `127.0.0.1:8080`, keeps the vault and the `ob` state on the named volume `obsidian-data` (mounted at `/data`), and runs with sync off until you enable it (see [First-time login](#first-time-login)).

Calculate your endpoint URL:

```bash
python scripts/verify_auth.py --domain localhost:8080 --no-https   # reads exported variables
```

Key endpoints:

- Health: `http://localhost:8080/app/health`
- MCP: `http://localhost:8080/app/{MCP_API_KEY}/{HASH}/mcp`

Stop with `docker compose down`; add `-v` to delete the data volume (the vault and the `ob` state).

## First-time login

Sync needs an Obsidian account login and a link between the vault directory and your remote vault. Do it once on the persistent volume; later starts reuse it and need no credentials. Set `OBSIDIAN_SYNC_ENABLED=true` in `.env` to turn the supervisor on.

### Option 1: interactive

Run `ob` once inside the container, with the same `HOME`, `XDG_CONFIG_HOME` and `VAULT_PATH` the server uses:

```bash
docker compose run --rm -it obsidian-mcp ob login
docker compose run --rm -it obsidian-mcp ob sync-setup --vault "My Vault" --path /data/vault --device-name obsidian-mcp
```

Replace `My Vault` with the name or id of your remote vault. `ob` prompts for the account password, a 2FA code if the account has one, and the vault's end-to-end encryption password. Then start the server with `OBSIDIAN_SYNC_ENABLED=true`. Always use the same spelling of the vault path (`ob` matches it lexically).

### Option 2: unattended

Put the credentials in the server's environment and the supervisor logs in and links the vault itself before the first sync:

| Variable | Value |
|---|---|
| `OBSIDIAN_SYNC_ENABLED` | `true` |
| `OBSIDIAN_VAULT` | Remote vault name or id |
| `OBSIDIAN_EMAIL` | Account email |
| `OBSIDIAN_PASSWORD` | Account password |
| `OBSIDIAN_VAULT_PASSWORD` | End-to-end encryption password of the vault |
| `OBSIDIAN_TOTP_SECRET` | Only if the account uses 2FA: the **base32 seed**, not an `otpauth://` URI |

The account and vault passwords reach `ob` on stdin. Only the email and the current 30-second TOTP code appear in the process list during login. Once the volume is linked and logged in, remove the credentials from the environment; the supervisor goes straight to `running`.

Check progress with the `sync_status` tool or `/app/health`.

## Connect an MCP client

Point an HTTP-capable MCP client at the MCP URL. A typical configuration, with placeholder values:

```json
{
  "mcpServers": {
    "obsidian": {
      "type": "http",
      "url": "https://your-domain.com/app/YOUR_API_KEY/YOUR_HASH/mcp"
    }
  }
}
```

Use HTTPS for anything beyond localhost: the key and its hash are part of the URL.

## Set up shared agent memory

After connecting, ask your agent to run `install_memory` for its client and show the proposed diff. Review the change before the agent applies it. Repeat on each client. In a new session, ask the agent to search for a remembered preference and check that the project key matches across clones.

See [Shared agent memory](tools.md#shared-agent-memory) for the sync rules and an example.

## Local development (without Docker)

Requirements: conda (Miniforge), Python 3.14, and Node.js 22 or later (only to run sync).

```bash
conda create -n obsidian-mcp -c conda-forge python=3.14
conda activate obsidian-mcp
pip install -e ".[dev]"
```

Run the HTTP server against a scratch vault without sync, on loopback only, with a freshly generated key (never reuse a key copied from an example):

```bash
export MCP_API_KEY="$(openssl rand -hex 32)" MD5_SALT="$(openssl rand -hex 16)"
VAULT_PATH=$PWD/scratch-vault OBSIDIAN_SYNC_ENABLED=false HOST=127.0.0.1 \
  python -m src.server_remote
python scripts/verify_auth.py --domain localhost:8080 --no-https --show-secrets   # reads MCP_API_KEY / MD5_SALT
```

`python -m src.server` serves the same tools over stdio only (it ignores `FASTMCP_TRANSPORT`), without the sync supervisor.

To run sync locally, install the pinned CLI with `npm ci` and set `OB_PATH=$PWD/node_modules/.bin/ob`. The repository's `.npmrc` disables install scripts and enforces a release-age cooldown. `ob sync` also needs the `better-sqlite3` native addon, whose install script that `.npmrc` disables; after reviewing it, build that one package explicitly with `npm rebuild better-sqlite3`. Without it the supervisor reports `failed` with a clear reason.

## Tests and lint

```bash
pytest -q                 # coverage floor 80%
ruff check . && ruff format --check . && mypy src && bandit -q -r src
```

Single-file runs fail the coverage floor; run the full suite, or add `--no-cov`.

## Build the docs

```bash
pip install -r requirements-docs.txt
zensical build
```

The site is written to `site/` (git-ignored).
