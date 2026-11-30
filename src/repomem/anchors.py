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


def anchor_hash(repo, anchor):
    """Hash of the anchored symbol's source (or of the whole file), or None if it no longer resolves."""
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


def hash_anchors(repo, anchors):
    """{anchor: hash} for every anchor; raises ValueError naming the first one that doesn't resolve."""
    hashes = {}
    for a in anchors:
        h = anchor_hash(repo, a)
        if h is None:
            raise ValueError(f"anchor does not resolve: {a!r} (use 'path' or 'path::Symbol', relative to repo)")
        hashes[a] = h
    return hashes
