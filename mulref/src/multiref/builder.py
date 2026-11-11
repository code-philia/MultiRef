"""Builder of the MulRef reference packets.

The output is byte-stable: it is checked against recorded packet hashes (see ``scripts/verify_packets.py``).

For each target the packet is one of two kinds.

* New answer file (every Python and Java target, and the Go targets whose answer file does not exist in the workspace):
  excerpts of historical step definitions chosen by the gap-guided retrieval loop, then the closing sentence and the
  work order's steps A, B and C copied from the target's own prompt.
* Existing answer file (Go targets whose answer file is already in the workspace): the words of that file count as covered
  before the loop starts, a unit must add at least two missing words, no convention example is shown, and the packet has
  no closing sentence.  If the file is hollowed out (lines holding only spaces) the packet ends with one sentence about its
  import block.  A target for which nothing qualifies gets that sentence alone, or no packet.
"""
import re
from dataclasses import replace
from pathlib import Path

from . import languages
from .render import ExcerptRenderer, check_verbatim, excerpt_only_packet, excerpt_packet
from .retrieval import select
from .settings import load_settings
from .task import work_order_steps
from .textutil import code_tokens

IMPORT_SENTENCE = ('The import block of %s lists neither "testing" nor "github.com/cucumber/godog": '
                   'add both when you write func %s.\n')
IDENTIFIER = re.compile(r"\b[A-Za-z_]\w*\b")


class PacketError(Exception):
    pass


def build_packet(task, settings=None):
    """The packet (bytes; empty if the target gets none) for a Task."""
    settings = settings or load_settings()
    answer_file = existing_answer_file(task)
    if answer_file is None:
        return _packet_for_new_file(task, settings)
    return _packet_for_existing_file(task, settings, answer_file)


# ----------------------------------------------------------------------------- new answer file
def _choose_excerpts(task, workspace, settings, **retrieval_options):
    """Run the retrieval loop and render the chosen units: a list of blocks, empty if nothing was chosen."""
    params = settings.languages[task.language]
    renderer = ExcerptRenderer(workspace, task.suite)
    entries = select(workspace, task.clauses, task.titles, suite=task.suite, params=params, settings=settings,
                     fits=lambda candidate: renderer.budget_bytes(candidate) <= params.byte_budget, **retrieval_options)
    blocks = renderer.blocks(entries)
    problems = check_verbatim(blocks, workspace.files)
    if problems:
        raise PacketError("%s: excerpt is not verbatim: %s" % (task.instance_id, problems[:2]))
    return blocks


def _packet_for_new_file(task, settings):
    options = {"always_shown_imports": settings.go_always_shown_imports} if task.language == "go" else {}
    workspace = languages.extract(task.language, task.repo, **options)
    if task.language == "python":
        workspace = drop_units_needing_missing_resources(workspace, task.repo, settings)
    blocks = _choose_excerpts(task, workspace, settings)
    return excerpt_packet(blocks, work_order_steps(task.prompt)).encode("utf-8") if blocks else b""


def drop_units_needing_missing_resources(workspace, repo_root, settings):
    """Python: a step unit whose handler loads a test resource that the workspace does not contain cannot be copied by the
    agent, so it is no candidate.  A resource is loaded by a call such as ``test_docx('name')``; a call whose argument is
    not a string literal cannot be checked and counts as missing."""
    loaders = settings.python_resource_loaders            # loader function -> file name suffix
    names = "|".join(re.escape(n) for n in loaders)
    any_call = re.compile(r"\b(%s)\s*\(" % names)
    literal_call = re.compile(r"\b(%s)\s*\(\s*(['\"])([^'\"]+)\2\s*\)" % names)
    resource_dir = Path(repo_root) / settings.python_resource_dir
    present = {p.name for p in resource_dir.iterdir()} if resource_dir.is_dir() else set()

    def needs_missing_resource(unit):
        d = workspace.decls[unit.handler]
        code = workspace.code(d.path, d.first, d.last)
        calls = any_call.findall(code)
        if not calls:
            return False
        literals = literal_call.findall(code)
        return len(literals) < len(calls) or any(name + loaders[fn] not in present for fn, _, name in literals)

    return replace(workspace, units=[u for u in workspace.units if not needs_missing_resource(u)])


# ----------------------------------------------------------------------------- existing answer file
def existing_answer_file(task):
    """Path of the answer file if the prompt names one and the workspace already holds it, else None."""
    path = task.suite.glue_path
    return task.repo / path if path and (task.repo / path).is_file() else None


def _packet_for_existing_file(task, settings, answer_file):
    text = answer_file.read_text(encoding="utf-8", errors="replace")
    sentence = import_sentence(task, text)
    workspace = languages.extract(task.language, task.repo)
    blocks = _choose_excerpts(task, workspace, settings, known_words=answer_file_words(text),
                              min_new_words=settings.existing_answer_min_new_words, convention_example=False)
    if not blocks:
        return sentence.encode("utf-8")
    return (excerpt_only_packet(blocks) + ("\n" + sentence if sentence else "")).encode("utf-8")


def answer_file_words(text):
    """Step words that the identifiers of the existing answer file already cover."""
    return set(code_tokens(set(IDENTIFIER.findall(text))))


def import_sentence(task, answer_text):
    """The sentence about the import block of a hollowed-out answer file; '' if no line of the file is blanked.

    A hollowed-out file has lines that hold only spaces, in its import block and elsewhere; it lacks the test entry,
    the scenario initializer, the step registrations and the "testing" and godog imports.  The sentence says so, so the
    claim is checked against the file and against step A of the prompt before it is made."""
    blank = [n for n, line in enumerate(answer_text.split("\n"), 1) if line and not line.strip()]
    if not blank:
        return ""
    path, test_name = task.suite.glue_path, task.suite.test_name
    block = re.search(r"^import\s*\((.*?)^\)", answer_text, re.S | re.M)
    if not block:
        raise PacketError("%s: no import block" % path)
    if ('"testing"' in block.group(1) or "cucumber/godog" in block.group(1) or "ScenarioInitializer" in answer_text
            or ".Step(" in answer_text or re.search(r"func\s+Test\w+\s*\(", answer_text)):
        raise PacketError("%s: a blanked file that still has a test entry, an initializer or the imports" % path)
    first, last = answer_text[:block.start()].count("\n") + 1, answer_text[:block.end()].count("\n") + 1
    inside = [n for n in blank if first <= n <= last]
    if not inside or len(inside) == len(blank):
        raise PacketError("%s: blanked lines outside the expected places" % path)
    if ("write %s (create it, or extend it" % path) not in task.prompt or ("with func %s (" % test_name) not in task.prompt:
        raise PacketError("step A of the prompt does not name %s and %s" % (path, test_name))
    return IMPORT_SENTENCE % (path, test_name)
