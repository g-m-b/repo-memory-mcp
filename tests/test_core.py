"""Run: python tests/test_core.py — remember, dedup, staleness, merge, import/export, anchors in many languages."""
import os, tempfile
from pathlib import Path

tmp = Path(tempfile.mkdtemp())
os.environ["REPOMEM_DB"] = str(tmp / "mem.db")  # must be set before importing the store
from repomem.agent_files import export, import_files
from repomem.anchors import anchor_hash
from repomem.store import recall, remember, set_status, update

repo = str(tmp / "repo")
Path(repo).mkdir()
(Path(repo) / "app.py").write_text("def pay(x):\n    return x * 2\n\ndef other():\n    pass\n")
(Path(repo) / "AGENTS.md").write_text("# Rules\n- Always run make lint before committing changes\n")

assert remember(repo, "pay() doubles amounts on purpose", "gotcha", ["app.py::pay"], "claude-code") == "saved"
assert remember(repo, "PAY() doubles amounts, on purpose!", "gotcha", ["app.py::pay"], "copilot").startswith("duplicate")
try:
    remember(repo, "x", "gotcha", ["../etc/passwd"]); raise AssertionError("traversal allowed")
except ValueError:
    pass
print("✓ remember saves; exact duplicate upvotes; path traversal in anchors rejected")

# editing an unrelated function keeps it active; editing pay() makes it stale
(Path(repo) / "app.py").write_text("def pay(x):\n    return x * 2\n\ndef other():\n    return 1\n")
assert recall(repo, "pay")[0]["status"] == "active"
(Path(repo) / "app.py").write_text("def pay(x):\n    return x * 3\n\ndef other():\n    return 1\n")
m = recall(repo, "pay")[0]
assert m["status"] == "stale" and m["votes"] == 2 and m["by"] == "claude-code"
set_status(m["id"], "active")
assert recall(repo, "pay")[0]["status"] == "active"
print("✓ editing the anchored function marks memory stale (unrelated edits don't); confirm re-pins it")

# near-duplicate on the same symbol is refused until merged or marked distinct
res = remember(repo, "pay() also rounds to cents", "gotcha", ["app.py::pay"], "cursor")
assert res.startswith("NOT SAVED") and '"id": %d' % m["id"] in res
assert update(m["id"], "pay() triples amounts on purpose and rounds to cents", agent="cursor") == "updated"
m2 = recall(repo, "pay")[0]
assert m2["by"] == "claude-code + cursor" and "rounds" in m2["text"] and m2["status"] == "active"
assert remember(repo, "pay() is called from the nightly job", "location", ["app.py::pay"], distinct=True) == "saved"
print("✓ near-duplicate on same symbol refused; update_memory merges and records editors; distinct=true allowed")

assert import_files(repo) == 1
assert export(repo) == 3
assert import_files(repo) == 0  # exported block is not re-imported
assert "recall_memory" in (Path(repo) / "AGENTS.md").read_text()
assert "recall_memory" in (Path(repo) / "CLAUDE.md").read_text()
assert "rounds to cents" not in (Path(repo) / "CLAUDE.md").read_text()  # rules only
export(repo)
assert (Path(repo) / "AGENTS.md").read_text().count("repomem:start") == 1  # idempotent
print("✓ import from AGENTS.md; export rules to AGENTS.md + CLAUDE.md; idempotent; no re-import")

# natural multi-word queries must still hit (regression: AND-ing words returned nothing)
assert recall(repo, "why does pay triple amounts zzz")[0]["text"].startswith("pay() triples")
assert len(recall(repo, "zzz nothing matches")) == 3  # falls back to brief
print("✓ natural multi-word recall ranks by matches; no match falls back to repo brief")

# qualified names disambiguate same-named methods (Python, stdlib ast)
(Path(repo) / "two.py").write_text("class A:\n    def get(self): return 1\nclass B:\n    def get(self): return 2\n")
ha, hb = anchor_hash(repo, "two.py::A.get"), anchor_hash(repo, "two.py::B.get")
(Path(repo) / "two.py").write_text("class A:\n    def get(self): return 1\nclass B:\n    def get(self): return 99\n")
assert ha and ha == anchor_hash(repo, "two.py::A.get") and hb != anchor_hash(repo, "two.py::B.get")
print("✓ qualified anchors (A.get vs B.get) track the right method")

# tree-sitter anchors for other languages: a symbol edit stales only that symbol; typos are rejected
try:
    import tree_sitter_language_pack  # noqa: F401
except ImportError:
    print("- skipped tree-sitter checks (pip install tree-sitter-language-pack)")
else:
    cases = {  # file, before, after (only `target` changes), target, untouched sibling
        "svc.ts": ("export class Svc {\n  get(id: string) { return id }\n  put() { return 1 }\n}\nexport const useX = () => 1\n",
                   "export class Svc {\n  get(id: string) { return id.trim() }\n  put() { return 1 }\n}\nexport const useX = () => 1\n",
                   "Svc.get", "useX"),
        "main.go": ("package m\ntype S struct{}\nfunc (s *S) Get() int { return 1 }\nfunc Run() {}\n",
                    "package m\ntype S struct{}\nfunc (s *S) Get() int { return 2 }\nfunc Run() {}\n", "S.Get", "Run"),
        "lib.rs": ("struct S;\nimpl S { fn get(&self) -> i32 { 1 } }\nfn run() {}\n",
                   "struct S;\nimpl S { fn get(&self) -> i32 { 2 } }\nfn run() {}\n", "S.get", "run"),
    }
    for fname, (before, after, target, other) in cases.items():
        (Path(repo) / fname).write_text(before)
        t0, o0 = anchor_hash(repo, f"{fname}::{target}"), anchor_hash(repo, f"{fname}::{other}")
        assert t0 and o0 and t0 != o0, (fname, "symbols should hash individually")
        assert anchor_hash(repo, f"{fname}::NoSuchThing") is None, (fname, "typo must not resolve")
        (Path(repo) / fname).write_text(after)
        assert anchor_hash(repo, f"{fname}::{target}") != t0, (fname, "edited symbol must change")
        assert anchor_hash(repo, f"{fname}::{other}") == o0, (fname, "sibling must stay stable")
    print("✓ tree-sitter anchors (TypeScript, Go, Rust): per-symbol staleness, typos rejected")
print("all checks passed")

# ---- regressions found by LLM judges (Claude Code + Copilot CLI) ----
from repomem import store
from repomem.agent_files import AGENT_RULES, MARK_END, MARK_START
from repomem.server import INSTRUCTIONS

big = str(tmp / "big")
Path(big).mkdir()
(Path(big) / "m.py").write_text("".join(f"def f{i}():\n    return {i}\n\n" for i in range(70)))
assert remember(big, "f0 is the entry point", "location", ["m.py::f0"]) == "saved"
for i in range(1, 61):  # 60 newer, more-voted memories push #f0 out of recall's top 50
    remember(big, f"f{i} detail number {i}", "gotcha", [f"m.py::f{i}"])
    remember(big, f"f{i} detail number {i}", "gotcha", [f"m.py::f{i}"])
assert remember(big, "f0 also validates input", "gotcha", ["m.py::f0"]).startswith("NOT SAVED"), "dedup must see all memories"
assert export(big) == 61, "export must not truncate at 50"
print("✓ dedup and export see every memory, not just recall's top 50")

a = remember(big, "alpha fact about f1", "gotcha", ["m.py::f1"], distinct=True)
b = remember(big, "beta fact about f2", "gotcha", ["m.py::f2"], distinct=True)
ids = {m["text"]: m["id"] for m in recall(big, "alpha beta", limit=None)}
try:
    update(ids["alpha fact about f1"], "BETA fact about f2!", repo=big); raise AssertionError("collision allowed")
except ValueError as e:
    assert "#" in str(e), e
try:
    set_status(999999, "rejected", repo=big); raise AssertionError("nonexistent id accepted")
except ValueError:
    pass
try:
    set_status(ids["alpha fact about f1"], "rejected", repo=repo); raise AssertionError("cross-repo id accepted")
except ValueError:
    pass
print("✓ update collisions, unknown ids and other repos' ids are clear errors")

set_status(ids["beta fact about f2"], "rejected", repo=big)
assert remember(big, "beta fact about f2", "gotcha", ["m.py::f2"]).startswith("NOT SAVED"), "rejected text must not be silently upvoted"
remember(big, "gamma shared fact", "gotcha", ["m.py::f3"], distinct=True)
remember(big, "gamma shared fact", "gotcha", ["m.py::f4"], distinct=True)
g = next(m for m in recall(big, "gamma", limit=None) if m["text"] == "gamma shared fact")
assert set(g["anchors"]) == {"m.py::f3", "m.py::f4"} and g["votes"] == 2, g
print("✓ exact duplicates keep new anchors; previously rejected text is reported, not upvoted")

(Path(big) / "CLAUDE.md").write_text(f"# mine\n{MARK_START}\nold rules\n")  # end marker deleted by a user
(Path(big) / "AGENTS.md").write_bytes(b"# caf\xe9 notes\n")  # not UTF-8
remember(big, f"evil {MARK_END}\n# injected heading", "gotcha", ["m.py::f5"], distinct=True)
export(big)
agents = (Path(big) / "AGENTS.md").read_bytes()
assert agents.startswith(b"# caf\xe9 notes"), "user bytes must survive"
assert agents.count(MARK_END.encode()) == 1 and b"\n# injected heading" not in agents
claude_md = (Path(big) / "CLAUDE.md").read_text()  # orphan text kept (never guess where a block ended), one fresh block
assert "recall_memory" in claude_md and claude_md.count(MARK_START) == 1 and claude_md.count(MARK_END) == 1, claude_md
print("✓ export: survives non-UTF-8 files, missing end marker, and memory text containing markers/newlines")

for word in ("recall", "remember", "update", "confirm", "forget"):
    assert f"`{word}`" not in INSTRUCTIONS, f"instructions name a tool that does not exist: {word}"
print("✓ server instructions only name real tools")

# parser availability flipping (offline whole-file hash -> online symbol hash) must not fake staleness
import repomem.anchors as anchors_mod
(Path(big) / "svc.ts").write_text("export function get() { return 1 }\nexport function put() { return 2 }\n")
real = anchors_mod._ts_defs
anchors_mod._ts_defs = lambda *a: (_ for _ in ()).throw(RuntimeError("offline"))
assert remember(big, "get is cached upstream", "gotcha", ["svc.ts::get"]) == "saved"
anchors_mod._ts_defs = real
m = next(m for m in recall(big, "cached upstream", limit=None) if m["text"] == "get is cached upstream")
assert m["status"] == "active", "offline->online hash method change must re-pin, not go stale"
(Path(big) / "svc.ts").write_text("export function get() { return 1 }\nexport function put() { return 3 }\n")
assert next(m for m in recall(big, "cached upstream", limit=None) if m["text"] == "get is cached upstream")["status"] == "active"
print("✓ hash method flip (offline/online) re-pins instead of marking stale")

(Path(big) / "gone.py").write_text("def x(): pass\n")
orig = Path.read_bytes
Path.read_bytes = lambda self: (_ for _ in ()).throw(PermissionError("denied"))
assert anchor_hash(big, "gone.py::x") is None, "unreadable file must resolve to None, not crash"
Path.read_bytes = orig
print("✓ unreadable anchored file reads as unresolved instead of crashing recall")
print("all judge regressions pass")

# ---- round-2 judge regressions ----
# hashing method flips AND the code changed -> must go stale (not silently re-pinned)
(Path(big) / "svc2.ts").write_text("export function get() { return 1 }\n")
anchors_mod._ts_defs = lambda *a: (_ for _ in ()).throw(RuntimeError("offline"))
assert remember(big, "svc2 get returns one", "gotcha", ["svc2.ts::get"]) == "saved"
anchors_mod._ts_defs = real
(Path(big) / "svc2.ts").write_text("export function get() { return 2 }\n")
assert next(m for m in recall(big, "svc2", limit=None) if m["text"] == "svc2 get returns one")["status"] == "stale"
print("✓ method flip + real code change -> stale (re-pin only when the file is byte-identical)")

# an exact duplicate must not re-pin an existing anchor (that would hide an unnoticed change)
(Path(big) / "d.py").write_text("def d():\n    return 1\n")
assert remember(big, "d returns one", "gotcha", ["d.py::d"]) == "saved"
(Path(big) / "d.py").write_text("def d():\n    return 2\n")  # changed; nobody has recalled yet
assert remember(big, "d returns one", "gotcha", ["d.py::d"]).startswith("duplicate")
assert next(m for m in recall(big, "returns one", limit=None) if m["text"] == "d returns one")["status"] == "stale"
print("✓ duplicate save keeps existing anchor pins, so an unnoticed change still goes stale")

# canonical anchors: path spelling and qualification don't defeat dedup
(Path(big) / "u.py").write_text("class User:\n    def save(self):\n        return 1\n")
assert remember(big, "save writes through", "gotcha", ["./u.py::save"]) == "saved"
m = next(m for m in recall(big, "writes through", limit=None) if m["text"] == "save writes through")
assert m["anchors"] == ["u.py::User.save"], m["anchors"]
assert remember(big, "save also logs", "gotcha", ["u.py::User.save"]).startswith("NOT SAVED")
print("✓ anchors stored canonically (./u.py::save -> u.py::User.save), so dedup sees them as one symbol")

# truly concurrent saves of the same text from separate processes: one row, every anchor kept, no errors
import subprocess, sys
(Path(big) / "c.py").write_text("".join(f"def c{i}():\n    return {i}\n\n" for i in range(6)))
code = ("import sys; from repomem.store import remember; "
        "print(remember(sys.argv[1], 'concurrent fact', 'gotcha', [sys.argv[2]], distinct=True))")
procs = [subprocess.Popen([sys.executable, "-c", code, big, f"c.py::c{i}"], stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, text=True, env=os.environ) for i in range(6)]
outs = [p.communicate() for p in procs]
assert all(not err for _, err in outs), [err for _, err in outs if err]
m = [m for m in recall(big, "concurrent fact", limit=None) if m["text"] == "concurrent fact"]
assert len(m) == 1 and m[0]["votes"] == 6 and len(m[0]["anchors"]) == 6, m
print("✓ 6 processes saving the same fact at once -> 1 memory, 6 votes, all 6 anchors, no errors")
# round 3: a file that briefly doesn't parse (mid-edit) must not stale its memories
(Path(big) / "w.py").write_text("def w():\n    return 1\n")
assert remember(big, "w returns one", "gotcha", ["w.py::w"]) == "saved"
(Path(big) / "w.py").write_text("def w(:\n    return 1\n")  # half-written
assert next(m for m in recall(big, "w returns one", limit=None) if m["text"] == "w returns one")["status"] == "active"
try:
    remember(big, "w is new", "gotcha", ["w.py::w"], distinct=True); raise AssertionError("unparseable anchor accepted")
except ValueError as e:
    assert "doesn't parse" in str(e)
(Path(big) / "w.py").write_text("def w():\n    return 2\n")  # finished edit, real change
assert next(m for m in recall(big, "w returns one", limit=None) if m["text"] == "w returns one")["status"] == "stale"
print("✓ mid-edit syntax errors keep the pin; the finished change is still detected")
print("all round-2 and round-3 regressions pass")
