"""Tests for lr_collect.py (offline: fake study tree + fake native API)."""
from __future__ import annotations

import csv
import io
import json
import os
from pathlib import Path
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.dirname(HERE))
import test_B_support as S  # noqa: E402
import lr_collect  # noqa: E402
import lr_eval  # noqa: E402

DOCUMENTED_COLUMNS = ("instance_id, project, feature_family, arm, kind, reference_policy, lane, job, status, attempted, "
                      "execution_measured, pass, zero_test_delta, capped, requests, prompt_tokens, completion_tokens, "
                      "total_tokens, seconds, cached_fee_usd_estimate, initial_packet_bytes").split(", ")
EVAL = ["--no-reference-check", "--min-free-gb", "0", "--max-load", "1e9", "--min-batch", "5", "--max-batch", "10",
        "--final"]


def tid(i, project="pa"):
    return "%s/features/f%02d.feature:%d" % (project, i // 3, 10 + i)


def read_rows(path):
    with open(path, newline="", encoding="utf-8") as stream:
        return list(csv.DictReader(stream))


def collect_cli(root, *extra):
    import contextlib
    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        code = lr_collect.main(["--study", str(root), *extra])
    return code, json.loads(buffer.getvalue()) if buffer.getvalue().strip() else {}


class Base(unittest.TestCase):
    def setUp(self):
        self.root = S.scratch_dir("co")
        self.addCleanup(S.trash, self.root)

    def evaluated(self, api=None, **kw):
        root = S.make_study(self.root / "study", **kw)
        lr_eval.main(["--study", str(root), *EVAL], api=api or S.FakeApi())
        return root


class Columns(Base):
    def test_header_is_exactly_the_documented_contract(self):
        self.assertEqual(lr_collect.COLUMNS, DOCUMENTED_COLUMNS)
        root = self.evaluated(projects=(("pa", 6),))
        collect_cli(root)
        with open(root / "per_attempt.csv", encoding="utf-8") as stream:
            self.assertEqual(stream.readline().rstrip("\n").split(","), DOCUMENTED_COLUMNS)

    def test_a_measured_row_carries_the_result_json_fields(self):
        root = self.evaluated(projects=(("pa", 6),))
        collect_cli(root)
        rows = {(r["instance_id"], r["arm"]): r for r in read_rows(root / "per_attempt.csv")}
        row = rows[(tid(2), "mref")]
        job = [j for j in json.loads((root / "bank" / "jobs.json").read_text())["jobs"]
               if j["target"] == tid(2) and j["arm"] == "mref"][0]
        result = json.loads((root / "lanes" / "0" / "frozen" / "runs" / job["job"] / "result.json").read_text())
        usage = result["usage"]
        expected_pass = int(S.sha(tid(2) + "mref")[:2], 16) % 3 != 0
        self.assertEqual(row["project"], "pa")
        self.assertEqual(row["feature_family"], "pa|features/f00.feature")
        self.assertEqual((row["kind"], row["reference_policy"], row["lane"], row["job"]),
                         ("primary", "multiref", "0", job["job"]))
        self.assertEqual((row["status"], row["attempted"], row["execution_measured"]), ("completed", "1", "1"))
        self.assertEqual(row["pass"], "1" if expected_pass else "0")
        self.assertEqual(row["zero_test_delta"], "1" if result["fixture_delta"]["zero_test_delta"] else "0")
        self.assertEqual(row["requests"], str(usage["requests"]))
        self.assertEqual(row["prompt_tokens"], str(usage["prompt_tokens"]))
        self.assertEqual(row["completion_tokens"], str(usage["completion_tokens"]))
        self.assertEqual(row["total_tokens"], str(usage["prompt_tokens"] + usage["completion_tokens"]))
        self.assertEqual(row["seconds"], repr(result["generation_seconds"]))
        self.assertEqual(row["cached_fee_usd_estimate"], repr(usage["cached_fee_usd_estimate"]))
        self.assertEqual(row["initial_packet_bytes"], str(result["initial_packet_bytes"]))

    def test_one_row_per_job_in_target_then_arm_order(self):
        root = self.evaluated(projects=(("pa", 5), ("pb", 4)))
        collect_cli(root)
        rows = read_rows(root / "per_attempt.csv")
        self.assertEqual(len(rows), 18)
        expected = [(t["instance_id"], arm) for t in json.loads((root / "bank" / "targets.json").read_text())["tasks"]
                    for arm in ("none", "mref")]
        self.assertEqual([(r["instance_id"], r["arm"]) for r in rows], expected)

    def test_capped_means_at_least_60_requests(self):
        counts = {(tid(0), "none"): 59, (tid(1), "none"): 60, (tid(2), "none"): 61}
        root = self.evaluated(projects=(("pa", 6),), requests=counts)
        collect_cli(root)
        rows = {(r["instance_id"], r["arm"]): r for r in read_rows(root / "per_attempt.csv")}
        self.assertEqual([rows[(tid(i), "none")]["capped"] for i in range(3)], ["0", "1", "1"])
        self.assertEqual(rows[(tid(3), "none")]["capped"], "0")

    def test_the_cap_comes_from_the_plan_analysis_when_registered(self):
        counts = {(tid(0), "none"): 49, (tid(1), "none"): 50}
        root = self.evaluated(projects=(("pa", 6),), requests=counts)
        collect_cli(root)
        rows = {(r["instance_id"], r["arm"]): r for r in read_rows(root / "per_attempt.csv")}
        self.assertEqual([rows[(tid(i), "none")]["capped"] for i in range(2)], ["0", "0"])  # default cap 60
        plan_path = root / "registration" / "plan.json"
        plan = json.loads(plan_path.read_text())
        plan["analysis"] = {"cap_requests": 50}
        plan_path.write_text(json.dumps(plan))
        collect_cli(root)
        rows = {(r["instance_id"], r["arm"]): r for r in read_rows(root / "per_attempt.csv")}
        self.assertEqual([rows[(tid(i), "none")]["capped"] for i in range(2)], ["0", "1"])
        self.assertEqual(json.loads((root / "per_attempt.meta.json").read_text())["cap_requests"], 50)


class Statuses(Base):
    def test_fault_unattempted_and_in_progress_rows(self):
        root = self.evaluated(projects=(("pa", 8),), faults={(tid(1), "none")}, unattempted={(tid(2), "none")},
                              in_progress={(tid(3), "none")})
        code, summary = collect_cli(root)
        self.assertEqual(code, 0)
        rows = {(r["instance_id"], r["arm"]): r for r in read_rows(root / "per_attempt.csv")}
        fault, missing, running = rows[(tid(1), "none")], rows[(tid(2), "none")], rows[(tid(3), "none")]
        self.assertEqual((fault["status"], fault["attempted"], fault["execution_measured"], fault["pass"]),
                         ("infrastructure_fault", "1", "0", ""))
        # the receipt of a faulted attempt is unknown: billing fields stay empty (never zero), capped unknown
        for column in ("requests", "prompt_tokens", "completion_tokens", "total_tokens", "cached_fee_usd_estimate",
                       "capped"):
            self.assertEqual(fault[column], "", column)
        self.assertNotEqual(fault["seconds"], "")
        self.assertEqual((missing["status"], missing["attempted"], missing["execution_measured"], missing["pass"]),
                         ("unattempted", "0", "0", ""))
        self.assertEqual(missing["requests"] + missing["seconds"] + missing["capped"], "")
        self.assertEqual(missing["lane"], "0")  # the planned lane
        self.assertEqual((running["status"], running["attempted"], running["pass"]), ("unattempted", "0", ""))
        self.assertTrue(any("still in progress" in w for w in summary["warnings"]))

    def test_unmeasured_native_record_gives_an_empty_pass(self):
        root = self.evaluated(api=S.FakeApi(unmeasured={(tid(1), "mref")}), projects=(("pa", 6),))
        collect_cli(root)
        rows = {(r["instance_id"], r["arm"]): r for r in read_rows(root / "per_attempt.csv")}
        row = rows[(tid(1), "mref")]
        self.assertEqual((row["status"], row["attempted"], row["execution_measured"], row["pass"]),
                         ("completed", "1", "0", ""))
        self.assertNotEqual(row["requests"], "")

    def test_makeup_lane_gives_a_second_row_for_the_same_cell(self):
        root = S.make_study(self.root / "study", projects=(("pa", 6),), faults={(tid(1), "none")})
        other = S.make_study(self.root / "again", projects=(("pa", 6),), lane="0_g1")
        job = [j for j in json.loads((other / "bank" / "jobs.json").read_text())["jobs"]
               if j["target"] == tid(1) and j["arm"] == "none"][0]
        import shutil
        shutil.copytree(other / "lanes" / "0_g1" / "frozen" / "runs" / job["job"],
                        root / "lanes" / "0_g1" / "frozen" / "runs" / job["job"])
        lr_eval.main(["--study", str(root), *EVAL], api=S.FakeApi())
        collect_cli(root)
        rows = [r for r in read_rows(root / "per_attempt.csv") if (r["instance_id"], r["arm"]) == (tid(1), "none")]
        # the analysis script's make-up register decides between them: both attempts stay visible, keyed by (job, lane)
        self.assertEqual([(r["lane"], r["status"], r["execution_measured"]) for r in rows],
                         [("0", "infrastructure_fault", "0"), ("0_g1", "completed", "1")])
        self.assertEqual(len({(r["job"], r["lane"]) for r in rows}), 2)
        self.assertEqual(len(read_rows(root / "per_attempt.csv")), 13)

    def test_ledger_only_job_is_an_unattempted_row_in_its_lane(self):
        root = S.make_study(self.root / "study", projects=(("pa", 6),), unattempted={(tid(2), "mref")})
        job = [j for j in json.loads((root / "bank" / "jobs.json").read_text())["jobs"]
               if j["target"] == tid(2) and j["arm"] == "mref"][0]
        S.write_json(root / "lanes" / "0" / "frozen" / "campaign_budget.json",
                     {"jobs": {job["job"]: {"status": "unattempted"}}})
        lr_eval.main(["--study", str(root), *EVAL], api=S.FakeApi())
        collect_cli(root)
        rows = [r for r in read_rows(root / "per_attempt.csv") if r["job"] == job["job"]]
        self.assertEqual([(r["lane"], r["status"], r["attempted"], r["pass"]) for r in rows],
                         [("0", "unattempted", "0", "")])

    def test_interrupted_job_is_a_fault_row_with_its_partial_counts_left_empty(self):
        root = S.make_study(self.root / "study", projects=(("pa", 6),), in_progress={(tid(2), "mref")})
        job = [j for j in json.loads((root / "bank" / "jobs.json").read_text())["jobs"]
               if j["target"] == tid(2) and j["arm"] == "mref"][0]
        S.write_json(root / "lanes" / "0" / "frozen" / "campaign_budget.json",
                     {"jobs": {job["job"]: {"status": "interrupted"}}})
        lr_eval.main(["--study", str(root), *EVAL], api=S.FakeApi())
        collect_cli(root)
        row = [r for r in read_rows(root / "per_attempt.csv") if r["job"] == job["job"]][0]
        self.assertEqual((row["status"], row["attempted"], row["execution_measured"], row["pass"], row["requests"]),
                         ("infrastructure_fault", "1", "0", "", ""))
        self.assertNotEqual(row["initial_packet_bytes"], "")


class Joining(Base):
    def test_collect_before_evaluation_warns_and_final_fails(self):
        root = S.make_study(self.root / "study", projects=(("pa", 6),))
        code, summary = collect_cli(root)
        self.assertEqual(code, 0)
        self.assertEqual(summary["completed_without_native_record"], 12)
        self.assertTrue(summary["warnings"])
        rows = read_rows(root / "per_attempt.csv")
        self.assertTrue(all(r["pass"] == "" and r["execution_measured"] == "0" for r in rows))
        code, summary = collect_cli(root, "--final")
        self.assertEqual(code, 2)
        self.assertTrue(any("--final" in p for p in summary["problems"]))
        # the rejected final table is kept apart; the earlier snapshot stays untouched
        self.assertTrue((root / "per_attempt.rejected.csv").is_file())
        self.assertEqual(json.loads((root / "per_attempt.meta.json").read_text())["per_attempt_file"],
                         "per_attempt.rejected.csv")
        self.assertEqual(len(read_rows(root / "per_attempt.csv")), 12)

    def test_final_passes_on_a_finished_study_and_is_idempotent(self):
        root = self.evaluated(projects=(("pa", 6),))
        code, summary = collect_cli(root, "--final")
        self.assertEqual((code, summary["problems"], summary["warnings"]), (0, [], []))
        first = (root / "per_attempt.csv").read_bytes()
        collect_cli(root, "--final")
        self.assertEqual((root / "per_attempt.csv").read_bytes(), first)
        meta = json.loads((root / "per_attempt.meta.json").read_text())
        self.assertEqual(meta["rows"], 12)
        self.assertEqual(meta["per_attempt_sha256"], lr_eval.sha256_file(root / "per_attempt.csv"))

    def test_a_record_that_does_not_belong_to_the_stored_prediction_is_a_problem(self):
        root = self.evaluated(projects=(("pa", 6),))
        path = root / "eval" / "pa__none__b01" / "complete.json"
        complete = json.loads(path.read_text())
        complete["records"][0]["final_filemap_sha256"] = "0" * 64
        path.write_text(json.dumps(complete))
        code, summary = collect_cli(root)
        self.assertEqual(code, 2)
        self.assertTrue(any("does not belong" in p for p in summary["problems"]))
        first = [r for r in read_rows(root / "per_attempt.csv") if r["arm"] == "none"][0]
        self.assertEqual((first["execution_measured"], first["pass"]), ("0", ""))

    def test_generation_flags_must_agree_with_result_json(self):
        root = self.evaluated(projects=(("pa", 6),))
        path = root / "eval" / "pa__mref__b01" / "complete.json"
        complete = json.loads(path.read_text())
        complete["records"][1]["generation_integrity_valid"] = False
        path.write_text(json.dumps(complete))
        code, summary = collect_cli(root)
        self.assertEqual(code, 2)
        self.assertTrue(any("generation flags" in p for p in summary["problems"]))

    def test_unchanged_fixture_controls_are_written_separately(self):
        root = self.evaluated(projects=(("pa", 5), ("pb", 4)))
        collect_cli(root)
        z = read_rows(root / "z_controls.csv")
        self.assertEqual(len(z), 9)
        self.assertEqual(list(z[0]), lr_collect.Z_COLUMNS)
        self.assertEqual({r["z_measured"] for r in z}, {"1"})

    def test_missing_controls_are_a_final_problem(self):
        root = S.make_study(self.root / "study", projects=(("pa", 6),))
        lr_eval.main(["--study", str(root), *EVAL, "--no-z"], api=S.FakeApi())
        code, summary = collect_cli(root)
        self.assertEqual(code, 0)
        self.assertTrue(any("control incomplete" in w for w in summary["warnings"]))
        code, summary = collect_cli(root, "--final")
        self.assertEqual(code, 2)

    def test_unfinished_plan_is_reported(self):
        root = self.evaluated(projects=(("pa", 6),))
        plan_dir = root / "eval" / "pa__none__b01"
        (plan_dir / "complete.json").unlink()
        code, summary = collect_cli(root)
        self.assertEqual(code, 0)
        self.assertIn("pa__none__b01", " ".join(summary["warnings"]))
        rows = {(r["instance_id"], r["arm"]): r for r in read_rows(root / "per_attempt.csv")}
        self.assertEqual(rows[(tid(0), "none")]["execution_measured"], "0")
        self.assertEqual(rows[(tid(0), "mref")]["execution_measured"], "1")

    def test_native_record_without_a_completed_attempt_is_a_problem(self):
        root = self.evaluated(projects=(("pa", 6),))
        victim = [j for j in json.loads((root / "bank" / "jobs.json").read_text())["jobs"]
                  if j["target"] == tid(0) and j["arm"] == "none"][0]
        (root / "lanes" / "0" / "frozen" / "runs" / victim["job"] / "result.json").unlink()
        code, summary = collect_cli(root)
        self.assertEqual(code, 2)
        self.assertTrue(any("without a completed attempt" in p for p in summary["problems"]))

    def test_half_written_complete_json_is_reported_not_a_crash(self):
        root = self.evaluated(projects=(("pa", 6),))
        (root / "eval" / "pa__none__b01" / "complete.json").write_text('{"status": "comp')
        code, summary = collect_cli(root)
        self.assertEqual(code, 2)
        self.assertTrue(any("unreadable" in p for p in summary["problems"]))

    def test_meta_records_how_the_evaluation_ran_and_a_key_in_its_environment_is_a_problem(self):
        root = self.evaluated(projects=(("pa", 6),))
        collect_cli(root)
        meta = json.loads((root / "per_attempt.meta.json").read_text())
        self.assertEqual(meta["evaluation"]["workers"], 2)
        self.assertEqual(meta["evaluation"]["environment"]["credential_like_variables_present_now"], [])
        self.assertEqual(meta["evaluation"]["tool"]["file"], "lr_eval.py")
        self.assertEqual(set(meta["tool"]), {"lr_collect.py", "lr_eval.py"})
        self.assertEqual(meta["tool"], {"lr_collect.py": lr_eval.sha256_file(lr_collect.__file__),
                                        "lr_eval.py": lr_eval.sha256_file(lr_eval.__file__)})
        self.assertEqual(meta["evaluation"]["tool"]["sha256"], meta["tool"]["lr_eval.py"])
        index_path = root / "eval" / "index.json"
        index = json.loads(index_path.read_text())
        index["environment"]["credential_like_variables_present_now"] = ["DEEPSEEK_API_KEY"]
        index_path.write_text(json.dumps(index))
        code, summary = collect_cli(root)
        self.assertEqual(code, 2)
        self.assertTrue(any("credential-like" in p for p in summary["problems"]))

    def test_an_unauthenticated_or_failed_verification_is_reported(self):
        root = self.evaluated(projects=(("pa", 6),))
        code, summary = collect_cli(root, "--final")
        self.assertEqual((code, summary["warnings"], summary["problems"]), (0, [], []))
        meta = json.loads((root / "per_attempt.meta.json").read_text())
        self.assertTrue(meta["evaluation"]["verification"]["ok"])
        index_path = root / "eval" / "index.json"
        index = json.loads(index_path.read_text())
        del index["verification"]
        index_path.write_text(json.dumps(index))
        code, summary = collect_cli(root, "--final")
        self.assertEqual(code, 0)
        self.assertTrue(any("no verification record" in w for w in summary["warnings"]))
        index["verification"] = {"ok": False, "plans": {"pa__none__b01": {"ok": False, "error": "x"}}}
        index_path.write_text(json.dumps(index))
        code, summary = collect_cli(root, "--final")
        self.assertEqual(code, 2)
        self.assertTrue(any("could not authenticate" in p and "pa__none__b01" in p for p in summary["problems"]))


class ReEvaluation(Base):
    def _plan(self, root, name, project, arm, ids, measured):
        directory = root / "eval" / name
        directory.mkdir(parents=True)
        S.write_json(directory / "plan.json", {"project": project, "arm": arm, "target_ids": ids, "run_id": name})
        records = [{"instance_id": t, "arm": arm, "infrastructure_measured": measured,
                    "integrity_gated_execution_passed": measured, "final_filemap_sha256": "x",
                    "native": {"outcome": "pass"}} for t in ids]
        S.write_json(directory / "complete.json", {"status": "complete", "records": records, "issues": []})

    def test_a_measured_record_is_never_replaced_by_an_unmeasured_one(self):
        root = S.make_study(self.root / "study", projects=(("pa", 3),))
        study = lr_eval.Study(root)
        ids = [tid(0)]
        self._plan(root, "pa__none__b01", "pa", "none", ids, measured=False)
        self._plan(root, "pa__none__b02", "pa", "none", ids, measured=True)
        chosen, _, used, _ = lr_collect.load_native(study)
        self.assertEqual(chosen[(tid(0), "none")][0], "pa__none__b02")
        self.assertEqual(set(used), {"pa__none__b01", "pa__none__b02"})
        root2 = S.make_study(self.root / "study2", projects=(("pa", 3),))
        self._plan(root2, "pa__none__b01", "pa", "none", ids, measured=True)
        self._plan(root2, "pa__none__b02", "pa", "none", ids, measured=False)
        chosen, _, _, _ = lr_collect.load_native(lr_eval.Study(root2))
        self.assertEqual(chosen[(tid(0), "none")][0], "pa__none__b01")

    def test_end_to_end_reevaluation_feeds_the_measured_record_into_the_csv(self):
        root = S.make_study(self.root / "study", projects=(("pa", 8),))
        tid0 = "pa/features/f00.feature:10"
        eval_args = ["--study", str(root), *EVAL, "--no-z"]
        lr_eval.main(eval_args, api=S.FakeApi(unmeasured={(tid0, "none")}))
        collect_cli(root)
        first = {(r["instance_id"], r["arm"]): r for r in read_rows(root / "per_attempt.csv")}
        self.assertEqual((first[(tid0, "none")]["execution_measured"], first[(tid0, "none")]["pass"]), ("0", ""))
        lr_eval.main(eval_args + ["--reevaluate-unmeasured"], api=S.FakeApi())
        collect_cli(root)
        second = {(r["instance_id"], r["arm"]): r for r in read_rows(root / "per_attempt.csv")}
        self.assertEqual(second[(tid0, "none")]["execution_measured"], "1")
        self.assertIn(second[(tid0, "none")]["pass"], ("0", "1"))


class Helpers(Base):
    def test_cell_formatting(self):
        self.assertEqual([lr_collect.cell(v) for v in (None, True, False, 0, 7, 0.1, 71.16995182799292, "x")],
                         ["", "1", "0", "0", "7", "0.1", "71.16995182799292", "x"])
        self.assertEqual(lr_collect.cell(0.0035296679999999997), "0.0035296679999999997")

    def test_filemap_sha256_matches_the_provenance_definition(self):
        import hashlib
        prediction = {"instance_id": "a/b:1", "view": "th",
                      "files": [{"path": "z.py", "content": "é\n"}, {"path": "a.py", "content": "x"}]}
        raw = json.dumps({"z.py": "é\n", "a.py": "x"}, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        self.assertEqual(lr_collect.filemap_sha256(prediction), hashlib.sha256(raw.encode()).hexdigest())
        prediction["files"].append({"path": "a.py", "content": "dup"})
        with self.assertRaises(ValueError):
            lr_collect.filemap_sha256(prediction)


if __name__ == "__main__":
    unittest.main()
