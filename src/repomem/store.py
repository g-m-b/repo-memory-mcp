"""SQLite memory store: remember, recall, update, status changes and staleness detection."""
import json
import os
import re
import sqlite3
import subprocess
import time
from pathlib import Path

from .anchors import anchor_hash, hash_anchors

DB = Path(os.environ.get("REPOMEM_DB", Path.home() / ".repomem" / "mem.db"))
KINDS = ("convention", "gotcha", "architecture", "location")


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
    """Git top-level of `path` (memories are keyed by it), or the path itself outside git."""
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


def norm(text):
    return re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()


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
    """status: 'active' (confirm: re-pin to current code), 'rejected', 'stale', or 'deleted' (remove)."""
    c = db()
    with c:
        if status == "deleted":
            c.execute("DELETE FROM memories WHERE id=?", (mem_id,))
        elif status == "active":
            r = c.execute("SELECT repo, hashes FROM memories WHERE id=?", (mem_id,)).fetchone()
            if r:
                new = {a: anchor_hash(r["repo"], a) for a in json.loads(r["hashes"])}
                if None in new.values():
                    raise ValueError("an anchor no longer exists; forget this memory or re-remember it")
                c.execute("UPDATE memories SET status='active', hashes=? WHERE id=?", (json.dumps(new), mem_id))
        else:
            c.execute("UPDATE memories SET status=? WHERE id=?", (status, mem_id))


def delete_repo(repo):
    with db() as c:
        c.execute("DELETE FROM memories WHERE repo=?", (repo,))
