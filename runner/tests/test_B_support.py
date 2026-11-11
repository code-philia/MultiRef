"""Shared fixtures for the evaluation and collection tests: a fake lean study tree and a fake native API.

Not a test module (it defines no TestCase). The fake API mimics the observable behaviour of
runtime_core/evaluation/native.py that lr_eval depends on (directory creation, seal callable, receipts, immutability,
resume rule, records) without Docker or the Req2Test-Bench evaluator.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
LR = os.path.dirname(HERE)
for path in (LR, HERE):
    if path not in sys.path:
        sys.path.insert(0, path)

import lr_paths  # noqa: E402

if not lr_paths.test_root():
    raise RuntimeError("MULREF_TEST_ROOT is not set: point it at an empty scratch folder (see README.md)")
SCRATCH = os.path.join(lr_paths.test_root(), "b")


def sha(text) -> str:
    return hashlib.sha256(text.encode() if isinstance(text, str) else text).hexdigest()


def scratch_dir(prefix="t") -> Path:
    os.makedirs(SCRATCH, exist_ok=True)
    return Path(tempfile.mkdtemp(prefix=prefix + "_", dir=SCRATCH))


def trash(path) -> None:
    """Never rm -rf: test trees are moved under the scratch trash."""
    trash_dir = Path(SCRATCH) / "_trash"
    trash_dir.mkdir(parents=True, exist_ok=True)
    shutil.move(str(path), str(trash_dir / ("%s.%d" % (Path(path).name, time.time_ns()))))


def write_json(path, value):
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")


CONFIG = {"official": {"dependency_paths": [], "frozen_input_sha256": {}, "home": "/nonexistent/home",
                       "python_executable": "/usr/bin/python3", "source_root": "/nonexistent/source"},
          "projects": {"pa": {}, "pb": {}}, "run_prefix": "lean-test", "workers": 2}


def write_run(runs, job, task, index, *, faulty=False, count=None, in_progress=False):
    """One lane run directory (attempt.json, prediction.json, result.json) like campaign._execute leaves it."""
    tid, arm, policy = task["instance_id"], job["arm"], job["reference_policy"]
    directory = Path(runs) / job["job"]
    directory.mkdir(parents=True, exist_ok=True)
    write_json(directory / "prediction.json", {
        "instance_id": tid, "view": "th", "model_name_or_path": "m-" + arm,
        "files": [{"path": "features/steps/a.py", "content": "# %s %s\n" % (tid, arm)}]})
    write_json(directory / "attempt.json", {
        "instance_id": tid, "project": task["project"], "view": "th", "condition": arm, "backend": "opencode",
        "reference_policy": policy, "replicate": 0, "phase": "main", "started_at": 1000.0 + index,
        "initial_packet_bytes": 0 if policy == "none" else 700 + index})
    if in_progress:
        return
    count = 10 + index % 7 if count is None else count
    write_json(directory / "result.json", {
        "instance_id": tid, "project": task["project"], "view": "th", "condition": arm, "backend": "opencode",
        "reference_policy": policy, "replicate": 0, "phase": "main", "started_at": 1000.0 + index,
        "initial_packet_bytes": 0 if policy == "none" else 700 + index,
        "generation_seconds": 12.5 + index, "elapsed_with_receipt_drain_seconds": 13.0 + index,
        "fixture_delta": {"zero_test_delta": index % 4 == 0, "integrity_valid": True},
        "budget_exhausted": count >= 60, "exit_code": 0, "integrity_valid": True, "infrastructure_error": faulty,
        "usage": {"requests": count, "complete_requests": count - (1 if faulty else 0),
                  "unknown_or_fault_receipts": 1 if faulty else 0, "prompt_tokens": 1000 * count,
                  "completion_tokens": 10 * count + index, "cached_fee_usd_estimate": 0.0001 * count,
                  "conservative_fee_usd_estimate": 0.001 * count},
        "status": "infrastructure_fault_no_retry" if faulty else "generated_not_yet_evaluated"})


def make_study(root, *, projects=(("pa", 25), ("pb", 12)), arms=(("none", "none"), ("mref", "multiref")),
               faults=(), unattempted=(), in_progress=(), requests=None, lane="0", run_prefix="lean-test",
               kinds=None, minimal_plan_arms=True, register_config=True):
    """Create a complete fake study; returns the Study root Path. faults/unattempted/in_progress: sets of
    (instance_id, arm). requests: dict (instance_id, arm) -> request count. minimal_plan_arms: registration/plan.json
    lists arms as the test plans of lr_bank do (id and packets_manifest only; policy and kind live in jobs.json)."""
    root = Path(root)
    tasks, jobs = [], []
    for project, count in projects:
        for index in range(count):
            tid = "%s/features/f%02d.feature:%d" % (project, index // 3, 10 + index)
            tasks.append({"instance_id": tid, "project": project,
                          "feature_family": "features/f%02d.feature" % (index // 3),
                          "source_inventory": {"features/steps/a.py": sha("a-" + tid)}, "acceptance": {}})
    if minimal_plan_arms:
        plan_arms = [{"id": a, "packets_manifest": None} for a, _ in arms]
    else:
        plan_arms = [{"id": a, "reference_policy": p, "kind": (kinds or {}).get(a, "primary"),
                      "packets_manifest": None} for a, p in arms]
    config = json.loads(json.dumps(CONFIG))
    config["run_prefix"] = run_prefix
    config["projects"] = {name: {} for name, _ in projects}  # the config must cover every project of the study
    (root / "registration").mkdir(parents=True, exist_ok=True)
    text = json.dumps(config, indent=2) + "\n"
    (root / "registration" / "evaluation_config.json").write_text(text, encoding="utf-8")
    write_json(root / "registration" / "plan.json", {
        "schema": "lean-opencode-plan/1", "study_id": root.name,
        "targets": {"ids": [t["instance_id"] for t in tasks], "source": "test"}, "arms": plan_arms,
        "evaluation": {"config": {"path": "registration/evaluation_config.json", "sha256": sha(text)}
                       if register_config else None, "workers": 2, "parallel_plans": 4, "z_controls": True}})
    runs = root / "lanes" / lane / "frozen" / "runs"
    for index, task in enumerate(tasks):
        for arm, policy in arms:
            tid = task["instance_id"]
            job = {"job": "main_%s_%s_r0" % (sha(tid)[:16], arm), "target": tid, "h16": sha(tid)[:16], "arm": arm,
                   "kind": (kinds or {}).get(arm, "primary"), "reference_policy": policy,
                   "block": "b%04d" % (index + 1), "lane": int(lane) if lane.isdigit() else 0}
            jobs.append(job)
            if (tid, arm) in unattempted:
                continue
            write_run(runs, job, task, index, faulty=(tid, arm) in faults,
                      count=(requests or {}).get((tid, arm)), in_progress=(tid, arm) in in_progress)
    write_json(root / "bank" / "targets.json", {"schema": "lean-bank-targets/1", "tasks": tasks})
    write_json(root / "bank" / "jobs.json", {"schema": "lean-bank-jobs/1", "n_arms": len(arms),
                                             "arms": [a for a, _ in arms], "lanes": 1, "jobs": jobs})
    return root


class FakeApi:
    """Duck-typed stand-in for lr_eval.NativeApi."""

    def __init__(self, delay=0.0, fail_projects=(), unmeasured=()):
        self.delay, self.fail_projects, self.unmeasured = delay, set(fail_projects), set(unmeasured)
        self.lock = threading.Lock()
        self.active = self.max_active = 0
        self.calls = []
        self.prepared, self.ran = [], []

    # -- API of NativeApi
    def configure_official(self, official):
        self.calls.append(("configure_official", dict(official)))

    def initial_prediction(self, root, task):
        return {"instance_id": task["instance_id"], "view": "th", "model_name_or_path": "unchanged-fixture",
                "files": [{"path": "features/steps/a.py", "content": "# fixture %s\n" % task["instance_id"]}]}

    def prepare_plan(self, config, predictions, generation_records, target_ids, output_dir, *, project, arm,
                     run_id, generation_seal, verify_generation_seal, workers=2, metrics="all"):
        if metrics not in ("exec", "all") or type(workers) is not int or workers < 1:
            raise ValueError("Invalid arm, metric mode, or worker count")
        protocol, _ = verify_generation_seal(generation_seal)
        descriptors = {a["id"] if isinstance(a, dict) else a: a for a in protocol.get("cells", protocol.get("arms", []))}
        if arm != "Z" and arm not in descriptors:
            raise ValueError("Native plan arm is absent from the frozen generation study")
        ids = list(target_ids)
        rows = [json.loads(line) for line in Path(predictions).read_text().splitlines() if line.strip()]
        if [r["instance_id"] for r in rows] != ids:
            raise ValueError("Keep every target prediction in the prospective panel order")
        sources = {r["instance_id"]: r for r in generation_records}
        if set(sources) != set(ids):
            raise ValueError("Generation provenance does not match target IDs")
        directory = Path(output_dir).resolve()
        directory.mkdir(parents=True, exist_ok=False)
        frozen = directory / "predictions.frozen.jsonl"
        frozen.write_bytes(Path(predictions).read_bytes())
        instances = directory / "instances.txt"
        instances.write_text("".join(t + "\n" for t in ids))
        records = []
        for row in rows:
            source = sources[row["instance_id"]]
            if arm != "Z" and source.get("arm", source.get("condition")) != arm:
                raise ValueError("Native plan mixes generation conditions")
            files = {f["path"]: f["content"] for f in row["files"]}
            records.append({"instance_id": row["instance_id"], "arm": arm,
                            **({k: descriptors[arm][k] for k in ("backend", "reference_policy")} if arm != "Z" else {}),
                            "generation_integrity_valid": bool(source["integrity_valid"]),
                            "generation_infrastructure_error": bool(source["infrastructure_error"]),
                            "final_filemap_sha256": hashlib.sha256(json.dumps(
                                files, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()})
        command = ["/usr/bin/python3.12", "-c", "from req2test.cli import main; raise SystemExit(main())", "evaluate",
                   "--project", project, "--split", "eval", "--view", "th", "--metrics", metrics,
                   "--workers", str(workers), "--predictions", str(frozen), "--instances", str(instances),
                   "--run-id", run_id]
        plan = {"schema": "mulref.native-plan/1", "status": "frozen_before_execution", "config": config,
                "project": project, "arm": arm, "view": "th", "target_ids": ids, "run_id": run_id, "workers": workers,
                "metrics": metrics, "command": command, "predictions": str(frozen),
                "cell": str(directory / "cell"), "records": records,
                "_fake_unmeasured": sorted(t for (t, a) in self.unmeasured if a == arm),
                "artifact_hashes": {str(frozen): sha(frozen.read_bytes()), str(Path(generation_seal).resolve()):
                                    sha(Path(generation_seal).read_bytes())}}
        with (directory / "plan.json").open("x") as stream:
            json.dump(plan, stream, indent=2)
        with self.lock:
            self.prepared.append((project, arm, run_id))
        return plan

    def run_plan(self, plan_path, *, resume=False):
        path = Path(plan_path).resolve()
        plan = json.loads(path.read_text())
        if (path.parent / "complete.json").exists():
            raise ValueError("A completed evaluation is immutable")
        started = list(path.parent.glob("attempt-*.started.json"))
        if started and not resume:
            raise ValueError("Existing native evidence requires explicit resume after inspection")
        token = str(time.time_ns())
        receipt = {"plan_sha256": sha(path.read_bytes()), "resume": resume, "command": plan["command"]}
        with (path.parent / ("attempt-%s.started.json" % token)).open("x") as stream:
            json.dump(receipt, stream)
        with self.lock:
            self.active += 1
            self.max_active = max(self.max_active, self.active)
            self.ran.append((plan["project"], plan["arm"], resume))
        try:
            time.sleep(self.delay)
        finally:
            with self.lock:
                self.active -= 1
        failing = plan["project"] in self.fail_projects
        with (path.parent / ("attempt-%s.finished.json" % token)).open("x") as stream:
            json.dump({**receipt, "returncode": 1 if failing else 0, "seconds": self.delay}, stream)
        if failing:
            raise RuntimeError("Official evaluator stopped; preserve evidence and inspect before resume")
        report = self.inspect_plan(plan)
        with (path.parent / "complete.json").open("x") as stream:
            json.dump(report, stream, indent=2)
        return report

    def inspect_plan(self, plan):
        """Deterministic report from the frozen plan alone (what the real inspect_plan derives from native evidence)."""
        records, issues = [], []
        for original in plan["records"]:
            tid = original["instance_id"]
            passed = int(sha(tid + plan["arm"])[:2], 16) % 3 != 0
            measured = tid not in plan.get("_fake_unmeasured", ())
            records.append({**original, "native": {"instance_id": tid, "passed": passed,
                                                    "outcome": "pass" if passed else "assertion_failure"
                                                    if measured else "infrastructure_excluded"},
                            "native_execution_integrity_valid": True, "metrics": "exec", "mutation_measured": False,
                            "infrastructure_measured": measured, "mutation_audit": None,
                            "integrity_gated_execution_passed": bool(passed and measured)})
            if not measured:
                issues.append({"instance_id": tid, "issue": "infrastructure_unmeasured"})
        return {"status": "complete" if not issues else "review_required", "records": records, "issues": issues,
                "duplicate_pair_records": [], "artifact_hashes": {}}

    def verify_hashes(self, hashes):
        for path, expected in hashes.items():
            if sha(Path(path).read_bytes()) != expected:
                raise ValueError("Frozen artifact changed: " + path)
