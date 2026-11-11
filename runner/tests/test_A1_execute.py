"""Integration tests: the UNCHANGED runtime.campaign._execute runs jobs inside lane roots produced by lr_bank, with the real
ParentFundingRegistry / CampaignLedger on scratch copies, a fake provider on 127.0.0.1 and a stub agent in the real bwrap
sandbox.  No provider call, no credential: the only environment value is the placeholder "placeholder-not-a-key".

Run: python3 -I -B tests/test_A1_execute.py -v   (MULREF_TEST_ROOT must name an empty scratch folder)
"""
import hashlib
import json
import os
import sys
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_A1_support as sup  # noqa: E402
from test_A1_support import lr_bank, lr_check  # noqa: E402

from runtime_core.runtime import campaign  # noqa: E402


def assert_local_only(protocol):
    assert protocol["provider"]["base_url"].startswith("http://127.0.0.1:"), protocol["provider"]
    assert protocol["runtime"]["opencode"].endswith("stub_opencode"), protocol["runtime"]


class ExecuteFixtureTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        sup.install_network_guard()
        sup.environment_for_execute()
        cls.provider = sup.FakeProvider()
        cls.provider.__enter__()
        cls.base, cls.registry, cls.runtime = sup.fixture_with_runtime("exec")
        cls.study = cls.base / "t_exec8"
        lr_bank.make_fixture_bank(cls.study, n_targets=8, lanes=2, schedule_seed="exec-seed", registry=cls.registry,
                                  runtime=cls.runtime, provider={"base_url": cls.provider.base_url, "model": "deepseek-flash"})
        cls.bank = lr_bank.load_bank(cls.study)

    @classmethod
    def tearDownClass(cls):
        cls.provider.__exit__(None, None, None)

    def lane(self, k, jobs, ns=None):
        lane = sup.setup_lane(self.study, k, ns or "temporal_lr_t_exec8_lane%d" % k, 10.0, self.registry, jobs)
        assert_local_only(lane["protocol"])
        return lane

    def test_one_block_end_to_end_and_reconciliation(self):
        block_id, jobs = lr_bank.lane_blocks(self.bank, 0)[0]
        lane = self.lane(0, jobs)
        before = sup.open_registry(self.registry).snapshot()
        totals_before = lr_check.registry_totals(before)
        results = sup.run_block(self.study, lane, block_id, jobs)
        self.assertTrue(all(isinstance(r, dict) for r in results), results)
        for result, job in zip(results, jobs):
            self.assertFalse(result["infrastructure_error"], result["first_request_validation"])
            self.assertEqual(result["usage"]["requests"], 2)
            self.assertEqual(result["usage"]["complete_requests"], 2)
            self.assertTrue(all(result["first_request_validation"].values()))
            self.assertFalse(result["packet_modified"])
            self.assertEqual(result["condition"], job["arm"])
            self.assertEqual(result["reference_policy"], job["reference_policy"])
            self.assertEqual(result["protocol_sha256"], hashlib.sha256(lane["protocol_path"].read_bytes()).hexdigest())
        lane_root = lane["root"]
        # prompts and attempt.json are bound to the bank
        prompts = lr_check.check_run_prompts(self.study, lane_root)
        self.assertTrue(prompts["ok"], prompts)
        self.assertEqual(prompts["n_runs"], 4)
        for job in jobs:
            run = lane_root / "runs" / job["job"]
            self.assertEqual((run / "prompt.txt").read_bytes(), lr_bank.expected_prompt(self.study, job, lane_root=lane_root).encode())
            self.assertEqual((run / "prompt.txt").read_bytes(), lr_bank.expected_prompt(self.study, job).encode())
            attempt = json.loads((run / "attempt.json").read_text())
            if job["reference_policy"] == "multiref":
                self.assertIn("PACKET", (run / "prompt.txt").read_text())
                self.assertGreater(attempt["initial_packet_bytes"], 0)
            else:
                self.assertEqual(attempt["initial_packet_bytes"], 0)
        # ledger and registry
        ledger = lane["ledger"].snapshot()
        self.assertEqual({j["status"] for j in ledger["jobs"].values()}, {"completed"})
        after = sup.open_registry(self.registry).snapshot()
        study = after["studies"][lane["namespace"]]
        self.assertEqual(study["blocks"][block_id]["status"], "settled")
        rec = lr_check.reconcile_lanes(self.registry["registry_path"], [lane_root], expect_settled=True, deep=True,
                                       include_totals=True, baseline_totals=totals_before)
        self.assertTrue(rec["ok"], rec["problems"])
        one = rec["lanes"][0]
        self.assertEqual(one["ledger_spent_nanodollars"], one["ledger_job_spent_sum"])
        self.assertEqual(one["ledger_spent_nanodollars"], one["registry_settled_known_nanodollars"])
        self.assertEqual(one["ledger_spent_nanodollars"], one["receipts_cost_nanodollars"])
        self.assertEqual(one["receipts_requests"], 8)
        self.assertGreater(one["ledger_spent_nanodollars"], 0)
        self.assertEqual(rec["registry_known_moved_nanodollars"], one["ledger_spent_nanodollars"])
        # receipts re-parse
        for job in jobs:
            res = lr_check.verify_run_receipts(lane_root / "runs" / job["job"], job_requests=2, job_status="completed")
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["complete_receipts"], 2)
        sample = lr_check.sample_receipts([lane_root], 3, seed=7)
        self.assertTrue(sample["ok"])
        self.assertEqual(sample["n_sampled"], 3)
        self.assertEqual(lr_check.sample_receipts([lane_root], 3, seed=7)["results"][0]["run"], sample["results"][0]["run"])  # seeded
        # first request: the two bare arms of one target send the same request; a packet arm differs
        runs = {j["arm"]: lane_root / "runs" / j["job"] for j in jobs}
        same = lr_check.compare_first_requests(runs["none"], runs["none_b"])
        self.assertTrue(same["all_equal"], same)
        diff = lr_check.compare_first_requests(runs["none"], runs["u3"])
        self.assertFalse(diff["all_equal"])
        self.assertFalse(diff["equal"]["client_request.raw"])
        # the lane root holds nothing but what the contract names
        self.assertEqual(set(os.listdir(lane_root)), {"blobs", "inputs", "runs", "protocol.json", "protocol.sha256",
                                                      "campaign_budget.json", "campaign_budget.lock", "dispatch.lock"})

    def test_check_all_on_a_finished_fixture_lane(self):
        study = self.base / "t_exec_all"
        with sup.FakeProvider() as prov:
            lr_bank.make_fixture_bank(study, n_targets=4, lanes=1, schedule_seed="all-seed", registry=self.registry,
                                      runtime=self.runtime, provider={"base_url": prov.base_url, "model": "deepseek-flash"})
            bank = lr_bank.load_bank(study)
            jobs = [j for _, js in lr_bank.lane_blocks(bank, 0)[:2] for j in js]
            lane = sup.setup_lane(study, 0, "temporal_lr_t_exec_all_lane0", 10.0, self.registry, jobs)
            for block_id, block_jobs in lr_bank.lane_blocks(bank, 0)[:2]:
                sup.run_block(study, lane, block_id, block_jobs)
        report = lr_check.check_all(study, sup.SCRATCH, registry_path=self.registry["registry_path"], sample=4, seed=3)
        sections = report["sections"]
        self.assertTrue(sections["bank"]["ok"], sections["bank"])
        self.assertEqual(sections["pins"]["ok"], sup.REAL_TOOLS, sections["pins"])      # the shipped pins hold exactly when the pinned binaries are present
        self.assertTrue(sections["run_prompts"]["ok"], sections["run_prompts"])
        self.assertTrue(sections["receipts_sample"]["ok"])
        self.assertTrue(sections["ledger_vs_registry"]["ok"], sections["ledger_vs_registry"])
        self.assertEqual(report["ok"], sup.REAL_TOOLS)

    def test_a_lean_lane_is_not_a_valid_four_cell_campaign(self):
        """validate_campaign (four cells, Codex, qualification) must refuse a lean lane, so no controller mistakes it for a screen campaign."""
        block_id, jobs = lr_bank.lane_blocks(self.bank, 1)[1]
        lane = self.lane(5, jobs, ns="temporal_lr_t_exec8_lane5_validate")
        with self.assertRaises(ValueError) as ctx:
            campaign.validate_campaign(lane["protocol_path"])
        self.assertIn("Unsupported campaign", str(ctx.exception))
        self.assertEqual(lane["protocol"]["schema"], "lean-opencode-lane/1")

    def test_tampering_is_detected_by_the_reconciliation(self):
        block_id, jobs = lr_bank.lane_blocks(self.bank, 1)[0]
        lane = self.lane(1, jobs)
        sup.run_block(self.study, lane, block_id, jobs)
        root, reg = lane["root"], self.registry["registry_path"]
        self.assertTrue(lr_check.reconcile_lanes(reg, [root], expect_settled=True)["ok"])

        def tampered(path, mutate):
            original = Path(path).read_bytes()
            try:
                Path(path).write_bytes(mutate(original))
                return lr_check.reconcile_lanes(reg, [root], expect_settled=True, deep=True)
            finally:
                Path(path).write_bytes(original)

        name = jobs[0]["job"]
        receipt = root / "runs" / name / "provider" / "0001" / "receipt.json"
        out = tampered(receipt, lambda b: b.replace(b'"prompt_tokens": 1200', b'"prompt_tokens": 1201'))
        self.assertFalse(out["ok"])
        ledger_path = root / "campaign_budget.json"

        def bump_total(raw):
            state = json.loads(raw)
            state["spent_nanodollars"] += 1
            return (json.dumps(state, indent=2) + "\n").encode()
        out = tampered(ledger_path, bump_total)
        self.assertFalse(out["ok"])

        def bump_job(raw):
            state = json.loads(raw)
            state["jobs"][name]["spent_nanodollars"] += 1
            state["spent_nanodollars"] += 1
            return (json.dumps(state, indent=2) + "\n").encode()
        out = tampered(ledger_path, bump_job)
        self.assertFalse(out["ok"])
        result = root / "runs" / name / "result.json"
        out = tampered(result, lambda b: b + b" ")
        self.assertFalse(out["ok"])
        state_before = Path(reg).read_bytes()
        state = json.loads(state_before)
        block = state["studies"][lane["namespace"]]["blocks"][block_id]
        block["settlement"]["known_spent_nanodollars"] += 1
        try:
            Path(reg).write_bytes((json.dumps(state, sort_keys=True, indent=2) + "\n").encode())
            out = lr_check.reconcile_lanes(reg, [root], expect_settled=True)
            self.assertFalse(out["ok"])
        finally:
            Path(reg).write_bytes(state_before)
        self.assertTrue(lr_check.reconcile_lanes(reg, [root], expect_settled=True)["ok"])
        # unknown namespace / different lane directory
        other = lr_check.reconcile_lane(json.loads(Path(reg).read_bytes()), "no_such_namespace", root)
        self.assertFalse(other["ok"])
        # the receipt re-parse sees a changed request body
        run = root / "runs" / name
        raw_path = run / "provider" / "0001" / "client_request.raw"
        if raw_path.exists():
            original = raw_path.read_bytes()
            try:
                raw_path.write_bytes(original.replace(b"stub system prompt", b"stub system promp7"))
                res = lr_check.verify_run_receipts(run, job_requests=2)
                self.assertFalse(res["ok"])
            finally:
                raw_path.write_bytes(original)
        self.assertTrue(lr_check.verify_run_receipts(run, job_requests=2)["ok"])

    def test_a_provider_fault_latches_the_lane_and_the_unknown_liability_reconciles(self):
        with sup.FakeProvider(fail_after=3) as bad:
            study = self.base / "t_exec_fault"
            lr_bank.make_fixture_bank(study, n_targets=8, lanes=2, schedule_seed="exec-seed", registry=self.registry,
                                      runtime=self.runtime, provider={"base_url": bad.base_url, "model": "deepseek-flash"})
            bank = lr_bank.load_bank(study)
            block_id, jobs = lr_bank.lane_blocks(bank, 0)[0]
            lane = sup.setup_lane(study, 0, "temporal_lr_t_exec_fault_lane0", 10.0, self.registry, jobs)
            assert_local_only(lane["protocol"])
            results = sup.run_block(study, lane, block_id, jobs)
        statuses = [r["status"] if isinstance(r, dict) else "exception" for r in results]
        self.assertTrue(any(isinstance(r, dict) and r["infrastructure_error"] for r in results), statuses)
        ledger = lane["ledger"].snapshot()
        self.assertIsNotNone(ledger["fault"])
        self.assertTrue(all(j["status"] in ("completed", "infrastructure_fault") for j in ledger["jobs"].values()))
        rec = lr_check.reconcile_lanes(self.registry["registry_path"], [lane["root"]], expect_settled=True, deep=True)
        self.assertTrue(rec["ok"], rec["problems"])
        self.assertGreater(rec["lanes"][0]["registry_settled_retained_nanodollars"], 0)        # unknown liability is retained
        for job in jobs:
            run = lane["root"] / "runs" / job["job"]
            if not run.exists():
                continue
            row = ledger["jobs"][job["job"]]
            res = lr_check.verify_run_receipts(run, job_requests=row["requests"], job_status=row["status"])
            self.assertTrue(res["ok"], res)

    def test_resumable_lane_second_block_and_second_lane_share_the_registry(self):
        study = self.base / "t_exec_multi"
        with sup.FakeProvider() as prov:
            lr_bank.make_fixture_bank(study, n_targets=8, lanes=2, schedule_seed="multi-seed", registry=self.registry,
                                      runtime=self.runtime, provider={"base_url": prov.base_url, "model": "deepseek-flash"})
            bank = lr_bank.load_bank(study)
            totals0 = lr_check.registry_totals(sup.open_registry(self.registry).snapshot())
            all_blocks = {k: lr_bank.lane_blocks(bank, k) for k in range(2)}
            lane0 = sup.setup_lane(study, 0, "temporal_lr_t_exec_multi_lane0", 12.0, self.registry,
                                   [j for _, js in all_blocks[0] for j in js])
            lane1 = sup.setup_lane(study, 1, "temporal_lr_t_exec_multi_lane1", 12.0, self.registry,
                                   [j for _, js in all_blocks[1] for j in js])
            for lane, k in ((lane0, 0), (lane1, 1)):
                for block_id, jobs in all_blocks[k][:2]:
                    out = sup.run_block(study, lane, block_id, jobs)
                    self.assertTrue(all(isinstance(r, dict) and not r["infrastructure_error"] for r in out), out)
            rec = lr_check.reconcile_lanes(self.registry["registry_path"], [lane0["root"], lane1["root"]], expect_settled=True,
                                           include_totals=True, baseline_totals=totals0)
            self.assertTrue(rec["ok"], rec["problems"])
            self.assertEqual(sum(l["blocks"]["settled"] for l in rec["lanes"]), 4)
            self.assertEqual(rec["registry_known_moved_nanodollars"], rec["settled_known_nanodollars"])
            self.assertEqual(lr_check.lane_dirs_of(study), sorted([lane0["root"], lane1["root"]]))
            # re-materialising the same lane (a restart) is a no-op
            lr_bank.materialise_lane(study, lane0["root"], [j for _, js in all_blocks[0] for j in js])
            self.assertEqual(lr_bank.verify_lane(study, lane0["root"], [j for _, js in all_blocks[0] for j in js])["files"],
                             3 * 4 * len(all_blocks[0]))

    def test_materialisation_gaps_are_noticed_by_execute(self):
        """If a lane misses a blob, the unchanged _execute refuses (and the ledger records an interruption), so verify_lane matters."""
        study = self.base / "t_exec_gap"
        with sup.FakeProvider() as prov:
            lr_bank.make_fixture_bank(study, n_targets=8, lanes=2, schedule_seed="gap-seed", registry=self.registry,
                                      runtime=self.runtime, provider={"base_url": prov.base_url, "model": "deepseek-flash"})
            bank = lr_bank.load_bank(study)
            block_id, jobs = lr_bank.lane_blocks(bank, 0)[0]
            lane = sup.setup_lane(study, 0, "temporal_lr_t_exec_gap_lane0", 10.0, self.registry, jobs)
            task, _ = lr_bank.task_for_job(study, jobs[0])
            os.unlink(lane["root"] / "blobs" / next(iter(task["source_inventory"].values())))
            with self.assertRaises(lr_bank.BankError):
                lr_bank.verify_lane(study, lane["root"], jobs)
            out = sup.run_block(study, lane, block_id, jobs, settle=False)
            self.assertTrue(any(isinstance(r, Exception) for r in out))


if __name__ == "__main__":
    unittest.main()
