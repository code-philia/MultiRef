#!/usr/bin/env python3
"""End to end on a scratch study, offline: a real bank (lr_bank.make_fixture_bank) -> generation by the real lr_run.py in test mode
(stub agent in the bubblewrap sandbox, fake provider on 127.0.0.1, scratch funding registry) -> native evaluation by lr_eval.py with a fake
native API (no Docker, no Req2Test-Bench) -> lr_collect.py -> per_attempt.csv.   No provider call, no credential.

    MULREF_TEST_ROOT=<empty scratch folder> python3 -I -B tests/test_e2e.py -v
"""
import csv
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path

sys.dont_write_bytecode = True
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import test_A2_harness as H  # noqa: E402
import test_B_support as S  # noqa: E402
from test_B_eval import HybridApi  # noqa: E402
import lr_bank  # noqa: E402
import lr_check  # noqa: E402
import lr_collect  # noqa: E402
import lr_eval  # noqa: E402

COMMON = ["--no-reference-check", "--min-free-gb", "0", "--max-load", "1e9", "--min-batch", "3", "--max-batch", "10"]


class EndToEnd(H.A2Case):
    def test_generation_evaluation_and_per_attempt_csv(self):
        u = self.universe(k=7)
        study = u.root / "studies" / "t_e2e"
        lr_bank.make_fixture_bank(
            study, n_targets=6, lanes=2, schedule_seed="e2e-seed", prompt_extra="[[STUB:WRITE=features/steps/test_generated.py]] [[STUB:REQUESTS=2]]\n",
            registry={"registry_path": u.reg["registry"], "legacy_ledger": u.reg["legacy"], "legacy_sha256": u.reg["legacy_sha256"]},
            runtime=u.runtime, provider={"base_url": u.provider.url, "model": "deepseek-flash"})
        jobs = json.loads((study / "bank" / "jobs.json").read_text())["jobs"]
        self.assertEqual(len(jobs), 24)
        # ---- generation: the real entry point, test mode (fake provider, placeholder key, scratch registry)
        env = {"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", "LR_TESTING": "1", "DEEPSEEK_API_KEY": H.TEST_KEY, "NO_PROXY": "127.0.0.1", **H.pass_env()}
        base = [sys.executable, "-I", "-B", str(H.LR / "lr_run.py"), "--study", str(study), "--registry", u.reg["registry"],
                "--legacy-ledger", u.reg["legacy"], "--legacy-sha256", u.reg["legacy_sha256"]]
        for extra in (["--check"], ["--plan-only"]):
            done = subprocess.run(base + extra, env=env, capture_output=True, text=True, timeout=120)
            self.assertEqual(done.returncode, 0, done.stdout[-1000:] + done.stderr[-1000:])
        done = subprocess.run(base, env=env, capture_output=True, text=True, timeout=600)
        self.assertEqual(done.returncode, 0, done.stdout[-2000:] + done.stderr[-2000:])
        self.assertIn("run end: finished; blocks settled 6 of 6", done.stdout)
        status = subprocess.run(base[:4] + ["--study", str(study), "--status"], env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(json.loads(status.stdout)["jobs_by_status"], {"completed": 24})
        self.assertEqual(u.provider.stats()["requests"], 48)                      # two requests per attempt
        # ---- evaluation: the fake native API, one plan per (project, arm) and the unchanged-fixture control
        config = json.loads(json.dumps(S.CONFIG))
        config.update(run_prefix="lean-e2e", projects={"fixproj": {}})
        config_path = study.parent / "evaluation_config.json"
        config_path.write_text(json.dumps(config, indent=2) + "\n")
        code = lr_eval.main(["--study", str(study), "--config", str(config_path), *COMMON, "--final", "--bank-verify", "fast"], api=HybridApi())
        self.assertEqual(code, 0)
        index = json.loads((study / "eval" / "index.json").read_text())
        self.assertEqual(sorted(index["plans"]), sorted("fixproj__%s__b01" % a for a in ("Z", "none", "none_b", "u3", "rbu3")))
        # ---- per_attempt.csv
        self.assertEqual(lr_collect.main(["--study", str(study), "--final"]), 0)
        with open(study / "per_attempt.csv", newline="") as stream:
            rows = list(csv.DictReader(stream))
        self.assertEqual(list(rows[0]), lr_collect.COLUMNS)
        self.assertEqual(len(lr_collect.COLUMNS), 21)
        self.assertEqual(len(rows), 24)
        self.assertEqual({r["status"] for r in rows}, {"completed"})
        self.assertEqual({r["attempted"] for r in rows}, {"1"})
        self.assertEqual({r["execution_measured"] for r in rows}, {"1"})
        self.assertTrue({r["pass"] for r in rows} <= {"0", "1"} and all(r["pass"] for r in rows))
        self.assertEqual({r["requests"] for r in rows}, {"2"})
        self.assertTrue(all(int(r["total_tokens"]) > 0 and float(r["cached_fee_usd_estimate"]) > 0 for r in rows))
        self.assertEqual({r["zero_test_delta"] for r in rows}, {"0"})                 # every attempt wrote its test file
        self.assertEqual({r["arm"] for r in rows}, {"none", "none_b", "u3", "rbu3"})
        self.assertEqual({r["initial_packet_bytes"] == "0" for r in rows if r["reference_policy"] == "none"}, {True})
        self.assertTrue(all(int(r["initial_packet_bytes"]) > 0 for r in rows if r["reference_policy"] == "multiref"))
        self.assertEqual(sorted(r["job"] for r in rows), sorted(j["job"] for j in jobs))
        meta = json.loads((study / "per_attempt.meta.json").read_text())
        self.assertEqual(meta["problems"], [])
        self.assertEqual(meta["rows_by_status"], {"completed": 24})
        with open(study / "z_controls.csv", newline="") as stream:
            self.assertEqual(len(list(stream)) - 1, 6)                                  # one unchanged-fixture control per target
        # the money is accounted for everywhere: ledger = registry = receipts = fake provider
        H.open_registry(u.reg).snapshot()                                             # the real registry class re-validates every settlement
        lanes = lr_check.lane_dirs_of(study)
        self.assertEqual(len(lanes), 2)
        reconciled = lr_check.reconcile_lanes(u.reg["registry"], lanes, deep=True, expect_settled=True)
        self.assertTrue(reconciled["ok"], reconciled["problems"])
        self.assertEqual(sum(lane["blocks"]["settled"] for lane in reconciled["lanes"]), 6)
        self.assertEqual(reconciled["settled_known_nanodollars"], u.provider.stats()["total_cost_nano"])
        self.assertTrue(all(lr_check.check_run_prompts(study, lane)["ok"] for lane in lanes))
        sample = lr_check.sample_receipts(lanes, 8, seed=3)
        self.assertTrue(sample["ok"] and sample["n_sampled"] == 8, sample)


if __name__ == "__main__":
    unittest.main(verbosity=2)
