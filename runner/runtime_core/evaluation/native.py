"""Bridge to a separately installed approved Req2Test release.

Plans freeze final predictions before native execution. The official evaluator,
project scoring rules, production-call index, and mutation universe remain the
source of truth. No benchmark code, kits, data, or target gold are bundled here.
Run this module in an environment with the approved release and its dependencies.
"""
from __future__ import annotations

from collections import Counter
import fcntl
import importlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time

from ..arms.registry import validate_arms
from .method_names import score_names
from .provenance import filemap, filemap_sha256, sha256, verify_hashes


INTEGRITY_FIELDS = ("rejected_files", "substrate_violation", "index_errors", "record_count_anomaly", "feature_from_solution")


def _read(path):
    return json.loads(Path(path).read_text())


def _rows(path):
    return [json.loads(line) for line in Path(path).read_text().splitlines() if line.strip()]


def _unique(rows, field):
    result = {r[field]: r for r in rows}
    if len(result) != len(rows):
        raise ValueError(f"Duplicate {field} in native evidence")
    return result


def _write_new(path, value):
    with Path(path).open("x") as stream:
        json.dump(value, stream, indent=2)
        stream.write("\n")


def configure_official(config):
    """Configure explicit external installation paths; never import experiment scripts."""
    verify_hashes(config.get("frozen_input_sha256", {}))
    root = Path(config["source_root"]).resolve()
    if not (root / "req2test/cli.py").is_file() or not (root / "benchmark/r2t").is_dir():
        raise ValueError("source_root must be the installed approved Req2Test release")
    for path in reversed([root, root / "benchmark", *[Path(p) for p in config.get("dependency_paths", [])]]):
        if str(path) not in sys.path:
            sys.path.insert(0, str(path))
    os.environ["REQ2TEST_HOME"] = str(Path(config["home"]).resolve())
    loaded = importlib.import_module("req2test")
    if not Path(loaded.__file__).resolve().is_relative_to(root):
        raise ValueError("A different Req2Test installation is already imported; use a fresh process")
    return root


def prepare_plan(config, predictions, generation_records, target_ids, output_dir, *,
                 project, arm, run_id, generation_seal, verify_generation_seal,
                 workers=2, metrics="all"):
    """Freeze an external evaluator invocation after verifying the entire panel seal.

    ``verify_generation_seal`` must validate the full generation panel, not just
    this project/arm. For Z controls, pass pre-generation fixture predictions
    and records whose final maps are independently verified against inventories.
    """
    if metrics not in ("exec", "all") or type(workers) is not int or workers < 1:
        raise ValueError("Invalid arm, metric mode, or worker count")
    if arm == "Z" and metrics != "exec":
        raise ValueError("Unchanged-fixture controls use execution only")
    if not re.fullmatch(r"[A-Za-z0-9_-]+", run_id):
        raise ValueError("Use a simple unique run ID")
    protocol, _ = verify_generation_seal(generation_seal)
    if protocol.get("schema") == "mulref.campaign/2" and metrics != "exec":
        raise ValueError("Campaign v2 excludes native mutation execution")
    descriptors = {a["id"] if isinstance(a, dict) else a: a
                   for a in protocol.get("cells", protocol.get("arms", []))}
    if arm != "Z" and arm not in descriptors:
        raise ValueError("Native plan arm is absent from the frozen generation study")
    if arm != "Z" and not isinstance(descriptors[arm], dict):
        validate_arms([arm], require_baseline=False)
    if not re.fullmatch(r"[A-Za-z0-9_-]+", arm):
        raise ValueError("Use a simple arm ID")
    root = configure_official(config)
    from req2test.predictions import validate_row
    from req2test.layout import load_kit, kit_inputs
    ids = list(target_ids)
    if not ids or len(set(ids)) != len(ids) or any(not t.startswith(project + "/") for t in ids):
        raise ValueError("Target IDs must be a unique single-project panel")
    prediction_path = Path(predictions).resolve()
    submitted = _rows(prediction_path)
    if [r["instance_id"] for r in submitted] != ids:
        raise ValueError("Keep every target prediction in the prospective panel order")
    generations = _unique(list(generation_records), "instance_id")
    if set(generations) != set(ids):
        raise ValueError("Generation provenance does not match target IDs")
    provenance = []
    for row in submitted:
        tid = row["instance_id"]
        clean = validate_row(row, str(prediction_path), warn=None).to_json()
        if clean != row or row.get("view") != "th":
            raise ValueError("No prediction metadata/path rewriting is permitted; use normalized TH predictions")
        source = generations[tid]
        if arm != "Z" and source.get("arm", source.get("condition")) != arm:
            raise ValueError("Native plan mixes generation conditions")
        delta = source.get("fixture_delta", {})
        hashes = {p: __import__("hashlib").sha256(c.encode()).hexdigest() for p, c in filemap(row).items()}
        expected_hashes = {p: h for p, h in delta.get("final_file_sha256", {}).items()
                           if p not in delta.get("invalid_utf8_test_files", [])}
        if delta.get("final_file_sha256") is not None and hashes != expected_hashes:
            raise ValueError("Native prediction differs from frozen collected final bytes")
        provenance.append({"instance_id": tid, "arm": arm,
            **({k: descriptors[arm][k] for k in ("backend", "reference_policy")}
               if arm != "Z" and isinstance(descriptors[arm], dict) else {}),
            "generation_integrity_valid": bool(source["integrity_valid"]),
            "generation_infrastructure_error": bool(source["infrastructure_error"]),
            "final_filemap_sha256": filemap_sha256(row)})
    kit = load_kit(project)
    inputs = kit_inputs(kit)
    fixed, rules = {}, None
    if metrics == "all":
        from req2test.mutate import kill_sets
        fixed = kill_sets(kit, ids)
        rules = _read(inputs.mutation["rules"])
    import yaml
    directory = Path(output_dir).resolve()
    directory.mkdir(parents=True, exist_ok=False)
    frozen = directory / "predictions.frozen.jsonl"
    frozen.write_bytes(prediction_path.read_bytes())
    instances = directory / "instances.txt"
    instances.write_text("".join(t + "\n" for t in ids))
    artifacts = [frozen, instances, Path(generation_seal).resolve(), Path(kit.root) / "kit.json",
                 inputs.boundary, inputs.worker_profile, inputs.view_profile("th"), inputs.release_items,
                 inputs.prod_index, inputs.gold_run, inputs.api_profile, inputs.i_api, inputs.i_cov]
    artifacts = [p for p in artifacts if p and Path(p).is_file()]
    artifacts += [p for base in (root / "req2test", root / "benchmark/r2t") for p in sorted(base.rglob("*.py"))]
    if metrics == "all":
        artifacts += [p for p in inputs.mutation.values() if isinstance(p, Path) and p.is_file()]
    artifacts += sorted((root / "benchmark/r2t").rglob("*.php"))
    command = [config.get("python_executable", sys.executable), "-c", "from req2test.cli import main; raise SystemExit(main())",
               "evaluate", "--project", project, "--split", "eval", "--view", "th", "--metrics", metrics,
               "--workers", str(workers), "--predictions", str(frozen), "--instances", str(instances), "--run-id", run_id]
    if config.get("docker_host"):
        command += ["--docker-host", config["docker_host"]]
    plan = {"schema": "mulref.native-plan/1", "status": "frozen_before_execution", "config": config,
            "project": project, "arm": arm, "view": "th", "target_ids": ids, "run_id": run_id,
            "kit_root": str(Path(kit.root).resolve()), "kit_version": kit.meta["kit_version"],
            "workers": workers, "metrics": metrics, "command": command, "predictions": str(frozen),
            "cell": str(Path(config["home"]).resolve() / "runs" / run_id / project / "th"),
            "records": provenance, "fixed_G": {tid: sorted(set(fixed.get(tid, ()))) for tid in ids},
            "rules": rules, "boundary": yaml.safe_load(inputs.boundary.read_text()),
            "reference_paths": {"I_api": str(inputs.i_api), "I_cov": str(inputs.i_cov),
                "gold_run": str(inputs.gold_run), "production_index": str(inputs.prod_index),
                "boundary": str(inputs.boundary)},
            "artifact_hashes": {str(p): sha256(p) for p in artifacts}}
    _write_new(directory / "plan.json", plan)
    return plan


def run_plan(plan_path, *, resume=False):
    """Execute only a frozen plan. Interrupted evidence is preserved for explicit resume.

    No hard wall-clock kill is imposed on official workers: Ctrl-C goes to the
    official coordinator and its cooperative checkpoint behavior remains intact.
    Generation request/time limits are unrelated to native mutation execution.
    """
    path = Path(plan_path).resolve()
    plan = _read(path)
    verify_hashes(plan["artifact_hashes"])
    root = configure_official(plan["config"])
    from req2test.layout import load_kit
    selected_kit = load_kit(plan["project"])
    if str(Path(selected_kit.root).resolve()) != plan["kit_root"] or selected_kit.meta["kit_version"] != plan["kit_version"]:
        raise ValueError("Official CLI would select a different kit than the frozen plan")
    with (path.parent / "execution.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if (path.parent / "complete.json").exists():
            raise ValueError("A completed evaluation is immutable")
        started = list(path.parent.glob("attempt-*.started.json")) or Path(plan["cell"]).exists()
        if started and not resume:
            raise ValueError("Existing native evidence requires explicit resume after inspection")
        token = str(time.time_ns())
        receipt = {"plan_sha256": sha256(path), "resume": resume, "command": plan["command"]}
        _write_new(path.parent / f"attempt-{token}.started.json", receipt)
        env = dict(os.environ)
        env["REQ2TEST_HOME"] = str(Path(plan["config"]["home"]).resolve())
        env["PYTHONPATH"] = os.pathsep.join([str(root), str(root / "benchmark"), *plan["config"].get("dependency_paths", [])])
        started_at = time.monotonic()
        with (path.parent / f"attempt-{token}.log").open("x") as stream:
            result = subprocess.run(plan["command"], stdout=stream, stderr=subprocess.STDOUT, env=env, check=False)
        _write_new(path.parent / f"attempt-{token}.finished.json", {**receipt, "returncode": result.returncode,
            "seconds": time.monotonic() - started_at})
        verify_hashes(plan["artifact_hashes"])
        if result.returncode:
            raise RuntimeError("Official evaluator stopped; preserve evidence and inspect before resume")
        report = inspect_plan(plan)
        _write_new(path.parent / "complete.json", report)
        return report


def mutation_audit(native, expected, observed, baseline, rules, classify, done_matches):
    """Audit official pair-level kill/drop semantics; never treat absent pairs as zero."""
    tid, expected = native["instance_id"], set(expected)
    pairs = {mid: observed[(tid, mid)] for mid in expected if (tid, mid) in observed}
    verdicts, issues = {}, []
    for mid, row in pairs.items():
        try:
            verdicts[mid] = classify(row, rules)
        except ValueError:
            issues.append("unknown_mutation_outcome:" + mid)
    counts = Counter(verdicts.values())
    if native["n_gt_kills"] != len(expected):
        issues.append("fixed_G_denominator_mismatch")
    passed = bool(native["passed"])
    complete_pairs = set(pairs) == expected and len(verdicts) == len(expected)
    if passed and complete_pairs:
        expected_counts = {"n_killed": counts["kill"], "n_dropped": counts["dropped"],
            "n_scored": len(expected) - counts["dropped"],
            "n_timeout_kills": sum(verdicts[mid] == "kill" and row.get("outcome") == "timeout" for mid, row in pairs.items()),
            "n_crash_kills": sum(verdicts[mid] == "kill" and bool(row.get("crash")) for mid, row in pairs.items())}
        issues += ["raw_pair_count_mismatch:" + k for k, v in expected_counts.items() if native[k] != v]
    if not passed and any(native[k] for k in ("n_killed", "n_scored", "n_dropped", "n_timeout_kills", "n_crash_kills")):
        issues.append("failed_test_has_mutation_credit")
    complete = done_matches and ((not passed and native["mutation_status"] == "not_passed") or
        (passed and complete_pairs and ((expected and baseline.get("outcome") == "passed" and native["mutation_status"] in ("scored", "not_scorable"))
         or (not expected and native["mutation_status"] == "not_scorable"))))
    if not complete:
        issues.append("native_mutation_measurement_incomplete")
    return {"mutation_complete": complete, "mutation_count_audit_valid": not issues,
            "expected_G_pairs": len(expected), "observed_G_pairs": len(pairs),
            "missing_G_pair_ids": sorted(expected - set(pairs)) if passed else [],
            "raw_pair_verdict_counts": dict(counts), "issues": issues}


def inspect_plan(plan):
    """Validate exact submission bytes, execution integrity, and complete fixed-G evidence."""
    verify_hashes(plan["artifact_hashes"])
    configure_official(plan["config"])
    if plan["metrics"] == "all":
        from req2test.score import Rules, classify
    cell, ids = Path(plan["cell"]), set(plan["target_ids"])
    native = _unique(_rows(cell / "instances.jsonl"), "instance_id")
    execution = _unique(_rows(cell / "exec.jsonl"), "item_id")
    normalized = _unique(_rows(cell / "predictions.norm.jsonl"), "instance_id")
    submitted = _unique(_rows(plan["predictions"]), "instance_id")
    if any(set(rows) != ids for rows in (native, execution, normalized, submitted)):
        raise ValueError("Native evidence does not contain the exact prospective panel")
    for tid in ids:
        normal = {"files": [{"path": f["file_path"], "content": f["code"]} for f in normalized[tid]["produced_files"]]}
        if filemap(submitted[tid]) != filemap(normal):
            raise ValueError("Official native input differs from exact submitted output bytes")
    pairs, duplicate_pairs = {}, []
    for path in sorted((cell / "mutation").glob("*.jsonl")) if plan["metrics"] == "all" else []:
        for row in _rows(path):
            key = (row["instance_id"], row["mutant_id"])
            if key in pairs:
                duplicate_pairs.append({"instance_id": key[0], "mutant_id": key[1],
                    "same_outcome": all(pairs[key].get(k) == row.get(k) for k in ("outcome", "crash", "harness_version"))})
            pairs[key] = row  # Same sorted-file/last-record policy as official scorer.
    if any(not d["same_outcome"] for d in duplicate_pairs):
        raise ValueError("Conflicting repeated native observations require explicit review")
    baseline_path = cell / "mutation.baseline.jsonl"
    baselines = _unique(_rows(baseline_path), "instance_id") if plan["metrics"] == "all" and baseline_path.exists() else {}
    done_matches = (plan["metrics"] == "all" and _read(cell / "mutation.done.json")["exec_sha256"] == sha256(cell / "exec.jsonl"))
    rules = Rules.from_json(plan["rules"]) if plan["metrics"] == "all" else None
    records, issues = [], []
    for original in plan["records"]:
        tid = original["instance_id"]
        row, ex = native[tid], execution[tid]
        execution_valid = not any(ex.get(k) for k in INTEGRITY_FIELDS)
        measured = not original["generation_infrastructure_error"] and row["outcome"] != "infrastructure_excluded"
        audit = mutation_audit(row, plan["fixed_G"][tid], pairs, baselines.get(tid, {}), rules, classify, done_matches) if plan["metrics"] == "all" else None
        if audit:
            issues.extend({"instance_id": tid, "issue": issue} for issue in audit["issues"])
        if not measured:
            issues.append({"instance_id": tid, "issue": "infrastructure_unmeasured"})
        records.append({**original, "native": row, "native_execution_integrity_valid": execution_valid,
            "metrics": plan["metrics"], "mutation_measured": plan["metrics"] == "all",
            "infrastructure_measured": measured, "mutation_audit": audit,
            "integrity_gated_execution_passed": bool(row["passed"] and measured and execution_valid and original["generation_integrity_valid"])})
    paths = [p for p in cell.iterdir() if p.is_file() and p.suffix in (".json", ".jsonl")]
    if plan["metrics"] == "all":
        paths += sorted((cell / "mutation").glob("*.jsonl"))
    return {"status": "complete" if not issues else "review_required", "records": records,
            "issues": issues, "duplicate_pair_records": duplicate_pairs,
            "artifact_hashes": {str(p): sha256(p) for p in paths}}


def extract_official_metrics(plan, complete, *, api_population, coverage_population,
                             gold_run, production_index, boundary):
    """Read official direct-call and behavior measurements after verified completion.

    Population sets and gold/index/boundary paths come from the installed kit.
    These evaluator-only inputs must never be mounted into agent workspaces.
    """
    if complete["status"] != "complete" or complete["issues"]:
        raise ValueError("Native execution and mutation audit must be complete first")
    verify_hashes(plan["artifact_hashes"])
    verify_hashes(complete["artifact_hashes"])
    configure_official(plan["config"])
    if set(api_population) != set(_read(plan["reference_paths"]["I_api"])) or set(coverage_population) != set(_read(plan["reference_paths"]["I_cov"])):
        raise ValueError("Metric populations differ from the frozen official eligibility sets")
    from req2test.layout import open_text
    for supplied, key in ((gold_run, "gold_run"), (production_index, "production_index"), (boundary, "boundary")):
        source = Path(plan["reference_paths"][key])
        if source.suffix == ".zst":
            import hashlib
            digest = hashlib.sha256()
            with open_text(source) as stream:
                for block in iter(lambda: stream.read(1 << 20), ""):
                    digest.update(block.encode("utf-8"))
            expected_digest = digest.hexdigest()
        else:
            expected_digest = sha256(source)
        if sha256(supplied) != expected_digest:
            raise ValueError("Supplied behavior reference differs from the frozen kit source")
    from r2t.bench import metrics as official
    from r2t.core.boundary import load_boundary
    cell = Path(plan["cell"])
    runs = official.read_runs(str(cell / "exec.jsonl"))
    gold = official.read_runs(str(gold_run))
    index = official.load_prod_index(str(production_index))
    bound = load_boundary(str(boundary))
    behaviour = _read(cell / "behaviour.json")
    records = []
    for gate in complete["records"]:
        tid = gate["instance_id"]
        gr, cr = official.direct_methods(gold[tid], bound, index), official.direct_methods(runs[tid], bound, index)
        names = lambda items: {identity[-1].split(":", 1)[0] for identity in items}
        def dynamic_score(g, c):
            adapted = score_names(g, c)
            if g and c is not None:
                adapted.update(official.api_call_similarity(g, c))
            return adapted
        qualified = dynamic_score(gr[0], cr[0] if cr is not None else None) if gr is not None else {
            "precision": None, "recall": None, "f1": None, "state": "gold_record_unavailable"}
        projected = dynamic_score(names(gr[0]), names(cr[0]) if cr is not None else None) if gr is not None else dict(qualified)
        eligible = tid in api_population
        if bool(behaviour[tid]["in_I_api"]) != eligible or bool(behaviour[tid]["in_I_cov"]) != (tid in coverage_population):
            raise ValueError("Native behavior eligibility disagrees with the frozen population")
        if gate["native"]["passed"] and gate["native"]["behaviour_status"] != "measured":
            raise ValueError("Passing output lacks a complete behavior measurement")
        if gate["native"]["passed"] and tid in coverage_population and gate["native"].get("coverage_j") is None:
            raise ValueError("Coverage-eligible passing output lacks a coverage measurement")
        if eligible and gate["native"]["passed"]:
            for key in ("precision", "recall", "f1"):
                if qualified[key] is None or abs(qualified[key] - behaviour[tid]["api_" + key]) > 1e-12:
                    raise ValueError("Official direct-call score disagrees with native behaviour score")
        fixed = {}
        for name, score in (("qualified_production_identity", qualified), ("production_name_projection", projected)):
            fixed[name] = {key: score[key] if gate["integrity_gated_execution_passed"] else 0.0
                           for key in ("precision", "recall", "f1")} if eligible else None
        records.append({**gate, "behaviour": behaviour[tid], "gold_in_api_population": eligible,
            "gold_in_coverage_population": tid in coverage_population,
            "raw_dynamic_qualified_production_identity": qualified,
            "raw_dynamic_production_name_projection": projected,
            "fixed_api_population_integrity_gated": fixed,
            "source": {"cell": str(cell)}})
    return {"status": "complete", "records": records, "issues": [],
            "sources_sha256": {**complete["artifact_hashes"], **{str(p): sha256(p) for p in (gold_run, production_index, boundary)}}}
