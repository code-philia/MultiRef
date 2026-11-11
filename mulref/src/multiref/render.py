"""Rendering of verbatim excerpts.

An excerpt block shows, for one file, the lines kept by the selected step units, in file order, with a marker (``...``,
``// ...``) in place of omitted code and one header line ``repo/<path> (lines <ranges>) [<scope label>]``.  Blocks are
grouped by file in order of first use and joined by a blank line; the packet is the header sentence, the blocks, and a
closing sentence.  The scope label tells the agent how the shown file relates to the file it must write.
"""
import re
from dataclasses import dataclass
from pathlib import PurePosixPath

HEADER = 'Historical test code from this repository (verbatim excerpts; "..." marks omitted lines).'
CLOSING = "Use the excerpts above for step A of the WORK ORDER."
CLOSING_BEFORE_STEPS = CLOSING + " The WORK ORDER's steps again:\n"
MARKER = {"python": "...", "go": "// ...", "java": "// ..."}
SCOPE_LABELS = {
    "python": {
        "loaded": "a step module behave loads together with your step files: do not register its patterns again",
        "other": "not a step module of this suite: copy what you need",
    },
    "java": {
        "loaded": "inside the accepted root, loaded together with your step classes: do not register its "
                  "patterns again",
        "other": "outside the accepted paths, an example that is not submitted: copy what you need into your "
                 "own class",
    },
    "go": {
        "compiled": "an accepted path compiled together with your file: reuse its top-level names and never "
                    "declare them again",
        "same_package": "same package as your file but outside the accepted paths, an example: copy what you "
                        "need under new top-level names",
        "excluded": "same directory but not compiled with your file (package clause or build constraint): copy "
                    "what you need under new names",
        "other": "another package, not compiled with your file: copy what you need under new names",
    },
}
# Scope labels that are left out of the block header, as (language, label key). Empty: the Python step-module label is written.
OMITTED_LABELS = frozenset()
GO_PACKAGE = re.compile(r"^package\s+(\w+)", re.M)
GO_DEFAULT_TAGS = frozenset({"linux", "amd64", "unix", "gc", "cgo"})
# Bytes of the packet around the blocks when it is measured against the byte budget: header sentence, closing sentence.
FRAME_BYTES = len((HEADER + "\n\n" + "\n\n" + CLOSING + "\n").encode("utf-8"))


# ----------------------------------------------------------------------------- Go build constraints
def _build_expression(expr, tag):
    tokens = re.findall(r"\(|\)|!|&&|\|\||[A-Za-z0-9_.]+", expr)
    if "".join(tokens) != re.sub(r"\s+", "", expr):
        raise ValueError("Unsupported Go build expression: " + expr)
    position = [0]

    def take():
        if position[0] >= len(tokens):
            raise ValueError("Truncated Go build expression: " + expr)
        position[0] += 1
        return tokens[position[0] - 1]

    def peek():
        return tokens[position[0]] if position[0] < len(tokens) else None

    def unary():
        token = take()
        if token == "!":
            return not unary()
        if token == "(":
            value = disjunction()
            if take() != ")":
                raise ValueError("Unbalanced Go build expression: " + expr)
            return value
        if token in ("&&", "||", ")"):
            raise ValueError("Invalid Go build expression: " + expr)
        return tag(token)

    def conjunction():
        value = unary()
        while peek() == "&&":
            take()
            right = unary()
            value = value and right
        return value

    def disjunction():
        value = conjunction()
        while peek() == "||":
            take()
            right = conjunction()
            value = value or right
        return value

    value = disjunction()
    if position[0] != len(tokens):
        raise ValueError("Trailing Go build expression tokens: " + expr)
    return value


def go_build_satisfied(source, tags):
    """Whether the file's ``//go:build`` (or legacy ``// +build``) constraint holds on linux/amd64 with ``tags``;
    file-name GOOS/GOARCH suffixes are not evaluated."""
    header = []
    for line in source.split("\n"):
        stripped = line.strip()
        if stripped.startswith("package ") or stripped == "package":
            break
        header.append(stripped)
    active = set(tags or []) | GO_DEFAULT_TAGS

    def tag(name):
        return name in active or re.fullmatch(r"go1\.\d+", name) is not None

    for line in header:
        if line.startswith("//go:build"):
            return _build_expression(line[len("//go:build"):].strip(), tag)
    for line in header:
        if line.startswith("// +build"):
            options = line[len("// +build"):].split()
            if not any(all(not tag(t[1:]) if t.startswith("!") else tag(t) for t in option.split(","))
                       for option in options):
                return False
    return True


# ----------------------------------------------------------------------------- scope labels
def scope_key(language, path, suite, files):
    """How the shown file relates to the answer file: a key of SCOPE_LABELS[language]."""
    if language == "go":
        if not suite.package_dir or str(PurePosixPath(path).parent) != suite.package_dir:
            return "other"
        clause = GO_PACKAGE.search(files[path])
        if not clause or clause.group(1) != suite.package_name or not go_build_satisfied(files[path], suite.go_build_tags):
            return "excluded"
        return "compiled" if path in set(suite.accepted_paths) else "same_package"
    root = (suite.acceptance_root or "").rstrip("/")
    if language == "python":      # a step module is a file directly in the acceptance root
        inside = str(PurePosixPath(path).parent) == root
    else:                         # a Java step class is any file below it
        inside = path.startswith(root + "/")
    return "loaded" if root and inside else "other"


def scope_label(language, path, suite, files, omitted=OMITTED_LABELS):
    key = scope_key(language, path, suite, files)
    return None if (language, key) in omitted else SCOPE_LABELS[language][key]


# ----------------------------------------------------------------------------- line selection
def kept_lines(workspace, entries):
    """({path: set of kept lines}, paths in order of first use) for a list of (unit, helper mode) entries.

    A unit shows its handler (or its registration statement), the registration statement of an inline handler, the helper
    declarations (whole or signature only, depending on the mode) and, in every file shown, its context lines."""
    kept, order = {}, []

    def add(path, lines):
        if path not in kept:
            kept[path] = set()
            order.append(path)
        kept[path].update(lines)

    for unit, mode in entries:
        if unit.handler:
            d = workspace.decls[unit.handler]
            add(d.path, range(d.first, d.last + 1))
        if unit.registration:
            path, first, last = unit.registration
            add(path, range(first, last + 1))
        shown_paths = {unit.path} | ({unit.registration[0]} if unit.registration else set())
        if mode != "none":
            for key in unit.helpers:
                d = workspace.decls[key]
                for first, last in (d.signature if mode == "signature" else [(d.first, d.last)]):
                    add(d.path, range(first, last + 1))
                shown_paths.add(d.path)
        for path, lines in unit.context.items():
            if path in shown_paths:
                add(path, lines)
    return kept, order


def line_runs(lines, kept):
    """Maximal runs [first, last] of kept non-blank lines separated only by blank lines."""
    nonblank = sorted(n for n in kept if 0 < n <= len(lines) and lines[n - 1].strip())
    runs = []
    for n in nonblank:
        if runs and all(not lines[j - 1].strip() for j in range(runs[-1][1] + 1, n)):
            runs[-1][1] = n
        else:
            runs.append([n, n])
    return tuple(tuple(r) for r in runs)


def _omission_marker(lines, previous_end, next_start, language):
    """The marker for the code hidden between two runs; in Python it takes the indentation of the first hidden line."""
    if language != "python":
        return MARKER[language]
    hidden = next(line for line in lines[previous_end:next_start - 1] if line.strip())
    return hidden[:len(hidden) - len(hidden.lstrip())] + MARKER["python"]


def _excerpt_lines(lines, runs, language):
    """The lines of the runs, runs of blank lines collapsed to one, omission markers between runs."""
    out = []
    for i, (first, last) in enumerate(runs):
        if i:
            out.append(_omission_marker(lines, runs[i - 1][1], first, language))
        previous_blank = False
        for n in range(first, last + 1):
            line = lines[n - 1]
            if line.strip():
                out.append(line)
                previous_blank = False
            elif not previous_blank:
                out.append("")
                previous_blank = True
    return out


def range_label(runs):
    return ", ".join(str(a) if a == b else f"{a}-{b}" for a, b in runs)


# ----------------------------------------------------------------------------- blocks and packets
@dataclass(frozen=True)
class Block:
    path: str
    runs: tuple
    label: str | None
    language: str
    body: str

    @property
    def text(self):
        label = f" [{self.label}]" if self.label else ""
        return f"repo/{self.path} (lines {range_label(self.runs)}){label}\n```{self.language}\n{self.body}\n```"


def render_blocks(files, kept, order, language, suite, omitted=OMITTED_LABELS):
    """One block per file of ``order`` that has kept lines."""
    blocks = []
    for path in order:
        lines = [ln.rstrip() for ln in files[path].split("\n")]
        runs = line_runs(lines, kept[path])
        if runs:
            body = "\n".join(_excerpt_lines(lines, runs, language))
            blocks.append(Block(path, runs, scope_label(language, path, suite, files, omitted), language, body))
    return blocks


def blocks_text(blocks):
    return "\n\n".join(b.text for b in blocks)


def excerpt_packet(blocks, steps):
    """Header sentence, blocks, closing sentence and the work order's steps (text of the prompt, ending in a newline)."""
    return HEADER + "\n\n" + blocks_text(blocks) + "\n\n" + CLOSING_BEFORE_STEPS + steps


def excerpt_only_packet(blocks):
    """Header sentence and blocks, no closing sentence."""
    return HEADER + "\n\n" + blocks_text(blocks) + "\n"


def check_verbatim(blocks, files):
    """Paths of blocks whose non-marker lines differ from the file's lines at the stated ranges."""
    problems = []
    for block in blocks:
        lines = [ln.rstrip() for ln in files[block.path].split("\n")]
        want = [ln for first, last in block.runs for ln in lines[first - 1:last] if ln.strip()]
        got = [ln for ln in block.body.split("\n") if ln.strip() and ln.strip() not in MARKER.values()]
        if got != want:
            problems.append(block.path)
    return problems


class ExcerptRenderer:
    """Renders the excerpts of a list of (unit, helper mode) entries of one workspace."""

    def __init__(self, workspace, suite):
        self.workspace, self.suite = workspace, suite

    def _blocks(self, entries, omitted):
        kept, order = kept_lines(self.workspace, entries)
        return render_blocks(self.workspace.files, kept, order, self.workspace.language, self.suite, omitted)

    def blocks(self, entries):
        return self._blocks(entries, OMITTED_LABELS)

    def budget_bytes(self, entries):
        """Size of the packet (header sentence, blocks, closing sentence) that the byte budget limits; 0 if nothing is shown.

        The budget counts every scope label, also those that the packet leaves out: the budgets were set with all labels
        shown, and counting fewer bytes would let more units in."""
        blocks = self._blocks(entries, frozenset())
        return FRAME_BYTES + len(blocks_text(blocks).encode("utf-8")) if blocks else 0
