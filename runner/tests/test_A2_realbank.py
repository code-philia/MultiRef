#!/usr/bin/env python3
"""The lane loop against the REAL lr_bank: a fixture bank made by lr_bank.make_fixture_bank/write_study_spec (stub runtime, fake provider and a
scratch registry recorded as spec overrides), run end to end by lr_run.py with the real load_bank / verify_pins / lane_protocol /
materialise_lane / task_for_job / expected_prompt.  Also: production mode refuses a test study.        python3 -B test_A2_realbank.py -v"""
import json
import os
import sys
import unittest
from pathlib import Path

sys.dont_write_bytecode = True
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import test_A2_harness as H  # noqa: E402
import lr_bank  # noqa: E402


class RealBankTests(H.A2Case):
    def real_study(self, u, name, **kwargs):
        study = u.root / "studies" / name
        lr_bank.make_fixture_bank(
            study, registry={"registry_path": u.reg["registry"], "legacy_ledger": u.reg["legacy"], "legacy_sha256": u.reg["legacy_sha256"]},
            runtime=u.runtime, provider={"base_url": u.provider.url, "model": "deepseek-flash"}, **kwargs)
        jobs = json.loads((study / "bank/jobs.json").read_text())["jobs"]
        return {"study": str(study), "jobs": jobs}

    def test_check_plan_and_full_run_with_the_real_bank(self):
        u = self.universe(k=7)
        info = self.real_study(u, "t_real_a2", n_targets=6, lanes=2, lane_cap_usd=23.0, study_max_usd=100.0)
        study = Path(info["study"])
        rp = u.runner(info, name="check", cli=["--check"], wopts=["--real-bank"])
        self.assertEqual(rp.run(180), 0, rp.text()[-2000:])
        self.assertIn("pins verified by lr_bank.verify_pins", rp.text())
        rp = u.runner(info, name="plan", cli=["--plan-only"], wopts=["--real-bank"])
        self.assertEqual(rp.run(180), 0, rp.text()[-2000:])
        plan = json.loads(rp.text())
        self.assertEqual((plan["plan"]["blocks"], plan["plan"]["attempts"], plan["plan"]["lanes"]), (6, 24, 2))
        monitor = H.RegistryMonitor(u.reg)
        monitor.start()
        rp = u.runner(info, name="run", wopts=["--real-bank"])
        code = rp.run(300)
        monitor.finish()
        self.assertEqual(code, 0, rp.text()[-2500:])
        self.assertEqual(monitor.violations, [])
        # accounting audit with the real bank's own helpers
        registry = H.open_registry(u.reg).snapshot()
        spaces = H.study_namespaces(registry, "t_real_a2")
        self.assertEqual(sorted(spaces), ["temporal_lr_t_real_a2_lane0", "temporal_lr_t_real_a2_lane1"])
        known = 0
        for ns, funded in spaces.items():
            root = H.lane_roots(study)[ns.rsplit("_lane", 1)[1]]
            ledger = H.ledger_of(root)
            self.assertEqual(sorted(b["status"] for b in funded["blocks"].values()), ["settled"] * 3)
            known += sum(b["settlement"]["known_spent_nanodollars"] for b in funded["blocks"].values())
            for name, job in ledger["jobs"].items():
                self.assertEqual(job["status"], "completed")
                bank_job = next(j for j in info["jobs"] if j["job"] == name)
                want = lr_bank.expected_prompt(str(study), bank_job, lane_root=str(root)).encode()
                self.assertEqual((root / "runs" / name / "prompt.txt").read_bytes(), want)
        self.assertEqual(known, u.provider.stats()["total_cost_nano"])
        self.assertEqual(u.provider.stats()["requests"], 24)
        status = json.loads((study / "status.json").read_text())
        self.assertEqual(status["counts"]["jobs_by_status"], {"completed": 24})
        self.assertNoPassFail(status)
        # production mode refuses this test study
        rp = H.RunnerProc(study, u.reg, name="live", cli=["--live", "--check"], env={"LR_TESTING": ""}, registry_args=False)
        rp.wopts = ["--real-bank"]
        self.assertEqual(rp.run(60), 2)
        self.assertIn("REFUSED", rp.text())

    def test_packing_and_filler_with_the_real_bank_for_n_2_to_6(self):
        arm_sets = {2: ["none", "u3"], 3: ["none", "none_b", "u3"], 4: ["none", "none_b", "u3", "rbu3"],
                    5: ["none", "none_b", "u3", "rbu3", "m5"], 6: ["none", "none_b", "u3", "rbu3", "m5", "m6"]}
        for n, ids in arm_sets.items():
            with self.subTest(n_arms=n):
                arms = [{"id": a, "reference_policy": "none" if a.startswith("none") else "multiref",
                         "kind": "control" if a == "none_b" else "primary",
                         "packets": {"type": "empty" if a.startswith("none") else "dir"}} for a in ids]
                u = self.universe(k=7)
                info = self.real_study(u, "t_realpack%d" % n, n_targets=5, lanes=2, arms=arms)
                jobs = info["jobs"]
                self.assertEqual(len(jobs) % 4, 0)
                rp = u.runner(info, name="run", wopts=["--real-bank"])
                self.assertEqual(rp.run(300), 0, rp.text()[-2500:])
                registry = H.open_registry(u.reg).snapshot()
                spaces = H.study_namespaces(registry, "t_realpack%d" % n)
                funded = [name for s in spaces.values() for b in s["blocks"].values() for name in b["jobs"]]
                self.assertEqual(sorted(funded), sorted(j["job"] for j in jobs), "every job of the bank ran exactly once")
                self.assertTrue(all(b["status"] == "settled" for s in spaces.values() for b in s["blocks"].values()))
                self.assertEqual(sum(1 for j in jobs if j["kind"] == "filler"), (-5 * n) % 4)
                self.assertEqual(u.provider.stats()["requests"], len(jobs))

    def test_direct_invocation_without_the_wrapper_uses_the_production_defaults(self):
        import subprocess
        u = self.universe(k=7)
        info = self.real_study(u, "t_direct", n_targets=2, lanes=1)
        env = {"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", "LR_TESTING": "1", "DEEPSEEK_API_KEY": H.TEST_KEY, "NO_PROXY": "127.0.0.1", **H.pass_env()}
        base = [sys.executable, "-I", "-B", str(H.LR / "lr_run.py"), "--study", info["study"], "--registry", u.reg["registry"],
                "--legacy-ledger", u.reg["legacy"], "--legacy-sha256", u.reg["legacy_sha256"]]
        for extra in (["--check"], ["--plan-only"]):
            result = subprocess.run(base + extra, env=env, capture_output=True, text=True, timeout=120)
            self.assertEqual(result.returncode, 0, result.stdout[-800:] + result.stderr[-800:])
        result = subprocess.run(base, env=env, capture_output=True, text=True, timeout=300)
        self.assertEqual(result.returncode, 0, result.stdout[-1500:] + result.stderr[-1500:])
        self.assertIn("run end: finished; blocks settled 2 of 2", result.stdout)
        spaces = H.study_namespaces(H.open_registry(u.reg).snapshot(), "t_direct")
        self.assertEqual([b["status"] for s in spaces.values() for b in s["blocks"].values()], ["settled", "settled"])
        status = subprocess.run(base[:4] + ["--study", info["study"], "--status"], env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(json.loads(status.stdout)["jobs_by_status"], {"completed": 8})

    def test_a_modified_or_extra_runtime_file_is_refused_before_anything_runs(self):
        """The pinned package inventory is checked at every start: tested on a private copy of the runner folder."""
        import shutil
        import subprocess
        u = self.universe(k=7)
        copy = u.root / "runner_copy"
        shutil.copytree(H.LR, copy, ignore=shutil.ignore_patterns("__pycache__", "tests", "bin"))
        study = u.root / "studies" / "t_gate"
        config = {"study": str(study), "runtime": u.runtime, "provider": {"base_url": u.provider.url, "model": "deepseek-flash"},
                  "registry": {"registry_path": u.reg["registry"], "legacy_ledger": u.reg["legacy"], "legacy_sha256": u.reg["legacy_sha256"]}}
        script = ("import json, sys\nsys.dont_write_bytecode = True\nsys.path.insert(0, %r)\nimport lr_bank\ncfg = json.loads(%r)\n"
                  "lr_bank.make_fixture_bank(cfg['study'], n_targets=4, lanes=1, registry=cfg['registry'], runtime=cfg['runtime'], "
                  "provider=cfg['provider'])\n") % (str(copy), json.dumps(config))
        env = {"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", "LR_TESTING": "1", "DEEPSEEK_API_KEY": H.TEST_KEY, "NO_PROXY": "127.0.0.1", **H.pass_env()}
        done = subprocess.run([sys.executable, "-I", "-B", "-c", script], env=env, capture_output=True, text=True, timeout=120)
        self.assertEqual(done.returncode, 0, done.stderr[-1500:])
        command = [sys.executable, "-I", "-B", str(copy / "lr_run.py"), "--study", str(study), "--registry", u.reg["registry"],
                   "--legacy-ledger", u.reg["legacy"], "--legacy-sha256", u.reg["legacy_sha256"], "--check"]

        def check():
            return subprocess.run(command, env=env, capture_output=True, text=True, timeout=120)

        before = u.registry_sha()
        first = check()
        self.assertEqual(first.returncode, 0, first.stdout[-1500:] + first.stderr[-1500:])
        self.assertIn("CHECK PASSED", first.stdout)
        victim = copy / "runtime_core" / "runtime" / "transport.py"
        original = victim.read_bytes()
        victim.write_bytes(original + b"\n# modified after pinning\n")
        refused = check()
        self.assertEqual(refused.returncode, 2, refused.stdout[-1500:])
        self.assertIn("REFUSED", refused.stdout)
        self.assertIn("snapshot.code_sha256", refused.stdout)
        victim.write_bytes(original)
        self.assertEqual(check().returncode, 0)
        extra = copy / "runtime_core" / "extra_module.py"
        extra.write_text("x = 1\n")
        refused = check()
        self.assertEqual((refused.returncode, "snapshot.code_sha256" in refused.stdout), (2, True))
        extra.unlink()
        sandbox = copy / "runtime_core" / "runtime" / "sandbox_bash"
        script_bytes = sandbox.read_bytes()
        sandbox.write_bytes(script_bytes.replace(b"--net", b"--map-root-user"))
        self.assertEqual(check().returncode, 2)
        sandbox.write_bytes(script_bytes)
        self.assertEqual(check().returncode, 0)
        self.assertEqual(u.registry_sha(), before, "the registry is never touched by --check")

    def test_the_real_bank_refuses_a_study_with_a_missing_or_edited_plan(self):
        u = self.universe(k=7)
        info = self.real_study(u, "t_real_noplan", n_targets=4, lanes=1)
        before = u.registry_sha()
        plan = Path(info["study"]) / "registration/plan.json"
        os.chmod(plan, 0o644)
        plan.write_bytes(plan.read_bytes() + b" ")
        rp = u.runner(info, name="edited", wopts=["--real-bank"])
        self.assertEqual(rp.run(120), 2)
        self.assertIn("differs from the sha256", rp.text())
        self.assertEqual(u.registry_sha(), before)
        self.assertFalse((Path(info["study"]) / "lanes").exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
