"""Local review UI (stdlib http.server + Pico.css): confirm, reject, edit, delete memories; export; delete repo."""
import html
import json
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs

from .agent_files import export
from .store import db, delete_repo, refresh, set_status, update

TEMPLATE = (Path(__file__).parent / "templates" / "dashboard.html").read_text()
ACTIONS = {"confirm": "active", "reject": "rejected", "delete": "deleted"}
MAX_BODY = 1 << 20  # form posts are tiny; refuse anything bigger before reading it


def esc(v):
    return html.escape(str(v), quote=True)


def _btn(action, label=None, cls="outline", confirm=None, **fields):
    hidden = "".join(f"<input type=hidden name={k} value='{esc(v)}'>" for k, v in fields.items())
    # Confirmation text goes in a data- attribute (HTML context only) and is read by JS in the
    # template; putting it inside an inline onsubmit string would let a quote in a repo path break out.
    guard = f" data-confirm='{esc(confirm)}'" if confirm else ""
    return f"<form method=post action=/{action}{guard}>{hidden}<button class='{cls}'>{label or action}</button></form>"


def _card(r):
    anchors = "".join(f"<code>{esc(a)}</code>" for a in json.loads(r["anchors"])) or "<span class=meta>no anchors</span>"
    status = r["status"]
    status_badge = f"<span class='badge s-{status}'>{status}</span>" if status != "active" else ""
    created = time.strftime("%Y-%m-%d", time.localtime(r["created"]))
    return f"""<article class=mem data-status={status}>
<div class="row spread"><div class=row><span class='badge k-{r['kind']}'>{r['kind']}</span>{status_badge}
<span class=meta>#{r['id']} · by {esc(r['agent'] or '?')} · {r['votes']} vote{'s' * (r['votes'] != 1)} · {created}</span></div>
<div class=row>{_btn('confirm', '✓ confirm', 'secondary outline', id=r['id']) if status != 'active' else ''}
{_btn('reject', 'reject', 'secondary outline', id=r['id']) if status != 'rejected' else ''}
{_btn('delete', 'delete', 'contrast outline', 'Delete this memory permanently?', id=r['id'])}</div></div>
<p>{esc(r['text'])}</p>
<div class=row>{anchors}</div>
<details class=edit><summary>edit</summary><form method=post action=/update style="display:block">
<input type=hidden name=id value={r['id']}><textarea name=text rows=4>{esc(r['text'])}</textarea>
<button>save</button></form></details></article>"""


def render():
    c = db()
    out, counts = [], {"active": 0, "stale": 0, "rejected": 0}
    for (repo,) in c.execute("SELECT DISTINCT repo FROM memories ORDER BY repo").fetchall():
        refresh(repo)
        rows = c.execute("SELECT * FROM memories WHERE repo=? ORDER BY status='stale' DESC, "
                         "status='rejected', votes DESC, created DESC", (repo,)).fetchall()
        for r in rows:
            counts[r["status"]] = counts.get(r["status"], 0) + 1
        out.append(f"""<details open><summary><strong>{esc(Path(repo).name)}</strong>
<span class=meta>{esc(repo.replace(str(Path.home()), "~", 1))} · {len(rows)} memories</span></summary>
<div class=row style="margin-bottom:1rem">{_btn('export', 'export to AGENTS.md / CLAUDE.md', 'secondary', repo=repo)}
{_btn('delete-repo', 'delete repo memory', 'contrast outline', f'Delete ALL memories for {repo}?', repo=repo)}</div>
{''.join(_card(r) for r in rows)}</details>""")
    stats = "".join(f"<span class='badge s-{k}'>{v} {k}</span>" for k, v in counts.items())
    return TEMPLATE.replace("{{STATS}}", stats).replace("{{BODY}}", "".join(out) or "<p>No memories yet.</p>")


class Handler(BaseHTTPRequestHandler):
    def _local_only(self):
        """Refuse anything not addressed to this loopback server. Checking Host blocks DNS rebinding
        (evil.example re-resolved to 127.0.0.1 sends Host: evil.example); Origin blocks cross-site POSTs."""
        port = self.server.server_address[1]
        allowed = {f"127.0.0.1:{port}", f"localhost:{port}"}
        if self.headers.get("Host") not in allowed:
            self._send(403, "forbidden host")
            return False
        origin = self.headers.get("Origin")
        if self.command == "POST" and origin and origin not in {f"http://{h}" for h in allowed}:
            self._send(403, "cross-origin request refused")
            return False
        return True

    def do_GET(self):
        if self._local_only():
            self._send(200, render())

    def do_POST(self):
        # Read the body before any early reply: closing a socket with unread data makes the OS
        # send a TCP reset, so the client would see "connection reset" instead of our 403.
        try:
            length = int(self.headers.get("Content-Length", 0))
        except ValueError:
            length = -1
        if not 0 <= length <= MAX_BODY:
            self.close_connection = True
            return self._send(413 if length > MAX_BODY else 400, "bad request body")
        body = self.rfile.read(length).decode(errors="replace")
        if not self._local_only():
            return
        form = {k: v[0] for k, v in parse_qs(body).items()}
        action = self.path.strip("/")
        try:
            if action in ACTIONS:
                set_status(int(form["id"]), ACTIONS[action])
            elif action == "update":
                update(int(form["id"]), form["text"].strip(), agent="dashboard")
            elif action in ("delete-repo", "export"):
                repos = {r for (r,) in db().execute("SELECT DISTINCT repo FROM memories")}
                if form["repo"] not in repos:  # never write AGENTS.md into an arbitrary directory
                    raise ValueError("unknown repo")
                (delete_repo if action == "delete-repo" else export)(form["repo"])
            else:
                return self._send(404, "unknown action")
        except (ValueError, KeyError) as e:
            return self._send(400, esc(e))
        except Exception as e:  # e.g. the repo folder moved, or AGENTS.md is read-only
            return self._send(500, f"{type(e).__name__}: {esc(e)}")
        self.send_response(303)
        self.send_header("Location", "/")
        self.end_headers()

    def _send(self, code, body):
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(body.encode())


def run(port=8765):
    print(f"repomem dashboard: http://127.0.0.1:{port}")
    HTTPServer(("127.0.0.1", port), Handler).serve_forever()
