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
