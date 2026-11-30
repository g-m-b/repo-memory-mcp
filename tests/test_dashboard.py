"""Run: python tests/test_dashboard.py — dashboard security checks against a real server on a free port."""
import http.client, os, tempfile, threading
from http.server import HTTPServer
from pathlib import Path
from urllib.parse import urlencode

tmp = Path(tempfile.mkdtemp())
os.environ["REPOMEM_DB"] = str(tmp / "mem.db")  # must be set before importing the store
from repomem.dashboard import Handler
from repomem.store import recall, remember

repo = tmp / "o'brien's repo"  # a quote in the path must not break or inject into the page's JS
repo.mkdir()
(repo / "a.py").write_text("def f():\n    return 1\n")
remember(str(repo), "f returns <b>one</b>", "gotcha", ["a.py::f"])

srv = HTTPServer(("127.0.0.1", 0), Handler)
port = srv.server_address[1]
threading.Thread(target=srv.serve_forever, daemon=True).start()


def req(method, path, host=f"127.0.0.1:{port}", origin=None, form=None):
    c = http.client.HTTPConnection("127.0.0.1", port)
    headers = {"Host": host, "Content-Type": "application/x-www-form-urlencoded"}
    if origin:
        headers["Origin"] = origin
    c.request(method, path, body=urlencode(form or {}), headers=headers)
    r = c.getresponse()
    return r.status, r.read().decode()


status, page = req("GET", "/")
assert status == 200 and "&lt;b&gt;one&lt;/b&gt;" in page and "<b>one</b>" not in page, "memory text must be escaped"
assert "data-confirm='Delete ALL memories for" in page and "onsubmit=\"return confirm(" not in page
assert "o&#x27;brien" in page, "repo path escaped inside the attribute"
print("✓ memory text HTML-escaped; confirmations live in data- attributes, not inline JS")

assert req("GET", "/", host=f"evil.example:{port}")[0] == 403, "DNS rebinding: foreign Host must be refused"
assert req("POST", "/delete-repo", host=f"evil.example:{port}", origin=f"http://evil.example:{port}",
           form={"repo": str(repo)})[0] == 403
assert req("POST", "/delete-repo", origin="http://evil.example", form={"repo": str(repo)})[0] == 403
assert recall(str(repo)), "nothing may be deleted by refused requests"
print("✓ foreign Host (DNS rebinding) and foreign Origin refused for GET and POST")

assert req("POST", "/export", origin=f"http://127.0.0.1:{port}", form={"repo": str(tmp / "elsewhere")})[0] == 400
assert not (tmp / "elsewhere" / "AGENTS.md").exists(), "export must only target known repos"
assert req("POST", "/reject", origin=f"http://localhost:{port}", host=f"localhost:{port}", form={"id": "999"})[0] == 400
assert req("POST", "/nope", form={"id": "1"})[0] == 404
status, _ = req("POST", "/export", origin=f"http://127.0.0.1:{port}", form={"repo": str(repo)})
assert status == 303 and (repo / "AGENTS.md").exists()
os.chmod(repo / "AGENTS.md", 0o444)
status, body = req("POST", "/export", form={"repo": str(repo)})
os.chmod(repo / "AGENTS.md", 0o644)
assert status == 500 and "PermissionError" in body, (status, body)
print("✓ export limited to known repos; bad ids/actions are 400/404; OS errors return 500 instead of a dropped connection")
for bad in ("abc", str(2 << 20)):
    c = http.client.HTTPConnection("127.0.0.1", port)
    c.putrequest("POST", "/reject", skip_host=True)
    c.putheader("Host", f"127.0.0.1:{port}")
    c.putheader("Content-Length", bad)
    c.endheaders()
    assert c.getresponse().status in (400, 413), bad
print("✓ malformed or oversized Content-Length answered with 400/413, never read into memory")
srv.shutdown()
print("all checks passed")
