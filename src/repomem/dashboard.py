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


def esc(v):
    return html.escape(str(v), quote=True)


def _btn(action, label=None, cls="outline", confirm=None, **fields):
    hidden = "".join(f"<input type=hidden name={k} value='{esc(v)}'>" for k, v in fields.items())
    guard = f" onsubmit=\"return confirm('{esc(confirm)}')\"" if confirm else ""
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
    def do_GET(self):
        self._send(200, render())

    def do_POST(self):
        origin = self.headers.get("Origin")
        if origin and origin.split("//")[-1] != self.headers.get("Host"):
            return self._send(403, "cross-origin request refused")
        length = int(self.headers.get("Content-Length", 0))
        form = {k: v[0] for k, v in parse_qs(self.rfile.read(length).decode()).items()}
        action = self.path.strip("/")
        try:
            if action in ACTIONS:
                set_status(int(form["id"]), ACTIONS[action])
            elif action == "update":
                update(int(form["id"]), form["text"].strip(), agent="dashboard")
            elif action == "delete-repo":
                delete_repo(form["repo"])
            elif action == "export":
                export(form["repo"])
        except (ValueError, KeyError) as e:
            return self._send(400, esc(e))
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
