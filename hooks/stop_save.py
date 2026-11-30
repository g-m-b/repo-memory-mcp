#!/usr/bin/env python3
"""Stop hook: before an agent finishes, make it save/merge what it learned into repomem.

Register under the event name "Stop" (Claude Code, and Copilot CLI: its camelCase "agentStop" ignores decision=block). Blocks only the FIRST stop of a session,
and only in repos repomem already tracks, so it costs one extra turn at most and can never loop.
# ponytail: blocks once per session even if the agent already saved; track remember/update calls via
# a postToolUse hook if that extra turn becomes annoying.
"""
import json, os, sqlite3, subprocess, sys
from pathlib import Path

DB = Path(os.environ.get("REPOMEM_DB", Path.home() / ".repomem" / "mem.db"))
REASON = ("Before finishing: if you found anything non-obvious about this repo that recall_memory did not "
          "already say, save it with repomem remember_memory (anchored to path::Symbol, e.g. src/api.ts::Client.get) or merge it into "
          "the closest memory with update_memory. If memory already covered everything, just finish.")

try:
    ev = json.load(sys.stdin)
except Exception:
    sys.exit(0)
sid = ev.get("sessionId") or ev.get("session_id")
if not sid or ev.get("stop_hook_active"):
    sys.exit(0)
cwd = ev.get("cwd") or os.getcwd()
try:
    repo = subprocess.check_output(["git", "-C", cwd, "rev-parse", "--show-toplevel"], text=True,
                                   stderr=subprocess.DEVNULL).strip()
except Exception:
    repo = str(Path(cwd).resolve())
try:
    tracked = sqlite3.connect(DB).execute("SELECT 1 FROM memories WHERE repo=? LIMIT 1", (repo,)).fetchone()
except Exception:
    tracked = None
marker = DB.parent / "stop-hook" / sid
if not tracked or marker.exists():
    sys.exit(0)
marker.parent.mkdir(parents=True, exist_ok=True)
marker.touch()
print(json.dumps({"decision": "block", "reason": REASON}))
