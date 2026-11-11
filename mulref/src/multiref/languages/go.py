"""Step units of godog (Go) test suites.

The test files are every ``*_test.go`` file of the workspace (``.git``, ``vendor``, ``node_modules`` and ``testdata``
directories excluded).  A step unit is a ``Step`` / ``Given`` / ``When`` / ``Then`` / ``And`` / ``But`` registration with a
static pattern in a package that imports godog.  Its helpers are the package-level declarations and methods that the
registration statement and the handler refer to (depth 2), resolved by name inside one package (same directory and package
clause) with light type inference, so that ``s.method()`` finds the right receiver.  The context lines of a unit are the
package clause and the import specs the shown code uses (plus the frame of their import block, and the import specs named in
``always_shown_imports``).  Structure-only analysis with tree-sitter.
"""
import ast
import os
import re

from ..workspace import Decl, Unit, Workspace, pick_declarations

_SKIP_DIRS = {".git", "vendor", "node_modules", "testdata"}
_ROLES = {"Step": "step", "Given": "given", "When": "when", "Then": "then", "And": "step", "But": "step"}
_KINDS = {"function_declaration": "func", "method_declaration": "method", "type_declaration": "type",
          "var_declaration": "var", "const_declaration": "const"}
_IDENTS = {"identifier", "type_identifier", "field_identifier", "package_identifier"}
_PARSER = None


def _parser():
    global _PARSER
    if _PARSER is None:
        import tree_sitter_go
        from tree_sitter import Language, Parser
        _PARSER = Parser(Language(tree_sitter_go.language()))
    return _PARSER


# ----------------------------------------------------------------------------- tree helpers
def _t(n):
    return n.text.decode("utf-8", "replace")


def _walk(n, named=True):
    stack = [n]
    while stack:
        n = stack.pop()
        yield n
        stack.extend(reversed(n.named_children if named else n.children))


def _rows(n):
    """1-based inclusive line range of a node."""
    start, (row, col) = n.start_point[0] + 1, n.end_point
    return start, max(start, row + 1 if col else row)


def _specs(n, types):
    for c in n.named_children:
        if c.type in types:
            yield c
        elif c.type.endswith("_list"):
            yield from _specs(c, types)


def _doc_start(n):
    """First line of the comment block directly above a declaration (or its own first line)."""
    row, p = n.start_point[0], n.prev_sibling
    while p is not None and p.type == "comment" and p.end_point[0] == row - 1:
        q = p.prev_sibling
        if q is not None and q.end_point[0] == p.start_point[0]:
            break  # trailing comment of the previous declaration
        row, p = p.start_point[0], q
    return row + 1


def _signature(n, start, end):
    """Lines kept when the body is cut: declaration head through the opening brace, plus the closing line."""
    body = n.child_by_field_name("body")
    if body is None and n.type not in ("function_declaration", "method_declaration"):
        body = next((c for c in _walk(n, False) if c.type in ("{", "(")), None)
    row = body.start_point[0] + 1 if body is not None else end
    return ((start, end),) if row + 1 >= end else ((start, row), (end, end))


def _literal(n, consts=None):
    """Static value of a Go string literal / concatenation / known const, else None."""
    t = n.type
    if t == "raw_string_literal":
        return _t(n)[1:-1].replace("\r", "")
    if t == "interpreted_string_literal":
        try:
            return ast.literal_eval(_t(n))
        except (ValueError, SyntaxError):
            return None
    if t == "parenthesized_expression":
        return _literal(n.named_children[0], consts)
    if t == "binary_expression" and n.child_by_field_name("operator").text == b"+":
        a, b = _literal(n.child_by_field_name("left"), consts), _literal(n.child_by_field_name("right"), consts)
        return a + b if a is not None and b is not None else None
    return (consts or {}).get(_t(n)) if t == "identifier" else None


def _base(n):
    """Named local-package type inside a type expression (pointer/slice/map/generic stripped), else None."""
    while n is not None and n.type not in ("qualified_type", "struct_type", "interface_type", "func_type"):
        if n.type == "type_identifier":
            return _t(n)
        nxt = n.child_by_field_name("type" if n.type == "generic_type" else "element") or n.child_by_field_name("value")
        n = nxt or (n.named_children[-1] if n.named_children else None)
    return None


# ----------------------------------------------------------------------------- repository index
class GoIndex:
    """Declarations, imports and light type information of every test file of a workspace."""

    def __init__(self, files, always_shown_imports=()):
        self.files, self.recs, self.imports, self.pkgrow = files, {}, {}, {}
        self.always_shown = frozenset(always_shown_imports)
        self.by_name, self.mname, self.mrecv, self.fields, self.embeds = {}, {}, {}, {}, {}
        self.specs, self.consts, self.godog = {}, {}, set()
        for path in sorted(files):
            root = _parser().parse(files[path].encode("utf-8")).root_node
            pkg = next((_t(c.named_children[0]) for c in root.named_children if c.type == "package_clause"), "")
            group, self.imports[path] = (os.path.dirname(path), pkg), []
            for c in root.named_children:
                if c.type == "package_clause":
                    self.pkgrow[path] = _rows(c)
                elif c.type == "import_declaration":
                    self._import(path, group, c)
                elif c.type in _KINDS:
                    self._declare(path, group, c)

    def _import(self, path, group, decl):
        block = _rows(decl) if any(c.type == "import_spec_list" for c in decl.named_children) else ()
        for s in _specs(decl, {"import_spec"}):
            p, alias = _literal(s.child_by_field_name("path")) or "", s.child_by_field_name("name")
            parts = p.split("/")
            last = re.sub(r"\.v\d+$", "", parts[-2] if re.fullmatch(r"v\d+", parts[-1]) and len(parts) > 1 else parts[-1])
            if alias is None:  # package name guessed from the path; a dot import (names None) is always kept
                names = {last, last.split(".")[0], last.split("-")[-1]}
            else:
                names = {_t(alias)} if alias.type == "package_identifier" else None if alias.type == "dot" else set()
            if "godog" in p.lower():
                self.godog.add(group)
            self.imports[path].append({"names": names, "rows": _rows(s), "block": block})

    def _declare(self, path, group, n):
        kind, names, recv = _KINDS[n.type], [], None
        if kind in ("func", "method"):
            names = [_t(n.child_by_field_name("name"))]
            if kind == "method":
                d = next(iter(_specs(n.child_by_field_name("receiver"), {"parameter_declaration"})), None)
                recv = _base(d.child_by_field_name("type")) if d is not None else None
        else:
            for s in _specs(n, {"type_spec", "type_alias", "var_spec", "const_spec"}):
                names += [_t(x) for x in s.children_by_field_name("name")]
                self._spec(group, kind, s)
        first, names = (names or [""])[0], [x for x in names if x != "_"]
        refs, calls = set(), []
        for x in _walk(n):
            if x.type in _IDENTS:
                refs.add(_t(x))
            elif x.type == "call_expression":
                f = x.child_by_field_name("function")
                if f is not None and f.type == "selector_expression" and _t(f.child_by_field_name("field")) in _ROLES:
                    calls.append(x)
        start, end = _doc_start(n), _rows(n)[1]
        rec = {"key": f"{path}::{n.start_byte}", "path": path, "kind": kind, "name": first, "receiver": recv,
               "lines": (start, end), "signature": _signature(n, start, end), "refs": sorted(refs), "is_step": False,
               "_node": n, "_group": group, "_calls": calls, "_pos": (path, n.start_byte)}
        self.recs[rec["key"]] = rec
        if kind == "method":
            self.mrecv.setdefault((group, recv, rec["name"]), []).append(rec)
            self.mname.setdefault((group, rec["name"]), []).append(rec)
        else:
            for nm in names:
                self.by_name.setdefault((group, nm), []).append(rec)

    def _spec(self, group, kind, s):
        names, st = [_t(x) for x in s.children_by_field_name("name")], s.child_by_field_name("type")
        if s.type == "type_spec" and st is not None and st.type == "struct_type":
            fields, embeds = {}, []
            lst = next((c for c in st.named_children if c.type == "field_declaration_list"), None)
            for fd in (lst.named_children if lst is not None else []):
                if fd.type == "field_declaration":
                    ty, fn = _base(fd.child_by_field_name("type")), fd.children_by_field_name("name")
                    fields.update({_t(x): ty for x in fn})
                    embeds += [ty] if ty and not fn else []
            self.fields[(group, names[0])], self.embeds[(group, names[0])] = fields, embeds
        elif len(names) == 1 and s.type != "type_spec":
            self.specs[(group, names[0])] = s
            v = s.child_by_field_name("value")
            lit = _literal(v.named_children[0], self.consts.get(group)) if kind == "const" and v is not None and v.named_children else None
            if lit is not None:
                self.consts.setdefault(group, {})[names[0]] = lit

    # ------------------------------------------------------------------ light type inference
    def mlookup(self, group, ty, name, seen=()):
        """Methods called `name` on type `ty`, including ones promoted from embedded fields."""
        if not ty or ty in seen:
            return []
        found = list(self.mrecv.get((group, ty, name), ()))
        for e in () if found else self.embeds.get((group, ty), ()):
            found += self.mlookup(group, e, name, seen + (ty,))
        return found

    def ret(self, rec):
        res = rec["_node"].child_by_field_name("result")
        d = next(iter(_specs(res, {"parameter_declaration"})), None) if res is not None and res.type == "parameter_list" else None
        return _base(d.child_by_field_name("type") if d is not None else res)

    def infer(self, n, env, g, depth=0):
        """Named type of an expression (or None)."""
        if n is None or depth > 6:
            return None
        t, d = n.type, depth + 1
        if t == "identifier":
            nm = _t(n)
            if nm in env:
                return env[nm]
            s = self.specs.get((g, nm))  # package-level var: declared type or type of its initializer
            v = s.child_by_field_name("value") if s is not None else None
            if s is None:
                return None
            return _base(s.child_by_field_name("type")) or (self.infer(v.named_children[0], {}, g, d) if v is not None and v.named_children else None)
        if t in ("parenthesized_expression", "unary_expression"):
            return self.infer(n.named_children[-1] if n.named_children else None, env, g, d)
        if t in ("composite_literal", "type_assertion_expression"):
            return _base(n.child_by_field_name("type"))
        if t == "selector_expression":
            ty = self.infer(n.child_by_field_name("operand"), env, g, d)
            return self.fields.get((g, ty), {}).get(_t(n.child_by_field_name("field")))
        if t == "call_expression":
            f, args = n.child_by_field_name("function"), n.child_by_field_name("arguments").named_children
            if f.type == "identifier":
                if _t(f) == "new" and args:
                    return _base(args[0])
                return next((self.ret(r) for r in self.by_name.get((g, _t(f)), ()) if r["kind"] == "func"), None)
            if f.type == "selector_expression":
                ty = self.infer(f.child_by_field_name("operand"), env, g, d)
                return next((self.ret(r) for r in self.mlookup(g, ty, _t(f.child_by_field_name("field")))), None)
        return None

    def locals(self, rec):
        """Names declared anywhere inside a top-level declaration, with inferred types (None if unknown)."""
        if "_env" not in rec:
            env = rec["_env"] = {}
            g = rec["_group"]
            for n in _walk(rec["_node"]):
                t = n.type
                if t in ("parameter_declaration", "variadic_parameter_declaration"):
                    env.update({_t(x): _base(n.child_by_field_name("type")) for x in n.children_by_field_name("name")})
                elif t == "short_var_declaration":
                    lhs, rhs = n.child_by_field_name("left").named_children, n.child_by_field_name("right").named_children
                    for i, x in enumerate(lhs):
                        j = i if len(rhs) == len(lhs) else (0 if i == 0 and len(rhs) == 1 else None)
                        if x.type == "identifier":
                            env[_t(x)] = self.infer(rhs[j], env, g) if j is not None else None
                elif t in ("var_spec", "const_spec"):
                    v, names = n.child_by_field_name("value"), n.children_by_field_name("name")
                    ty = _base(n.child_by_field_name("type"))
                    if ty is None and len(names) == 1 and v is not None and v.named_children:
                        ty = self.infer(v.named_children[0], env, g)
                    env.update({_t(x): ty for x in names})
                elif t == "type_spec":
                    env[_t(n.child_by_field_name("name"))] = None
                elif t == "range_clause" and n.child_by_field_name("left") is not None:
                    env.update({_t(x): None for x in n.child_by_field_name("left").named_children if x.type == "identifier"})
        return rec["_env"]

    def deps(self, node, owner):
        """Package-level declarations and methods that `node` (inside `owner`) refers to."""
        g, env, found = owner["_group"], self.locals(owner), {}
        imported = set().union(*(i["names"] or () for i in self.imports[owner["path"]]))
        for n in _walk(node):
            t = n.type
            if t == "selector_expression":
                op, f = n.child_by_field_name("operand"), _t(n.child_by_field_name("field"))
                ty = self.infer(op, env, g)
                if ty is not None:
                    cands = self.mlookup(g, ty, f)
                elif op.type == "identifier" and _t(op) in imported:
                    continue
                else:  # unknown receiver type: accept methods of the types this declaration mentions
                    cands = [m for m in self.mname.get((g, f), ()) if m["receiver"] in owner["refs"]]
            elif t == "type_identifier" or (t == "identifier" and _t(n) not in env):
                cands = self.by_name.get((g, _t(n)), ())
            else:
                continue
            found.update((r["key"], r) for r in cands)
        return found

    def handler(self, h, owner):
        """Declaration a registration's handler argument refers to (None for func literals)."""
        h, g = (h.child_by_field_name("function") if h.type == "call_expression" else h), owner["_group"]
        if h.type == "identifier":
            return next((r for r in self.by_name.get((g, _t(h)), ()) if r["kind"] == "func"), None)
        if h.type != "selector_expression":
            return None
        op, f = h.child_by_field_name("operand"), _t(h.child_by_field_name("field"))
        ty = self.infer(op, self.locals(owner), g)
        if ty is not None or (op.type == "identifier" and any(_t(op) in (i["names"] or ()) for i in self.imports[owner["path"]])):
            return next(iter(self.mlookup(g, ty, f)), None)
        by_pref = sorted(self.mname.get((g, f), ()), key=lambda r: (r["receiver"] not in owner["refs"],
                                                                    r["path"] != owner["path"], r["_pos"]))
        return by_pref[0] if by_pref else None

    # ------------------------------------------------------------------ context lines
    def context_lines(self, items):
        """{path: set of lines}: the package clause and the import specs used by the shown code, with the frame of their
        import block.  ``items`` is a list of (path, identifiers used by the shown code in that file)."""
        out = {}
        for path in sorted({p for p, _ in items}):
            used = set().union(*(refs for p, refs in items if p == path)) | self.always_shown
            keep = set(range(self.pkgrow[path][0], self.pkgrow[path][1] + 1)) if path in self.pkgrow else set()
            for imp in self.imports[path]:
                if imp["names"] is None or imp["names"] & used:
                    keep.update(range(imp["rows"][0], imp["rows"][1] + 1))
                    keep.update(imp["block"])
            out[path] = keep
        return out

    def declaration_spans(self, path):
        """[(first line, last line, declaration)] of the top-level declarations of one file (doc comments not included)."""
        return [_rows(r["_node"]) + (r,) for r in self.recs.values() if r["path"] == path]


# ----------------------------------------------------------------------------- extraction
def read_files(root):
    """{path: text} of every *_test.go file below root (line endings normalised to LF)."""
    files = {}
    for d, dirs, names in os.walk(root):
        dirs[:] = sorted(x for x in dirs if x not in _SKIP_DIRS)
        for nm in sorted(names):
            if nm.endswith("_test.go"):
                p = os.path.join(d, nm)
                with open(p, "rb") as fh:
                    text = fh.read().decode("utf-8-sig", "replace").replace("\r\n", "\n").replace("\r", "\n")
                files[os.path.relpath(p, root).replace(os.sep, "/")] = text
    return dict(sorted(files.items()))


def _unit(index, rec, call, args, pattern, handler):
    stmt = call.parent if call.parent.type == "expression_statement" else call
    usable = lambda r: not r["is_step"] and r is not handler and not r["_calls"]  # never another step / registry
    d1 = index.deps(stmt, rec)
    if handler is not None:
        d1.update(index.deps(handler["_node"], handler))
        d1.update((r["key"], r) for r in index.by_name.get((handler["_group"], handler["receiver"]), ()) if r["kind"] == "type")
    d1 = sorted((r for r in d1.values() if usable(r)), key=lambda r: r["_pos"])
    seen, d2 = {r["key"] for r in d1}, {}
    for r in d1:
        r.setdefault("_deps", index.deps(r["_node"], r))
        d2.update(r["_deps"])
    d2 = sorted((r for k, r in d2.items() if k not in seen and usable(r)), key=lambda r: r["_pos"])
    if handler is not None:
        body_node = handler["_node"].child_by_field_name("body")
    else:
        body_node = args[1].child_by_field_name("body") if args[1].type == "func_literal" else args[1]
    body = list(_walk(body_node)) if body_node is not None else []
    items = [(rec["path"], {_t(x) for x in _walk(stmt) if x.type in _IDENTS})]
    items += [(r["path"], set(r["refs"])) for r in ([handler] if handler is not None else []) + d1 + d2]
    return Unit(id=f"go:{rec['path']}::{call.start_byte}", path=handler["path"] if handler else rec["path"],
                role=_ROLES[_t(call.child_by_field_name("function").child_by_field_name("field"))], pattern=pattern,
                handler=handler["key"] if handler else None, registration=(rec["path"],) + _rows(stmt),
                helpers=tuple(r["key"] for r in d1 + d2),
                context={p: frozenset(lines) for p, lines in index.context_lines(items).items()},
                identifiers=tuple(sorted({_t(x) for x in body if x.type in _IDENTS})))


def extract(root, always_shown_imports=()):
    """Step units of the workspace below ``root``; ``always_shown_imports`` names import specs (by local package name)
    that every shown file keeps in its context lines, whether or not the shown code uses them."""
    files = read_files(root)
    index, found = GoIndex(files, always_shown_imports), []
    for rec in index.recs.values():
        for call in rec["_calls"] if rec["_group"] in index.godog else ():
            args = [a for a in call.child_by_field_name("arguments").named_children if a.type != "comment"]
            pattern = _literal(args[0], index.consts.get(rec["_group"])) if len(args) >= 2 else None
            if pattern is not None:
                handler = index.handler(args[1], rec)
                if handler is not None:
                    handler["is_step"] = True
                found.append((rec, call, args, pattern, handler))
    units = sorted((((rec["path"], call.start_byte), _unit(index, rec, call, args, pattern, handler))
                    for rec, call, args, pattern, handler in found), key=lambda x: x[0])
    decls = {k: Decl(r["path"], r["lines"][0], r["lines"][1], r["signature"]) for k, r in index.recs.items()}
    return Workspace("go", files, decls, [u for _, u in units], index)


def function_context(files, spans, always_shown_imports=()):
    """{path: set of lines}: for functions given as (path, first line, last line), the package clause and the import specs
    that the declarations they cover use (plus the frame of the import block and ``always_shown_imports``)."""
    index = GoIndex(files, always_shown_imports)
    items = []
    for path, first, last in spans:
        chosen = pick_declarations(index.declaration_spans(path), first, last)
        items.append((path, set().union(set(), *(set(r["refs"]) for _, _, r in chosen))))
    return index.context_lines(items)
