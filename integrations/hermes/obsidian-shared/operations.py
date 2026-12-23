"""Narrow tool surface. Endpoint, tool selection and project are never model inputs."""

from __future__ import annotations

import re

from .recall import scoped, visible


def spec(name, description, **params):
    return {
        "name": "shared_" + name,
        "description": description,
        "parameters": {
            "type": "object",
            "properties": {k: dict(type="string", **v) for k, v in params.items()},
            "required": list(params),
            "additionalProperties": False,
        },
    }


ID = {"pattern": "^[0-9a-f]{32}$"}
REV = {"pattern": "^[0-9a-f]{64}$"}
CONTENT = {"minLength": 1, "maxLength": 16000}
READ = [
    spec(
        "search",
        "Search Obsidian by a short literal substring. Use a specific keyword.",
        query={"minLength": 1, "maxLength": 200},
    ),
    spec(
        "get",
        "Read an Obsidian memory by ID, including its current revision.",
        memory_id=ID,
    ),
]
EDIT = [
    spec(
        "add",
        "Only on explicit user request. Check for duplicates first. Never save secrets.",
        title={"minLength": 1, "maxLength": 120},
        content=CONTENT,
        scope={"enum": ["project", "global"]},
    ),
    spec(
        "update",
        "Replace a memory only on explicit request. First read it with shared_get.",
        memory_id=ID,
        expected_sha256=REV,
        content=CONTENT,
    ),
]
DELETE = [
    spec(
        "remove",
        "Only for an explicitly requested deletion. Read the current revision first.",
        memory_id=ID,
        expected_sha256=REV,
    ),
]
MODES = {"off": READ, "edit": READ + EDIT, "manage": READ + EDIT + DELETE}


def valid(schemas, name, args):
    schema = next((s for s in schemas if s["name"] == name), None)
    if not schema or not isinstance(args, dict):
        return False
    props = schema["parameters"]["properties"]
    if set(args) != set(props):
        return False
    for key, rule in props.items():
        v = args[key]
        if not isinstance(v, str) or not v.strip() or "\x00" in v:
            return False
        if len(v) > rule.get("maxLength", 16000) or (
            "enum" in rule and v not in rule["enum"]
        ):
            return False
        if "pattern" in rule and not re.fullmatch(rule["pattern"], v):
            return False
    return True


def error(code):
    return {"ok": False, "error": {"code": code}}


def failure(result):
    # Tool errors from full-vault servers can carry detailed file diagnostics.
    code = result.get("error", {}).get("code")
    return error(
        code
        if code
        in {
            "already_exists",
            "conflict",
            "invalid_argument",
            "not_found",
            "too_large",
            "internal_error",
            "invalid_path",
        }
        else "server_error"
    )


def receipt(result, project, *, expected=None, removed=False):
    if result.get("ok") is not True:
        return failure(result)
    if expected and result.get("memory_id") != expected:
        raise ValueError("Wrong memory ID")
    if result.get("deleted", False) is not removed or not visible(
        {**result, "deleted": False}, project
    ):
        raise ValueError("Unexpected memory scope or deletion status")
    return {
        k: result[k]
        for k in ("ok", "memory_id", "sha256", "scope", "project", "deleted", "updated")
        if k in result
    }


def invoke(client, name, args, project):
    context = scoped(project)
    if name == "shared_search":
        result = client.call(
            "search_memories", dict(**args, limit=5, include_deleted=False, **context)
        )
        if result.get("ok") is not True:
            return failure(result)
        blocked = {
            i.get("memory_id") for i in result.get("issues", []) if i.get("blocking")
        }
        items = []
        for r in result["memories"][:5]:
            if r.get("deleted") or not visible(r, project) or r["memory_id"] in blocked:
                continue
            items.append(
                {
                    "memory_id": r["memory_id"],
                    "title": r.get("title"),
                    "scope": r["scope"],
                    "excerpt": r["content"][:600],
                    "sha256": r["sha256"],
                }
            )
        return {
            "ok": True,
            "memories": items,
            "total": result["total"],
            "issues": result.get("issue_count", len(result.get("issues", []))),
        }

    if name == "shared_add":
        if args["scope"] == "project" and not project:
            return error("project_not_configured")
        check = client.call(
            "list_memories", dict(query=args["title"], limit=10, **context)
        )
        if check.get("ok") is not True:
            return failure(check)
        for r in check["memories"]:
            if r["title"].casefold() == args["title"].casefold():
                return error("already_exists")
        return receipt(
            client.call(
                "add_memory",
                dict(**args, **(context if args["scope"] == "project" else {})),
            ),
            project,
        )

    item = client.call("get_memory", dict(memory_id=args["memory_id"], **context))
    if item.get("ok") is not True:
        return failure(item)
    if item.get("memory_id") != args["memory_id"] or not visible(item, project):
        return error("not_found")
    body = item["content"]
    truncated = bool(item.get("truncated")) or len(body) > 16000
    if name == "shared_get":
        return {
            **receipt(item, project),
            "title": item["title"][:200],
            "content": body[:16000],
            "truncated": truncated,
        }
    if truncated:
        return error("review_oversized_note_in_obsidian")
    if args["expected_sha256"] != item["sha256"]:
        return error("conflict")
    target = {"shared_update": "update_memory", "shared_remove": "remove_memory"}[name]
    return receipt(
        client.call(target, dict(**args, **scoped(item.get("project")))),
        project,
        expected=args["memory_id"],
        removed=name == "shared_remove",
    )
