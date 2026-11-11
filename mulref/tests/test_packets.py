"""Offline tests of the multiref package on tiny synthetic targets: all data are made up.

    PYTHONPATH=src python3 -m unittest discover -s tests

The Go tests need tree-sitter (tree_sitter and tree_sitter_go importable) and are skipped without it."""
import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path

try:
    import multiref  # noqa: F401
except ImportError:  # not started with PYTHONPATH=src
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
try:
    import tree_sitter  # noqa: F401
    import tree_sitter_go  # noqa: F401
    HAS_TREE_SITTER = True
except ImportError:
    HAS_TREE_SITTER = False

from multiref import builder  # noqa: E402
from multiref.render import CLOSING, CLOSING_BEFORE_STEPS, HEADER  # noqa: E402
from multiref.settings import load_settings  # noqa: E402
from multiref.task import BOUNDARY_MARKER, SUITE_MARKER, load_task  # noqa: E402

REQUIREMENT_END = "\n\nImplement Background and every Examples row as part of the selected requirement."   # ends the requirement block of a prompt
STEPS = ("A. Draft now. Write the step code.\nB. Check narrowly. " + "Look up one name at a time. " * 25
         + "\nC. Fix and finish. Edit, then stop.\n")


def make_target(root, name, language, steps, files, work_order=STEPS, boundary=None, suite=None):
    """Write one synthetic target below ``root`` (layout of multiref.task) and load it.
    ``steps`` is [(keyword, text)], ``files`` maps a path inside the workspace to its text."""
    instance_id = "demo/features/%s.feature:1" % name
    folder = Path(root) / hashlib.sha256(instance_id.encode()).hexdigest()[:16]
    gherkin = "  Scenario: Example\n" + "".join("    %s %s\n" % step for step in steps)
    meta = {"instance_id": instance_id, "project": "demo", "language": language,
            "feature": {"title": "Demo", "background": None},
            "scenario": {"title": "Example", "kind": "scenario", "gherkin": gherkin.rstrip("\n")},
            "acceptance_root": "features/steps/" if language == "python" else None,
            "clauses": [{"index": i, "text": text, "bound": False, "occurrences": [i]} for i, (_, text) in enumerate(steps)]}
    blocks = "".join(marker + json.dumps(value, indent=2) + "\n\n"
                     for marker, value in ((BOUNDARY_MARKER, boundary), (SUITE_MARKER, suite)) if value)
    prompt = ("Write the code for the requirement.\n\nFeature: Demo\n" + gherkin + REQUIREMENT_END + "\n\n" + blocks
              + "WORK ORDER\n" + work_order)
    folder.mkdir(parents=True)
    (folder / "task.json").write_text(json.dumps(meta), encoding="utf-8")
    (folder / "prompt.txt").write_text(prompt, encoding="utf-8")
    for path, text in files.items():
        (folder / "repo" / path).parent.mkdir(parents=True, exist_ok=True)
        (folder / "repo" / path).write_text(text, encoding="utf-8")
    return load_task(folder)


def fenced_lines(packet):
    """The lines inside the code fences of a packet."""
    out, inside = [], False
    for line in packet.split("\n"):
        if line.startswith("```"):
            inside = not inside
        elif inside:
            out.append(line)
    return out


class Synthetic(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = tmp.name


COLORS = ["red", "blue", "green", "amber", "violet", "white", "black", "pink", "brown", "grey"]


def shelf_module(colors):
    """A behave step module with one long step definition per colour."""
    out = ["from behave import given", ""]
    for c in colors:
        out += ["", f'@given("the {c} shelf holds {{count}} widgets")', f"def {c}_shelf(context, count):"]
        out += [f"    context.shelves['{c}', {i}] = 'keeps the {c} shelf in step {i} of the stock check'" for i in range(4)]
    return "\n".join(out) + "\n"


SHELF_FILES = {"features/steps/shelves.py": shelf_module(COLORS[:5]), "features/steps/stock.py": shelf_module(COLORS[5:])}


class PythonTargets(Synthetic):
    def test_packet_has_verbatim_excerpts_closing_steps_and_respects_the_budget(self):
        task = make_target(self.root, "shelves", "python", [("Given", "the %s shelf holds three widgets" % c) for c in COLORS], SHELF_FILES)
        packet = builder.build_packet(task).decode("utf-8")
        self.assertTrue(packet.startswith(HEADER + "\n\n"))
        self.assertTrue(packet.endswith("\n\n" + CLOSING_BEFORE_STEPS + STEPS))   # closing sentence, then the steps verbatim
        source = {line.rstrip() for text in SHELF_FILES.values() for line in text.split("\n")}
        for line in fenced_lines(packet):
            self.assertTrue(line.strip() in ("", "...") or line in source, line)    # every excerpt line is a workspace line
        budget = load_settings().languages["python"].byte_budget
        shown = packet.split("\n\n" + CLOSING_BEFORE_STEPS)[0] + "\n\n" + CLOSING + "\n"
        self.assertLessEqual(len(shown.encode()), budget)
        self.assertGreater(len(packet.encode()), budget)       # kept for byte identity: the repeated steps are not counted
        # Five of ten fit.
        self.assertEqual(packet.count("@given("), 5)
        self.assertTrue(all("repo/features/steps/%s.py (lines " % m in packet for m in ("shelves", "stock")))

    def test_imports_used_only_by_an_unshown_helper_are_shown(self):
        orders = ("from behave import given\nfrom decimal import Decimal\n\n\ndef price_of(text):\n    return Decimal(text)\n\n\n"
                  '@given("the order costs {amount} coins")\ndef order_costs(context, amount):\n    context.total = price_of(amount)\n')
        task = make_target(self.root, "orders", "python", [("Given", "the order costs ten coins")], {"features/steps/orders.py": orders})
        packet = builder.build_packet(task).decode("utf-8")
        self.assertIn("def order_costs", packet)
        self.assertIn("from decimal import Decimal", packet)   # kept for byte identity: the helper's import is shown ...
        self.assertNotIn("def price_of", packet)               # ... although the helper itself is not

    def test_nothing_qualifies(self):
        steps = [("Given", "the moon is full")]
        packet = builder.build_packet(make_target(self.root, "moon", "python", steps, SHELF_FILES)).decode("utf-8")
        self.assertEqual(packet.count("@given("), 2)                       # two definitions are shown as a convention example
        self.assertTrue(packet.endswith(CLOSING_BEFORE_STEPS + STEPS))
        helpers_only = {"features/steps/helpers.py": "def helper():\n    return 1\n"}
        self.assertEqual(builder.build_packet(make_target(self.root, "bare", "python", steps, helpers_only)), b"")


GO_SUITE = {"glue_path": "bdd/answer_test.go", "package_dir": "bdd", "package_name": "bdd", "test_name": "TestAnswer",
            "go_build_tags": []}
GO_ORDER = ("A. Draft now. write bdd/answer_test.go (create it, or extend it if it exists) with func TestAnswer (one suite).\n"
            "B. Check narrowly. Look up names.\nC. Fix and finish. Edit, then stop.\n")
GO_STEPS = "\n".join(["package bdd", "", "import (", '\t"fmt"', "", '\t"github.com/cucumber/godog"', ")", "",
                      "func widgetCountIs(n int) error {", '\treturn fmt.Errorf("widget count %d", n)', "}", "",
                      "func initSteps(sc *godog.ScenarioContext) {", "\tsc.Step(`^the widget count is (\\d+)$`, widgetCountIs)", "}", ""])
HOLLOWED = "\n".join(["package bdd", "", "import (", "    ", '\t"fmt"', "    ", ")", "", "    ", "func answerHelper() string {",
                      '\treturn fmt.Sprint("none")', "}", ""])
COMPLETE = "\n".join(["package bdd", "", "import (", '\t"fmt"', '\t"testing"', "", '\t"github.com/cucumber/godog"', ")", "",
                      "func TestAnswer(t *testing.T) {", "\tvar widgetCount int", "\tfmt.Println(widgetCount)",
                      "\t_ = godog.TestSuite{}", "}", ""])
SENTENCE = ('The import block of bdd/answer_test.go lists neither "testing" nor "github.com/cucumber/godog": '
            'add both when you write func TestAnswer.\n')


@unittest.skipUnless(HAS_TREE_SITTER, "tree-sitter is not installed")
class GoTargets(Synthetic):
    def target(self, name, step_text, answer=None):
        files = {"bdd/steps_test.go": GO_STEPS, **({"bdd/answer_test.go": answer} if answer else {})}
        boundary = {"mode": "exact", "paths": [GO_SUITE["glue_path"]]}
        return make_target(self.root, name, "go", [("Given", step_text)], files, GO_ORDER, boundary, GO_SUITE)

    def test_hollowed_answer_file_gets_excerpts_and_the_import_sentence(self):
        packet = builder.build_packet(self.target("hollow", "the widget count is 3", HOLLOWED)).decode("utf-8")
        self.assertTrue(packet.startswith(HEADER) and packet.endswith("\n\n" + SENTENCE))
        self.assertIn("func widgetCountIs(n int) error {", packet)
        self.assertNotIn(CLOSING, packet)                                   # an existing file gets no closing sentence ...
        self.assertNotIn("A. Draft now", packet)                            # ... and no repeated steps
        self.assertNotIn('"github.com/cucumber/godog"', packet[:-len(SENTENCE)])   # kept for byte identity (see the next test)
        self.assertEqual(builder.build_packet(self.target("moon", "the moon is full", HOLLOWED)), SENTENCE.encode())

    def test_framework_imports_are_shown_for_a_new_answer_file_only(self):
        packet = builder.build_packet(self.target("new", "the widget count is 3")).decode("utf-8")
        self.assertIn('\t"github.com/cucumber/godog"\n', packet)           # shown although the excerpted code does not use it
        self.assertTrue(packet.endswith("\n\n" + CLOSING_BEFORE_STEPS + GO_ORDER))

    def test_existing_file_with_nothing_to_add_gets_no_packet(self):
        self.assertEqual(builder.build_packet(self.target("complete", "the widget count is 3", COMPLETE)), b"")


if __name__ == "__main__":
    unittest.main()
