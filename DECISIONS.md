# Decisions

Recorded decisions for obsidian-mcp. Treat as final.

1. **Inbound auth**: sibling path scheme `/app/{MCP_API_KEY}/{sha256(MD5_SALT+key)}`. No OAuth.
2. **Sync**: `ob sync --continuous`, supervised as a child process of the server.
3. **Credentials**: from env (`OBSIDIAN_EMAIL`, `OBSIDIAN_PASSWORD`, `OBSIDIAN_VAULT_PASSWORD`, optional `OBSIDIAN_TOTP_SECRET`). On GKE they are delivered via 1Password -> GCP Secret Manager -> ExternalSecret. `ob` only accepts them as flags, so they appear in argv inside the pod during bootstrap.
4. **Delete** is soft: files move to the vault `.trash/`.
5. **Move/rename** takes `update_links`, default `true`.
6. **GKE chart**: 5Gi RWO PVC at `/data`, single replica, `Recreate` strategy.
7. **Out of scope**: binary attachments, Obsidian Publish, editing `.obsidian`.
