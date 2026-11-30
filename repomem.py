"""repomem: cross-agent, code-anchored repo memory over MCP.

  python repomem.py serve              # MCP stdio server (cwd = repo, or REPOMEM_REPO)
  python repomem.py dashboard [port]   # http://127.0.0.1:8765
  python repomem.py import  <repo>     # pull bullets from AGENTS.md / CLAUDE.md / copilot / cursor rules
  python repomem.py export  <repo>     # write agent rules + memory snapshot into AGENTS.md / CLAUDE.md
"""
import ast, hashlib, html, json, os, re, sqlite3, subprocess, sys, time
from pathlib import Path

DB = Path(os.environ.get("REPOMEM_DB", Path.home() / ".repomem" / "mem.db"))
KINDS = ("convention", "gotcha", "architecture", "location")
IMPORT_FILES = ["AGENTS.md", "CLAUDE.md", ".github/copilot-instructions.md", ".cursor/rules"]
MARK_START, MARK_END = "<!-- repomem:start -->", "<!-- repomem:end -->"


def db():
    DB.parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(DB)
    c.row_factory = sqlite3.Row
    c.execute("""CREATE TABLE IF NOT EXISTS memories(
        id INTEGER PRIMARY KEY, repo TEXT, text TEXT, norm TEXT, kind TEXT,
        anchors TEXT, hashes TEXT, agent TEXT, sha TEXT, created REAL,
        status TEXT DEFAULT 'active', votes INTEGER DEFAULT 1, UNIQUE(repo, norm))""")
    return c


def repo_root(path="."):
    p = Path(path).resolve()
    try:
        return subprocess.check_output(["git", "-C", p, "rev-parse", "--show-toplevel"],
                                       text=True, stderr=subprocess.DEVNULL).strip()
    except Exception:
        return str(p)


def head_sha(repo):
    try:
        return subprocess.check_output(["git", "-C", repo, "rev-parse", "HEAD"], text=True,
                                       stderr=subprocess.DEVNULL).strip()
    except Exception:
        return None


def _py_defs(src):
    """(qualified name, source) of every class/function, via stdlib ast (no grammar download)."""
    text = src.decode(errors="replace")
    def walk(node, quals):
        for n in ast.iter_child_nodes(node):
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                yield ".".join(quals + [n.name]), ast.get_source_segment(text, n).encode()
                yield from walk(n, quals + [n.name])
            else:
                yield from walk(n, quals)
    return walk(ast.parse(text), [])


# Definition-like tree-sitter node types across grammars (functions, methods, classes, structs,
# traits, interfaces, type specs, `const f = () => …`). Parameters/JSX/imports also carry names: skip.
_DEF = re.compile(r"(declaration|definition|variable_declarator|_item|_spec|specifier|"
                  r"^class$|^method$|^module$|^singleton_method$|^object$)")
_SKIP = re.compile(r"(parameter|argument|jsx|import|^field_declaration$|^variable_declaration$|"
                   r"lexical_declaration|property_declaration)")


def _ts_name(n):
    nm = n.child_by_field_name("name")
    if nm is not None:  # identifiers only: skips destructuring like `const [a, b] = …`
        return nm.text.decode() if nm.type.endswith(("identifier", "constant", "name")) else None
    d = n.child_by_field_name("declarator")  # C/C++: function_definition -> declarator chain
    while d is not None:
        if d.type.endswith("identifier"):
            return d.text.decode().split("::")[-1]
        d = d.child_by_field_name("declarator") or d.child_by_field_name("name")
    for c in n.named_children:  # Kotlin & co: name is a plain identifier child
        if c.type in ("simple_identifier", "type_identifier", "identifier"):
            return c.text.decode()


def _ts_defs(path, src):
    """(qualified name, source) of every definition, via tree-sitter. Raises if unavailable."""
    import tree_sitter_language_pack as tslp
    root = tslp.get_parser(tslp.detect_language_from_path(str(path))).parse(src).root_node
    def walk(n, quals):
        nm = _ts_name(n) if _DEF.search(n.type) and not _SKIP.search(n.type) else None
        rec = n.child_by_field_name("receiver") if n.type == "method_declaration" else None
        if nm and rec is not None:  # Go: func (s *S[T]) Get() -> S.Get
            nm = re.findall(r"\w+", re.sub(r"\[.*?\]", "", rec.text.decode()))[-1] + "." + nm
        if nm:
            yield ".".join(quals + [nm]), n.text
        for c in n.children:
            yield from walk(c, quals + [nm] if nm else quals)
    return walk(root, [])


def anchor_hash(repo, anchor):
    """Anchor = 'path' or 'path::Symbol' ('Symbol' may be qualified: 'Class.method').
    Returns a hash of the symbol's source (or of the whole file), or None if it no longer resolves."""
    rel, _, sym = anchor.partition("::")
    f = (Path(repo) / rel).resolve()
    if not f.is_relative_to(Path(repo).resolve()) or not f.is_file():
        return None
    src = f.read_bytes()
    if not sym:
        return hashlib.sha1(src).hexdigest()
    try:
        defs = _py_defs(src) if f.suffix == ".py" else _ts_defs(f, src)
        for qual, body in defs:
            if qual == sym or qual.endswith("." + sym):
                return hashlib.sha1(body).hexdigest()
        return None
    except SyntaxError:
        return None
    except Exception:
        # ponytail: no tree-sitter, unknown language or grammar download failed (offline) ->
        # fall back to whole-file hashing; the symbol itself is not validated in that case.
        return hashlib.sha1(src).hexdigest()


def norm(text):
    return re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()


def hash_anchors(repo, anchors):
    hashes = {}
    for a in anchors:
        h = anchor_hash(repo, a)
        if h is None:
            raise ValueError(f"anchor does not resolve: {a!r} (use 'path' or 'path::Symbol', relative to repo)")
        hashes[a] = h
    return hashes


def remember(repo, text, kind="convention", anchors=(), agent="unknown", distinct=False):
    if kind not in KINDS:
        raise ValueError(f"kind must be one of {KINDS}")
    hashes = hash_anchors(repo, anchors)
    c = db()
    with c:
        if c.execute("UPDATE memories SET votes = votes + 1 WHERE repo=? AND norm=?", (repo, norm(text))).rowcount:
            return "duplicate: existing memory upvoted"
    # Same symbol already has memories -> make the agent extend one instead of adding a near-copy.
    symbols = {a for a in anchors if "::" in a}
    related = [m for m in recall(repo) if symbols & set(m["anchors"])]
    if related and not distinct:
        return ("NOT SAVED: memories already exist for these symbols. If yours overlaps one, call "
                "update_memory(id, merged_text) to extend/correct it. If it is a genuinely separate "
                "fact, call remember_memory again with distinct=true.\n" +
                json.dumps([{k: m[k] for k in ("id", "text", "by")} for m in related], indent=1))
    with c:
        c.execute("INSERT INTO memories(repo,text,norm,kind,anchors,hashes,agent,sha,created) VALUES(?,?,?,?,?,?,?,?,?)",
                  (repo, text, norm(text), kind, json.dumps(list(anchors)), json.dumps(hashes),
                   agent, head_sha(repo), time.time()))
    return "saved"


def refresh(repo):
    """Mark memories stale when any anchored code changed or vanished."""
    # ponytail: rehashes every anchored memory on each call; fine to ~10k memories, then key off git diff.
    c = db()
    with c:
        for m in c.execute("SELECT id, hashes FROM memories WHERE repo=? AND status='active'", (repo,)).fetchall():
            if any(anchor_hash(repo, a) != h for a, h in json.loads(m["hashes"]).items()):
                c.execute("UPDATE memories SET status='stale' WHERE id=?", (m["id"],))


def recall(repo, query=""):
    refresh(repo)
    rows = db().execute("SELECT * FROM memories WHERE repo=? AND status IN ('active','stale') "
                        "ORDER BY status, votes DESC, created DESC", (repo,)).fetchall()
    # Rank by how many query words hit; agents send natural multi-word queries, so never AND them.
    # No hits -> return the brief anyway. ponytail: substring scoring, add embeddings if recall misses.
    words = norm(query).split()
    score = lambda r: sum(w in (r["text"] + r["anchors"]).lower() for w in words)
    hits = sorted((r for r in rows if score(r)), key=score, reverse=True)
    rows = (hits or rows)[:50]
    return [dict(id=r["id"], text=r["text"], kind=r["kind"], anchors=json.loads(r["anchors"]),
                 status=r["status"], by=r["agent"], votes=r["votes"]) for r in rows]


def update(mem_id, text, anchors=None, agent="unknown"):
    """Replace a memory's text (and optionally anchors), re-pin to current code, record the editor."""
    c = db()
    r = c.execute("SELECT * FROM memories WHERE id=?", (mem_id,)).fetchone()
    if not r:
        raise ValueError(f"no memory {mem_id}")
    anchors = json.loads(r["anchors"]) if anchors is None else anchors
    hashes = hash_anchors(r["repo"], anchors)
    by = r["agent"] if agent in r["agent"].split(" + ") else f"{r['agent']} + {agent}"
    with c:
        c.execute("UPDATE memories SET text=?, norm=?, anchors=?, hashes=?, agent=?, status='active', sha=? WHERE id=?",
                  (text, norm(text), json.dumps(anchors), json.dumps(hashes), by, head_sha(r["repo"]), mem_id))
    return "updated"


def set_status(mem_id, status):
    c = db()
    with c:
        if status == "deleted":
            c.execute("DELETE FROM memories WHERE id=?", (mem_id,))
        elif status == "active":  # confirm: re-pin to current code
            r = c.execute("SELECT repo, hashes FROM memories WHERE id=?", (mem_id,)).fetchone()
            if r:
                new = {a: anchor_hash(r["repo"], a) for a in json.loads(r["hashes"])}
                if None in new.values():
                    raise ValueError("an anchor no longer exists; forget this memory or re-remember it")
                c.execute("UPDATE memories SET status='active', hashes=? WHERE id=?", (json.dumps(new), mem_id))
        else:
            c.execute("UPDATE memories SET status=? WHERE id=?", (status, mem_id))


def import_files(repo):
    n = 0
    for name in IMPORT_FILES:
        p = Path(repo) / name
        files = sorted(p.glob("*.md*")) if p.is_dir() else [p] if p.is_file() else []
        for f in files:
            text = f.read_text(errors="replace")
            text = re.sub(re.escape(MARK_START) + ".*?" + re.escape(MARK_END), "", text, flags=re.S)
            for line in text.splitlines():
                m = re.match(r"\s*[-*]\s+(.{15,})", line)
                if m and remember(repo, m.group(1).strip(), agent=f"import:{f.relative_to(repo)}") == "saved":
                    n += 1
    return n


AGENT_RULES = """## Shared repo memory (repomem)
This repo has a shared memory, written by other coding agents, served by the `repomem` MCP server.
- At the START of every task, call `recall_memory` (with a few keywords) BEFORE exploring the code.
- When you learn something non-obvious and durable, call `remember_memory`, anchored to `path::Symbol` (e.g. `src/api.ts::Client.get`).
- If a recalled memory is incomplete or wrong, fix it with `update_memory(id, text)` instead of adding a new one.
- Stale memories had their code change: verify them, then `confirm_memory` or `forget_memory`.
- BEFORE your final answer (even for read-only questions): if you found anything non-obvious that the
  recalled memories did not already say, save it (`remember_memory`) or merge it into the closest memory
  (`update_memory`). Skip only if memory already covered everything."""


def export(repo):
    """AGENTS.md (Copilot, Cursor, Codex, VS Code) gets the rules plus memories, as a fallback when
    MCP is off. CLAUDE.md (Claude Code) and copilot-instructions.md (if present) get only the rules."""
    refresh(repo)
    rows = [m for m in recall(repo) if m["status"] == "active"]
    mems = ["", "### Current memories (snapshot; recall_memory is authoritative)"] + [
        f"- [{m['kind']}] {m['text']}" + (f" ({', '.join(m['anchors'])})" if m["anchors"] else "") for m in rows]
    targets = {"AGENTS.md": AGENT_RULES + "\n".join(mems), "CLAUDE.md": AGENT_RULES}
    if (Path(repo) / ".github/copilot-instructions.md").exists():
        targets[".github/copilot-instructions.md"] = AGENT_RULES
    for name, block in targets.items():
        p = Path(repo) / name
        body = f"{MARK_START}\n{block}\n{MARK_END}"
        old = p.read_text() if p.exists() else ""
        if MARK_START in old:
            new = re.sub(re.escape(MARK_START) + ".*?" + re.escape(MARK_END), lambda _: body, old, flags=re.S)
        else:
            new = old + ("\n\n" if old else "") + body + "\n"
        p.write_text(new)
    return len(rows)


# ---------------------------------------------------------------- MCP server
def serve():
    from mcp.server.mcpserver import MCPServer, Context

    repo = repo_root(os.environ.get("REPOMEM_REPO", "."))
    mcp = MCPServer("repomem", instructions=(
        "Shared repo memory written by other coding agents. Call `recall` at the start of a task "
        "before exploring the codebase. Call `remember` whenever you learn something non-obvious "
        "(convention, gotcha, architecture, where something lives), anchored to the code it is about. "
        "If a recalled memory is incomplete or wrong, fix it with `update_memory` rather than adding a "
        "near-duplicate. Memories marked stale had their anchored code change: verify, then `confirm` or `forget`."))

    def agent(ctx):
        try:
            p = ctx.session.client_params
            info = getattr(p, "client_info", None) or getattr(p, "clientInfo", None)
            return info.name
        except Exception:
            return "unknown"

    @mcp.tool()
    def recall_memory(query: str = "") -> str:
        """Search this repo's shared memory. Empty query returns the top memories (a repo brief).
        Use this BEFORE exploring the codebase. If a result is incomplete or wrong, fix it with update_memory."""
        return json.dumps(recall(repo, query), indent=1) or "[]"

    @mcp.tool()
    def remember_memory(text: str, kind: str, anchors: list[str], ctx: Context, distinct: bool = False) -> str:
        """Save one non-obvious, durable fact about this repo for all future agents.
        kind: convention | gotcha | architecture | location.
        anchors: code it is about, as 'relative/path' or 'relative/path::Symbol' in any language
        (qualify methods: 'app/models.py::User.save', 'src/api.ts::Client.get', 'pkg/s.go::Server.Run').
        Anchor everything you can: anchored memories are auto-flagged stale when the code changes.
        If memories already exist for the same symbol this returns them unsaved: extend one with
        update_memory, or pass distinct=true only if your fact is genuinely separate."""
        return remember(repo, text, kind, anchors, agent(ctx), distinct)

    @mcp.tool()
    def update_memory(id: int, text: str, ctx: Context, anchors: list[str] | None = None) -> str:
        """Rewrite an existing memory to extend or correct it (merge in what you learned; keep what
        is still true). Optionally replace its anchors. Re-pins it to the current code."""
        return update(id, text, anchors, agent(ctx))

    @mcp.tool()
    def confirm_memory(id: int) -> str:
        """Mark a stale memory as still true after you verified it against the current code."""
        set_status(id, "active")
        return "confirmed"

    @mcp.tool()
    def forget_memory(id: int) -> str:
        """Reject a memory that is wrong or obsolete."""
        set_status(id, "rejected")
        return "forgotten"

    mcp.run("stdio")


# ---------------------------------------------------------------- dashboard
PAGE = """<!doctype html><html lang=en><meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1">
<title>repomem</title>
<link rel=stylesheet href="https://cdn.jsdelivr.net/npm/@picocss/pico@2.0.6/css/pico.min.css">
<style>
main{max-width:1100px}
.mem{margin:0 0 1rem;padding:1rem 1.25rem}
.mem[data-status=stale]{border-left:4px solid #e0a800}
.mem[data-status=rejected]{opacity:.5}
.row{display:flex;gap:.5rem;align-items:center;flex-wrap:wrap}
.spread{justify-content:space-between}
.badge{font-size:.75rem;padding:.1rem .55rem;border-radius:1rem;background:var(--pico-secondary-background);color:var(--pico-secondary-inverse);white-space:nowrap}
.k-gotcha{background:#c0392b}.k-convention{background:#2e7d32}.k-architecture{background:#1565c0}.k-location{background:#6a1b9a}
.s-stale{background:#e0a800;color:#000}.s-rejected{background:#777}
.mem p{margin:.6rem 0}
.meta{font-size:.8rem;color:var(--pico-muted-color)}
code{font-size:.75rem}
form{display:inline;margin:0}
button,[role=button]{padding:.2rem .7rem;font-size:.8rem;margin:0;width:auto}
textarea{font-size:.9rem;margin:.5rem 0}
details.edit summary{font-size:.8rem}
.stats .badge{font-size:.85rem;padding:.25rem .8rem}
.filters{display:grid;grid-template-columns:1fr 12rem;gap:.75rem;margin:1rem 0}
.filters *{margin:0}
@media(max-width:600px){.filters{grid-template-columns:1fr}}
</style>
<main class=container>
<div class="row spread"><h1 style="margin:0">repomem</h1><div class="row stats">STATS</div></div>
<p class=meta>Shared, code-anchored memory written by your coding agents. Stale = the anchored code changed since it was saved.</p>
<div class=filters><input type=search id=q placeholder="Filter memories, anchors, agents…">
<select id=st><option value="">All statuses</option><option>active</option><option>stale</option><option>rejected</option></select></div>
BODY
</main>
<script>
const q=document.getElementById('q'), st=document.getElementById('st');
function f(){const t=q.value.toLowerCase(), s=st.value;
 document.querySelectorAll('.mem').forEach(m=>m.hidden=!(m.textContent.toLowerCase().includes(t)&&(!s||m.dataset.status===s)));}
q.oninput=st.onchange=f;
</script></html>"""


def dashboard(port=8765):
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from urllib.parse import parse_qs
    esc = lambda v: html.escape(str(v), quote=True)

    def btn(action, label=None, cls="outline", confirm=None, **kv):
        hidden = "".join(f"<input type=hidden name={k} value='{esc(v)}'>" for k, v in kv.items())
        guard = f" onsubmit=\"return confirm('{esc(confirm)}')\"" if confirm else ""
        return f"<form method=post action=/{action}{guard}>{hidden}<button class='{cls}'>{label or action}</button></form>"

    def card(r):
        anchors = "".join(f"<code>{esc(a)}</code>" for a in json.loads(r["anchors"])) or "<span class=meta>no anchors</span>"
        status = r["status"]
        status_badge = f"<span class='badge s-{status}'>{status}</span>" if status != "active" else ""
        return f"""<article class=mem data-status={status}>
<div class="row spread"><div class=row><span class='badge k-{r['kind']}'>{r['kind']}</span>{status_badge}
<span class=meta>#{r['id']} · by {esc(r['agent'] or '?')} · {r['votes']} vote{'s' * (r['votes'] != 1)} · {time.strftime('%Y-%m-%d', time.localtime(r['created']))}</span></div>
<div class=row>{btn('confirm', '✓ confirm', 'secondary outline', id=r['id']) if status != 'active' else ''}
{btn('reject', 'reject', 'secondary outline', id=r['id']) if status != 'rejected' else ''}
{btn('delete', 'delete', 'contrast outline', 'Delete this memory permanently?', id=r['id'])}</div></div>
<p>{esc(r['text'])}</p>
<div class=row>{anchors}</div>
<details class=edit><summary>edit</summary><form method=post action=/update style="display:block">
<input type=hidden name=id value={r['id']}><textarea name=text rows=4>{esc(r['text'])}</textarea>
<button>save</button></form></details></article>"""

    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            c = db()
            out, counts = [], {"active": 0, "stale": 0, "rejected": 0}
            for (repo,) in c.execute("SELECT DISTINCT repo FROM memories ORDER BY repo"):
                refresh(repo)
                rows = c.execute("SELECT * FROM memories WHERE repo=? ORDER BY status='stale' DESC, "
                                 "status='rejected', votes DESC, created DESC", (repo,)).fetchall()
                for r in rows:
                    counts[r["status"]] = counts.get(r["status"], 0) + 1
                out.append(f"""<details open><summary><strong>{esc(Path(repo).name)}</strong>
<span class=meta>{esc(repo.replace(str(Path.home()), "~", 1))} · {len(rows)} memories</span></summary>
<div class=row style="margin-bottom:1rem">{btn('export', 'export to AGENTS.md / CLAUDE.md', 'secondary', repo=repo)}
{btn('delete-repo', 'delete repo memory', 'contrast outline', f'Delete ALL memories for {repo}?', repo=repo)}</div>
{''.join(card(r) for r in rows)}</details>""")
            stats = "".join(f"<span class='badge s-{k}'>{v} {k}</span>" for k, v in counts.items())
            self._send(200, PAGE.replace("STATS", stats).replace("BODY", "".join(out) or "<p>No memories yet.</p>"))

        def do_POST(self):
            origin = self.headers.get("Origin")
            if origin and origin.split("//")[-1] != self.headers.get("Host"):
                return self._send(403, "cross-origin request refused")
            form = {k: v[0] for k, v in parse_qs(self.rfile.read(int(self.headers.get("Content-Length", 0))).decode()).items()}
            action = self.path.strip("/")
            try:
                if action in ("confirm", "reject", "delete"):
                    set_status(int(form["id"]), {"confirm": "active", "reject": "rejected", "delete": "deleted"}[action])
                elif action == "update":
                    update(int(form["id"]), form["text"].strip(), agent="dashboard")
                elif action == "delete-repo":
                    with db() as c:
                        c.execute("DELETE FROM memories WHERE repo=?", (form["repo"],))
                elif action == "export":
                    export(form["repo"])
            except (ValueError, KeyError) as e:
                return self._send(400, html.escape(str(e)))
            self.send_response(303)
            self.send_header("Location", "/")
            self.end_headers()

        def _send(self, code, body):
            self.send_response(code)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(body.encode())

    print(f"repomem dashboard: http://127.0.0.1:{port}")
    HTTPServer(("127.0.0.1", port), H).serve_forever()

if __name__ == "__main__":
    cmd, *rest = sys.argv[1:] or ["serve"]
    if cmd == "serve":
        serve()
    elif cmd == "dashboard":
        dashboard(int(rest[0]) if rest else 8765)
    elif cmd == "import":
        print(f"imported {import_files(repo_root(rest[0] if rest else '.'))} memories")
    elif cmd == "export":
        print(f"exported {export(repo_root(rest[0] if rest else '.'))} memories; rules written to AGENTS.md + CLAUDE.md")
    else:
        sys.exit(__doc__)
