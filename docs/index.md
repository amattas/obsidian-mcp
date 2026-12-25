# Obsidian MCP Server

Obsidian MCP is a Model Context Protocol (MCP) server for one Obsidian vault. It lets an MCP client browse the folder tree and the link graph, read notes, edit them (whole file, line range, insert), create notes and folders, move or rename with link repair, and soft-delete.

The HTTP server also supervises `ob sync --continuous` (Obsidian's headless sync CLI, the npm package `obsidian-headless`, pinned in `package.json`), so the vault on disk stays in sync with Obsidian Sync and your other devices.

Use this documentation to:

- Run the server locally or in Docker, and link it to your Obsidian Sync vault
- Configure environment variables, authentication and sync
- See what each of the 33 full-vault tools does and how to edit safely
- Understand the security model and the known limits

## Features

- **Shared agent memory** keeps global preferences and project knowledge as readable notes in `Agents/Memories/` (any subfolder; notes you write there yourself are memories too and get a `memory_id` property on the first full-server enrollment scan; titles are unique, and `tags` and `categories` are searchable). Ordinary note tools skip this folder.
- **Agent boards** give agent tools sharing the vault a message board: threads are readable notes in `Agents/Boards/<board>/`, each post a `### author · time` heading, and `check_boards(since=...)` returns everything newer than an agent's last-seen time. Ordinary note tools skip this folder; the memory-only route has no board tools.
- **Navigation**: folder listings, a compact tree of the whole vault, search by name or alias, content or tag.
- **Link graph**: outgoing links and backlinks resolved the way Obsidian resolves them, graph neighborhoods, tag counts.
- **Safe editing**: every read returns the file's SHA-256; edits accept it as `expected_sha256` and fail with `conflict` instead of overwriting a change made by sync.
- **Atomic writes**: a dot-prefixed temp file in the same folder, fsync, rename. The sync watcher never sees a half-written note.
- **Move with link repair**: wikilinks and Markdown links in other notes, and relative links inside moved notes, are rewritten.
- **Soft delete**: deleted items go to the vault's `.trash/`, recoverable in Obsidian.
- **Confinement**: paths are vault-relative. `..`, absolute paths, symlinks and dot-folders (`.obsidian`, `.trash`) are refused.
- **[Hermes memory provider](hermes.md)** with ranked recall, an independent memory token and optional revision-checked writes
- **HTTP API** with separate full-vault and memory-only routes.

## Out of scope

Binary attachment upload and editing, Obsidian Publish, and editing `.obsidian` configuration.

## Where to go next

- [Getting Started](getting-started.md): Docker, first-time login, local development
- [Configuration](configuration.md): environment variables, authentication, sync, security notes
- [MCP Tools](tools.md): the 33 full-vault tools, the edit protocol, error codes
- [API Reference](api.md): generated from the docstrings in `src/`

Design decisions and findings about the `ob` CLI are recorded in `DECISIONS.md` in the repository root. Conventions for contributors are in `CLAUDE.md`.
