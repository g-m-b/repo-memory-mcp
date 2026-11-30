"""Resolve and hash code anchors: 'path' or 'path::Symbol' ('Symbol' may be qualified: 'Class.method').

Python uses stdlib ast; every other language uses tree-sitter (tree-sitter-language-pack).
A memory's anchors are hashed when it is saved; when a hash changes the memory goes stale.
"""
import ast
import hashlib
import re
from pathlib import Path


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


UNPARSED = "?"  # the file exists but doesn't parse right now (e.g. mid-edit): can't tell, check later


def resolve_anchor(repo, anchor):
    """(canonical anchor, hash) or (anchor, None) if it doesn't resolve.

    canonical: repo-relative POSIX path, and the fully qualified symbol, so 'a.py::save',
    './a.py::User.save' and 'a.py::User.save' all become 'a.py::User.save' (dedup compares these).
    hash: 'sym:<sha1>' of the symbol's source or 'file:<sha1>' of the whole file; the prefix records
    HOW it was hashed (see same_code)."""
    rel, _, sym = anchor.partition("::")
    try:
        root = Path(repo).resolve()
        f = (root / rel).resolve()
        if not f.is_relative_to(root) or not f.is_file():
            return anchor, None
        src = f.read_bytes()
    except OSError:  # deleted between checks, unreadable, too-long path...
        return anchor, None
    path = f.relative_to(root).as_posix()
    if not sym:
        return path, "file:" + hashlib.sha1(src).hexdigest()
    if f.suffix == ".py":
        try:
            defs = list(_py_defs(src))
        except (SyntaxError, ValueError):  # mid-edit or NUL bytes: unknown, not "gone"
            return anchor, UNPARSED
    else:
        try:
            defs = list(_ts_defs(f, src))
        except Exception:
            # ponytail: no tree-sitter, unknown language or grammar download failed (offline) ->
            # fall back to whole-file hashing; the symbol itself is not validated in that case.
            return f"{path}::{sym}", "file:" + hashlib.sha1(src).hexdigest()
    for qual, body in defs:
        if qual == sym or qual.endswith("." + sym):
            return f"{path}::{qual}", "sym:" + hashlib.sha1(body).hexdigest()
    return anchor, None


def anchor_hash(repo, anchor):
    return resolve_anchor(repo, anchor)[1]


def same_code(repo, anchor, old, new):
    """Compare a stored anchor hash with the current one.
    True: unchanged. False: changed or gone (-> stale). None: re-pin to `new`.
    When only the hashing METHOD differs (tree-sitter unavailable when saved, available now, or the
    reverse) the digests aren't comparable, so stay conservative instead of guessing."""
    if new is None:
        return False
    if new == UNPARSED:  # a half-written file must not stale every memory in it: keep the pin
        return True
    old_kind, _, old_hex = old.rpartition(":")
    new_kind, _, new_hex = new.rpartition(":")
    if not old_kind or old_kind == new_kind:
        return old_hex == new_hex  # unprefixed hashes from older versions compare by digest
    if old_kind == "file":  # grammar became available: re-pin only if the file is byte-identical
        now = anchor_hash(repo, anchor.partition("::")[0])
        return None if now and now.rpartition(":")[2] == old_hex else False
    return True  # symbol pin but the grammar is unavailable now: can't compare, keep the old pin


def hash_anchors(repo, anchors):
    """{canonical anchor: hash}; raises ValueError naming the first anchor that doesn't resolve."""
    hashes = {}
    for a in anchors:
        canonical, h = resolve_anchor(repo, a)
        if h == UNPARSED:
            raise ValueError(f"{a!r}: the file doesn't parse right now; anchor it once the syntax is fixed")
        if h is None:
            raise ValueError(f"anchor does not resolve: {a!r} (use 'path' or 'path::Symbol', relative to repo)")
        hashes[canonical] = h
    return hashes
