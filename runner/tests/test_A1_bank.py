"""Tests of lr_bank.py: pins, bank, lane materialisation, lane protocol, task_for_job.  Fixtures live below MULREF_TEST_ROOT."""
import copy
import hashlib
import json
import os
import shutil
import sys
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_A1_support as sup  # noqa: E402
from test_A1_support import lr_bank, lr_check  # noqa: E402
import lr_paths  # noqa: E402
from unittest import mock  # noqa: E402

ARMS4 = [
    {"id": "none", "reference_policy": "none", "kind": "primary", "packets": {"type": "empty"}},
    {"id": "none_b", "reference_policy": "none", "kind": "control", "packets": {"type": "empty"}},
    {"id": "u3", "reference_policy": "multiref", "kind": "primary", "packets": {"type": "dir"}},
    {"id": "rbu3", "reference_policy": "multiref", "kind": "primary", "packets": {"type": "dir"}},
]


def arms_n(n):
    out = [{"id": "a%d" % i, "reference_policy": "none" if i % 2 == 0 else "multiref", "kind": "primary",
            "packets": {"type": "empty" if i % 2 == 0 else "dir"}} for i in range(n)]
    return out


class FixtureBankTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.base = sup.fresh_dir("bank")
        cls.study = cls.base / "t_fix8"
        cls.report = lr_bank.make_fixture_bank(cls.study, n_targets=8, lanes=3, schedule_seed="seed-8")
        cls.bank = lr_bank.load_bank(cls.study)

    def test_load_bank_shape(self):
        b = self.bank
        self.assertEqual(len(b["targets"]), 8)
        self.assertEqual(len(b["jobs"]), 32)
        self.assertEqual(len(b["blocks"]), 8)
        self.assertEqual(b["lanes"], 3)
        self.assertEqual([a["id"] for a in b["arms"]], ["none", "none_b", "u3", "rbu3"])
        self.assertEqual(set(b["jobs_by_name"]), {j["job"] for j in b["jobs"]})
        self.assertEqual(set(b["paths"]), {"bank", "blobs", "targets", "jobs", "spec", "plan"})
        json.dumps(b)  # JSON-able, no Path objects

    def test_registered_order_and_rotation(self):
        b = self.bank
        seed = b["spec"]["schedule_seed"]
        ids = [t["instance_id"] for t in b["targets"]]
        self.assertEqual(ids, sorted(ids, key=lambda i: hashlib.sha256((seed + ":" + i).encode()).hexdigest()))
        arms = [a["id"] for a in b["arms"]]
        for index, task in enumerate(b["targets"]):
            self.assertEqual(task["target_index"], index)
            jobs = [j for j in b["jobs"] if j["target"] == task["instance_id"]]
            self.assertEqual([j["arm"] for j in jobs], arms[index % 4:] + arms[:index % 4])

    def test_blocks_are_four_distinct_jobs(self):
        for block in self.bank["blocks"]:
            self.assertEqual(len(block["jobs"]), 4)
            self.assertEqual(len({j["job"] for j in block["jobs"]}), 4)
            self.assertEqual([j["pos"] for j in block["jobs"]], [0, 1, 2, 3])
        self.assertEqual([b["lane"] for b in self.bank["blocks"]], [i % 3 for i in range(8)])
        self.assertEqual(sum(len(lr_bank.lane_blocks(self.bank, k)) for k in range(3)), 8)

    def test_task_for_job_paths_and_isolated_copy(self):
        job = self.bank["jobs"][2]
        task, cell = lr_bank.task_for_job(self.study, job)
        h = job["h16"]
        self.assertEqual(task["source_manifest"], "inputs/main/%s/source.json" % h)
        self.assertEqual(task["prompt"], "inputs/main/%s/prompt.txt" % h)
        self.assertEqual(task["packet"], "inputs/main/%s/packet.%s.txt" % (h, job["arm"]))
        self.assertEqual(cell, {"id": job["arm"], "backend": "opencode", "reference_policy": job["reference_policy"]})
        for key in ("instance_id", "project", "view", "acceptance", "source_inventory", "source_manifest_sha256", "prompt_sha256",
                    "packet_sha256", "h16", "feature_family"):
            self.assertIn(key, task)
        self.assertEqual(task["view"], "th")
        task["source_inventory"]["x"] = "y"
        task["acceptance"]["root"] = "mutated"
        again, _ = lr_bank.task_for_job(self.study, job["job"])       # by name
        self.assertNotIn("x", again["source_inventory"])
        self.assertNotEqual(again["acceptance"]["root"], "mutated")
        for other in self.bank["jobs"]:
            if other["reference_policy"] == "none":
                t, c = lr_bank.task_for_job(self.study, other)
                self.assertEqual(t["packet_sha256"], lr_bank.EMPTY_SHA256)
                self.assertEqual(c["reference_policy"], "none")

    def test_task_for_job_rejects_unknown_or_altered_job(self):
        with self.assertRaises(lr_bank.BankError):
            lr_bank.task_for_job(self.study, "main_0000000000000000_none_r0")
        altered = dict(self.bank["jobs"][0], lane=2)
        with self.assertRaises(lr_bank.BankError):
            lr_bank.task_for_job(self.study, altered)

    def test_job_name_matches_campaign_job_name(self):
        from runtime_core.runtime import campaign
        for job in self.bank["jobs"]:
            task, cell = lr_bank.task_for_job(self.study, job)
            self.assertEqual(campaign.job_name(task["instance_id"], cell["id"], "main"), job["job"])

    def test_materialise_lane_layout_hardlinks_and_idempotence(self):
        lane = self.base / "lane_a" / "frozen"
        lane.mkdir(parents=True)
        jobs = self.bank["jobs"][:8]
        before = set(os.listdir(lane.parent))
        self.assertIsNone(lr_bank.materialise_lane(self.study, lane, jobs))
        self.assertEqual(set(os.listdir(lane.parent)), before)            # nothing outside lane_root
        self.assertEqual(set(os.listdir(lane)), {"blobs", "inputs"})
        for job in jobs:
            task, cell = lr_bank.task_for_job(self.study, job)
            for rel, sha in ((task["source_manifest"], task["source_manifest_sha256"]), (task["prompt"], task["prompt_sha256"]),
                             (task["packet"], task["packet_sha256"])):
                path = lane / rel
                self.assertTrue(path.is_file() and not path.is_symlink())
                self.assertEqual(lr_bank.sha_file(path), sha)
                self.assertEqual(path.stat().st_mode & 0o777, 0o444)
            for sha in task["source_inventory"].values():
                blob = lane / "blobs" / sha
                self.assertTrue(os.path.samefile(blob, self.study / "bank" / "blobs" / sha))     # hard link, same filesystem
                self.assertGreaterEqual(blob.stat().st_nlink, 2)
        snapshot = sorted(str(p.relative_to(lane)) for p in lane.rglob("*"))
        lr_bank.materialise_lane(self.study, lane, jobs)                    # idempotent
        self.assertEqual(sorted(str(p.relative_to(lane)) for p in lane.rglob("*")), snapshot)
        self.assertEqual(lr_bank.verify_lane(self.study, lane, jobs)["files"], 3 * len(jobs))
        lr_bank.materialise_lane(self.study, lane, self.bank["jobs"][8:12])  # adding another block keeps the first
        self.assertEqual(lr_bank.verify_lane(self.study, lane, jobs)["files"], 3 * len(jobs))

    def test_materialise_lane_copy_fallback_when_link_fails(self):
        lane = self.base / "lane_b" / "frozen"
        lane.mkdir(parents=True)
        real_link = os.link
        calls = []

        bank_dir = str(self.study / "bank")

        def failing_link(src, dst, *a, **k):
            if str(src).startswith(bank_dir) and "/blobs/" in str(src):
                calls.append(src)
                raise OSError(18, "Invalid cross-device link")
            return real_link(src, dst, *a, **k)
        os.link = failing_link
        try:
            lr_bank.materialise_lane(self.study, lane, self.bank["jobs"][:4])
        finally:
            os.link = real_link
        self.assertTrue(calls)
        task, _ = lr_bank.task_for_job(self.study, self.bank["jobs"][0])
        sha = next(iter(task["source_inventory"].values()))
        blob = lane / "blobs" / sha
        self.assertEqual(lr_bank.sha_file(blob), sha)
        self.assertFalse(os.path.samefile(blob, self.study / "bank" / "blobs" / sha))
        self.assertEqual(lr_bank.verify_lane(self.study, lane, self.bank["jobs"][:4])["files"], 12)

    def test_materialise_lane_refuses_to_overwrite_different_bytes(self):
        lane = self.base / "lane_c" / "frozen"
        lane.mkdir(parents=True)
        job = self.bank["jobs"][0]
        lr_bank.materialise_lane(self.study, lane, [job])
        task, _ = lr_bank.task_for_job(self.study, job)
        prompt = lane / task["prompt"]
        prompt.chmod(0o644)
        prompt.write_bytes(b"tampered")
        with self.assertRaises(lr_bank.BankError):
            lr_bank.materialise_lane(self.study, lane, [job])
        with self.assertRaises(lr_bank.BankError):
            lr_bank.verify_lane(self.study, lane, [job])
        self.assertEqual(prompt.read_bytes(), b"tampered")                 # nothing was overwritten

    def test_materialise_lane_refuses_symlink_roots_and_missing_root(self):
        real = self.base / "lane_d_real"
        real.mkdir()
        link = self.base / "lane_d_link"
        link.symlink_to(real)
        with self.assertRaises(lr_bank.BankError):
            lr_bank.materialise_lane(self.study, link, [self.bank["jobs"][0]])
        with self.assertRaises(lr_bank.BankError):
            lr_bank.materialise_lane(self.study, self.base / "does_not_exist", [self.bank["jobs"][0]])
        with self.assertRaises(lr_bank.BankError):
            lr_bank.materialise_lane(self.study, real, [{"job": "nope"}])

    def test_verify_lane_detects_missing_blob(self):
        lane = self.base / "lane_e" / "frozen"
        lane.mkdir(parents=True)
        job = self.bank["jobs"][0]
        lr_bank.materialise_lane(self.study, lane, [job])
        task, _ = lr_bank.task_for_job(self.study, job)
        sha = next(iter(task["source_inventory"].values()))
        os.unlink(lane / "blobs" / sha)
        with self.assertRaises(lr_bank.BankError):
            lr_bank.verify_lane(self.study, lane, [job])

    def test_expected_prompt(self):
        lane = self.base / "lane_f" / "frozen"
        lane.mkdir(parents=True)
        for job in self.bank["jobs"][:4]:
            lr_bank.materialise_lane(self.study, lane, [job])
            text = lr_bank.expected_prompt(self.study, job)
            self.assertEqual(text, lr_bank.expected_prompt(self.study, job, lane_root=lane))
            prompt = (self.study / "bank" / "prompts" / job["h16"] / "prompt.txt").read_text()
            packet = (self.study / "bank" / "packets" / job["arm"] / job["h16"] / "packet.txt").read_text()
            if job["reference_policy"] == "multiref":
                self.assertEqual(text, prompt + "\n" + "" + "\n\n" + packet)
                self.assertIn("PACKET", text)
            else:
                self.assertEqual(text, prompt + "\n\n\n")

    def test_initial_prediction_works_on_the_bank_root(self):
        """The unchanged-fixture (Z) control: campaign.initial_prediction reads root/blobs/<sha>; root = <study>/bank works."""
        from runtime_core.runtime import campaign
        task, _ = lr_bank.task_for_job(self.study, self.bank["jobs"][0])
        prediction = campaign.initial_prediction(self.study / "bank", task)
        paths = [f["path"] for f in prediction["files"]]
        self.assertEqual(prediction["instance_id"], task["instance_id"])
        self.assertIn("features/steps/steps.py", paths)
        self.assertNotIn("src/pkg/core.py", paths)
        self.assertNotIn("features/steps/test_files/data.txt", paths)

    def test_lane_protocol_keys_determinism_and_no_codex(self):
        lane = self.base / "lane_g" / "frozen"
        lane.mkdir(parents=True)
        p1 = lr_bank.lane_protocol(self.study, lane, "temporal_lr_t_fix8_lane0", 23.4)
        p2 = lr_bank.lane_protocol(self.study, lane, "temporal_lr_t_fix8_lane0", 23.4)
        self.assertEqual(lr_bank.protocol_bytes(p1), lr_bank.protocol_bytes(p2))
        self.assertNotEqual(lr_bank.protocol_bytes(p1), lr_bank.protocol_bytes(lr_bank.lane_protocol(self.study, lane, "other_ns", 23.4)))
        self.assertEqual(set(p1["runtime"]), {"opencode", "rg", "bwrap"})
        self.assertNotIn("codex", json.dumps({k: v for k, v in p1.items() if k != "code_sha256"}).lower())
        self.assertEqual(p1["generation_limits"], {"requests": 60, "seconds": 900, "usd": 1.45, "input_tokens": 10000000,
                                                   "output_tokens": 1000000, "output_tokens_per_request": 16384})
        self.assertEqual(p1["common_guidance"], "")
        self.assertEqual(p1["provider"], {"base_url": "https://api.deepseek.com", "model": "deepseek-flash"})
        self.assertEqual((p1["campaign_usd"], p1["qualification_usd"]), (23.4, 20))
        self.assertEqual(lr_bank.lane_protocol(self.study, lane, "x", 5.8)["qualification_usd"], 5.8)
        self.assertEqual(p1["parent_funding"]["namespace"], "temporal_lr_t_fix8_lane0")
        self.assertEqual(set(p1["parent_funding"]), {"registry_path", "legacy_ledger", "legacy_sha256", "namespace"})
        self.assertEqual(p1["schema"], "lean-opencode-lane/1")
        self.assertEqual([c["id"] for c in p1["cells"]], ["none", "none_b", "u3", "rbu3"])
        self.assertTrue(all(c["backend"] == "opencode" for c in p1["cells"]))
        self.assertNotIn("tasks", p1)
        raw = lr_bank.protocol_bytes(p1)
        self.assertEqual(json.loads(raw), p1)
        self.assertTrue(raw.endswith(b"\n"))

    def test_lane_protocol_input_validation(self):
        lane = self.base / "lane_h" / "frozen"
        lane.mkdir(parents=True)
        for ns in ("", "-bad", "a b", "x" * 300, None):
            with self.assertRaises(lr_bank.BankError):
                lr_bank.lane_protocol(self.study, lane, ns, 10)
        for cap in (0, -1, 501, "10", True, None):
            with self.assertRaises(lr_bank.BankError):
                lr_bank.lane_protocol(self.study, lane, "ok_ns", cap)
        with self.assertRaises(lr_bank.BankError):
            lr_bank.lane_protocol(self.study, self.base / "missing", "ok_ns", 10)

    def test_lane_protocol_is_accepted_by_the_unchanged_funding_helpers(self):
        from runtime_core.runtime import campaign
        cfg = sup.make_registry(self.base / "reg_x")
        lane = self.base / "lane_i" / "frozen"
        lane.mkdir(parents=True)
        base = sup.fresh_dir("bank_reg") / "t_fix_reg"
        lr_bank.make_fixture_bank(base, n_targets=4, lanes=1, registry=cfg)
        p = lr_bank.lane_protocol(base, lane, "temporal_lr_t_fix_reg_lane0", 10)
        checked = campaign._funding_config(p["parent_funding"])               # the reviewed validator
        self.assertEqual(checked["registry_path"], cfg["registry_path"])
        parent = sup.open_registry(p["parent_funding"])
        self.assertEqual(parent.snapshot()["limits"]["max_active_blocks"], 7)
        self.assertTrue(campaign._funding_config(p["parent_funding"]))

    def test_tampered_bank_is_refused_full_but_fast_checks_only_indexes(self):
        study = self.base / "t_fix_tamper"
        lr_bank.make_fixture_bank(study, n_targets=4, lanes=1)
        lr_bank.load_bank(study)
        blob = next((study / "bank" / "blobs").iterdir())
        blob.chmod(0o644)
        blob.write_bytes(blob.read_bytes() + b"x")
        with self.assertRaises(lr_bank.BankError):
            lr_bank.load_bank(study)
        lr_bank.load_bank(study, verify="fast")                                  # documented: no blob re-hash

    def test_extra_and_missing_files_are_refused(self):
        study = self.base / "t_fix_extra"
        lr_bank.make_fixture_bank(study, n_targets=4, lanes=1)
        (study / "bank" / "blobs" / ("0" * 64)).write_bytes(b"")
        with self.assertRaises(lr_bank.BankError):
            lr_bank.load_bank(study)
        os.unlink(study / "bank" / "blobs" / ("0" * 64))
        lr_bank.load_bank(study)
        victim = next((study / "bank" / "prompts").rglob("prompt.txt"))
        victim.rename(victim.with_name("moved.txt"))
        with self.assertRaises(lr_bank.BankError):
            lr_bank.load_bank(study)

    def test_changed_index_files_are_refused(self):
        study = self.base / "t_fix_index"
        lr_bank.make_fixture_bank(study, n_targets=4, lanes=1)
        jobs = study / "bank" / "jobs.json"
        jobs.chmod(0o644)
        jobs.write_text(jobs.read_text() + " ")
        for verify in ("full", "fast"):
            with self.assertRaises(lr_bank.BankError):
                lr_bank.load_bank(study, verify=verify)

    def test_jobs_that_are_not_the_registered_schedule_are_refused(self):
        study = self.base / "t_fix_wrong_rotation"
        real = lr_bank.make_jobs

        def no_rotation(order, arms, lanes):
            jobs, fillers = real(order, arms, lanes)
            # a plausible-looking bank whose arm order ignores the rotation: every target starts with arm 0
            for job in jobs:
                job["lane"] = (job["lane"] + 1) % lanes
            return jobs, fillers
        lr_bank.make_jobs = no_rotation
        try:
            lr_bank.make_fixture_bank(study, n_targets=4, lanes=2, write_spec=False)
        finally:
            lr_bank.make_jobs = real
        plan = lr_bank.make_test_plan(study, lanes=2)
        lr_bank.write_study_spec(study, plan_path=plan)
        with self.assertRaises(lr_bank.BankError) as ctx:
            lr_bank.load_bank(study)
        self.assertIn("registered schedule", str(ctx.exception))

    def test_spec_refuses_a_plan_that_disagrees_with_the_bank(self):
        study = self.base / "t_fix_bad_plan"
        lr_bank.make_fixture_bank(study, n_targets=4, lanes=1, write_spec=False)
        plan_path = lr_bank.make_test_plan(study, lanes=1)
        plan = json.loads(plan_path.read_text())
        bad = copy.deepcopy(plan)
        bad["arms"][2]["packets_manifest"]["sha256"] = "0" * 64
        plan_path.chmod(0o644)
        plan_path.write_text(json.dumps(bad))
        with self.assertRaises(lr_bank.BankError):
            lr_bank.write_study_spec(study, plan_path=plan_path)
        bad = copy.deepcopy(plan)
        bad["arms"] = bad["arms"][:3]                                         # an arm of the bank missing from the plan
        plan_path.write_text(json.dumps(bad))
        with self.assertRaises(lr_bank.BankError):
            lr_bank.write_study_spec(study, plan_path=plan_path)
        bad = copy.deepcopy(plan)
        bad["limits"]["requests"] = 30
        plan_path.write_text(json.dumps(bad))
        with self.assertRaises(lr_bank.BankError):
            lr_bank.write_study_spec(study, plan_path=plan_path)
        bad = copy.deepcopy(plan)
        bad["targets"]["ids"] = sorted(bad["targets"]["ids"], reverse=True)       # same set, not the registered order
        plan_path.write_text(json.dumps(bad))
        with self.assertRaises(lr_bank.BankError):
            lr_bank.write_study_spec(study, plan_path=plan_path)
        bad = copy.deepcopy(plan)
        bad["targets"]["ids_sha256"] = "1" * 64
        plan_path.write_text(json.dumps(bad))
        with self.assertRaises(lr_bank.BankError):
            lr_bank.write_study_spec(study, plan_path=plan_path)
        plan_path.write_text(json.dumps(plan))
        spec = lr_bank.write_study_spec(study, plan_path=plan_path)               # the unmodified plan is accepted
        self.assertEqual(spec["plan"]["sha256"], lr_bank.sha_file(plan_path))
        self.assertEqual(spec["funding"]["lanes"], 1)

    def test_plan_is_required_for_real_runs(self):
        study = self.base / "t_fix_noplan"
        lr_bank.make_fixture_bank(study, n_targets=4, lanes=1, plan=False)
        with self.assertRaises(lr_bank.BankError):
            lr_bank.load_bank(study)                                             # require_plan defaults to True
        self.assertEqual(len(lr_bank.load_bank(study, require_plan=False)["targets"]), 4)
        plan_study = self.base / "t_fix_plan_changed"
        lr_bank.make_fixture_bank(plan_study, n_targets=4, lanes=1)
        plan = plan_study / "registration" / "plan.json"
        plan.chmod(0o644)
        plan.write_text(plan.read_text() + " ")
        with self.assertRaises(lr_bank.BankError):
            lr_bank.load_bank(plan_study)

    def test_spec_differing_from_pins_is_refused(self):
        study = self.base / "t_fix_pins"
        lr_bank.make_fixture_bank(study, n_targets=4, lanes=1)
        spec_path = study / "study_spec.json"
        spec = json.loads(spec_path.read_text())
        spec["limits"]["requests"] = 61
        spec_path.chmod(0o644)
        spec_path.write_text(json.dumps(spec))
        with self.assertRaises(lr_bank.BankError):                                # spec sha no longer matches / or limits differ
            lr_bank.load_bank(study, require_plan=False)

    def test_overrides_only_for_test_studies(self):
        study = self.base / "not_a_test_study"
        with self.assertRaises(lr_bank.BankError):
            lr_bank.make_fixture_bank(study, n_targets=4)                         # name must start with t_

    @unittest.skipUnless(sup.REAL_TOOLS, sup.SKIP_NO_TOOLS)
    def test_spec_of_a_non_test_study_uses_the_real_pins_and_is_checked_against_them(self):
        """The operator's path: a study NOT named t_*, no overrides, plan required, pins verified when the spec is written."""
        scratch = self.base / "realpath"
        scratch.mkdir()
        staging = scratch / "t_stage"
        lr_bank.make_fixture_bank(staging, n_targets=4, lanes=1, write_spec=False)
        plan_src = lr_bank.make_test_plan(staging, lanes=1)
        plan_doc = json.loads(plan_src.read_text())
        study = scratch / "x_real_like"
        os.rename(staging, study)
        (study / "registration" / "plan.json").chmod(0o644)
        plan_doc.update(study_id="x_real_like", test=False)
        (study / "registration" / "plan.json").write_text(json.dumps(plan_doc, indent=2) + "\n")
        spec = lr_bank.write_study_spec(study, plan_path=study / "registration" / "plan.json")
        self.assertFalse(spec["test"])
        self.assertEqual(spec["overrides"], [])
        pins = lr_bank.load_pins()
        self.assertEqual(spec["runtime"], pins["runtime"])
        self.assertEqual({k: spec["funding"][k] for k in ("registry_path", "legacy_ledger", "legacy_sha256")}, pins["parent_funding"])
        bank = lr_bank.load_bank(study)
        self.assertEqual(bank["spec"]["code"]["snapshot"], pins["snapshot"]["import_root"])
        lane = scratch / "lane" / "frozen"
        lane.mkdir(parents=True)
        protocol = lr_bank.lane_protocol(study, lane, "temporal_lr_x_real_like_lane0", 23.4)
        self.assertEqual(protocol["runtime"], {k: v["path"] for k, v in pins["runtime"].items()})
        self.assertEqual(protocol["parent_funding"]["registry_path"], pins["parent_funding"]["registry_path"])
        # no overrides are accepted for a non-test study, neither when writing nor when loading
        spec_path = study / "study_spec.json"
        edited = json.loads(spec_path.read_text())
        edited["overrides"] = ["runtime"]
        edited["runtime"]["opencode"]["path"] = str(scratch / "not_the_pinned_binary")
        spec_path.chmod(0o644)
        spec_path.write_text(json.dumps(edited))
        with self.assertRaises(lr_bank.BankError):
            lr_bank.load_bank(study)
        (self.base / "x_other").mkdir(exist_ok=True)
        with self.assertRaises(lr_bank.BankError) as ctx:
            lr_bank.write_study_spec(self.base / "x_other", registry=lr_bank.load_pins()["parent_funding"])
        self.assertIn("only allowed for studies named t_", str(ctx.exception))

    def test_registry_location_comes_from_the_settings_and_is_checked_when_given(self):
        base = sup.fresh_dir("settings")
        registry = {"MULREF_REGISTRY": str(base / "reg" / "parent_budget.json"), "MULREF_LEGACY_LEDGER": str(base / "reg" / "legacy.json"),
                    "MULREF_LEGACY_SHA256": "ab" * 32}
        with mock.patch.dict(os.environ, registry):
            pins = lr_bank.load_pins()
            self.assertEqual(pins["parent_funding"], {"registry_path": registry["MULREF_REGISTRY"],
                                                      "legacy_ledger": registry["MULREF_LEGACY_LEDGER"], "legacy_sha256": "ab" * 32})
            study = base / "t_fix_funding"
            lr_bank.make_fixture_bank(study, n_targets=4, lanes=1)                  # the spec records the funding location of the settings
            spec = json.loads((study / "study_spec.json").read_text())
            self.assertEqual({k: spec["funding"][k] for k in ("registry_path", "legacy_ledger", "legacy_sha256")}, pins["parent_funding"])
            self.assertEqual(len(lr_bank.load_bank(study)["targets"]), 4)
            self.assertEqual(lr_bank.lane_protocol(study, base, "ns_funding", 10)["parent_funding"]["registry_path"], registry["MULREF_REGISTRY"])
        with mock.patch.dict(os.environ, dict(registry, MULREF_REGISTRY=str(base / "elsewhere.json"))):
            with self.assertRaises(lr_bank.BankError) as caught:                      # the setting changed after the spec was written
                lr_bank.load_bank(study)
            self.assertIn("funding.registry_path", str(caught.exception))
        env = {k: v for k, v in os.environ.items() if k not in ("MULREF_REGISTRY", "MULREF_LEGACY_LEDGER", "MULREF_LEGACY_SHA256")}
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertEqual(lr_bank.load_pins()["parent_funding"], {"registry_path": None, "legacy_ledger": None, "legacy_sha256": None})

    def test_never_overwrites(self):
        study = self.base / "t_fix_once"
        lr_bank.make_fixture_bank(study, n_targets=4, lanes=1)
        with self.assertRaises(lr_bank.BankError):
            lr_bank.make_fixture_bank(study, n_targets=4, lanes=1)
        with self.assertRaises(lr_bank.BankError):
            lr_bank.write_study_spec(study, plan_path=study / "registration" / "plan.json")

    def test_override_sections_are_listed_and_limits_never_looser(self):
        study = self.base / "t_fix_override"
        lr_bank.make_fixture_bank(study, n_targets=4, lanes=1, limits={"requests": 5, "seconds": 900, "usd": 1.45, "input_tokens": 10000000,
                                                                       "output_tokens": 1000000, "output_tokens_per_request": 16384})
        b = lr_bank.load_bank(study)
        self.assertEqual(b["spec"]["overrides"], ["limits"])
        self.assertEqual(lr_bank.lane_protocol(study, self.base, "ns_a", 10)["generation_limits"]["requests"], 5)
        with self.assertRaises(lr_bank.BankError):
            lr_bank.make_fixture_bank(self.base / "t_fix_override2", n_targets=4, lanes=1,
                                      limits={"requests": 61, "seconds": 900, "usd": 1.45, "input_tokens": 10000000,
                                              "output_tokens": 1000000, "output_tokens_per_request": 16384})


class JobPlanTests(unittest.TestCase):
    """Fillers and rotation for N = 1..7 arms (pure functions and small fixture banks)."""

    def test_make_jobs_pads_with_distinct_bare_fillers(self):
        for n_arms in range(1, 8):
            arms = lr_bank.normalise_arms(arms_n(n_arms))
            order = ["proj/features/f%02d.feature:%d" % (i, i) for i in range(11)]
            jobs, fillers = lr_bank.make_jobs(order, arms, lanes=3)
            total = len(order) * n_arms
            pad = (-total) % 4
            self.assertEqual(len(jobs), total + pad, n_arms)
            self.assertEqual(len(jobs) % 4, 0)
            self.assertEqual(len(fillers), pad)
            self.assertEqual(len({j["job"] for j in jobs}), len(jobs))
            for f in fillers:
                self.assertEqual((f["reference_policy"], f["kind"]), ("none", "filler"))
            for j in jobs:
                if j["kind"] == "filler":
                    self.assertEqual(j["reference_policy"], "none")
            blocks = {}
            for j in jobs:
                blocks.setdefault(j["block"], []).append(j)
            for members in blocks.values():
                self.assertEqual(len(members), 4)
                self.assertEqual(len({m["job"] for m in members}), 4)
            primary = [j for j in jobs if j["kind"] != "filler"]
            self.assertEqual(len(primary), total)
            for index, target in enumerate(order):
                mine = [j["arm"] for j in primary if j["target"] == target]
                names = [a["id"] for a in arms]
                self.assertEqual(mine, names[index % n_arms:] + names[:index % n_arms])
            self.assertEqual([j["lane"] for j in jobs[::4]], [i % 3 for i in range(len(jobs) // 4)])

    def test_303_targets_need_filler_only_when_not_a_multiple_of_four(self):
        expected = {2: 2, 3: 3, 4: 0, 5: 1, 6: 2}
        order = ["p/features/x.feature:%d" % i for i in range(303)]
        for n_arms, pad in expected.items():
            jobs, fillers = lr_bank.make_jobs(order, lr_bank.normalise_arms(arms_n(n_arms)), lanes=7)
            self.assertEqual(len(fillers), pad, n_arms)           # design 1.2: N=2 -> 2, N=3 -> 3, N=5 -> 1, N=6 -> 2
            self.assertEqual(len(jobs), 303 * n_arms + pad)

    def test_fixture_bank_with_filler_arms_loads(self):
        base = sup.fresh_dir("filler")
        study = base / "t_fill3"
        lr_bank.make_fixture_bank(study, n_targets=7, arms=arms_n(3), lanes=2)
        bank = lr_bank.load_bank(study)
        self.assertEqual(len(bank["jobs"]), 24)                    # 21 + 3 fillers
        self.assertEqual([a["id"] for a in bank["arms"]][-3:], ["fill1", "fill2", "fill3"])
        self.assertEqual({j["kind"] for j in bank["jobs"]}, {"primary", "filler"})
        for j in bank["jobs"]:
            if j["kind"] == "filler":
                task, cell = lr_bank.task_for_job(study, j)
                self.assertEqual(cell["reference_policy"], "none")
                self.assertEqual(task["packet_sha256"], lr_bank.EMPTY_SHA256)

    def test_fixture_banks_for_two_to_six_arms_load_and_cover_every_pair(self):
        base = sup.fresh_dir("narms")
        arm_sets = {2: ["none", "u3"], 3: ["none", "none_b", "u3"], 4: ["none", "none_b", "u3", "rbu3"],
                    5: ["none", "none_b", "u3", "rbu3", "m5"], 6: ["none", "none_b", "u3", "rbu3", "m5", "m6"]}
        for n, ids in arm_sets.items():
            arms = [{"id": a, "reference_policy": "none" if a.startswith("none") else "multiref",
                     "kind": "control" if a == "none_b" else "primary",
                     "packets": {"type": "empty" if a.startswith("none") else "dir"}} for a in ids]
            study = base / ("t_n%d" % n)
            lr_bank.make_fixture_bank(study, n_targets=5, arms=arms, lanes=2)
            bank = lr_bank.load_bank(study)
            pad = (-5 * n) % 4
            self.assertEqual(len(bank["jobs"]), 5 * n + pad, n)
            self.assertEqual(len(bank["blocks"]), (5 * n + pad) // 4)
            self.assertEqual(sum(j["kind"] == "filler" for j in bank["jobs"]), pad)
            for target in bank["targets"]:
                self.assertEqual(sorted(j["arm"] for j in bank["jobs"] if j["target"] == target["instance_id"] and j["kind"] != "filler"), sorted(ids))

    def test_schedule_order_is_hash_order(self):
        ids = ["a:1", "b:2", "c:3", "d:4"]
        self.assertEqual(lr_bank.schedule_order(ids, "s"), sorted(ids, key=lambda i: hashlib.sha256(("s:" + i).encode()).hexdigest()))

    def test_arm_validation(self):
        bad = [
            [],
            [{"id": "a b", "reference_policy": "none", "kind": "primary", "packets": {"type": "empty"}}],
            [{"id": "a", "reference_policy": "multiref", "kind": "primary", "packets": {"type": "empty"}}],
            [{"id": "a", "reference_policy": "none", "kind": "primary", "packets": {"type": "dir"}}],
            [{"id": "a", "reference_policy": "none", "kind": "filler", "packets": {"type": "empty"}}],
            [{"id": "a", "reference_policy": "none", "kind": "primary", "packets": {"type": "empty"}},
             {"id": "a", "reference_policy": "none", "kind": "control", "packets": {"type": "empty"}}],
        ]
        for arms in bad:
            with self.assertRaises(lr_bank.BankError):
                lr_bank.normalise_arms(arms)


class SourceManifestTests(unittest.TestCase):
    def test_memory_and_directory_scans_agree_with_freeze_campaign_format(self):
        base = sup.fresh_dir("manifest")
        files = {"src/a.py": (b"print(1)\n", 0o644), "src/b/c.txt": (b"x", 0o664), "z.md": (b"", 0o755), "src/b.py": (b"y", 0o644),
                 "src/a.d/e": (b"e", 0o644), "empty_dir_marker/f": (b"f", 0o644)}
        mem_json, mem_inv, blobs = lr_bank.scan_source_memory(files)
        root = base / "tree"
        for name, (raw, mode) in files.items():
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(raw)
            path.chmod(mode)
        (root / "really_empty").mkdir()
        dir_json, dir_inv, _ = lr_bank.scan_source_dir(root)
        self.assertEqual(set(dir_inv), set(mem_inv))
        manifest = json.loads(dir_json)
        self.assertEqual(list(manifest), ["files", "modes", "directories"])
        self.assertIn("really_empty", manifest["directories"])
        self.assertEqual(manifest["modes"]["z.md"], 0o755)
        # freeze_campaign's own iteration order: sorted(Path.rglob) -> "src/a.d/e" sorts before "src/a.py"
        self.assertEqual(list(manifest["files"]), [p.relative_to(root).as_posix() for p in sorted(root.rglob("*")) if p.is_file()])
        self.assertTrue(dir_json.endswith(b"}\n"))
        self.assertEqual(sorted(blobs), sorted(set(mem_inv.values())))

    def test_symlinks_are_refused(self):
        base = sup.fresh_dir("manifest_link")
        (base / "t").mkdir()
        (base / "t" / "a").write_text("x")
        (base / "t" / "l").symlink_to(base / "t" / "a")
        with self.assertRaises(lr_bank.BankError):
            lr_bank.scan_source_dir(base / "t")


class PinsTests(unittest.TestCase):
    def test_pins_file_contents(self):
        pins = lr_bank.load_pins()
        self.assertEqual(set(pins["runtime"]), {"opencode", "rg", "bwrap"})
        self.assertEqual(pins["runtime"]["opencode"]["version"], "1.19.0")
        self.assertTrue(pins["runtime"]["rg"]["sha256"].startswith("e62198eb19b1"))
        self.assertTrue(pins["runtime"]["bwrap"]["sha256"].startswith("e3189038"))
        self.assertTrue(pins["runtime"]["opencode"]["sha256"].startswith("135ac3f86c43"))
        self.assertEqual(pins["runtime"]["rg"]["path"], lr_paths.runtime_path("rg"))
        self.assertEqual(pins["runtime"]["bwrap"]["path"], lr_paths.runtime_path("bwrap"))
        self.assertEqual(pins["runtime"]["opencode"]["path"], lr_paths.runtime_path("opencode"))
        self.assertEqual(pins["snapshot"]["n_files"], 24)
        self.assertEqual(pins["snapshot"]["n_files"], len(pins["snapshot"]["code_sha256"]))
        self.assertIn("runtime/sandbox_bash", pins["snapshot"]["code_sha256"])
        self.assertEqual(Path(pins["snapshot"]["path"]), lr_bank.HERE / "runtime_core")
        self.assertNotIn("codex", json.dumps({k: v for k, v in pins.items() if k != "note"}).lower())

    def test_the_pins_file_holds_no_location(self):
        """Hashes, versions and limits are pinned; where things live is a setting."""
        document = json.loads(lr_bank.PINS_PATH.read_text())

        def strings(value):
            if isinstance(value, str):
                yield value
            elif isinstance(value, dict):
                for item in value.values():
                    yield from strings(item)
            elif isinstance(value, list):
                for item in value:
                    yield from strings(item)

        self.assertEqual([s for s in strings(document) if os.path.isabs(s)], [])
        self.assertTrue(all("path" not in entry for entry in document["runtime"].values()))
        self.assertNotIn("path", document["snapshot"])
        self.assertNotIn("import_root", document["snapshot"])
        self.assertNotIn("parent_funding", document)

    @unittest.skipUnless(sup.REAL_TOOLS, sup.SKIP_NO_TOOLS)
    def test_verify_pins_live_with_version_probe_and_import_check(self):
        report = lr_bank.verify_pins(scratch_dir=sup.SCRATCH, import_check=True)
        self.assertTrue(report["ok"])
        names = {c["pin"] for c in report["checked"]}
        for needed in ("runtime.opencode.sha256", "runtime.opencode.version", "runtime.rg.sha256", "runtime.bwrap.sha256",
                       "snapshot.code_sha256", "snapshot.import.code_inventory()", "limits.values"):
            self.assertIn(needed, names)
        self.assertTrue(all(c["ok"] for c in report["checked"]))

    def test_inventory_function_equals_the_real_one(self):
        from runtime_core.runtime.protocol import code_inventory
        self.assertEqual(lr_bank.snapshot_inventory(lr_bank.load_pins()["snapshot"]["path"]), code_inventory())

    def test_every_mismatch_is_refused(self):
        base = sup.fresh_dir("pins")
        pins = sup.fixture_pins(base / "tools")                          # stand-ins for the three binaries; inventory and limits are the shipped pins
        report = lr_bank.verify_pins(pins, scratch_dir=base, probe_version=True, import_check=True)
        self.assertTrue(report["ok"] and all(c["ok"] for c in report["checked"]))
        bad = copy.deepcopy(pins)
        bad["runtime"]["rg"]["sha256"] = "0" * 64
        bad["runtime"]["bwrap"]["sha256"] = "1" * 64
        with self.assertRaises(lr_bank.PinError) as ctx:
            lr_bank.verify_pins(bad, scratch_dir=base, probe_version=False)
        self.assertIn("runtime.rg.sha256", str(ctx.exception))
        self.assertIn("runtime.bwrap.sha256", str(ctx.exception))       # all mismatches are listed, not only the first
        bad = copy.deepcopy(pins)
        key = next(iter(bad["snapshot"]["code_sha256"]))
        bad["snapshot"]["code_sha256"][key] = "2" * 64
        with self.assertRaises(lr_bank.PinError):
            lr_bank.verify_pins(bad, scratch_dir=base, probe_version=False)
        bad = copy.deepcopy(pins)
        bad["generation_limits"]["requests"] = 120
        with self.assertRaises(lr_bank.PinError):
            lr_bank.verify_pins(bad, scratch_dir=base, probe_version=False)
        bad = copy.deepcopy(pins)
        bad["runtime"]["opencode"]["version"] = "1.18.0"
        with self.assertRaises(lr_bank.PinError) as caught:
            lr_bank.verify_pins(bad, scratch_dir=base, probe_version=True)
        self.assertIn("runtime.opencode.version", str(caught.exception))
        bad = copy.deepcopy(pins)
        bad["runtime"]["opencode"]["path"] = str(base / "no_such_binary")
        with self.assertRaises(lr_bank.PinError):
            lr_bank.verify_pins(bad, scratch_dir=base, probe_version=False)
        with self.assertRaises(ValueError):
            lr_bank.verify_pins(pins, probe_version=True)               # scratch_dir is mandatory for the probe (never /tmp)
        with self.assertRaises(ValueError):
            lr_bank.verify_pins(pins, scratch_dir="/tmp/lr_probe_refused", probe_version=True)

    def test_codex_in_pins_is_refused(self):
        base = sup.fresh_dir("pins_codex")
        pins = copy.deepcopy(lr_bank.load_pins())
        pins["runtime"]["codex"] = {"path": "/x/codex", "sha256": "0" * 64}
        path = base / "pins.json"
        path.write_text(json.dumps(pins))
        with self.assertRaises(lr_bank.BankError):
            lr_bank.load_pins(path)

    def test_check_pins_wrapper_never_raises(self):
        base = sup.fresh_dir("pins_wrap")
        pins = sup.fixture_pins(base / "tools")
        pins["runtime"]["rg"]["sha256"] = "0" * 64
        res = lr_check.check_pins(base, probe_version=False, pins=pins)
        self.assertFalse(res["ok"])
        self.assertIn("runtime.rg.sha256", res["problems"][0])
        self.assertTrue(lr_check.check_pins(base, probe_version=True, pins=sup.fixture_pins(base / "tools2"))["ok"])
        # the shipped pins are satisfied exactly when the pinned binaries are present
        self.assertEqual(lr_check.check_pins(base, probe_version=True)["ok"], sup.REAL_TOOLS)

    def test_runner_hashes_in_spec_follow_the_files(self):
        base = sup.fresh_dir("runner")
        study = base / "t_fix_runner"
        lr_bank.make_fixture_bank(study, n_targets=4, lanes=1)
        spec = json.loads((study / "study_spec.json").read_text())
        runner = spec["code"]["runner_sha256"]
        self.assertIn("lr_bank.py", runner)
        self.assertIn("lr_pins.json", runner)
        self.assertIn("lr_paths.py", runner)
        for name, sha in runner.items():
            self.assertEqual(lr_bank.sha_file(lr_bank.HERE / name), sha)


class InventoryGateTests(unittest.TestCase):
    """The runtime package is pinned by a file inventory of its directory: a changed, added or removed file is refused."""

    def setUp(self):
        self.base = sup.fresh_dir("inventory")
        self.package = self.base / "pkg" / "runtime_core"
        shutil.copytree(lr_bank.HERE / "runtime_core", self.package, ignore=shutil.ignore_patterns("__pycache__"))
        self.pins = sup.fixture_pins(self.base / "tools")
        self.pins["snapshot"]["path"] = str(self.package)
        self.pins["snapshot"]["import_root"] = str(self.package.parent)

    def verify(self):
        return lr_bank.verify_pins(self.pins, scratch_dir=self.base, probe_version=False)

    def test_the_shipped_inventory_is_what_lr_bank_derives_from_the_files(self):
        pins = lr_bank.load_pins()
        inventory = lr_bank.snapshot_inventory(lr_bank.HERE / "runtime_core")
        self.assertEqual(inventory, pins["snapshot"]["code_sha256"])
        self.assertEqual(lr_bank._canon_sha(inventory), pins["snapshot"]["code_inventory_sha256"])
        self.assertEqual(len(inventory), pins["snapshot"]["n_files"])
        self.assertEqual(sorted(p for p in inventory if not p.endswith(".py")), ["runtime/sandbox_bash"])
        self.assertTrue(self.verify()["ok"])                        # an untouched copy passes

    def test_a_changed_file_is_refused(self):
        victim = self.package / "runtime" / "transport.py"
        victim.write_bytes(victim.read_bytes() + b"\n")
        with self.assertRaises(lr_bank.PinError) as caught:
            self.verify()
        self.assertIn("snapshot.code_sha256", str(caught.exception))

    def test_a_changed_sandbox_script_is_refused(self):
        victim = self.package / "runtime" / "sandbox_bash"
        victim.write_bytes(victim.read_bytes().replace(b"--net", b"--map-root-user"))
        with self.assertRaises(lr_bank.PinError):
            self.verify()

    def test_an_added_or_removed_file_is_refused(self):
        (self.package / "extra_module.py").write_text("x = 1\n")
        with self.assertRaises(lr_bank.PinError):
            self.verify()
        (self.package / "extra_module.py").unlink()
        self.assertTrue(self.verify()["ok"])
        (self.package / "campaign_funding.py").unlink()
        with self.assertRaises(lr_bank.PinError):
            self.verify()

    def test_files_the_runtime_inventory_ignores_do_not_matter(self):
        (self.package / "notes.bin").write_bytes(b"\0")
        (self.package / "__pycache__").mkdir()
        (self.package / "__pycache__" / "x.cpython-312.pyc").write_bytes(b"\0")
        self.assertTrue(self.verify()["ok"])

    def test_the_pins_file_itself_must_be_consistent(self):
        self.pins["snapshot"]["code_inventory_sha256"] = "0" * 64
        with self.assertRaises(lr_bank.PinError) as caught:
            self.verify()
        self.assertIn("snapshot.code_inventory_sha256", str(caught.exception))

    def test_the_import_closure_stays_inside_the_shipped_package(self):
        """Every runtime_core module that any shipped module imports (also inside functions) is a shipped file."""
        import ast
        root = lr_bank.HERE
        shipped = {p.relative_to(root).as_posix() for p in (root / "runtime_core").rglob("*.py")}
        missing = set()
        for name in sorted(shipped):
            tree = ast.parse((root / name).read_text())
            package = name.split("/")[:-1]
            for node in ast.walk(tree):
                targets = []
                if isinstance(node, ast.ImportFrom):
                    base = package[:len(package) - (node.level - 1)] if node.level else []
                    mod = base + (node.module.split(".") if node.module else [])
                    if not node.level and mod[:1] != ["runtime_core"]:
                        continue
                    targets = [mod] + [mod + [a.name] for a in node.names]
                elif isinstance(node, ast.Import):
                    targets = [a.name.split(".") for a in node.names if a.name.split(".")[0] == "runtime_core"]
                for mod in targets:
                    path = "/".join(mod)
                    if path + ".py" in shipped or path + "/__init__.py" in shipped:
                        continue
                    if mod and any(p.startswith(path + "/") or p == path for p in shipped):
                        continue
                    if len(mod) > 1 and ("/".join(mod[:-1]) + ".py" in shipped or "/".join(mod[:-1]) + "/__init__.py" in shipped):
                        continue                                                       # a name imported from a module
                    missing.add((name, path))
        self.assertEqual(sorted(missing), [])


if __name__ == "__main__":
    unittest.main()
