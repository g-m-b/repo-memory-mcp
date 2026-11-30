"""SQLite memory store: remember, recall, update, status changes and staleness detection.

Several agents (separate processes) share one database file, so: WAL mode plus a generous busy
timeout; anchors are hashed BEFORE any write lock is taken; each read-decide-write runs inside one
BEGIN IMMEDIATE transaction (no check-then-insert races); refresh() writes compare-and-swap.
"""
import json
import os
import re
import sqlite3
import subprocess
import time
from contextlib import contextmanager
from pathlib import Path

from .anchors import UNPARSED, anchor_hash, hash_anchors, resolve_anchor, same_code

DB = Path(os.environ.get("REPOMEM_DB", Path.home() / ".repomem" / "mem.db"))
KINDS = ("convention", "gotcha", "architecture", "location")


def db():
    DB.parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(DB, timeout=30, isolation_level=None)  # transactions are explicit (_write)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA journal_mode=WAL")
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


def _row(c, mem_id, repo=None):
    """The memory row, scoped to `repo` when given; ValueError if it does not exist there."""
    sql, args = "SELECT * FROM memories WHERE id=?", [mem_id]
    if repo is not None:
        sql, args = sql + " AND repo=?", args + [repo]
    r = c.execute(sql, args).fetchone()
    if not r:
        raise ValueError(f"no memory #{mem_id}" + (" in this repo" if repo is not None else ""))
    return r


@contextmanager
def _write(c):
    """One serialized read-decide-write: takes the write lock up front, so no other agent can slip
    in between our check and our write."""
    c.execute("BEGIN IMMEDIATE")
    try:
        yield
        c.execute("COMMIT")
    except BaseException:
        c.execute("ROLLBACK")
        raise


def remember(repo, text, kind="convention", anchors=(), agent="unknown", distinct=False):
    if kind not in KINDS:
        raise ValueError(f"kind must be one of {KINDS}")
    hashes = hash_anchors(repo, anchors)  # slow (parsing) -> before the lock; keys are canonical anchors
    anchors = list(hashes)
    c = db()
    with _write(c):
        same = c.execute("SELECT * FROM memories WHERE repo=? AND norm=?", (repo, norm(text))).fetchone()
        if same:
            if same["status"] == "rejected":
                return (f"NOT SAVED: identical memory #{same['id']} was rejected by a reviewer. If you are sure "
                        "it is now true, verify against the code and save a reworded, more precise version.")
            old_anchors, old_hashes = json.loads(same["anchors"]), json.loads(same["hashes"])
            added = {a: h for a, h in hashes.items() if a not in old_hashes}  # never re-pin existing anchors:
            c.execute("UPDATE memories SET votes=votes+1, anchors=?, hashes=? WHERE id=?",  # that would hide
                      (json.dumps(old_anchors + list(added)), json.dumps({**old_hashes, **added}), same["id"]))
            return f"duplicate: existing memory #{same['id']} upvoted"  # an unnoticed change to them
        # Same symbol already has memories -> make the agent extend one instead of adding a near-copy.
        symbols = {a for a in anchors if "::" in a}
        related = [m for m in _all(c, repo) if symbols & set(json.loads(m["anchors"]))] if symbols else []
        if related and not distinct:
            return ("NOT SAVED: memories already exist for these symbols. If yours overlaps one, call "
                    "update_memory(id, merged_text) to extend/correct it. If it is a genuinely separate "
                    "fact, call remember_memory again with distinct=true.\n" +
                    json.dumps([{"id": m["id"], "text": m["text"], "by": m["agent"]} for m in related], indent=1))
        c.execute("INSERT INTO memories(repo,text,norm,kind,anchors,hashes,agent,sha,created) VALUES(?,?,?,?,?,?,?,?,?)",
                  (repo, text, norm(text), kind, json.dumps(anchors), json.dumps(hashes),
                   agent, head_sha(repo), time.time()))
    return "saved"


def _all(c, repo, statuses=("active", "stale")):
    marks = ",".join("?" * len(statuses))
    return c.execute(f"SELECT * FROM memories WHERE repo=? AND status IN ({marks}) "
                     "ORDER BY status, votes DESC, created DESC", (repo, *statuses)).fetchall()


def refresh(repo):
    """Mark memories stale when anchored code changed or vanished. Hashing (file reads, parsing,
    possibly a grammar download) happens with no lock held; each write is compare-and-swap on the
    hashes we read, so a concurrent update_memory/confirm is never overwritten."""
    # ponytail: rehashes every anchored memory on each call; fine to ~10k memories, then key off git diff.
    c = db()
    stale, repin = [], []
    for m in _all(c, repo, ("active",)):
        old = json.loads(m["hashes"])
        resolved = {a: resolve_anchor(repo, a) for a in old}
        verdicts = {a: same_code(repo, a, old[a], resolved[a][1]) for a in old}
        if False in verdicts.values():
            stale.append((m["id"], m["hashes"]))
            continue
        # Unchanged code: re-pin where only the hashing method changed, and upgrade anchors saved by
        # older versions to their canonical spelling (so dedup recognises them).
        new = {resolved[a][0]: resolved[a][1] if v is None else old[a] for a, v in verdicts.items()}
        if new != old:
            names = {a: resolved[a][0] for a in old}
            anchors = [names.get(a, a) for a in json.loads(m["anchors"])]
            repin.append((json.dumps(new), json.dumps(anchors), m["id"], m["hashes"]))
    with _write(c):
        c.executemany("UPDATE memories SET status='stale' WHERE id=? AND hashes=? AND status='active'", stale)
        c.executemany("UPDATE memories SET hashes=?, anchors=? WHERE id=? AND hashes=? AND status='active'", repin)


def recall(repo, query="", limit=50):
    refresh(repo)
    rows = _all(db(), repo)
    # Rank by how many query words hit; agents send natural multi-word queries, so never AND them.
    # No hits -> return the brief anyway. ponytail: substring scoring, add embeddings if recall misses.
    words = norm(query).split()
    score = lambda r: sum(w in (r["text"] + r["anchors"]).lower() for w in words)
    hits = sorted((r for r in rows if score(r)), key=score, reverse=True)
    rows = (hits or rows)[:limit]
    return [dict(id=r["id"], text=r["text"], kind=r["kind"], anchors=json.loads(r["anchors"]),
                 status=r["status"], by=r["agent"], votes=r["votes"]) for r in rows]


def update(mem_id, text, anchors=None, agent="unknown", repo=None):
    """Replace a memory's text (and optionally anchors), re-pin to current code, record the editor.
    ponytail: last writer wins if two agents rewrite the SAME memory concurrently (each from its own
    earlier read); add a version column + expected_version on update_memory if that shows up."""
    c = db()
    r = _row(c, mem_id, repo)
    hashes = hash_anchors(r["repo"], json.loads(r["anchors"]) if anchors is None else anchors)
    try:
        with _write(c):
            r = _row(c, mem_id, repo)  # re-read under the lock: fresh agent list
            by = r["agent"] if agent in r["agent"].split(" + ") else f"{r['agent']} + {agent}"
            c.execute("UPDATE memories SET text=?, norm=?, anchors=?, hashes=?, agent=?, status='active', sha=? "
                      "WHERE id=?", (text, norm(text), json.dumps(list(hashes)), json.dumps(hashes), by,
                                     head_sha(r["repo"]), mem_id))
    except sqlite3.IntegrityError:
        other = c.execute("SELECT id FROM memories WHERE repo=? AND norm=?", (r["repo"], norm(text))).fetchone()
        raise ValueError(f"memory #{other['id']} already says this; forget_memory one of #{mem_id} / #{other['id']} "
                         "or reword") from None
    return "updated"


def set_status(mem_id, status, repo=None):
    """status: 'active' (confirm: re-pin to current code), 'rejected', 'stale', or 'deleted' (remove)."""
    c = db()
    r = _row(c, mem_id, repo)
    new = None
    if status == "active":
        new = {a: anchor_hash(r["repo"], a) for a in json.loads(r["hashes"])}
        if None in new.values():
            raise ValueError("an anchor no longer exists; forget this memory or re-remember it")
        if UNPARSED in new.values():
            raise ValueError("an anchored file doesn't parse right now; confirm once the syntax is fixed")
    with _write(c):
        if status == "deleted":
            c.execute("DELETE FROM memories WHERE id=?", (mem_id,))
        elif new is not None:  # compare-and-swap: hashes were computed from the row read above
            if not c.execute("UPDATE memories SET status='active', hashes=? WHERE id=? AND hashes=?",
                             (json.dumps(new), mem_id, r["hashes"])).rowcount:
                raise ValueError(f"memory #{mem_id} changed meanwhile; recall it again, then retry")
        else:
            c.execute("UPDATE memories SET status=? WHERE id=?", (status, mem_id))


def delete_repo(repo):
    c = db()
    with _write(c):
        c.execute("DELETE FROM memories WHERE repo=?", (repo,))
