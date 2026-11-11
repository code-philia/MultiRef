"""Data model shared by the language extractors, the retrieval loop and the renderer.

A *workspace* is the set of historical test files an agent can read.  A *step unit* is one step definition of those tests
(a pattern and the handler that runs it) together with the lines of code needed to show it: the handler, the registration
statement if the handler is written inline, the test helpers it calls, and the context lines (package line, imports,
enclosing class frame) of every file involved.
"""
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class Decl:
    """A declaration: file, first and last line (a leading doc comment included) and the lines kept when only its
    signature is shown (a tuple of (first, last) ranges)."""
    path: str
    first: int
    last: int
    signature: tuple


@dataclass
class Unit:
    id: str
    path: str                        # file that holds the handler (or the registration if there is no named handler)
    role: str | None              # "given", "when", "then"; "step" or None when the definition fits any role
    pattern: str
    handler: str | None           # key of the declaration that holds the handler code, None for an inline handler
    registration: tuple | None    # (path, first, last) of an inline registration statement
    helpers: tuple                   # keys of the test helpers the handler calls (depth 1 first, then depth 2)
    context: dict                    # path -> frozenset of line numbers: package line, imports, enclosing class frame
    identifiers: tuple               # identifiers the handler body uses


@dataclass
class Workspace:
    language: str
    files: dict                      # path -> text
    decls: dict                      # key -> Decl
    units: list                      # [Unit], sorted by id
    index: Any = None                # language-specific syntax index

    def code(self, path, first, last):
        """The text of lines first..last (1-based, inclusive) of a file."""
        return "\n".join(self.files[path].split("\n")[first - 1:last])


def pick_declarations(spans, first, last):
    """Of [(start, end, record)]: the outermost spans inside [first, last]; if there is none, the innermost span that
    contains [first, last]; else []."""
    inside = [s for s in spans if first <= s[0] and s[1] <= last]
    if inside:
        return [s for s in inside if not any(o is not s and o[0] <= s[0] and s[1] <= o[1] and (o[0], o[1]) != (s[0], s[1])
                                             for o in inside)]
    around = [s for s in spans if s[0] <= first and last <= s[1]]
    return [min(around, key=lambda s: s[1] - s[0])] if around else []
