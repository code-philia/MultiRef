#!/usr/bin/env python3
"""Scenarios without a paid path: network guard, mode and key rules, registration missing, pin mismatch, --plan-only / --status are read-only,
start-up refusals.  Every refusal must leave the registry byte-identical and create no lane.   python3 -B test_A2_basic.py -v"""
import json
import os
import socket
import subprocess
import sys
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

sys.dont_write_bytecode = True
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import test_A2_harness as H  # noqa: E402
import lr_fakeprov  # noqa: E402
import lr_run  # noqa: E402


class BasicTests(H.A2Case):
    def assertUntouched(self, universe, info, before_sha):
        self.assertEqual(universe.registry_sha(), before_sha, "the registry changed during a refused start")
        self.assertFalse((Path(info["study"]) / "lanes").exists(), "a lane directory was created during a refused start")
        self.assertFalse((Path(info["study"]) / "status.json").exists())

    # ------------------------------------------------------------------------------------------------------------ guard
    def test_network_guard_and_fake_provider_key_gate(self):
        u = self.universe()
        with self.assertRaises(RuntimeError) as ctx:
            socket.create_connection(("93.184.216.34", 80), timeout=1)
        self.assertIn("NETGUARD", str(ctx.exception))
        with self.assertRaises(RuntimeError):
            socket.getaddrinfo("example.com", 80)
        with self.assertRaises(RuntimeError):
            subprocess.Popen(["curl", "--version"])
        # loopback works, and the fake provider accepts only the placeholder key
        body = json.dumps({"model": "deepseek-flash", "messages": [{"role": "user", "content": "hi"}]}).encode()
        request = urllib.request.Request(u.provider.url + "/chat/completions", data=body,
                                         headers={"Authorization": "Bearer sk-not-the-placeholder", "Content-Type": "application/json"})
        with self.assertRaises(urllib.error.HTTPError) as err:
            urllib.request.urlopen(request, timeout=10)
        self.assertEqual(err.exception.code, 401)
        self.assertEqual(u.provider.stats()["bad_keys"], 1)
        request = urllib.request.Request(u.provider.url + "/chat/completions", data=body,
                                         headers={"Authorization": "Bearer " + H.TEST_KEY, "Content-Type": "application/json"})
        answer = json.loads(urllib.request.urlopen(request, timeout=10).read())
        self.assertEqual(answer["usage"]["completion_tokens"], 50)

    # ------------------------------------------------------------------------------------------------------------ mode rules (functions)
    def test_provider_url_and_key_and_path_rules(self):
        good = {"base_url": "https://api.deepseek.com", "model": "deepseek-flash"}
        lr_run.check_provider("live", good)
        for bad in ("http://api.deepseek.com", "https://api.deepseek.com:8443", "https://api.deepseek.com/v1", "https://x.api.deepseek.com",
                    "https://api.deepseek.com.evil.example", "https://user:pw@api.deepseek.com", "http://127.0.0.1:5000"):
            with self.assertRaises(lr_run.Refusal, msg=bad):
                lr_run.check_provider("live", {"base_url": bad, "model": "deepseek-flash"})
        with self.assertRaises(lr_run.Refusal):
            lr_run.check_provider("live", {"base_url": "https://api.deepseek.com", "model": "other"})
        lr_run.check_provider("test", {"base_url": "http://127.0.0.1:41234", "model": "deepseek-flash"})
        for bad in ("https://api.deepseek.com", "http://localhost:41234", "http://127.0.0.1:41234/v1", "https://127.0.0.1:41234", "http://10.0.0.1:80"):
            with self.assertRaises(lr_run.Refusal, msg=bad):
                lr_run.check_provider("test", {"base_url": bad, "model": "deepseek-flash"})
        secret = "sk-0123456789abcdef-not-real"
        with self.assertRaises(lr_run.Refusal) as ctx:
            lr_run.check_key("test", {"DEEPSEEK_API_KEY": secret})
        self.assertNotIn(secret, str(ctx.exception))
        lr_run.check_key("test", {"DEEPSEEK_API_KEY": H.TEST_KEY})
        for env in ({}, {"DEEPSEEK_API_KEY": ""}, {"DEEPSEEK_API_KEY": H.TEST_KEY}):
            with self.assertRaises(lr_run.Refusal):
                lr_run.check_key("live", env)
        lr_run.check_key("live", {"DEEPSEEK_API_KEY": secret})
        scratch_study = H.SCRATCH / "x" / "t_study"
        outside = H.TEST_ROOT.parent / "mulref_outside_the_scratch_tree"        # not below MULREF_TEST_ROOT
        reserved = H.TEST_ROOT / "reserved_tree"                               # a tree named in MULREF_KEEP_OUT
        with mock.patch.dict(os.environ, {"MULREF_KEEP_OUT": str(reserved)}):
            lr_run.enforce_paths("test", scratch_study, {"registry_path": str(H.SCRATCH / "r" / "p.json")})
            for bad_study in (outside / "t_x", reserved / "t_x"):
                with self.assertRaises(lr_run.Refusal):
                    lr_run.enforce_paths("test", bad_study, {})
            with self.assertRaises(lr_run.Refusal):     # a registry in a reserved tree can never be used in test mode
                lr_run.enforce_paths("test", scratch_study, {"registry_path": str(reserved / "funding" / "parent_budget.json")})
            with self.assertRaises(lr_run.Refusal):     # nor one outside the scratch tree
                lr_run.enforce_paths("test", scratch_study, {"registry_path": str(outside / "parent_budget.json")})
            with self.assertRaises(lr_run.Refusal):     # production never runs inside the scratch tree
                lr_run.enforce_paths("live", scratch_study, {})
            with self.assertRaises(lr_run.Refusal):
                lr_run.enforce_paths("live", outside / "x", {"registry_path": str(H.SCRATCH / "r" / "p.json")})
            with self.assertRaises(lr_run.Refusal):     # nor inside a reserved tree
                lr_run.enforce_paths("live", reserved / "x", {})
            lr_run.enforce_paths("live", outside / "x", {})
        with mock.patch.dict(os.environ):                # without a scratch tree there is no test mode at all
            os.environ.pop("MULREF_TEST_ROOT")
            with self.assertRaises(lr_run.Refusal):
                lr_run.enforce_paths("test", scratch_study, {})

    # ------------------------------------------------------------------------------------------------------------ mode rules (CLI)
    def test_cli_mode_refusals(self):
        u = self.universe()
        info = u.study("t_modes", targets=4, lanes=1)
        before = u.registry_sha()
        secret = "sk-0123456789abcdef-not-real"
        cases = [
            ("no_mode", {"LR_TESTING": ""}, [], "refuses"),
            ("live_and_testing", {}, ["--live"], "mutually exclusive"),
            ("live_inside_scratch", {"LR_TESTING": ""}, ["--live"], "scratch"),
            ("real_key_in_test", {"DEEPSEEK_API_KEY": secret}, [], "placeholder"),
        ]
        for name, env, cli, needle in cases:
            rp = u.runner(info, name=name, cli=cli, env=env)
            code = rp.run(120)
            text = rp.text()
            self.assertEqual(code, 2, "%s: %s" % (name, text[-600:]))
            self.assertIn("REFUSED", text, name)
            self.assertNotIn(secret, text, "the key was printed")
            self.assertUntouched(u, info, before)
        # a production URL inside a test-mode study
        bad = u.study("t_produrl", targets=4, lanes=1)
        spec_path = Path(bad["study"]) / "study_spec.json"
        spec = json.loads(spec_path.read_text())
        spec["provider"]["base_url"] = "https://api.deepseek.com"
        spec_path.write_bytes(H.encoded(spec))
        rp = u.runner(bad, name="produrl", cli=["--check"])
        self.assertEqual(rp.run(120), 2)
        self.assertIn("loopback", rp.text())
        self.assertUntouched(u, bad, before)

    # ------------------------------------------------------------------------------------------------------------ registration
    def test_registration_missing_refuses(self):
        u = self.universe()
        before = u.registry_sha()
        # (a) spec records no plan at all
        a = u.study("t_noplan", targets=4, lanes=1, with_plan=False)
        rp = u.runner(a, name="a")
        self.assertEqual(rp.run(120), 2)
        self.assertIn("registration", rp.text())
        self.assertUntouched(u, a, before)
        # (b) plan file deleted after the spec recorded its sha
        b = u.study("t_gone", targets=4, lanes=1)
        os.rename(Path(b["study"]) / "registration/plan.json", Path(b["study"]).parent / "plan_moved_away.json")
        rp = u.runner(b, name="b")
        self.assertEqual(rp.run(120), 2)
        self.assertIn("plan.json is missing", rp.text())
        self.assertUntouched(u, b, before)
        # (c) plan edited after registration
        c = u.study("t_edited", targets=4, lanes=1)
        plan = Path(c["study"]) / "registration/plan.json"
        plan.write_bytes(plan.read_bytes() + b" ")
        rp = u.runner(c, name="c")
        self.assertEqual(rp.run(120), 2)
        self.assertIn("differs from the sha256", rp.text())
        self.assertUntouched(u, c, before)
        # (d) --check refuses as well
        rp = u.runner(c, name="d", cli=["--check"])
        self.assertEqual(rp.run(120), 2)

    # ------------------------------------------------------------------------------------------------------------ pins
    def _pin_case(self, label, mutate, needle):
        u = self.universe()
        info = u.study("t_pin_" + label, targets=4, lanes=1)
        before = u.registry_sha()
        mutate(u, info)
        for cli, name in (([], "run"), (["--check"], "check")):
            rp = u.runner(info, name=name, cli=cli)
            code = rp.run(120)
            self.assertEqual(code, 2, "%s %s: %s" % (label, name, rp.text()[-800:]))
            self.assertIn(needle, rp.text(), label)
            self.assertUntouched(u, info, before)

    def test_pin_mismatch_refuses(self):
        def opencode_changed(u, info):
            path = Path(u.runtime["opencode"]["path"])
            os.chmod(path, 0o755)
            path.write_bytes(path.read_bytes() + b"\n# changed after pinning\n")

        def runner_pin(u, info):
            spec_path = Path(info["study"]) / "study_spec.json"
            spec = json.loads(spec_path.read_text())
            spec["code"]["runner_sha256"]["lr_run.py"] = "0" * 64
            spec_path.write_bytes(H.encoded(spec))

        def runner_file_missing(u, info):
            spec_path = Path(info["study"]) / "study_spec.json"
            spec = json.loads(spec_path.read_text())
            spec["code"]["runner_sha256"]["lr_not_there.py"] = "0" * 64
            spec_path.write_bytes(H.encoded(spec))

        def code_pin(u, info):
            spec_path = Path(info["study"]) / "study_spec.json"
            spec = json.loads(spec_path.read_text())
            name = sorted(spec["code"]["code_sha256"])[0]
            spec["code"]["code_sha256"][name] = "f" * 64
            spec_path.write_bytes(H.encoded(spec))

        def limits_pin(u, info):
            spec_path = Path(info["study"]) / "study_spec.json"
            spec = json.loads(spec_path.read_text())
            spec["limits"]["requests"] = 61
            spec_path.write_bytes(H.encoded(spec))

        def bwrap_pin(u, info):
            spec_path = Path(info["study"]) / "study_spec.json"
            spec = json.loads(spec_path.read_text())
            spec["runtime"]["bwrap"]["sha256"] = "1" * 64
            spec_path.write_bytes(H.encoded(spec))

        self._pin_case("opencode", opencode_changed, "pins:")
        self._pin_case("runnerpin", runner_pin, "runner file lr_run.py")
        self._pin_case("runnermissing", runner_file_missing, "runner file lr_not_there.py")
        self._pin_case("codepin", code_pin, "pins:")
        self._pin_case("limits", limits_pin, "pins:")
        self._pin_case("bwrap", bwrap_pin, "pins:")

    # ------------------------------------------------------------------------------------------------------------ read-only commands
    def test_plan_only_and_status_write_nothing(self):
        u = self.universe()
        info = u.study("t_plan", targets=5, n_arms=3, lanes=2)       # 15 jobs -> 1 filler job -> 16 jobs, 4 blocks
        study = Path(info["study"])
        before_tree = set(H.tree_listing(study))
        before_reg = u.registry_sha()
        rp = u.runner(info, name="plan", cli=["--plan-only"])
        self.assertEqual(rp.run(120), 0, rp.text()[-800:])
        plan = json.loads(rp.text())
        self.assertEqual(plan["plan"]["blocks"], 4)
        self.assertEqual(plan["plan"]["filler_jobs"], 1)
        self.assertEqual(plan["plan"]["attempts"], 16)
        self.assertEqual(plan["registry"]["k"], 7)
        self.assertEqual(plan["registry"]["unsettled_blocks"], 0)
        self.assertEqual(plan["problems"], [])
        rp = u.runner(info, name="status", cli=["--status"], registry_args=False)
        self.assertEqual(rp.run(120), 0, rp.text()[-800:])
        status = json.loads(rp.text())
        self.assertEqual(status["jobs_by_status"], {})
        self.assertEqual(status["holds"], [])
        after_tree = set(H.tree_listing(study))
        self.assertEqual(after_tree - before_tree, {"tmp"}, "only the empty version-probe scratch directory may appear")
        self.assertEqual(u.registry_sha(), before_reg)

    def test_headroom_and_slot_refusals(self):
        u = self.universe(cap_blocks=3)                  # registry cap 17.4 USD < (2 lanes + 2) x 5.80
        info = u.study("t_head", targets=4, lanes=2)
        before = u.registry_sha()
        rp = u.runner(info, name="plan", cli=["--plan-only"])
        self.assertEqual(rp.run(120), 2)
        self.assertIn("headroom", rp.text())
        rp = u.runner(info, name="run")
        self.assertEqual(rp.run(120), 2)
        self.assertIn("headroom", rp.text())
        self.assertUntouched(u, info, before)
        u2 = self.universe(k=2)
        info2 = u2.study("t_slots", targets=4, lanes=1, leave_slots=2)
        before2 = u2.registry_sha()
        rp = u2.runner(info2, name="run")
        self.assertEqual(rp.run(120), 2)
        self.assertIn("leaves no slot", rp.text())
        self.assertUntouched(u2, info2, before2)

    def test_no_registry_and_stop_file_refuse(self):
        u = self.universe()
        info = u.study("t_noreg", targets=4, lanes=1, funding_extra={"registry_path": None})
        before = u.registry_sha()
        rp = u.runner(info, name="noreg", registry_args=False)
        self.assertEqual(rp.run(120), 2)
        self.assertIn("no registry configured", rp.text())
        self.assertUntouched(u, info, before)
        info2 = u.study("t_stop", targets=4, lanes=1)
        (Path(info2["study"]) / "STOP").write_text("")
        rp = u.runner(info2, name="stop")
        self.assertEqual(rp.run(120), 2)
        self.assertIn("STOP file exists", rp.text())
        self.assertUntouched(u, info2, before)
        # a registry path that does not exist is refused (a study never creates funding)
        info3 = u.study("t_missingreg", targets=4, lanes=1)
        rp = H.RunnerProc(info3["study"], dict(u.reg, registry=str(H.SCRATCH / "nowhere/registry/parent_budget.json")), name="missing")
        self.assertEqual(rp.run(120), 2)
        self.assertIn("does not exist", rp.text())
        self.assertFalse((H.SCRATCH / "nowhere").exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
