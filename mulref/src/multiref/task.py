"""Inputs of one target: the task prompt, the requirement, the step clauses and the workspace.

Directory layout of one target (``<inputs>/<h16>/``, ``h16`` = first 16 hex digits of sha256 of the instance id)::

    task.json    instance_id, project, language, feature {title, background}, scenario {title, kind, gherkin},
                 acceptance_root, clauses [{index, text, bound, occurrences}]
    prompt.txt   the prompt the agent receives (requirement, answer boundary, native suite interface, work order)
    repo/        the workspace the agent can read (historical tests only)

``clauses`` are the steps of the requirement, expanded over the rows of a scenario outline, as listed in the work order;
``bound`` marks a step that existing step code at the accepted paths already defines, ``occurrences`` the positions of the
step in the expanded requirement.
"""
import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path


BOUNDARY_MARKER = "Accepted answer boundary (all other files, including requirements and supplied context, are protected):\n"
SUITE_MARKER = "Official native suite interface:\n"
STEP_KEYWORDS = {"Given": "given", "When": "when", "Then": "then", "And": None, "But": None, "*": None}


@dataclass(frozen=True)
class Clause:
    index: int
    text: str
    bound: bool
    role: str | None


@dataclass(frozen=True)
class Suite:
    """Where the answer goes, as the prompt states it."""
    acceptance_root: str | None
    accepted_paths: tuple
    package_dir: str | None
    package_name: str | None
    glue_path: str | None          # the file to write (Go: the native suite file)
    test_name: str | None
    go_build_tags: tuple


@dataclass
class Task:
    h16: str
    instance_id: str
    project: str
    language: str
    root: Path
    prompt: str
    titles: list
    clauses: list
    suite: Suite

    @property
    def repo(self):
        return self.root / "repo"


# ----------------------------------------------------------------------------- prompt
def work_order_steps(prompt):
    """The prompt's text from its step A to its end (steps A, B and C), which must occur exactly once each."""
    if [prompt.count(s) for s in ("\nA. ", "\nB. ", "\nC. ")] != [1, 1, 1]:
        raise ValueError("the prompt does not hold exactly one step A, B and C")
    tail = prompt[prompt.index("\nA. ") + 1:]
    if not (tail.startswith("A. Draft now.") and "\nB. Check narrowly." in tail and "\nC. Fix and finish." in tail
            and tail.endswith("\n")):
        raise ValueError("unexpected work order tail")
    return tail


def _json_block(prompt, marker):
    if marker not in prompt:
        return None
    value, _ = json.JSONDecoder().raw_decode(prompt[prompt.index(marker) + len(marker):])
    return value


def parse_suite(prompt, acceptance_root):
    boundary, native = _json_block(prompt, BOUNDARY_MARKER), _json_block(prompt, SUITE_MARKER)
    accepted = sorted(boundary.get("paths", [])) if boundary and boundary.get("mode") == "exact" else []
    native = native or {}
    return Suite(acceptance_root=acceptance_root, accepted_paths=tuple(accepted), package_dir=native.get("package_dir"),
                 package_name=native.get("package_name"), glue_path=native.get("glue_path"),
                 test_name=native.get("test_name"), go_build_tags=tuple(sorted(native.get("go_build_tags") or [])))


# ----------------------------------------------------------------------------- step roles
def _gherkin_steps(text):
    """[(role, text)] of the step lines of a Background or Scenario block; And / But / * take the previous role."""
    out, last = [], None
    for raw in (text or "").split("\n"):
        s = raw.strip()
        word, _, rest = s.partition(" ")
        if word in STEP_KEYWORDS and rest:
            last = STEP_KEYWORDS[word] or last
            out.append((last, rest.strip()))
    return out


def _example_rows(gherkin):
    rows, header, inside = [], None, False
    for raw in gherkin.split("\n"):
        s = raw.strip()
        if s.lower().startswith(("examples:", "scenarios:")):
            inside, header = True, None
            continue
        if inside and s.startswith("|"):
            cells = [c.strip() for c in s.strip("|").split("|")]
            if header is None:
                header = cells
            else:
                rows.append(dict(zip(header, cells)))
    return rows


def clause_roles(feature, scenario, clauses):
    """{clause index: role} from the requirement's Gherkin (Background, then the scenario with outlines expanded row by row,
    the order of the occurrence numbers).  A clause whose occurrences disagree on the role, or do not match, has no role."""
    gherkin = scenario["gherkin"]
    body = gherkin.split("\n", 1)[1] if "\n" in gherkin else ""
    body = re.split(r"\n\s*(?:Examples|Scenarios):", body)[0]
    steps = _gherkin_steps((feature.get("background") or "").split("\n", 1)[-1]) + _gherkin_steps(body)
    rows = _example_rows(gherkin) if scenario.get("kind") == "outline" else [{}]
    occurrences = []
    for row in rows or [{}]:
        occurrences.extend((role, re.sub(r"<([^>]+)>", lambda m: row.get(m.group(1), m.group(0)), text)) for role, text in steps)
    out = {}
    for c in clauses:
        listed = c.get("occurrences", [])
        roles = {occurrences[o][0] for o in listed if o < len(occurrences) and occurrences[o][1] == c["text"]}
        out[c["index"]] = roles.pop() if len(roles) == 1 and len(listed) and all(
            o < len(occurrences) and occurrences[o][1] == c["text"] for o in listed) else None
    return out


# ----------------------------------------------------------------------------- loading
def load_task(task_dir):
    root = Path(task_dir)
    meta = json.loads((root / "task.json").read_text(encoding="utf-8"))
    if hashlib.sha256(meta["instance_id"].encode()).hexdigest()[:16] != root.name:
        raise ValueError("directory name %s is not the hash of the instance id %s" % (root.name, meta["instance_id"]))
    prompt = (root / "prompt.txt").read_bytes().decode("utf-8")
    roles = clause_roles(meta["feature"], meta["scenario"], meta["clauses"])
    clauses = [Clause(c["index"], c["text"], bool(c["bound"]), roles.get(c["index"])) for c in meta["clauses"]]
    return Task(h16=root.name, instance_id=meta["instance_id"], project=meta["project"], language=meta["language"], root=root,
                prompt=prompt, titles=[meta["feature"].get("title"), meta["scenario"].get("title")], clauses=clauses,
                suite=parse_suite(prompt, meta.get("acceptance_root")))


def list_tasks(inputs_dir):
    """Directories of the targets below an inputs directory, sorted by h16."""
    return sorted(p.parent for p in Path(inputs_dir).glob("*/task.json"))
