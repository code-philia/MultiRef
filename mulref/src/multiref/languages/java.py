"""Step units of Cucumber-JVM (Java) test suites.

The test files are the ``.java`` files below any ``src/test/java`` directory.  A step unit is a method annotated with a
Cucumber step annotation (``@Given`` / ``@When`` / ``@Then`` / ``@And`` / ``@But``) with a static pattern, or a
cucumber-java8 lambda registration.  Helpers are resolved by name: members of the same class (and its test superclasses and
enclosing classes), and members of other test classes reached as ``Class.member`` or through a field, parameter or local
whose declared type is that class (depth 2).  A class that contains a step is never a helper.  The context lines of a unit
are, per file involved, the package line, the import lines the shown code uses (star imports always) and the header and
closing lines of the enclosing classes.  Structure-only analysis with tree-sitter.
"""
import os
import re

from ..workspace import Decl, Unit, Workspace, pick_declarations

_SKIP_DIRS = {".git", "node_modules", "target", "build"}
_ROLES = {"Given": "given", "When": "when", "Then": "then", "And": "step", "But": "step"}
_TYPES = {"class_declaration", "interface_declaration", "enum_declaration", "record_declaration",
          "annotation_type_declaration"}
_MEMBERS = {"method_declaration": "method", "constructor_declaration": "ctor", "compact_constructor_declaration": "ctor",
            "field_declaration": "field", "constant_declaration": "field", "static_initializer": "ctor", "block": "ctor"}
_IDENTS = {"identifier", "type_identifier"}
_NOT_USE = {"scoped_identifier", "scoped_type_identifier", "package_declaration", "import_declaration", "annotation",
            "marker_annotation", "labeled_statement", "break_statement", "continue_statement", "inferred_parameters",
            "element_value_pair", "method_reference"}
_PARSER = None


def _parser():
    global _PARSER
    if _PARSER is None:
        import tree_sitter_java
        from tree_sitter import Language, Parser
        _PARSER = Parser(Language(tree_sitter_java.language()))
    return _PARSER


# ----------------------------------------------------------------------------- tree helpers
def _t(n):
    return n.text.decode("utf-8", "replace")


def _walk(n):
    stack = [n]
    while stack:
        n = stack.pop()
        yield n
        stack.extend(reversed(n.named_children))


def _rows(n):
    """1-based inclusive line range of a node."""
    start, (row, col) = n.start_point[0] + 1, n.end_point
    return start, max(start, row + 1 if col else row)


def _doc_start(n):
    """First line of the comment block directly above a declaration (or its own first line; annotations are inside)."""
    row, p = n.start_point[0], n.prev_sibling
    while p is not None and p.type in ("line_comment", "block_comment") and p.end_point[0] == row - 1:
        q = p.prev_sibling
        if q is not None and q.end_point[0] == p.start_point[0]:
            break  # trailing comment of the previous member
        row, p = p.start_point[0], q
    return row + 1


def _signature(n, start, end):
    """Lines kept when the body is cut: declaration head through the opening brace, plus the closing line."""
    body = n.child_by_field_name("body")
    row = body.start_point[0] + 1 if body is not None else end
    return ((start, end),) if row + 1 >= end else ((start, row), (end, end))


def _unescape(s):
    esc = {"b": "\b", "t": "\t", "n": "\n", "f": "\f", "r": "\r", "s": " "}
    return re.sub(r"\\(u+[0-9a-fA-F]{4}|[0-7]{1,3}|.)", lambda m: chr(int(m.group(1).lstrip("u"), 16)) if m.group(1)[0] == "u"
                  else chr(int(m.group(1), 8)) if m.group(1)[0] in "01234567" else esc.get(m.group(1), m.group(1)), s, flags=re.S)


def _jbase(n):
    """Simple name of the class a type expression denotes (generics and arrays stripped), else None."""
    while n is not None:
        if n.type == "type_identifier":
            return _t(n)
        if n.type == "scoped_type_identifier":
            return _t(n.named_children[-1])
        n = n.child_by_field_name("element") if n.type == "array_type" else (n.named_children[0] if n.type == "generic_type" else None)
    return None


# ----------------------------------------------------------------------------- repository index
class JavaIndex:
    """Classes, members, imports and step annotations of every test file of a workspace."""

    def __init__(self, files):
        self.files, self.recs, self.imports, self.pkgrow = files, {}, {}, {}
        self.classes, self.members, self.consts, self.found, self.steps, self.static = {}, {}, {}, [], {}, {}
        for path in sorted(files):
            root = _parser().parse(files[path].encode("utf-8")).root_node
            self.imports[path], self.steps[path], self.static[path] = [], {}, set()
            for c in root.named_children:
                if c.type == "package_declaration":
                    self.pkgrow[path] = _rows(c)
                elif c.type == "import_declaration":
                    self._import(path, c)
                elif c.type in _TYPES:
                    self._type(path, c, None)
        for rec in self.recs.values():  # a class that contains a step is never a helper
            for k in rec["class_chain"] if rec["is_step"] else ():
                self.recs[k]["_has_step"] = True

    def _import(self, path, c):
        m = re.match(r"import\s+(?:static\s+)?([\w.$]+?)(\.\*)?\s*;", _t(c))
        full, star = (m.group(1), bool(m.group(2))) if m else ("", False)
        self.imports[path].append({"name": None if star else full.rsplit(".", 1)[-1], "rows": _rows(c)})
        if re.match(r"import\s+static\b", _t(c)):  # class whose static members are visible unqualified
            parts = full.split(".")
            self.static[path].add(parts[-1] if star else parts[-2] if len(parts) > 1 else "")
        m = re.match(r"(?:io\.cucumber|cucumber\.api)\.java\.([a-z]{2}(?:_\w+)?)\.(\w+|\*)$", full + (".*" if star else ""))
        if m and m.group(2) == "*":  # step annotation names this file can use unqualified (role None: other language)
            self.steps[path].update(_ROLES if m.group(1) == "en" else {})
        elif m:
            self.steps[path][m.group(2)] = _ROLES.get(m.group(2)) if m.group(1) == "en" else None
        if full.startswith(("io.cucumber.java8", "cucumber.api.java8")):
            self.steps[path]["<java8>"] = None

    def _add(self, path, n, kind, names, cls):
        start, end = _doc_start(n), _rows(n)[1]
        rec = {"key": f"{path}::{n.start_byte}", "path": path, "kind": kind, "name": names[0] if names else "",
               "lines": (start, end), "signature": _signature(n, start, end),
               "refs": sorted({_t(x) for x in _walk(n) if x.type in _IDENTS}), "is_step": False,
               "class_chain": cls["class_chain"] + [cls["key"]] if cls else [], "_node": n, "_cls": cls,
               "_pos": (path, n.start_byte), "_type": None, "_super": []}
        self.recs[rec["key"]] = rec
        for nm in names if cls else ():
            self.members.setdefault(cls["key"], {}).setdefault(nm, []).append(rec)
        return rec

    def _type(self, path, n, outer):
        name, body = _t(n.child_by_field_name("name")), n.child_by_field_name("body")
        rec = self._add(path, n, "class", [name], outer)
        rec["_super"] = [_jbase(x) for c in n.named_children if c.type in ("superclass", "super_interfaces", "extends_interfaces")
                         for x in _walk(c) if x.type in ("type_identifier", "scoped_type_identifier")]
        rec["_head"] = list(range(n.start_point[0] + 1, (body if body is not None else n).start_point[0] + 2))
        self.classes.setdefault(name, []).append(rec)
        members = []
        for m in body.named_children if body is not None else []:
            members += m.named_children if m.type == "enum_body_declarations" else [m]
        for m in members:
            if m.type in _TYPES:
                self._type(path, m, rec)
            elif m.type in _MEMBERS:
                self._member(path, m, rec)

    def _member(self, path, m, cls):
        kind, decl = _MEMBERS[m.type], m.children_by_field_name("declarator")
        names = [_t(d.child_by_field_name("name")) for d in decl] if kind == "field" else (
            [_t(m.child_by_field_name("name"))] if m.type == "method_declaration" else [])
        rec = self._add(path, m, kind, names, cls)
        rec["_type"] = _jbase(m.child_by_field_name("type"))
        for d in decl:  # constants usable inside annotations: String X = "..." / "a" + "b"
            v, nm = d.child_by_field_name("value"), _t(d.child_by_field_name("name"))
            lit = self.literal(v, path) if v is not None else None
            if lit is not None:
                self.consts[(path, nm)] = self.consts[(cls["name"], nm)] = lit
        mods = next((c for c in m.named_children if c.type == "modifiers"), None)
        for a in (x for x in _walk(mods) if x.type == "annotation") if mods is not None else ():
            full = _t(a.child_by_field_name("name"))
            nm = full.rsplit(".", 1)[-1]
            if nm in self.steps[path] or ("cucumber" in full and nm in _ROLES):
                rec["is_step"] = True
                self.found.append((rec, a, self.steps[path].get(nm, _ROLES.get(nm))))
        if "<java8>" in self.steps[path]:  # cucumber-java8: Given("text", args -> {...}) registrations
            for call in (x for x in _walk(m) if x.type == "method_invocation"):
                args, name = call.child_by_field_name("arguments").named_children, _t(call.child_by_field_name("name"))
                if call.child_by_field_name("object") is None and name in _ROLES and len(args) >= 2 \
                        and args[1].type in ("lambda_expression", "method_reference"):
                    rec["is_step"] = True
                    self.found.append((rec, call, _ROLES[name]))

    def literal(self, n, path):
        """Static string value of a literal / concatenation / known constant, else None."""
        t = n.type
        if t == "string_literal":
            return None if _t(n).startswith('"""') else _unescape(_t(n)[1:-1])
        if t == "parenthesized_expression":
            return self.literal(n.named_children[0], path)
        if t == "binary_expression" and n.child_by_field_name("operator").text == b"+":
            a, b = self.literal(n.child_by_field_name("left"), path), self.literal(n.child_by_field_name("right"), path)
            return a + b if a is not None and b is not None else None
        if t == "identifier":
            return self.consts.get((path, _t(n)))
        if t == "field_access":
            return self.consts.get((_t(n.child_by_field_name("object")), _t(n.child_by_field_name("field"))))
        return None

    # ------------------------------------------------------------------ name resolution
    def supers(self, c):
        out, queue = {}, [c]
        while queue:
            k = queue.pop(0)
            if k["key"] not in out:
                out[k["key"]] = k
                queue += [s for nm in k["_super"] for s in self.classes.get(nm, ())]
        return list(out.values())

    def scope(self, cls):
        """Classes searched for an unqualified name: the class, its test superclasses, then the enclosing classes."""
        out = {}
        while cls is not None:
            out.update((k["key"], k) for k in self.supers(cls))
            cls = cls["_cls"]
        return list(out.values())

    def of_type(self, ty):
        return [k for c in self.classes.get(ty, ()) for k in self.supers(c)]

    def member(self, classes, name, kinds):
        return [r for c in classes for r in self.members.get(c["key"], {}).get(name, ()) if r["kind"] in kinds]

    def locals(self, rec):
        """Parameters and local variables declared inside a member, with their declared class (None if unknown)."""
        if "_env" not in rec:
            env = rec["_env"] = {}
            for n in _walk(rec["_node"]):
                if n.type in ("formal_parameter", "catch_formal_parameter", "enhanced_for_statement", "resource"):
                    nm = n.child_by_field_name("name")  # a Java 9 `try (existingVar)` resource has no name
                    env.update({_t(nm): _jbase(n.child_by_field_name("type"))} if nm is not None else {})
                elif n.type == "local_variable_declaration":
                    env.update({_t(d.child_by_field_name("name")): _jbase(n.child_by_field_name("type"))
                                for d in n.children_by_field_name("declarator")})
                elif n.type in ("spread_parameter", "inferred_parameters"):
                    env.update({_t(x): None for x in _walk(n) if x.type == "identifier"})
        return rec["_env"]

    def ctype(self, n, env, cls, scope, depth=0):
        """Declared class name of an expression (or None)."""
        if n is None or depth > 5:
            return None
        t, d = n.type, depth + 1
        if t == "identifier":
            f = self.member(scope, _t(n), ("field",))
            return env[_t(n)] if _t(n) in env else (f[0]["_type"] if f else None)
        if t == "this":
            return cls["name"]
        if t in ("cast_expression", "object_creation_expression"):
            return _jbase(n.child_by_field_name("type"))
        if t in ("parenthesized_expression", "array_access"):
            return self.ctype(n.named_children[0], env, cls, scope, d)
        if t in ("field_access", "method_invocation"):
            obj = n.child_by_field_name("object")
            cs = scope if obj is None else self.of_type(self.ctype(obj, env, cls, scope, d))
            fld = t == "field_access"
            m = self.member(cs, _t(n.child_by_field_name("field" if fld else "name")), ("field",) if fld else ("method",))
            return m[0]["_type"] if m else None
        return None

    def deps(self, node, owner):
        """Members / nested classes that `node` (inside `owner`) refers to."""
        cls = owner if owner["kind"] == "class" else owner["_cls"]
        env, scope, found = self.locals(owner), self.scope(cls), {}
        for n in _walk(node):
            t, cands = n.type, ()
            if t in ("method_invocation", "field_access"):
                obj, call = n.child_by_field_name("object"), t == "method_invocation"
                name = _t(n.child_by_field_name("name" if call else "field"))
                if obj is None or obj.type in ("this", "super"):
                    cs = scope + [k for c in self.static[owner["path"]] for k in self.of_type(c)]
                elif obj.type == "identifier" and _t(obj) not in env and not self.member(scope, _t(obj), ("field",)):
                    cs = self.of_type(_t(obj))  # Class.member
                else:
                    cs = self.of_type(self.ctype(obj, env, cls, scope))
                cands = self.member(cs, name, ("method",) if call else ("field", "class"))
            elif t == "type_identifier":
                cands = self.member(scope, _t(n), ("class",))
            elif t == "identifier" and _t(n) not in env and self._is_use(n):
                cands = self.member(scope, _t(n), ("field",))
            found.update((r["key"], r) for r in cands)
        return found

    @staticmethod
    def _is_use(n):
        p = n.parent
        if p is None or p.type in _NOT_USE:
            return False
        return all(p.child_by_field_name(f) != n for f in ("name", "field"))

    # ------------------------------------------------------------------ context lines
    def context_lines(self, items):
        """{path: set of lines}: package line, used import lines (star imports always) and header and closing lines of the
        enclosing classes.  ``items`` is a list of (member record, identifiers used by the shown code of that member)."""
        out = {}
        for path in sorted({r["path"] for r, _ in items}):
            used = set().union(*(refs for r, refs in items if r["path"] == path))
            keep = set(range(self.pkgrow[path][0], self.pkgrow[path][1] + 1)) if path in self.pkgrow else set()
            for imp in self.imports[path]:
                if imp["name"] is None or imp["name"] in used:  # star imports are always kept
                    keep.update(range(imp["rows"][0], imp["rows"][1] + 1))
            for k in {k for r, _ in items if r["path"] == path for k in r["class_chain"]}:
                keep.update(self.recs[k]["_head"] + [self.recs[k]["lines"][1]])
            out[path] = keep
        return out

    def declaration_spans(self, path):
        """[(first line, last line, record)] of every class and member of one file (doc comments not included)."""
        return [_rows(r["_node"]) + (r,) for r in self.recs.values() if r["path"] == path]


# ----------------------------------------------------------------------------- extraction
def read_files(root):
    """{path: text} of every .java file below a src/test/java directory (line endings normalised to LF)."""
    files = {}
    for d, dirs, names in os.walk(root):
        inside = "/src/test/java/" in "/" + os.path.relpath(d, root).replace(os.sep, "/") + "/"
        dirs[:] = sorted(x for x in dirs if inside or x not in _SKIP_DIRS)  # package names are never skipped
        for nm in sorted(names) if inside else ():
            if nm.endswith(".java"):
                with open(os.path.join(d, nm), "rb") as fh:
                    text = fh.read().decode("utf-8-sig", "replace").replace("\r\n", "\n").replace("\r", "\n")
                files[os.path.relpath(os.path.join(d, nm), root).replace(os.sep, "/")] = text
    return dict(sorted(files.items()))


def _unit(index, rec, node, role):
    path, lam = rec["path"], node.type == "method_invocation"
    if lam:  # lambda registration: the statement is the inline "registration", the lambda is the handler body
        args = node.child_by_field_name("arguments").named_children
        pattern, stmt, root = index.literal(args[0], path), node.parent if node.parent.type == "expression_statement" else node, args[1]
        own = {_t(x) for x in _walk(stmt) if x.type in _IDENTS}
    else:
        a = node.child_by_field_name("arguments")
        pairs = a.named_children if a is not None else []
        vals = [p.child_by_field_name("value") for p in pairs if p.type == "element_value_pair" and _t(p.child_by_field_name("key")) == "value"]
        vals = vals or [p for p in pairs if p.type != "element_value_pair"]
        pattern, stmt, root, own = (index.literal(vals[0], path) if vals else None), None, rec["_node"].child_by_field_name("body"), set(rec["refs"])
    if pattern is None:
        return None
    usable = lambda r: not r["is_step"] and r is not rec and not r.get("_has_step")  # never another step or a class holding one
    d1 = sorted((r for r in index.deps(stmt or rec["_node"], rec).values() if usable(r)), key=lambda r: r["_pos"])
    seen, d2 = {r["key"] for r in d1}, {}
    for r in d1:
        r.setdefault("_deps", index.deps(r["_node"], r))
        d2.update(r["_deps"])
    d2 = sorted((r for k, r in d2.items() if k not in seen and usable(r)), key=lambda r: r["_pos"])
    body = list(_walk(root)) if root is not None else []
    items = [(rec, own)] + [(r, set(r["refs"])) for r in d1 + d2]
    return Unit(id=f"java:{path}::{node.start_byte}", path=path, role=role, pattern=pattern,
                handler=None if lam else rec["key"], registration=(path,) + _rows(stmt) if lam else None,
                helpers=tuple(r["key"] for r in d1 + d2),
                context={p: frozenset(lines) for p, lines in index.context_lines(items).items()},
                identifiers=tuple(sorted({_t(x) for x in body if x.type in _IDENTS})))


def extract(root):
    files = read_files(root)
    index, units = JavaIndex(files), []
    for rec, node, role in index.found:
        unit = _unit(index, rec, node, role)
        if unit is not None:
            units.append(((rec["path"], node.start_byte), unit))
    decls = {k: Decl(r["path"], r["lines"][0], r["lines"][1], r["signature"]) for k, r in index.recs.items()}
    return Workspace("java", files, decls, [u for _, u in sorted(units, key=lambda x: x[0])], index)


def function_context(files, spans):
    """{path: set of lines}: for methods given as (path, first line, last line), the package line, the import lines the
    methods use and the header and closing lines of their enclosing classes."""
    index = JavaIndex(files)
    items = []
    for path, first, last in spans:
        chosen = pick_declarations(index.declaration_spans(path), first, last)
        items.extend((r, set(r["refs"])) for _, _, r in chosen)
    return index.context_lines(items) if items else {}
