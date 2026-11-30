"""MCP stdio server exposing the repo memory as tools. The repo is the working directory (or REPOMEM_REPO)."""
import functools
import json
import os

from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from .store import recall, remember, repo_root, set_status, update

INSTRUCTIONS = (
    "Shared repo memory written by other coding agents. Call `recall_memory` at the start of a task "
    "before exploring the codebase. Call `remember_memory` whenever you learn something non-obvious "
    "(convention, gotcha, architecture, where something lives), anchored to the code it is about. "
    "If a recalled memory is incomplete or wrong, fix it with `update_memory` rather than adding a "
    "near-duplicate. Memories marked stale had their anchored code change: verify, then "
    "`confirm_memory` or `forget_memory`.")


def _agent(ctx):
    """The MCP client's name (e.g. claude-code, copilot-cli): recorded as the memory's author."""
    try:
        p = ctx.session.client_params
        info = getattr(p, "client_info", None) or getattr(p, "clientInfo", None)
        return info.name
    except Exception:
        return "unknown"


def _agent_facing(fn):
    """ValueErrors from the store are messages for the agent ("anchor does not resolve", "memory #4
    already says this", "no memory #9 in this repo"). The SDK hides any non-ToolError behind a bare
    "Error executing tool", so convert them."""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except ValueError as e:
            raise ToolError(str(e)) from e
    return wrapper


def serve():
    repo = repo_root(os.environ.get("REPOMEM_REPO", "."))
    mcp = MCPServer("repomem", instructions=INSTRUCTIONS)

    @mcp.tool()
    @_agent_facing
    def recall_memory(query: str = "") -> str:
        """Search this repo's shared memory. Empty query returns the top memories (a repo brief).
        Use this BEFORE exploring the codebase. If a result is incomplete or wrong, fix it with update_memory."""
        return json.dumps(recall(repo, query), indent=1)

    @mcp.tool()
    @_agent_facing
    def remember_memory(text: str, kind: str, anchors: list[str], ctx: Context, distinct: bool = False) -> str:
        """Save one non-obvious, durable fact about this repo for all future agents.
        kind: convention | gotcha | architecture | location.
        anchors: code it is about, as 'relative/path' or 'relative/path::Symbol' in any language
        (qualify methods: 'app/models.py::User.save', 'src/api.ts::Client.get', 'pkg/s.go::Server.Run').
        Anchor everything you can: anchored memories are auto-flagged stale when the code changes.
        If memories already exist for the same symbol this returns them unsaved: extend one with
        update_memory, or pass distinct=true only if your fact is genuinely separate."""
        return remember(repo, text, kind, anchors, _agent(ctx), distinct)

    @mcp.tool()
    @_agent_facing
    def update_memory(id: int, text: str, ctx: Context, anchors: list[str] | None = None) -> str:
        """Rewrite an existing memory to extend or correct it (merge in what you learned; keep what
        is still true). Optionally replace its anchors. Re-pins it to the current code."""
        return update(id, text, anchors, _agent(ctx), repo=repo)

    @mcp.tool()
    @_agent_facing
    def confirm_memory(id: int) -> str:
        """Mark a stale memory as still true after you verified it against the current code."""
        set_status(id, "active", repo=repo)
        return "confirmed"

    @mcp.tool()
    @_agent_facing
    def forget_memory(id: int) -> str:
        """Reject a memory that is wrong or obsolete."""
        set_status(id, "rejected", repo=repo)
        return "forgotten"

    mcp.run("stdio")
