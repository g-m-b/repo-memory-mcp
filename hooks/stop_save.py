#!/usr/bin/env python3
"""Stop hook: before an agent finishes, make it save/merge what it learned into repomem.

Register under the event name "Stop" in Claude Code and in Copilot CLI (Copilot's camelCase
"agentStop" ignores decision=block). Stdlib only, so any python3 can run it.

Blocks at most once per session, and only when all of these hold:
  - the repo is tracked by repomem (it has at least one memory);
  - the agent has not already called remember_memory / update_memory this session (read from the
    transcript the agent passes in);
  - this is the session's first stop (stop_hook_active / per-session marker), so it can never loop.

The forced extra turn must never cost the user their answer:
  - `claude -p` prints only the LAST message, so there the agent is told to repeat its previous answer
    verbatim after saving (otherwise the result would be just "memory is up to date").
  - Everywhere else (interactive sessions, and Copilot CLI in every mode, including -p and -s, which print
    every message) the agent ends with one short line. An empty final turn would make Copilot print
    "No response was returned".
"""
import hashlib, json, os, re, sqlite3, subprocess, sys
from pathlib import Path

DB = Path(os.environ.get("REPOMEM_DB", Path.home() / ".repomem" / "mem.db"))
SAVE = ("Before finishing: if you found anything non-obvious about this repo that recall_memory did not "
        "already say, save it with repomem remember_memory (anchored to path::Symbol, e.g. "
        "src/api.ts::Client.get) or merge it into the closest memory with update_memory. ")
END_INTERACTIVE = "Then finish with one short line: what you saved, or 'Memory already up to date.'"
END_HEADLESS = ("This is a non-interactive run and the caller only receives your LAST message, so after "
                "saving (or deciding nothing needs saving) your final message must repeat your previous "
                "complete answer verbatim, with nothing added about memory.")
# Actual tool CALLS only. Transcripts also list available tools (Copilot's tool baseline has
# {"name":"repomem-update_memory"}), which must not count as "already saved". Any server name works
# (users may register repomem as e.g. "memory"):
#   Claude Code tool_use:      "name":"mcp__<server>__update_memory","input":{...}
#   Copilot CLI tool execution: "toolName":"<server>-update_memory"
SAVED = re.compile(r'"name":\s*"mcp__[^"]+__(?:remember|update)_memory",\s*"input"'
                   r'|"toolName":\s*"[^"]+-(?:remember|update)_memory"')


def already_saved(transcript):
    try:  # whole text, so a pretty-printed (multi-line) record still matches
        return bool(SAVED.search(Path(transcript).read_text(errors="replace")))
    except (OSError, TypeError):
        return False


def prints_only_last_message():
    """True when the agent above us is `claude -p` / `--print` (output = final message only).
    Copilot CLI prints every assistant message even with -p/-s, so it never needs the repeat."""
    pid = os.getppid()
    for _ in range(6):  # hook <- shell <- agent; walk a few levels up
        try:
            out = subprocess.check_output(["ps", "-o", "ppid=,args=", "-p", str(pid)], text=True).strip()
        except Exception:
            return False
        if not out:
            return False
        ppid, _, args = out.partition(" ")
        argv = args.split()
        prog = Path(argv[0]).name if argv else ""
        # ponytail: whitespace-split argv; a prompt containing " -p " could false-positive,
        # which only costs a repeated answer.
        if prog == "claude":
            return "-p" in argv or "--print" in argv
        if prog == "copilot":
            return False
        pid = int(ppid.strip() or 0)
        if pid <= 1:
            return False
    return False


def main():
    try:
        ev = json.load(sys.stdin)
    except Exception:
        return
    sid = ev.get("sessionId") or ev.get("session_id")
    if not sid or ev.get("stop_hook_active"):
        return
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
    marker = DB.parent / "stop-hook" / hashlib.sha256(str(sid).encode()).hexdigest()  # sid may contain "../"
    if not tracked or already_saved(ev.get("transcript_path") or ev.get("transcriptPath")):
        return
    marker.parent.mkdir(parents=True, exist_ok=True)
    try:  # O_EXCL: atomic "first stop of this session", even if two hook processes race
        os.close(os.open(marker, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
    except FileExistsError:
        return
    print(json.dumps({"decision": "block", "reason": SAVE + (END_HEADLESS if prints_only_last_message() else END_INTERACTIVE)}))


if __name__ == "__main__":
    main()
