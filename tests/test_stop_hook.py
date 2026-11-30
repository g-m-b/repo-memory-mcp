"""Run: python tests/test_stop_hook.py — drives hooks/stop_save.py as a subprocess with fake transcripts."""
import json, os, subprocess, sys, tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HOOK = ROOT / "hooks" / "stop_save.py"
tmp = Path(tempfile.mkdtemp())
os.environ["REPOMEM_DB"] = str(tmp / "mem.db")  # must be set before importing the store
from repomem.store import remember, repo_root

repo = tmp / "repo"
repo.mkdir()
subprocess.run(["git", "init", "-q", str(repo)], check=True)
(repo / "app.py").write_text("def f():\n    return 1\n")
assert remember(repo_root(repo), "f returns one", "gotcha", ["app.py::f"], "test") == "saved"


def transcript(name, *lines):
    p = tmp / name
    p.write_text("\n".join(json.dumps(line) for line in lines) + "\n")
    return str(p)


def hook(session, cwd=repo, **extra):
    ev = {"session_id": session, "cwd": str(cwd), **extra}
    out = subprocess.run([sys.executable, str(HOOK)], input=json.dumps(ev), capture_output=True, text=True,
                         env=os.environ).stdout.strip()
    return json.loads(out) if out else None


# Copilot's tool baseline lists every tool by name; that is NOT a call.
baseline = {"type": "session.tool_baseline", "data": {"tools": [{"name": "repomem-update_memory"}]}}
recall_only = transcript("recall.jsonl", baseline, {"type": "tool.execution_start", "data": {"toolName": "repomem-recall_memory"}})
copilot_saved = transcript("cp.jsonl", baseline, {"type": "tool.execution_start", "data": {"toolName": "repomem-update_memory"}})
claude_saved = transcript("cc.jsonl", {"message": {"content": [
    {"type": "tool_use", "id": "toolu_1", "name": "mcp__repomem__remember_memory", "input": {"text": "x"}}]}})

first = hook("s1", transcript_path=recall_only)
assert first and first["decision"] == "block", first
assert first["reason"].startswith("Before finishing")
assert hook("s1", transcript_path=recall_only) is None, "second stop in the same session must pass"
assert hook("s2", transcript_path=recall_only, stop_hook_active=True) is None, "already continuing -> pass"
assert hook("s3", transcriptPath=copilot_saved) is None, "Copilot already called update_memory -> pass"
assert hook("s4", transcript_path=claude_saved) is None, "Claude already called remember_memory -> pass"
assert hook("s5", cwd=tmp, transcript_path=recall_only) is None, "untracked repo -> pass"
print("✓ stop hook: blocks once per session, skips sessions that already saved, untracked repos and re-entry")

# judge regressions
evil = "../../" + str(tmp.relative_to("/")) + "/escaped"
assert hook(evil, transcript_path=recall_only)["decision"] == "block"
assert not (tmp / "escaped").exists(), "session id must not be usable as a path"
renamed = transcript("renamed.jsonl", {"message": {"content": [
    {"type": "tool_use", "id": "t", "name": "mcp__memory__update_memory", "input": {}}]}})
assert hook("s6", transcript_path=renamed) is None, "server registered under another name still counts as saved"
pretty = tmp / "pretty.jsonl"
pretty.write_text(json.dumps({"type": "tool_use", "name": "mcp__repomem__remember_memory", "input": {"t": 1}}, indent=2))
assert hook("s7", transcript_path=str(pretty)) is None, "multi-line records still count"
print("✓ stop hook: session ids can't escape the marker dir; any server name and multi-line records detected")

# `claude -p` prints only its last message -> the agent must be told to repeat its answer.
# Run the hook under a parent process that looks like `claude -p` (argv[0]=claude, has -p).
ev = json.dumps({"session_id": "s8", "cwd": str(repo), "transcript_path": recall_only})
out = subprocess.run(["bash", "-c", f'exec -a claude bash -c \'{sys.executable} {HOOK}; true\' x -p'],
                     input=ev, capture_output=True, text=True).stdout
assert "repeat your previous complete answer verbatim" in out, out
ev = json.dumps({"session_id": "s9", "cwd": str(repo), "transcript_path": recall_only})
out = subprocess.run(["bash", "-c", f'exec -a copilot bash -c \'{sys.executable} {HOOK}; true\' x -p -s'],
                     input=ev, capture_output=True, text=True).stdout
assert "one short line" in out, out
print("✓ stop hook: claude -p gets 'repeat your answer'; Copilot (even -s) gets 'one short line'")
print("all checks passed")
