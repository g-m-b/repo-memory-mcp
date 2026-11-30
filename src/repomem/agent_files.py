"""Bridge to the instruction files agents read on their own (AGENTS.md, CLAUDE.md, Copilot, Cursor).

import_files: seed memories from bullet points already in those files.
export:       write the "use repomem" rules (plus a memory snapshot in AGENTS.md) into them.
"""
import re
from pathlib import Path

from .store import recall, refresh, remember

IMPORT_FILES = ["AGENTS.md", "CLAUDE.md", ".github/copilot-instructions.md", ".cursor/rules"]
MARK_START, MARK_END = "<!-- repomem:start -->", "<!-- repomem:end -->"
_BLOCK = re.compile(re.escape(MARK_START) + ".*?" + re.escape(MARK_END), flags=re.S)

AGENT_RULES = """## Shared repo memory (repomem)
This repo has a shared memory, written by other coding agents, served by the `repomem` MCP server.
- At the START of every task, call `recall_memory` (with a few keywords) BEFORE exploring the code.
- When you learn something non-obvious and durable, call `remember_memory`, anchored to `path::Symbol` (e.g. `src/api.ts::Client.get`).
- If a recalled memory is incomplete or wrong, fix it with `update_memory(id, text)` instead of adding a new one.
- Stale memories had their code change: verify them, then `confirm_memory` or `forget_memory`.
- BEFORE your final answer (even for read-only questions): if you found anything non-obvious that the
  recalled memories did not already say, save it (`remember_memory`) or merge it into the closest memory
  (`update_memory`). Skip only if memory already covered everything."""


def import_files(repo):
    n = 0
    for name in IMPORT_FILES:
        p = Path(repo) / name
        files = sorted(p.glob("*.md*")) if p.is_dir() else [p] if p.is_file() else []
        for f in files:
            text = _BLOCK.sub("", f.read_text(errors="replace"))  # never re-import our own export
            for line in text.splitlines():
                m = re.match(r"\s*[-*]\s+(.{15,})", line)
                if m and remember(repo, m.group(1).strip(), agent=f"import:{f.relative_to(repo)}") == "saved":
                    n += 1
    return n


def _one_line(text):
    """Memory text is agent-written: keep it to one bullet and never let it fake our markers."""
    return re.sub(r"\s+", " ", text).replace("<!--", "<!-").strip()


def export(repo):
    """AGENTS.md (Copilot, Cursor, Codex, VS Code) gets the rules plus memories, as a fallback when
    MCP is off. CLAUDE.md (Claude Code) and copilot-instructions.md (if present) get only the rules.
    Only the marked repomem block is rewritten, so re-running is safe; the rest of each file is kept
    byte-for-byte, even if it isn't valid UTF-8."""
    refresh(repo)
    rows = [m for m in recall(repo, limit=None) if m["status"] == "active"]
    mems = ["", "### Current memories (snapshot; recall_memory is authoritative)"] + [
        f"- [{m['kind']}] {_one_line(m['text'])}" + (f" ({_one_line(', '.join(m['anchors']))})" if m["anchors"] else "")
        for m in rows]
    targets = {"AGENTS.md": AGENT_RULES + "\n".join(mems), "CLAUDE.md": AGENT_RULES}
    if (Path(repo) / ".github/copilot-instructions.md").exists():
        targets[".github/copilot-instructions.md"] = AGENT_RULES
    for name, block in targets.items():
        p = Path(repo) / name
        body = f"{MARK_START}\n{block}\n{MARK_END}"
        old = p.read_text(encoding="utf-8", errors="surrogateescape") if p.exists() else ""
        if _BLOCK.search(old):
            new = _BLOCK.sub(lambda _: body, old, count=1)
        else:  # no block yet, or a user deleted the end marker: drop any orphan start marker, append
            old = old.replace(MARK_START, "").rstrip("\n")
            new = old + ("\n\n" if old else "") + body + "\n"
        p.write_text(new, encoding="utf-8", errors="surrogateescape")
    return len(rows)
