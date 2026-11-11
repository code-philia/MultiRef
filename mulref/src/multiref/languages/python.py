"""Step units of behave (Python) test suites.

The test files are the modules directly below ``features/steps``.  A step unit is a function (or class) decorated with
``@given`` / ``@when`` / ``@then`` / ``@step`` and a literal pattern.  Its helpers are the module-level declarations its body
references, in the same module or imported from another steps module, to depth 2; other step functions are never helpers.
The context lines of a unit are the import statements, in every file involved, that bind a name the shown code uses.
"""
import ast
from pathlib import Path

from ..workspace import Decl, Unit, Workspace, pick_declarations

STEP_DECORATORS = {"given", "when", "then", "step"}
HELPER_DEPTH = 2
STEPS_DIR = ("features", "steps")


def _decorator_pattern(decorator):
    """(role, pattern) of a step decorator with a literal pattern, else None."""
    if (isinstance(decorator, ast.Call) and decorator.args and isinstance(decorator.args[0], ast.Constant)
            and isinstance(decorator.args[0].value, str)):
        f = decorator.func
        name = f.id if isinstance(f, ast.Name) else f.attr if isinstance(f, ast.Attribute) else None
        if name and name.lower() in STEP_DECORATORS:
            return name.lower(), decorator.args[0].value
    return None


def _names(node):
    return {n.id for n in ast.walk(node) if isinstance(n, ast.Name)}


def _identifiers(node):
    out = set()
    for n in ast.walk(node):
        if isinstance(n, ast.Name):
            out.add(n.id)
        elif isinstance(n, ast.Attribute):
            out.add(n.attr)
        elif isinstance(n, ast.keyword) and n.arg:
            out.add(n.arg)
    return out


def _signature_lines(node, start):
    """Lines kept when a body is cut: decorators and the def line(s), plus a docstring if there is one."""
    if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) or not node.body:
        return ((start, node.end_lineno),)
    first = node.body[0]
    end = first.lineno - 1
    if isinstance(first, ast.Expr) and isinstance(getattr(first, "value", None), ast.Constant) and isinstance(first.value.value, str):
        end = first.end_lineno
    return ((start, max(start, end)),)


def _load_modules(root):
    """({path: text}, {path: syntax tree}) of the parseable modules directly below features/steps (sorted by path)."""
    repo = Path(root)
    files, trees = {}, {}
    for f in sorted(repo.joinpath(*STEPS_DIR).glob("*.py")):
        if f.is_symlink() or not f.is_file():
            continue
        text = f.read_text(encoding="utf-8")
        try:
            tree = ast.parse(text)
        except SyntaxError:
            continue
        path = f.relative_to(repo).as_posix()
        files[path], trees[path] = text, tree
    return files, trees


def read_files(root):
    return _load_modules(root)[0]


def extract(root):
    files, trees = _load_modules(root)
    decls, refs, is_step, units, imports, defined = {}, {}, {}, [], {}, {}
    for path, tree in trees.items():
        imports[path], defined[path] = [], {}
        for node in tree.body:
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                bound = [(a.asname or a.name).split(".")[0] for a in node.names]
                imports[path].append({"lines": (node.lineno, node.end_lineno), "names": set(bound), "bound": bound,
                                      "module": node.module if isinstance(node, ast.ImportFrom) else None,
                                      "imported": [a.name for a in node.names]})
                continue
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                names = [node.name]
                start = min([d.lineno for d in node.decorator_list] + [node.lineno])
            elif isinstance(node, (ast.Assign, ast.AnnAssign)):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                names = sorted({n.id for t in targets for n in ast.walk(t) if isinstance(n, ast.Name)})
                start = node.lineno
            else:
                continue
            if not names:
                continue
            key = f"{path}::{start}"
            steps = [p for p in (_decorator_pattern(d) for d in getattr(node, "decorator_list", [])) if p]
            decls[key] = Decl(path, start, node.end_lineno, _signature_lines(node, start))
            refs[key], is_step[key] = _names(node) - set(names), bool(steps)
            for name in names:
                defined[path].setdefault(name, key)
            for n, (role, pattern) in enumerate(steps):
                units.append(Unit(id=f"{path}::{node.name}#{n}", path=path, role=role, pattern=pattern, handler=key,
                                  registration=None, helpers=(), context={},
                                  identifiers=tuple(sorted(_identifiers(node) - {node.name}))))

    def resolve(path, name):
        """Declaration that ``name`` denotes inside ``path``: defined there, else imported from another steps module."""
        if name in defined.get(path, {}):
            return defined[path][name]
        for imp in imports.get(path, []):
            if imp["module"] is None or name not in imp["names"]:
                continue
            other = "features/steps/" + imp["module"].split(".")[-1] + ".py"
            for original, bound in zip(imp["imported"], imp["bound"]):       # "from helpers import x as y"
                if bound == name and original in defined.get(other, {}):
                    return defined[other][original]
        return None

    for unit in units:
        seen, frontier, helpers = {unit.handler}, [(unit.handler, 0)], []
        while frontier:
            key, depth = frontier.pop(0)
            if depth >= HELPER_DEPTH:
                continue
            for name in sorted(refs[key]):
                found = resolve(decls[key].path, name)
                if found is None or found in seen or is_step[found]:
                    continue
                seen.add(found)
                helpers.append(found)
                frontier.append((found, depth + 1))
        unit.helpers = tuple(helpers)
        used = {}
        for key in [unit.handler] + helpers:
            used.setdefault(decls[key].path, set()).update(refs[key])
        context = {}
        for path, names in sorted(used.items()):
            for imp in imports.get(path, []):
                if imp["names"] & names or imp["module"] == "__future__":
                    context.setdefault(path, set()).update(range(imp["lines"][0], imp["lines"][1] + 1))
        unit.context = {p: frozenset(lines) for p, lines in context.items()}
    units.sort(key=lambda u: u.id)
    return Workspace("python", files, decls, units)


def function_context(files, spans):
    """{path: set of lines}: for functions given as (path, first line, last line), the module-level import statements that
    bind a name the function uses (and ``__future__`` imports)."""
    out = {}
    for path, first, last in spans:
        tree = ast.parse(files[path])
        defs = [(n.lineno, n.end_lineno, n) for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))]
        chosen = pick_declarations(defs, first, last)
        if chosen:
            used = set().union(*(_names(n) - {n.name} for _, _, n in chosen))
        else:
            used = set().union(set(), *(_names(n) for n in tree.body if n.lineno <= last and n.end_lineno >= first))
        keep = out.setdefault(path, set())
        for n in tree.body:
            if isinstance(n, (ast.Import, ast.ImportFrom)):
                bound = {(x.asname or x.name).split(".")[0] for x in n.names}
                if bound & used or (isinstance(n, ast.ImportFrom) and n.module == "__future__"):
                    keep.update(range(n.lineno, n.end_lineno + 1))
    return out
