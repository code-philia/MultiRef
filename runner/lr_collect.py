#!/usr/bin/env python3
"""lr_collect.py - join the lanes' results with the native plans' records into per_attempt.csv
(the columns are listed below).

    python3 -I -B lr_collect.py --study <study dir> [--final] [--out-dir DIR]

One row per ATTEMPT = per (job, lane): normally one per job of bank/jobs.json (registered target order, arms in
registration order); a job that a registered make-up pass re-ran in a fresh lane has one row per lane (the faulted
or unattempted original and the make-up), which the analysis script's make-up register then resolves. A job no lane holds gets
one `unattempted` row in its planned lane.
  status      completed | infrastructure_fault | unattempted      (result.json / lane ledger)
  attempted   1 for completed and infrastructure_fault
  pass        the official integrity_gated_execution_passed as 1/0, EMPTY when not measured
              (native.py:285-288; measured = infrastructure_measured is True and the flag is a bool)
  execution_measured, zero_test_delta, capped (requests >= 60), requests, prompt_tokens, completion_tokens,
  total_tokens (= prompt + completion), seconds (generation_seconds), cached_fee_usd_estimate,
  initial_packet_bytes   - from result.json "usage" (= runtime/accounting.py:27-49 receipt_totals) and attempt.json
  feature_family = <project>|<feature file>
All booleans are 1/0 and an unknown value is an empty cell. As in campaign_analysis.normalize_campaign_record,
the six billing fields are left empty when a receipt is unknown or faulted (never a zero).

Also written next to it: per_attempt.meta.json (counts, warnings, problems, input hashes) and z_controls.csv
(the unchanged-fixture control of every registered target). Nothing here prints pass/fail figures.
Exit code: 0 ok, 2 problems (or, with --final, an unfinished study: then the table is written as
per_attempt.rejected.csv and per_attempt.csv is left alone), 1 usage/configuration error.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
from pathlib import Path
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import lr_eval  # noqa: E402  (sibling module: Study, find_attempts, scan_plans, json helpers)
from lr_eval import (CONTROL_ARM, LeanError, Study, choose_attempt, gather_attempts, read_json,  # noqa: E402
                     read_json_if, scan_plans, sha256_file)

TOOL_SHA256 = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()  # of the code that was loaded
COLUMNS = ["instance_id", "project", "feature_family", "arm", "kind", "reference_policy", "lane", "job", "status",
           "attempted", "execution_measured", "pass", "zero_test_delta", "capped", "requests", "prompt_tokens",
           "completion_tokens", "total_tokens", "seconds", "cached_fee_usd_estimate", "initial_packet_bytes"]
Z_COLUMNS = ["instance_id", "project", "z_pass", "z_measured", "z_outcome", "z_execution_integrity_valid"]
CAP_REQUESTS = 60


def cell(value):
    """CSV text of a value: booleans as 1/0, None as empty, floats by repr (the shortest round-trip form)."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, float):
        return repr(value)
    return str(value)


def filemap_sha256(prediction) -> str:
    """evaluation/provenance.py:filemap_sha256 (same bytes; asserted equal in the replay check)."""
    files = {}
    for entry in prediction["files"]:
        if entry["path"] in files:
            raise ValueError("Duplicate path in prediction")
        files[entry["path"]] = entry["content"]
    raw = json.dumps(files, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(raw.encode()).hexdigest()


def batch_number(batch: str) -> int:
    match = re.fullmatch(r"b(\d+)", batch)
    return int(match.group(1)) if match else 0


def load_native(study: Study):
    """({(instance, arm): (plan name, record)}, {instance: control record}, {plan name: info}, problems)."""
    chosen, controls, used, problems = {}, {}, {}, []
    plans = scan_plans(study.root / "eval")
    order = sorted(plans.values(), key=lambda i: (i["project"], i["arm"], batch_number(i["batch"]), i["name"]))
    for info in order:
        if info["state"] not in ("complete", "review_required"):
            continue
        complete = read_json_if(info["dir"] / "complete.json")
        if complete is None:
            problems.append("complete.json of %s is unreadable (still being written?)" % info["name"])
            continue
        used[info["name"]] = {"state": info["state"], "complete_sha256": sha256_file(info["dir"] / "complete.json"),
                              "records": len(complete["records"]), "issues": len(complete.get("issues") or [])}
        for record in complete["records"]:
            tid = record["instance_id"]
            if record.get("arm") != info["arm"]:
                problems.append("record arm %r differs from plan arm %r in %s" % (record.get("arm"), info["arm"],
                                                                              info["name"]))
                continue
            if info["arm"] == CONTROL_ARM:
                controls[tid] = record
                continue
            key = (tid, info["arm"])
            measured = record.get("infrastructure_measured") is True
            if key in chosen:
                previous_measured = chosen[key][1].get("infrastructure_measured") is True
                if previous_measured and not measured:
                    continue  # an earlier measured record is never replaced by an unmeasured one
            chosen[key] = (info["name"], record)
    return chosen, controls, used, problems


def request_cap(study: Study) -> int:
    """The cap of the `capped` column: plan.analysis.cap_requests, else 60."""
    return int((study.plan.get("analysis") or {}).get("cap_requests", CAP_REQUESTS))


def build_row(study: Study, job: dict, attempt: dict, found, problems: list, warnings: list, cap: int = CAP_REQUESTS) -> dict:
    tid, arm = job["target"], job["arm"]
    row = {name: "" for name in COLUMNS}
    status = attempt["status"]
    if status == "in_progress":
        warnings.append("job %s is still in progress (counted as unattempted)" % job["job"])
        status = "unattempted"
    row.update(instance_id=tid, project=study.project_of(tid), feature_family=study.feature_family(tid), arm=arm,
               kind=job.get("kind", ""), job=job["job"], status=status,
               reference_policy=job.get("reference_policy") or study.arms[arm].get("reference_policy", ""),
               lane=attempt["lane"] if attempt["lane"] is not None else str(job.get("lane", "")))
    row["attempted"] = cell(status in ("completed", "infrastructure_fault"))
    result, meta = attempt["result"], attempt["attempt"] or {}
    row["execution_measured"] = "0"
    if result is not None:
        usage = result.get("usage") or {}
        known = not usage.get("unknown_or_fault_receipts", 0) and "requests" in usage
        row["seconds"] = cell(result.get("generation_seconds"))
        packet = result.get("initial_packet_bytes", meta.get("initial_packet_bytes"))
        row["initial_packet_bytes"] = cell(packet)
        row["zero_test_delta"] = cell((result.get("fixture_delta") or {}).get("zero_test_delta"))
        if known:
            requests = usage["requests"]
            row["requests"] = cell(requests)
            row["prompt_tokens"] = cell(usage["prompt_tokens"])
            row["completion_tokens"] = cell(usage["completion_tokens"])
            row["total_tokens"] = cell(usage["prompt_tokens"] + usage["completion_tokens"])
            row["cached_fee_usd_estimate"] = cell(usage["cached_fee_usd_estimate"])
            row["capped"] = cell(requests >= cap)
    elif meta:
        row["initial_packet_bytes"] = cell(meta.get("initial_packet_bytes"))
    if found is None:
        return row
    plan_name, record = found
    prediction = read_json(attempt["dir"] / "prediction.json")
    if record.get("final_filemap_sha256") != filemap_sha256(prediction):
        problems.append("native record does not belong to the stored prediction: %s (%s)" % (job["job"], plan_name))
        return row
    if (record.get("generation_integrity_valid") is not bool(result.get("integrity_valid"))
            or record.get("generation_infrastructure_error") is not False):
        problems.append("generation flags of the native record differ from result.json: " + job["job"])
        return row
    passed = record.get("integrity_gated_execution_passed")
    measured = record.get("infrastructure_measured") is True and isinstance(passed, bool)
    row["execution_measured"] = cell(measured)
    row["pass"] = cell(passed) if measured else ""
    return row


def collect(study: Study, *, final: bool = False):
    gathered = gather_attempts(study)
    chosen, controls, used, problems = load_native(study)
    cap = request_cap(study)
    warnings = []
    rows = []
    jobs = sorted(study.jobs, key=lambda j: (study.order[j["target"]], study.arm_order[j["arm"]]))
    for job in jobs:
        options = gathered[job["job"]]
        if sum(1 for o in options if o["status"] == "completed") > 1:
            raise LeanError("job %s completed in several lanes: %s" % (job["job"], [o["lane"] for o in options]))
        if not options:
            options = [choose_attempt(job, [])]
        found = chosen.get((job["target"], job["arm"]))
        for option in options:
            rows.append(build_row(study, job, option, found if option["status"] == "completed" else None,
                                  problems, warnings, cap))
    completed_cells = {(r["instance_id"], r["arm"]) for r in rows if r["status"] == "completed"}
    for key in sorted(set(chosen) - completed_cells):
        problems.append("native record without a completed attempt: %s / %s (%s)" % (key + (chosen[key][0],)))
    by_status = {}
    for row in rows:
        by_status[row["status"]] = by_status.get(row["status"], 0) + 1
    unevaluated = [r["job"] for r in rows if r["status"] == "completed"
                   and (r["instance_id"], r["arm"]) not in chosen]
    if unevaluated:
        warnings.append("%d completed attempt(s) have no native record yet" % len(unevaluated))
    plans = scan_plans(study.root / "eval")
    unfinished = sorted(n for n, i in plans.items() if i["state"] not in ("complete", "review_required"))
    if unfinished:
        warnings.append("plans not finished: " + ", ".join(unfinished))
    in_progress = sorted(name for name, options in gathered.items() if any(o["status"] == "in_progress" for o in options))
    if final:
        if in_progress:
            problems.append("jobs still in progress: %d" % len(in_progress))
        if unevaluated:
            problems.append("--final: %d completed attempt(s) without a native record" % len(unevaluated))
        if unfinished:
            problems.append("--final: unfinished plans: " + ", ".join(unfinished))
    index = read_json_if(study.root / "eval" / "index.json") or {}
    evaluation = {key: index.get(key) for key in ("tool", "config", "bank", "snapshot", "environment", "workers",
                                                  "parallel_plans", "verification")}
    if evaluation["verification"]:
        evaluation["verification"] = {k: evaluation["verification"].get(k) for k in ("at", "ok", "checked")}
    verification = index.get("verification")
    if verification is None:
        warnings.append("eval/index.json has no verification record (run lr_eval.py --verify)")
    elif not verification.get("ok"):
        problems.append("lr_eval could not authenticate the finished plans: " + ", ".join(
            sorted(n for n, r in (verification.get("plans") or {}).items() if not r.get("ok"))))
    if (index.get("environment") or {}).get("credential_like_variables_present_now"):
        problems.append("lr_eval ran with credential-like variables in its environment: "
                        + ", ".join(index["environment"]["credential_like_variables_present_now"]))
    z_rows = []
    for task in study.tasks:
        tid = task["instance_id"]
        record = controls.get(tid)
        if record is None:
            continue
        measured = record.get("infrastructure_measured") is True and isinstance(
            record.get("integrity_gated_execution_passed"), bool)
        z_rows.append({"instance_id": tid, "project": study.project_of(tid),
                       "z_pass": cell(record["integrity_gated_execution_passed"]) if measured else "",
                       "z_measured": cell(measured), "z_outcome": record["native"].get("outcome", ""),
                       "z_execution_integrity_valid": cell(record.get("native_execution_integrity_valid"))})
    missing_z = [p for p in study.projects if any(
        study.project_of(t["instance_id"]) == p and t["instance_id"] not in controls for t in study.tasks)]
    if missing_z and study.evaluation.get("z_controls", True):
        warnings.append("unchanged-fixture control incomplete for: " + ", ".join(missing_z))
        if final:
            problems.append("--final: unchanged-fixture control incomplete for: " + ", ".join(missing_z))
    meta = {"schema": "lean-per-attempt-meta/1", "study_id": study.study_id,
            "tool": {"lr_collect.py": TOOL_SHA256, "lr_eval.py": lr_eval.TOOL_SHA256},
            "evaluation": evaluation, "cap_requests": cap, "rows": len(rows),
            "rows_by_status": by_status, "completed_without_native_record": len(unevaluated),
            "plans_used": used, "plans_unfinished": unfinished, "warnings": warnings, "problems": problems,
            "final": final, "inputs": {"jobs_sha256": sha256_file(study.root / "bank" / "jobs.json"),
                                       "targets_sha256": sha256_file(study.root / "bank" / "targets.json")}}
    return rows, z_rows, meta


def write_csv(path: Path, columns, rows) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp-%d" % os.getpid())
    with open(temporary, "w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=columns, lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)
    return sha256_file(path)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Join lane results and native records into per_attempt.csv.")
    parser.add_argument("--study", required=True)
    parser.add_argument("--out-dir", default=None, help="default: the study directory")
    parser.add_argument("--final", action="store_true",
                        help="the study is finished: unevaluated or in-progress attempts are problems")
    args = parser.parse_args(argv)
    try:
        study = Study(args.study)
        rows, z_rows, meta = collect(study, final=args.final)
    except LeanError as error:
        print("error: %s" % error, file=sys.stderr)
        return 1
    out = Path(args.out_dir) if args.out_dir else study.root
    # a --final collection with problems must never look like the finished table: it is written beside it
    name = "per_attempt.rejected.csv" if (args.final and meta["problems"]) else "per_attempt.csv"
    meta["per_attempt_file"] = name
    meta["per_attempt_sha256"] = write_csv(out / name, COLUMNS, rows)
    meta["z_controls_sha256"] = write_csv(out / "z_controls.csv", Z_COLUMNS, z_rows)
    lr_eval.write_json_atomic(out / "per_attempt.meta.json", meta)
    print(json.dumps({"rows": meta["rows"], "rows_by_status": meta["rows_by_status"],
                      "completed_without_native_record": meta["completed_without_native_record"],
                      "warnings": meta["warnings"], "problems": meta["problems"]}, indent=2))
    return 2 if meta["problems"] else 0


if __name__ == "__main__":
    sys.exit(main())
