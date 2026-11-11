#!/usr/bin/env python3
"""lr_check.py: mechanical comparability and integrity checks for lean studies.

Everything here is READ-ONLY (the only thing written is the `lr_pin_probe` directory that `opencode --version` fills inside the
scratch directory you pass to the pins check).  Registries and ledgers are parsed as plain JSON; this module never constructs
ParentFundingRegistry or CampaignLedger (their constructors take locks and write evidence), and never opens a lock file.
Standard library only; the runtime snapshot (the runtime package) is imported lazily for the receipt re-parse (canonical_request,
usage_from_receipt, responses_usage), exactly the functions the stage driver uses (run_temporal_stage.py:261-325).

Checks:
    check_pins(scratch_dir)                          runtime pins, snapshot inventory, limits, provider (via lr_bank.verify_pins)
    check_run_prompts(study_dir, lane_root)          every finished attempt of a lane: prompt.txt == rebuilt prompt, attempt.json bound to the bank
    first_request_hashes(run_dir) / compare_first_requests(new_run, ref_run)      first request of an attempt (client_request.raw & co)
    reconcile_lane / reconcile_lanes                 ledger vs registry (+ receipts) per lane, read-only
    verify_run_receipts / sample_receipts            receipt re-parse of sampled attempts
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
import sys
import tarfile
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import lr_bank  # noqa: E402
import lr_paths  # noqa: E402
from lr_bank import BankError, digest, sha_file  # noqa: E402

FIRST_REQUEST_FILES = ("client_request.raw", "client_request.json", "request.json")
FINAL = {"completed", "infrastructure_fault"}
TARIFF_NANO = {"cache_miss": 300, "cache_hit": 6, "output": 1200}


def _json(path):
    return json.loads(Path(path).read_bytes().decode("utf-8"))


def _enc(value) -> bytes:
    """campaign_funding._encoded: the bytes whose sha256 the registry stores for ledger job records."""
    return (json.dumps(value, sort_keys=True, indent=2, allow_nan=False) + "\n").encode()


def _usage_cost(usage, cached=True) -> int:
    """campaign_budget.usage_cost in nanodollars."""
    inputs, outputs = usage["prompt_tokens"], usage["completion_tokens"]
    hits = usage.get("prompt_cache_hit_tokens", 0) if cached else 0
    return (inputs - hits) * TARIFF_NANO["cache_miss"] + hits * TARIFF_NANO["cache_hit"] + outputs * TARIFF_NANO["output"]


# ----------------------------------------------------------------------------------------------------------------------
# 1. pins
# ----------------------------------------------------------------------------------------------------------------------
def check_pins(scratch_dir, *, probe_version=True, import_check=False, pins=None) -> dict:
    """Non-raising wrapper of lr_bank.verify_pins: {"ok", "problems", "report"}."""
    try:
        report = lr_bank.verify_pins(pins, scratch_dir=scratch_dir, probe_version=probe_version, import_check=import_check)
        return {"ok": True, "problems": [], "report": report}
    except lr_bank.PinError as error:
        return {"ok": False, "problems": [str(error)], "report": None}


# ----------------------------------------------------------------------------------------------------------------------
# 2. prompt rebuild
# ----------------------------------------------------------------------------------------------------------------------
def rebuild_prompt(base_prompt: bytes, packet: bytes = b"", guidance: str = "") -> bytes:
    """campaign.py:527-530: prompt_file + "\\n" + common_guidance + "\\n\\n" + packet (bytes)."""
    return base_prompt + b"\n" + guidance.encode("utf-8") + b"\n\n" + packet


def check_run_prompts(study_dir, lane_root) -> dict:
    """Every attempt directory under lane_root/runs: prompt.txt == rebuilt prompt (from the lane's own materialised files)
    and attempt.json agrees with the bank (target, arm, policy, packet sha/bytes, source inventory, protocol sha)."""
    bank = lr_bank._bank_fast(study_dir)
    lane = Path(lane_root)
    protocol_sha = sha_file(lane / "protocol.json") if (lane / "protocol.json").is_file() else None
    out = {"n_runs": 0, "ok_runs": 0, "problems": []}
    runs = lane / "runs"
    for run in sorted(runs.iterdir()) if runs.is_dir() else []:
        if not (run / "prompt.txt").is_file():
            continue
        out["n_runs"] += 1
        problems = []
        job = bank["jobs_by_name"].get(run.name)
        if job is None:
            out["problems"].append({"run": run.name, "problem": "not a job of this bank"})
            continue
        task, cell = lr_bank.task_for_job(study_dir, job)
        expected = lr_bank.expected_prompt(study_dir, job, lane_root=lane)
        if (run / "prompt.txt").read_bytes() != expected.encode("utf-8"):
            problems.append("prompt.txt differs from the rebuilt prompt")
        attempt = _json(run / "attempt.json") if (run / "attempt.json").is_file() else None
        if attempt is None:
            problems.append("attempt.json missing")
        else:
            packet = (lane / task["packet"]).read_bytes() if cell["reference_policy"] == "multiref" else b""
            want = {"instance_id": task["instance_id"], "condition": cell["id"], "backend": "opencode",
                    "reference_policy": cell["reference_policy"], "phase": "main", "project": task["project"],
                    "initial_packet_sha256": digest(packet), "initial_packet_bytes": len(packet),
                    "source_inventory_sha256": digest(json.dumps(task["source_inventory"], sort_keys=True))}
            if protocol_sha is not None:
                want["protocol_sha256"] = protocol_sha
            for key, value in want.items():
                if attempt.get(key) != value:
                    problems.append("attempt.json %s differs" % key)
            if cell["reference_policy"] == "multiref" and digest(packet) != task["packet_sha256"]:
                problems.append("lane packet differs from the bank packet sha")
        if problems:
            out["problems"].append({"run": run.name, "problems": problems})
        else:
            out["ok_runs"] += 1
    out["ok"] = out["n_runs"] == out["ok_runs"]
    return out


# ----------------------------------------------------------------------------------------------------------------------
# 3. first request
# ----------------------------------------------------------------------------------------------------------------------
def first_request_hashes(run_dir) -> dict:
    """sha256 of provider/0001/{client_request.raw, client_request.json, request.json} of one attempt directory.
    Physical files win; otherwise provider_payloads.manifest.json (archived attempts).  Missing -> None."""
    run = Path(run_dir)
    manifest = None
    result = {"source": None}
    for name in FIRST_REQUEST_FILES:
        physical = run / "provider" / "0001" / name
        if physical.is_file():
            result[name] = sha_file(physical)
            result["source"] = result["source"] or "files"
            continue
        if manifest is None:
            path = run / "provider_payloads.manifest.json"
            manifest = {r["path"]: r for r in _json(path)["files"]} if path.is_file() else {}
        row = manifest.get("provider/0001/" + name)
        result[name] = row["sha256"] if row else None
        if row:
            result["source"] = "manifest" if result["source"] in (None, "manifest") else "mixed"
    return result


def compare_first_requests(new_run, ref_run) -> dict:
    new, ref = first_request_hashes(new_run), first_request_hashes(ref_run)
    equal = {name: (new[name] is not None and new[name] == ref[name]) for name in FIRST_REQUEST_FILES}
    available = all(new[n] is not None and ref[n] is not None for n in FIRST_REQUEST_FILES)
    return {"available": available, "equal": equal, "all_equal": available and all(equal.values()),
            "new": new, "ref": ref}


# ----------------------------------------------------------------------------------------------------------------------
# 4. ledger vs registry
# ----------------------------------------------------------------------------------------------------------------------
def registry_state(registry_path) -> dict:
    """The registry as plain JSON (no class, no lock file, no write)."""
    state = _json(registry_path)
    if state.get("schema") != "mulref.parent-funding/1":
        raise BankError("not a parent funding registry: %s" % registry_path)
    return state


def registry_totals(state) -> dict:
    """campaign_funding._totals on raw JSON (the imported legacy ledger counts too)."""
    imported = state["legacy"]["summary"]
    allowance = state["limits"]["attempt_uncached_nanodollars"]
    spent, reserve, unreconciled = imported["known_spent_nanodollars"], imported["retained_reservation_nanodollars"], 0
    for study in state["studies"].values():
        for block in study["blocks"].values():
            if block["status"] == "settled":
                known = block["settlement"]["known_spent_nanodollars"]
                held = block["settlement"]["retained_reservation_nanodollars"]
            else:
                known, held, unreconciled = 0, 4 * allowance, unreconciled + 1
            spent, reserve = spent + known, reserve + held
    return {"known_spent_nanodollars": spent, "reserved_nanodollars": reserve,
            "committed_plus_reserved_nanodollars": spent + reserve, "unreconciled_blocks": unreconciled,
            "remaining_authorization_nanodollars": state["limits"]["campaign_nanodollars"] - spent - reserve}


def _receipts_of(run_dir):
    paths = sorted((Path(run_dir) / "provider").glob("*/receipt.json"))
    return [(p.parent.name, _json(p)) for p in paths]


def reconcile_lane(state, namespace, lane_dir, *, deep=False, expect_settled=False, check_receipts=True) -> dict:
    """One lane (a directory with protocol.json and campaign_budget.json) against the registry snapshot `state`.

    Checks: the study is registered with this ledger path and protocol sha256; funded blocks == ledger blocks (jobs, phase);
    every ledger job belongs to a funded block; settled blocks: evidence file sha256, identity, known-spent and retained
    amounts equal the ledger's four jobs, ledger_jobs_sha256 equal, result.json sha256 equal; per job: the receipts on disk sum
    to the ledger's spent/uncached/token counts and their wire equals the funded wire.  deep=True also re-hashes every file
    named in each settlement.  expect_settled=True turns unsettled blocks into problems.  check_receipts=False skips the
    per-receipt sums (faster; the settlement evidence and ledger amounts are still compared)."""
    lane = Path(os.path.abspath(lane_dir))
    problems = []
    info = {"namespace": namespace, "lane": str(lane)}
    study = state["studies"].get(namespace)
    if study is None:
        return {**info, "ok": False, "problems": ["namespace not registered in the registry"]}
    ledger_path, protocol_path = lane / "campaign_budget.json", lane / "protocol.json"
    ledger = _json(ledger_path)
    if study["ledger_path"] != str(ledger_path):
        problems.append("registered ledger_path %s differs from %s" % (study["ledger_path"], ledger_path))
    if protocol_path.is_file() and study["protocol_sha256"] != sha_file(protocol_path):
        problems.append("registered protocol_sha256 differs from protocol.json")
    if study["model"] != "deepseek-flash":
        problems.append("registered model differs")
    allowance = state["limits"]["attempt_uncached_nanodollars"]
    if ledger["limits"]["attempt_uncached_nanodollars"] != allowance:
        problems.append("ledger attempt allowance differs from the registry's")
    funded_jobs = {name for block in study["blocks"].values() for name in block["jobs"]}
    if set(ledger["jobs"]) - funded_jobs:
        problems.append("ledger jobs without funding: %s" % sorted(set(ledger["jobs"]) - funded_jobs)[:3])
    if set(ledger["blocks"]) - set(study["blocks"]):
        problems.append("ledger blocks without funding: %s" % sorted(set(ledger["blocks"]) - set(study["blocks"]))[:3])
    status_counts = {}
    for job in ledger["jobs"].values():
        status_counts[job["status"]] = status_counts.get(job["status"], 0) + 1
    block_counts = {"reserved": 0, "claimed": 0, "settled": 0}
    settled_known = settled_held = receipts_cost = receipts_requests = 0
    job_spent_sum = sum(job["spent_nanodollars"] for job in ledger["jobs"].values())
    if ledger["spent_nanodollars"] != job_spent_sum:
        problems.append("ledger spent_nanodollars differs from the sum of its jobs")
    for block_id, block in study["blocks"].items():
        block_counts[block["status"]] += 1
        local = ledger["blocks"].get(block_id)
        if local is not None and (local["jobs"] != block["jobs"] or local["phase"] != block["phase"]):
            problems.append("block %s: funded and local identity differ" % block_id)
        if block["status"] == "reserved" and local is not None and expect_settled:
            problems.append("block %s is admitted locally but still only reserved (claim missing)" % block_id)
        if block["status"] != "settled":
            if expect_settled:
                problems.append("block %s is %s, not settled" % (block_id, block["status"]))
            continue
        ev = block["settlement"]
        raw = Path(ev["path"]).read_bytes() if Path(ev["path"]).is_file() else None
        if raw is None or hashlib.sha256(raw).hexdigest() != ev["sha256"]:
            problems.append("block %s: settlement evidence missing or changed" % block_id)
            continue
        saved = json.loads(raw)
        if (saved["namespace"], saved["block_id"], saved["jobs"], saved["phase"], saved["protocol_sha256"], saved["ledger_path"]) != \
                (namespace, block_id, block["jobs"], block["phase"], study["protocol_sha256"], study["ledger_path"]):
            problems.append("block %s: settlement identity differs" % block_id)
        jobs = {name: ledger["jobs"].get(name) for name in block["jobs"]}
        if any(job is None for job in jobs.values()):
            problems.append("block %s: a settled job is missing from the ledger" % block_id)
            continue
        if digest(_enc(jobs)) != saved["ledger_jobs_sha256"]:
            problems.append("block %s: ledger jobs changed since settlement" % block_id)
        known = sum(job["spent_nanodollars"] for job in jobs.values())
        held = sum(job["remaining_reservation_nanodollars"] for job in jobs.values())
        if known != ev["known_spent_nanodollars"] or held != ev["retained_reservation_nanodollars"] \
                or known != saved["known_spent_nanodollars"] or held != saved["retained_reservation_nanodollars"]:
            problems.append("block %s: settled amounts differ from the ledger (%d/%d vs %d/%d)" % (
                block_id, ev["known_spent_nanodollars"], ev["retained_reservation_nanodollars"], known, held))
        settled_known += ev["known_spent_nanodollars"]
        settled_held += ev["retained_reservation_nanodollars"]
        for name, job in jobs.items():
            if job["status"] not in FINAL:
                problems.append("job %s of a settled block is %s" % (name, job["status"]))
            result = lane / "runs" / name / "result.json"
            if not result.is_file() or sha_file(result) != job.get("result_sha256"):
                problems.append("job %s: result.json missing or differs from the ledger" % name)
            if not check_receipts:
                continue
            receipts = _receipts_of(lane / "runs" / name)
            cost = uncached = prompt = completion = 0
            for number, (dirname, receipt) in enumerate(receipts, 1):
                if dirname != "%04d" % number or receipt.get("request_number") != number:
                    problems.append("job %s: receipt sequence broken at %s" % (name, dirname))
                    break
                if receipt.get("wire") != block["wires"][name]:
                    problems.append("job %s: receipt wire differs from the funded wire" % name)
                if receipt.get("state") == "complete":
                    usage = receipt["usage"]
                    cost += _usage_cost(usage)
                    uncached += _usage_cost(usage, cached=False)
                    prompt += usage["prompt_tokens"]
                    completion += usage["completion_tokens"]
            receipts_requests += len(receipts)
            receipts_cost += cost
            if (len(receipts), cost, uncached, prompt, completion) != (
                    job["requests"], job["spent_nanodollars"], job["uncached_nanodollars"], job["prompt_tokens"], job["completion_tokens"]):
                problems.append("job %s: receipts on disk do not add up to the ledger (%d requests, %d nano vs %d, %d)" % (
                    name, len(receipts), cost, job["requests"], job["spent_nanodollars"]))
        if deep:
            for path, expected in saved["files_sha256"].items():
                if not Path(path).is_file() or sha_file(path) != expected:
                    problems.append("block %s: settled evidence file changed: %s" % (block_id, path))
    unsettled_cost = sum(1 for b in study["blocks"].values() if b["status"] != "settled")
    return {**info, "ok": not problems, "problems": problems, "ledger_sha256": sha_file(ledger_path),
            "blocks": {"funded": len(study["blocks"]), "ledger": len(ledger["blocks"]), **block_counts},
            "jobs": status_counts, "ledger_fault": ledger.get("fault"),
            "ledger_spent_nanodollars": ledger["spent_nanodollars"], "ledger_job_spent_sum": job_spent_sum,
            "registry_settled_known_nanodollars": settled_known, "registry_settled_retained_nanodollars": settled_held,
            "receipts_cost_nanodollars": receipts_cost, "receipts_requests": receipts_requests,
            "unsettled_blocks": unsettled_cost}


def lane_dirs_of(study_dir):
    """<study>/lanes/*/frozen directories that hold a ledger."""
    base = Path(study_dir) / "lanes"
    return sorted(p / "frozen" for p in base.iterdir() if (p / "frozen" / "campaign_budget.json").is_file()) if base.is_dir() else []


def reconcile_lanes(registry_path, lane_dirs, *, deep=False, expect_settled=False, include_totals=False, baseline_totals=None,
                    check_receipts=True) -> dict:
    """Reconcile several lanes with one registry snapshot.  The namespace of a lane is read from its protocol.json
    (parent_funding.namespace).  include_totals adds the registry totals; baseline_totals (a dict from an earlier
    registry_totals) then checks that the registry's known spend moved by exactly the lanes' settled spend."""
    state = registry_state(registry_path)
    lanes, problems = [], []
    settled_total = 0
    for lane_dir in lane_dirs:
        try:
            namespace = _json(Path(lane_dir) / "protocol.json")["parent_funding"]["namespace"]
            result = reconcile_lane(state, namespace, lane_dir, deep=deep, expect_settled=expect_settled, check_receipts=check_receipts)
        except (OSError, ValueError, KeyError) as error:
            result = {"lane": str(lane_dir), "ok": False, "problems": ["cannot reconcile %s: %s: %s" % (lane_dir, type(error).__name__, error)]}
            namespace = "?"
        lanes.append(result)
        problems += ["%s: %s" % (namespace, p) for p in result["problems"]]
        settled_total += result.get("registry_settled_known_nanodollars", 0)
    out = {"ok": not problems, "problems": problems, "lanes": lanes, "settled_known_nanodollars": settled_total}
    if include_totals:
        out["registry_totals"] = registry_totals(state)
        if baseline_totals is not None:
            moved = out["registry_totals"]["known_spent_nanodollars"] - baseline_totals["known_spent_nanodollars"]
            out["registry_known_moved_nanodollars"] = moved
            if moved != settled_total:
                out["ok"] = False
                out["problems"].append("registry known spend moved by %d, the lanes settled %d" % (moved, settled_total))
    return out


# ----------------------------------------------------------------------------------------------------------------------
# 5. receipt re-parse (run_temporal_stage.py:261-325)
# ----------------------------------------------------------------------------------------------------------------------
def _snapshot_functions():
    pins = lr_bank.load_pins()
    sys.dont_write_bytecode = True
    if pins["snapshot"]["import_root"] not in sys.path:
        sys.path.insert(0, pins["snapshot"]["import_root"])
    from runtime_core.runtime.native_transport import canonical_request, responses_usage  # noqa: E402
    from runtime_core.runtime.transport import usage_from_receipt  # noqa: E402
    return canonical_request, responses_usage, usage_from_receipt


def verify_run_receipts(run_dir, *, model="deepseek-flash", wire=None, output_limit=16384, job_requests=None,
                        job_status="completed") -> dict:
    """Re-parse the retained native request/response streams of ONE attempt: every request body is re-canonicalised and must equal
    the stored client_request.json / request.json / request_delta.json; every complete receipt's usage must equal the usage decoded
    from response.raw; an unmeasured receipt must be the last request of an infrastructure fault.  Never raises for a data
    problem: returns {"ok", "errors", counts}."""
    canonical_request, responses_usage, usage_from_receipt = _snapshot_functions()
    run = Path(run_dir)
    errors, evidence = [], {}
    known = unknown = 0
    archive, inventory, loaded = None, {}, {}
    try:
        manifest_path = run / "provider_payloads.manifest.json"
        if manifest_path.is_file():
            manifest = _json(manifest_path)
            inventory = {r["path"]: r for r in manifest["files"]}
            if len(inventory) != len(manifest["files"]):
                errors.append("duplicate manifest rows")
            if sha_file(run / "provider_payloads.tar.gz") != manifest["archive"]["sha256"]:
                errors.append("archive sha256 differs from its manifest")
            archive = tarfile.open(run / "provider_payloads.tar.gz", "r:gz")
            names, only_files = [], True
            for member in archive:                      # ONE pass over the gzip stream (random access would rewind it)
                names.append(member.name)
                if member.isfile():
                    loaded[member.name] = archive.extractfile(member).read()
                else:
                    only_files = False
            if len(names) != len(inventory) or set(names) != set(inventory) or not only_files:
                errors.append("archive members differ from the manifest")

        def payload(name):
            physical = run / name
            if physical.exists():
                if not physical.is_file() or physical.is_symlink():
                    raise ValueError("unsafe payload " + name)
                raw = physical.read_bytes()
            else:
                if archive is None or name not in inventory or name not in loaded:
                    raise ValueError("missing payload " + name)
                raw = loaded[name]
            if name in inventory and (len(raw) != inventory[name]["bytes"] or hashlib.sha256(raw).hexdigest() != inventory[name]["sha256"]):
                raise ValueError("payload bytes differ from the manifest: " + name)
            evidence[name] = hashlib.sha256(raw).hexdigest()
            return raw

        paths = sorted((run / "provider").glob("*/receipt.json"))
        expected = job_requests if job_requests is not None else len(paths)
        if [p.parent.name for p in paths] != ["%04d" % n for n in range(1, expected + 1)]:
            errors.append("receipt sequence differs (%d receipts, %d expected)" % (len(paths), expected))
        for number, path in enumerate(paths, 1):
            prefix = "provider/%04d/" % number
            try:
                record = _json(path)
                if wire is None:
                    wire = record.get("wire")
                if (record.get("wire"), record.get("request_number"), record.get("model"), record.get("phase")) != (wire, number, model, "generation"):
                    errors.append("%s: receipt identity differs" % prefix)
                    continue
                original, body, delta = canonical_request(payload(prefix + "client_request.raw"), model, wire, output_limit)
                if (json.loads(payload(prefix + "client_request.json")) != original or json.loads(payload(prefix + "request.json")) != body
                        or _json(run / prefix / "request_delta.json") != delta):
                    errors.append("%s: request content or settings changed" % prefix)
                if record["state"] == "complete":
                    decoder = responses_usage if wire == "responses" else usage_from_receipt
                    usage, terminal = decoder(payload(prefix + "response.raw"), body.get("stream", False))
                    if not (terminal and usage == record["usage"]):
                        errors.append("%s: stream usage differs from the receipt" % prefix)
                    known += 1
                else:
                    if not (record["state"] == "fault_no_retry" and record.get("usage") is None
                            and job_status == "infrastructure_fault" and number == expected):
                        errors.append("%s: unmeasured receipt is not the last request of a final fault" % prefix)
                    unknown += 1
            except (ValueError, KeyError, OSError, tarfile.TarError) as error:
                errors.append("%s: %s" % (prefix, error))
    finally:
        if archive is not None:
            archive.close()
    return {"ok": not errors, "errors": errors, "complete_receipts": known, "unknown_receipts": unknown,
            "n_payloads_checked": len(evidence), "from_archive": archive is not None}


def sample_receipts(lane_dirs, n, seed, *, model="deepseek-flash", output_limit=16384, name_contains=None) -> dict:
    """Re-parse the receipts of n randomly sampled finished attempts (seeded) from the given lane directories.
    name_contains (e.g. "_opencode_") restricts the candidates by run-directory name."""
    candidates = []
    for lane in lane_dirs:
        lane = Path(lane)
        ledger = _json(lane / "campaign_budget.json") if (lane / "campaign_budget.json").is_file() else {"jobs": {}}
        for run in sorted((lane / "runs").iterdir()) if (lane / "runs").is_dir() else []:
            job = ledger["jobs"].get(run.name)
            if job and job["status"] in FINAL and (run / "result.json").is_file() and (not name_contains or name_contains in run.name):
                candidates.append((run, job))
    chosen = random.Random(seed).sample(candidates, min(n, len(candidates)))
    results = []
    for run, job in chosen:
        res = verify_run_receipts(run, model=model, wire=None, output_limit=output_limit,
                                  job_requests=job["requests"], job_status=job["status"])
        results.append({"run": str(run), "requests": job["requests"], **res})
    return {"n_candidates": len(candidates), "n_sampled": len(chosen), "n_ok": sum(r["ok"] for r in results),
            "ok": all(r["ok"] for r in results) and bool(results), "results": results}


def check_all(study_dir, scratch_dir, *, registry_path=None, lane_dirs=None, sample=20, seed=1, deep=False,
              expect_settled=False) -> dict:
    """One call for the operator: pins, bank (full verify) and, for the given lane directories, run prompts, ledger-vs-registry and a sampled receipt re-parse.
    Sections whose inputs are absent are reported as skipped.  Never raises for a data problem."""
    out = {"sections": {}}

    def section(name, fn):
        try:
            out["sections"][name] = fn()
        except Exception as error:  # noqa: BLE001 - a check that cannot run is a failed check
            out["sections"][name] = {"ok": False, "error": "%s: %s" % (type(error).__name__, error)}

    section("pins", lambda: check_pins(scratch_dir, probe_version=True, import_check=True))
    section("bank", lambda: (lambda b: {"ok": True, "targets": len(b["targets"]), "jobs": len(b["jobs"]), "blocks": len(b["blocks"]),
                                        "spec_sha256": b["spec_sha256"]})(lr_bank.load_bank(study_dir, verify="full", require_plan=True)))
    lanes = [Path(p) for p in (lane_dirs if lane_dirs is not None else lane_dirs_of(study_dir))]
    if lanes:
        section("run_prompts", lambda: {"ok": all(check_run_prompts(study_dir, l)["ok"] for l in lanes),
                                        "lanes": {str(l): check_run_prompts(study_dir, l) for l in lanes}})
        section("receipts_sample", lambda: sample_receipts(lanes, sample, seed))
        if registry_path:
            section("ledger_vs_registry", lambda: reconcile_lanes(registry_path, lanes, deep=deep, expect_settled=expect_settled))
        else:
            out["sections"]["ledger_vs_registry"] = {"ok": None, "skipped": "no registry path given"}
    else:
        for name in ("run_prompts", "receipts_sample", "ledger_vs_registry"):
            out["sections"][name] = {"ok": None, "skipped": "no lane directories"}
    out["ok"] = all(v.get("ok") in (True, None) for v in out["sections"].values()) and \
        all(out["sections"][n].get("ok") is True for n in ("pins", "bank"))
    return out


# ----------------------------------------------------------------------------------------------------------------------
# command line
# ----------------------------------------------------------------------------------------------------------------------
def _emit(result):
    print(json.dumps(result, indent=1, sort_keys=True))
    return 0 if result.get("ok") else 1


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("pins")
    p.add_argument("--scratch", required=True)
    p.add_argument("--no-probe", action="store_true")
    p.add_argument("--import-check", action="store_true")
    p = sub.add_parser("run-prompts")
    p.add_argument("--study-dir", required=True)
    p.add_argument("--lane-root", required=True)
    p = sub.add_parser("reconcile")
    p.add_argument("--study-dir")
    p.add_argument("--lane-root", action="append")
    p.add_argument("--registry", required=True)
    p.add_argument("--deep", action="store_true")
    p.add_argument("--expect-settled", action="store_true")
    p = sub.add_parser("receipts")
    p.add_argument("--lane-root", action="append", required=True)
    p.add_argument("--n", type=int, default=20)
    p.add_argument("--seed", type=int, default=1)
    p = sub.add_parser("all", help="every check for a study (lanes are taken from <study>/lanes/*/frozen unless --lane-root is given)")
    p.add_argument("--study-dir", required=True)
    p.add_argument("--scratch", required=True)
    p.add_argument("--registry")
    p.add_argument("--lane-root", action="append")
    p.add_argument("--n", type=int, default=20)
    p.add_argument("--seed", type=int, default=1)
    p.add_argument("--deep", action="store_true")
    p.add_argument("--expect-settled", action="store_true")
    args = parser.parse_args(argv)
    if args.cmd == "pins":
        return _emit(check_pins(args.scratch, probe_version=not args.no_probe, import_check=args.import_check))
    if args.cmd == "run-prompts":
        return _emit(check_run_prompts(args.study_dir, args.lane_root))
    if args.cmd == "reconcile":
        lanes = args.lane_root or lane_dirs_of(args.study_dir)
        return _emit(reconcile_lanes(args.registry, lanes, deep=args.deep, expect_settled=args.expect_settled))
    if args.cmd == "receipts":
        return _emit(sample_receipts(args.lane_root, args.n, args.seed))
    if args.cmd == "all":
        return _emit(check_all(args.study_dir, args.scratch, registry_path=args.registry, lane_dirs=args.lane_root,
                               sample=args.n, seed=args.seed, deep=args.deep, expect_settled=args.expect_settled))
    return 2


if __name__ == "__main__":
    sys.exit(main())
