"""Tests of lr_check.py on scratch fixtures; ledgers and registries are the scratch ones of the fixtures."""
import contextlib
import io
import json
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_A1_support as sup  # noqa: E402
from test_A1_support import lr_bank, lr_check  # noqa: E402


class PromptRebuildTests(unittest.TestCase):
    def test_rebuild_prompt_function(self):
        self.assertEqual(lr_check.rebuild_prompt(b"base", b"", ""), b"base\n\n\n")
        self.assertEqual(lr_check.rebuild_prompt(b"base", b"PKT", ""), b"base\n\n\nPKT")
        self.assertEqual(lr_check.rebuild_prompt(b"base", b"PKT", "G"), b"base\nG\n\nPKT")

class FirstRequestTests(unittest.TestCase):
    def test_hashes_and_comparison_of_first_request_files(self):
        base = sup.fresh_dir("firstreq")
        for name, text in (("a", "same"), ("b", "same"), ("c", "other")):
            request = base / name / "provider" / "0001"
            request.mkdir(parents=True)
            for file in lr_check.FIRST_REQUEST_FILES:
                (request / file).write_bytes(("%s %s" % (file, text)).encode())
        a, b, c = base / "a", base / "b", base / "c"
        self.assertEqual(lr_check.first_request_hashes(a)["source"], "files")
        self.assertTrue(lr_check.compare_first_requests(a, b)["all_equal"])
        diff = lr_check.compare_first_requests(a, c)
        self.assertTrue(diff["available"] and not diff["all_equal"])
        self.assertFalse(lr_check.compare_first_requests(a, base / "nothing")["available"])

    def test_the_manifest_form_of_an_archived_attempt_gives_the_same_hashes(self):
        base = sup.fresh_dir("firstreq_manifest")
        files = base / "files" / "provider" / "0001"
        files.mkdir(parents=True)
        rows = []
        for file in lr_check.FIRST_REQUEST_FILES:
            raw = ("content of %s" % file).encode()
            (files / file).write_bytes(raw)
            rows.append({"path": "provider/0001/" + file, "sha256": lr_bank.digest(raw), "bytes": len(raw)})
        archived = base / "archived"
        archived.mkdir()
        (archived / "provider_payloads.manifest.json").write_text(json.dumps({"files": rows}))
        physical, manifest = lr_check.first_request_hashes(base / "files"), lr_check.first_request_hashes(archived)
        self.assertEqual((physical["source"], manifest["source"]), ("files", "manifest"))
        for file in lr_check.FIRST_REQUEST_FILES:
            self.assertEqual(physical[file], manifest[file])
        self.assertTrue(lr_check.compare_first_requests(base / "files", archived)["all_equal"])

class RegistryTotalsTests(unittest.TestCase):
    def test_registry_totals_function_on_a_hand_made_state(self):
        """registry_totals on a tiny hand-made state equals the class arithmetic."""
        state = {"legacy": {"summary": {"known_spent_nanodollars": 7, "retained_reservation_nanodollars": 3}},
                 "limits": {"attempt_uncached_nanodollars": 1450000000, "campaign_nanodollars": 500000000000},
                 "studies": {"a": {"blocks": {"b1": {"status": "settled", "settlement": {"known_spent_nanodollars": 10, "retained_reservation_nanodollars": 0}},
                                              "b2": {"status": "claimed"}}}}}
        totals = lr_check.registry_totals(state)
        self.assertEqual(totals["known_spent_nanodollars"], 17)
        self.assertEqual(totals["reserved_nanodollars"], 3 + 4 * 1450000000)
        self.assertEqual(totals["unreconciled_blocks"], 1)

    def test_a_file_that_is_not_a_registry_is_refused(self):
        base = sup.fresh_dir("not_registry")
        (base / "ledger.json").write_text(json.dumps({"schema": "mulref.budget/2"}))
        with self.assertRaises(lr_bank.BankError):
            lr_check.registry_state(base / "ledger.json")


class CliTests(unittest.TestCase):
    def run_main(self, argv):
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            code = lr_check.main(argv)
        return code, json.loads(buffer.getvalue())

    def test_pins_command_exit_code_follows_the_pinned_binaries(self):
        base = sup.fresh_dir("cli")
        code, report = self.run_main(["pins", "--scratch", str(base)])
        self.assertEqual(code, 0 if sup.REAL_TOOLS else 1)
        self.assertEqual(report["ok"], sup.REAL_TOOLS)

    def test_check_all_reports_pins_and_bank(self):
        base = sup.fresh_dir("cli_all")
        study = base / "t_fx"
        lr_bank.make_fixture_bank(study, n_targets=4, lanes=1)
        report = lr_check.check_all(study, base / "probe")
        self.assertTrue(report["sections"]["bank"]["ok"])
        self.assertEqual(report["ok"], sup.REAL_TOOLS)


if __name__ == "__main__":
    unittest.main()
