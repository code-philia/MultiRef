#!/usr/bin/env python3
"""Tests of lr_paths.py (the settings) and a scan that no machine-specific location is left in the shipped files.

    python3 -I -B tests/test_paths.py -v
"""
import os
import re
import sys
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
RUNNER = HERE.parent
sys.path.insert(0, str(RUNNER))
sys.dont_write_bytecode = True
import lr_paths  # noqa: E402


def clean_environment():
    return {k: v for k, v in os.environ.items() if not k.startswith("MULREF_")}


class SettingsTests(unittest.TestCase):
    def test_defaults_without_any_setting(self):
        with mock.patch.dict(os.environ, clean_environment(), clear=True):
            self.assertIsNone(lr_paths.test_root())
            self.assertEqual(lr_paths.keep_out(), [])
            self.assertEqual(lr_paths.runtime_bin(), str(RUNNER / "bin"))
            self.assertEqual(lr_paths.runtime_path("opencode"), str(RUNNER / "bin" / "opencode"))
            self.assertEqual(lr_paths.runtime_path("rg"), str(RUNNER / "bin" / "rg"))
            self.assertEqual(lr_paths.runtime_path("bwrap"), "/usr/bin/bwrap")
            self.assertEqual(lr_paths.registry(), {"registry_path": None, "legacy_ledger": None, "legacy_sha256": None})
            for getter in (lr_paths.eval_config, lr_paths.source_protocol, lr_paths.prepared_root, lr_paths.packet_root):
                self.assertIsNone(getter())
            with self.assertRaises(KeyError):
                lr_paths.runtime_path("codex")

    def test_settings_are_read_when_needed_and_blank_means_unset(self):
        env = dict(clean_environment(), MULREF_RUNTIME_BIN="/opt/tools", MULREF_RG="/opt/other/rg", MULREF_BWRAP="/opt/bwrap",
                   MULREF_KEEP_OUT="/a/one%s/b/two" % os.pathsep, MULREF_TEST_ROOT="/scratch/root", MULREF_REGISTRY="  ",
                   MULREF_LEGACY_SHA256="ab" * 32, MULREF_EVAL_CONFIG="/cfg/eval.json")
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertEqual(lr_paths.runtime_path("opencode"), "/opt/tools/opencode")
            self.assertEqual(lr_paths.runtime_path("rg"), "/opt/other/rg")
            self.assertEqual(lr_paths.runtime_path("bwrap"), "/opt/bwrap")
            self.assertEqual(lr_paths.keep_out(), ["/a/one", "/b/two"])
            self.assertEqual(lr_paths.test_root(), "/scratch/root")
            self.assertEqual(lr_paths.registry(), {"registry_path": None, "legacy_ledger": None, "legacy_sha256": "ab" * 32})
            self.assertEqual(lr_paths.eval_config(), "/cfg/eval.json")
            os.environ["MULREF_RG"] = "/changed/rg"                       # read at call time, not at import time
            self.assertEqual(lr_paths.runtime_path("rg"), "/changed/rg")

    def test_complete_pins_adds_locations_and_never_changes_pinned_values(self):
        raw = {"runtime": {"opencode": {"sha256": "1", "version": "1.19.0"}, "rg": {"sha256": "2"}, "bwrap": {"sha256": "3", "path": "/own/bwrap"}},
               "snapshot": {"package": "runtime_core", "code_sha256": {"a.py": "4"}}, "source_protocol": {"sha256": "5"},
               "generation_limits": {"requests": 60}}
        before = repr(raw)
        env = dict(clean_environment(), MULREF_REGISTRY="/r/p.json", MULREF_LEGACY_LEDGER="/r/l.json", MULREF_LEGACY_SHA256="cd" * 32,
                   MULREF_SOURCE_PROTOCOL="/p/protocol.json")
        with mock.patch.dict(os.environ, env, clear=True):
            pins = lr_paths.complete_pins(raw)
        self.assertEqual(repr(raw), before, "the input is not modified")
        self.assertEqual(pins["runtime"]["opencode"], {"sha256": "1", "version": "1.19.0", "path": str(RUNNER / "bin" / "opencode")})
        self.assertEqual(pins["runtime"]["bwrap"]["path"], "/own/bwrap", "a path in the pins file wins over the setting")
        self.assertEqual(pins["snapshot"]["import_root"], str(RUNNER))
        self.assertEqual(pins["snapshot"]["path"], str(RUNNER / "runtime_core"))
        self.assertEqual(pins["snapshot"]["code_sha256"], {"a.py": "4"})
        self.assertEqual(pins["parent_funding"], {"registry_path": "/r/p.json", "legacy_ledger": "/r/l.json", "legacy_sha256": "cd" * 32})
        self.assertEqual(pins["source_protocol"], {"sha256": "5", "path": "/p/protocol.json"})
        self.assertEqual(pins["generation_limits"], {"requests": 60})


class NoMachineSpecificLocationTests(unittest.TestCase):
    PATTERNS = [r"/home/", r"/srv/", r"/data\d*/", r"/tmp/multiref"]

    def test_no_shipped_file_names_a_machine_specific_location(self):
        found = []
        for path in sorted(RUNNER.rglob("*")):
            relative = path.relative_to(RUNNER).as_posix()
            if not path.is_file() or "__pycache__" in relative or relative.startswith(("bin/", "tests/test_paths.py")):
                continue
            try:
                text = path.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                continue
            for pattern in self.PATTERNS:
                for match in re.finditer(pattern, text):
                    found.append((relative, pattern, text[max(0, match.start() - 20):match.end() + 20].replace("\n", " ")))
        self.assertEqual(found, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
