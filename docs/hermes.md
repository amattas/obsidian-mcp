# Use Obsidian as a Hermes memory provider

The `obsidian-shared` provider connects one Hermes profile to a stateless Obsidian MCP server. The server ranks notes for each question. Hermes receives up to four excerpts and can fetch a current note by ID. The plugin keeps no local copy of the vault and never archives conversations.

## 1. Configure the server

Use the server from this revision, version 0.3.0 or newer. Keep the existing full-vault key and salt if other clients use them. The new credential is independent. Generate it privately in your secret manager or with `openssl rand -hex 32` in a private terminal. Give only the memory credential to Hermes.

| Server variable | Initial setting |
| --- | --- |
| `MCP_MEMORY_TOKEN` | A new secret of 32–256 ASCII letters, digits, underscores or hyphens, including at least one letter or digit |
| `MCP_MEMORY_ACCESS` | `read` |
| `MCP_MEMORY_PROJECT` | Leave unset for global memories only. For a project, use a stable key such as `github.com/team/repo` |
| `VAULT_PATH` | Keep your existing vault directory |
| `OBSIDIAN_SYNC_ENABLED` | Keep your existing setting |

Use the deployment's normal secret injection. For local Compose, set these in the git-ignored .env beside docker-compose.yml, restrict it to its owner and run `docker compose up -d --build`. On a managed deployment, roll out the new image and expose the **exact** `/mcp` route through your existing TLS ingress. Forward the Authorization header and disable credential, request body and response body logging. The deployment chart lives outside this repository.

The server accepts this bearer token only at `/mcp`. It exposes no ordinary notes, directory operations, sync status, file paths, optimization tools or deletion history through that route. It rejects browser Origin headers. If both keys are configured, existing clients keep their full-vault path. Setting only the memory token disables all full-vault HTTP access. With neither credential, loopback mode still exposes the full vault to local clients. Keep a credential configured on shared hosts.

## 2. Install in one private Hermes profile

Use a dedicated profile for one trust boundary. Everyone who can use the profile may see retrieved text. The plugin uses Python 3.11 or later in Hermes's own environment and has no additional dependencies.

Check `hermes memory status` first. Selecting this plugin replaces any other external provider. If upgrading, stop the relevant Hermes sessions and move the old plugin directory outside the plugins tree before installing. Do not overlay two versions.

From a checkout, run the following commands. For a named profile, make sure `HERMES_HOME` points at that profile and all commands address the same profile.

```bash
python3 scripts/package_hermes.py
plugins_dir="${HERMES_HOME:-$HOME/.hermes}/plugins"
mkdir -p "$plugins_dir"
unzip -n dist/hermes-obsidian-shared.zip -d "$plugins_dir"
hermes memory setup
```

With the standalone download, skip the build command and use the downloaded ZIP path in place of `dist/hermes-obsidian-shared.zip`.

Select **obsidian-shared** in the interactive picker. Enter the URL, token and project at the prompts. If a build skips prompts, set these values in the profile's private .env using an editor and merge the YAML below into config.yaml. Keep credentials out of YAML, prompts, shell arguments and source control. A long-running gateway needs the same settings when it starts.

| Hermes variable | Value |
| --- | --- |
| `OBSIDIAN_SHARED_URL` | `https://your-host.example/mcp` or `http://127.0.0.1:8080/mcp` on the same machine |
| `OBSIDIAN_SHARED_TOKEN` | The exact value of the server's `MCP_MEMORY_TOKEN` |
| `OBSIDIAN_SHARED_PROJECT` | Match the server project or leave unset for global reads. Remove any existing value to clear a previous project |
| `OBSIDIAN_SHARED_WRITES` | `off` by default |
| `OBSIDIAN_SHARED_RECALL` | `keywords` by default. Set `off` to use only explicit tools |

```yaml
memory:
  provider: obsidian-shared
```

Start a fresh chat or restart the relevant gateway. A separate `mcp_servers` entry is unnecessary. Remove any redundant full-vault entry from this profile if you intend to restrict its access to memory.

## 3. Check recall and permissions

1. Run `hermes memory status`. This checks local discovery and settings.
2. Pick a non-sensitive, existing memory with an assigned ID. In a fresh private chat, ask a question containing one distinctive term without giving away the answer. Look for an Obsidian recall indicator on versions that support it. This checks automatic recall.
3. Ask Hermes to use `shared_search` with the term and `shared_get` with the returned ID. This checks transport and tool dispatch independently. A successful status check alone does not test the network.
4. If you hand-wrote Markdown notes without IDs, the restricted server skips them. Run `list_memories` on the trusted full server to assign missing IDs, or use the existing full-access stdio client. This enrollment can modify note properties. Repeat while the server reports more pending IDs. Repair duplicate IDs and malformed notes on the trusted side.

### Enable writes deliberately

| Allowed actions | Server `MCP_MEMORY_ACCESS` | Hermes `OBSIDIAN_SHARED_WRITES` |
| --- | --- | --- |
| Ranked recall, search and get | `read` | `off` |
| Also add and update | `edit` | `edit` |
| Also tombstone a memory | `manage` | `manage` |

Both sides must allow an operation. With a server project selected, reads include global and that project's memories, and writes are limited to that project. Without a server project, only global records are visible and writable. Authorization applies to the credential, not to individual chat participants. The full-vault route remains privileged. Use separate deployments and vaults for unrelated users.

`shared_add` checks existing titles. `shared_update` and `shared_remove` require the current ID and revision from `shared_get`. Another client changing that record causes a conflict. Reread and reconcile instead of retrying. For an uncertain write outcome, inspect the current record before taking action. The plugin never retries a write automatically. The model is told to write only on explicit request. Enabling writes does not add a separate human approval dialog. Keep read access if that distinction matters.

Hermes's own stores are independent. After verifying the provider and any desired write access, you may add `memory_enabled: false` and `user_profile_enabled: false` under `memory` to disable the local files. Keep the memory toolset enabled. No local history or memories are migrated.

## Data handling and limits

- Automatic recall sends at most 12 distinct keywords derived from the question. A heuristic skips common credential patterns, email addresses, URLs, slash commands and long messages. It cannot guarantee removal of every sensitive term. Set `OBSIDIAN_SHARED_RECALL=off` to disable this traffic. The model provider and Hermes session history can receive returned note text.
- The plugin makes a fresh lookup on each eligible turn with a 1.5 second network budget. A failure skips recall for that turn without replaying old results. Explicit calls have a five-second network budget. Operating system name resolution can take longer. Plain HTTP is allowed only for loopback. Redirects are refused.
- Automatic recall uses up to 3,000 characters of titles and excerpts plus identifiers and framing, with a final ceiling below 4,000 characters. A full explicit read is limited to 16,000 body characters. Review longer notes directly in Obsidian. Ranking is lexical and favors title, tag, category and adjacent word matches. It uses no embeddings.
- Each restricted scan and ranked lookup has a 32 MiB budget across readable memory Markdown for **all projects combined**. The server still checks cross-project identity and title uniqueness. A title collision can reveal that the name is occupied. The token cannot fetch another project's record. A scan over budget fails without publishing partial matches.
- To migrate gradually, the plugin also accepts the prior full URL ending in `/app/<key>/<hash>/mcp` with no bearer token. This grants full access to anyone with the URL. On a legacy server missing ranked recall, the adapter tries one literal keyword search. The legacy search can assign IDs. Separate the credentials and switch to the new endpoint as soon as the server is upgraded.

## Test and roll back

The plugin ZIP contains offline tests. Run `python3 -B -m unittest discover -s "$plugins_dir/obsidian-shared/tests"`. The server checkout has an optional real Hermes integration test. From the server's dev environment run the following command with the path to a Hermes Python interpreter. It uses a temporary profile and vault, a loopback listener and synthetic notes. No model credentials are needed.

```bash
HERMES_TEST_PYTHON=/absolute/path/to/hermes/python python -m pytest --no-cov -q tests/hermes/test_live_provider.py
```

For rollback, select the previous provider in `hermes memory setup`, restore any local memory flags and restart Hermes. Remove the plugin directory and clear its profile variables. Revoke the memory token at the server and restart it. Keep the full-vault key if that service is still required. With no remaining credential, stop the service or bind it explicitly to loopback. Removing the plugin never deletes vault notes.
