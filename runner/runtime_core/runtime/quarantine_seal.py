"""Terminal mixed-input seals retaining every registered cell and its evidence.

Input eligibility is independent of operational completion and model validity.
Quarantined predictions are authenticated and costed, but never exported for
native or static scoring. Legacy /2 seals remain with the legacy reader.
"""
from pathlib import Path
import fcntl
import json

from .artifacts import digest, read

SCHEMA = "mulref.campaign/3"
POLICY = "input_valid_completed_attempts"


def canonical_sha(value):
    return digest(json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode())


def _reference(root, path):
    path = Path(path).absolute()
    if not path.is_relative_to(root) or any(p.is_symlink() for p in (path, *path.parents)):
        raise ValueError("Seal context must be local and symlink-free")
    return {"path": path.relative_to(root).as_posix(), "sha256": digest(path.read_bytes())}


def context(protocol_path, chain_record, assignment_record, budget):
    from .amendments import verify_implementation_chain
    from .input_amendments import validate_input_assignment
    from .campaign import _inside
    root = Path(protocol_path).absolute().parent
    def pinned(record):
        path = _inside(root, record["path"])
        if digest(path.read_bytes()) != record["sha256"]:
            raise ValueError("Sealed input/implementation context changed")
        return path
    chain = verify_implementation_chain(protocol_path, pinned(chain_record), ledger=budget)
    assignment = validate_input_assignment(protocol_path, pinned(assignment_record), ledger=budget)
    if chain.get("_assignment", {}).get("_sha256") != assignment["_sha256"]:
        raise ValueError("Implementation chain and input assignment disagree")
    return chain, assignment


def registered_rows(protocol, budget, assignment):
    """Derive all rows from fixed registration and immutable input assignment."""
    from .campaign import job_name
    from .input_amendments import input_identity
    quarantine = set(assignment["quarantined_job_ids"])
    allowed = set(assignment["allowed_job_ids"])
    rows = []
    for task in protocol["tasks"]:
        for cell in protocol["cells"]:
            name = job_name(task["instance_id"], cell["id"])
            job = budget["jobs"].get(name, {})
            state = job.get("status", "unattempted")
            valid = name not in quarantine
            eligible = valid and state == "completed"
            reason = ("input_ineligible_quarantined" if not valid else
                      None if eligible else "generation_" + state)
            rows.append({"job_id": name, "instance_id": task["instance_id"],
                         "condition": cell["id"], "replicate": 0,
                         "project": task["project"], "feature_family": task["feature_family"],
                         "fold": task.get("fold"), "operational_status": state,
                         "attempted": state != "unattempted", "input_valid": valid,
                         "input_eligibility_reason": None if valid else "coreshop_donor_alias_exclusion_defect",
                         "input_stratum": "quarantined_original" if not valid else
                             "corrected_coreshop_v3" if name in allowed else "original_clean",
                         "input_protocol": input_identity(task, assignment),
                         "prediction_eligible": eligible,
                         "measurement_state": "candidate_frozen_not_yet_scored" if eligible else "unmeasured",
                         "missing_reason": reason,
                         "known_spent_nanodollars": job.get("spent_nanodollars", 0),
                         "remaining_reservation_nanodollars": job.get("remaining_reservation_nanodollars", 0)})
    if not quarantine <= {r["job_id"] for r in rows} or quarantine & allowed:
        raise ValueError("Input assignment quarantine differs from registered cells")
    return rows


def controls(protocol, root, assignment):
    """Original identities are retained; corrected controls form another stratum."""
    from .campaign import initial_prediction
    from .input_amendments import resolve_task_input, task_sha256
    result = {"registered_original": [], "amended_corrected": []}
    corrected = assignment["control_tasks"]
    for task in protocol["tasks"]:
        tid = task["instance_id"]
        original = {"instance_id": tid, "input_valid": tid not in corrected,
                    "input_eligibility_reason": "superseded_ineligible_original_coreshop_control" if tid in corrected else None,
                    "task_sha256": task_sha256(task),
                    "prediction_sha256": canonical_sha(initial_prediction(root, task))}
        result["registered_original"].append(original)
        if tid in corrected:
            effective = resolve_task_input(task, assignment, control=True)
            result["amended_corrected"].append({"instance_id": tid, "input_valid": True,
                "input_eligibility_reason": None, "task_sha256": task_sha256(effective),
                "assignment_sha256": assignment["_sha256"],
                "prediction_sha256": canonical_sha(initial_prediction(root, effective))})
    if set(corrected) != {r["instance_id"] for r in result["amended_corrected"]}:
        raise ValueError("Corrected controls contain an unregistered identity")
    return result


def _verify_prediction_bytes(root, directory, task, prediction):
    """Reconstruct accepted final bytes; truthful invalid model edits are retained."""
    from .campaign import _inside
    from .workspace import accepted
    before = task["source_inventory"]
    identity = digest(json.dumps(before, sort_keys=True))
    result, attempt = read(directory / "result.json"), read(directory / "attempt.json")
    if result.get("source_inventory_sha256") != identity or attempt.get("source_inventory_sha256") != identity:
        raise ValueError("Attempt source inventory differs from its assigned input")
    delta, archive = read(directory / "fixture_delta.json"), read(directory / "delta_archive.json")
    if result.get("fixture_delta") != delta or archive["initial_source_manifest"] != task["source_manifest"]:
        raise ValueError("Delta does not bind the actual assigned starting source")
    files = {r["path"]:r["sha256"] for r in archive["files"]}
    if len(files) != len(archive["files"]) or len(set(archive["deleted_files"])) != len(archive["deleted_files"]):
        raise ValueError("Duplicate archived delta path")
    final = dict(before);payload = {}
    for name, h in files.items():
        # Validate each logical name separately; blob reads never follow it.
        _inside(root, name)
        if len(h) != 64 or any(c not in "0123456789abcdef" for c in h):raise ValueError("Invalid delta blob identity")
        value = _inside(directory, "delta_blobs/" + h).read_bytes()
        if digest(value) != h:raise ValueError("Changed model bytes differ from the archived delta")
        final[name] = h;payload[name] = value
    for name in archive["deleted_files"]:
        _inside(root, name);final.pop(name, None)
    links = set(archive["symlinks"])
    expected_hashes = {name:h for name,h in final.items() if accepted(name, task["acceptance"]) and name not in links}
    if delta["final_file_sha256"] != expected_hashes:
        raise ValueError("Final answer map differs from assigned source and archived edits")
    expected, unreadable = {}, []
    for name,h in expected_hashes.items():
        value = payload[name] if name in payload else _inside(root, "blobs/" + h).read_bytes()
        if digest(value) != h:raise ValueError("Unchanged assigned source blob differs")
        try:expected[name] = value.decode("utf-8")
        except UnicodeDecodeError:unreadable.append(name)
    actual = {r["path"]:r["content"] for r in prediction["files"]}
    if len(actual) != len(prediction["files"]) or actual != expected or sorted(delta["invalid_utf8_test_files"]) != sorted(unreadable):
        raise ValueError("Submitted prediction differs from reconstructable accepted source bytes")


def _panel(protocol_path, protocol, budget, chain, assignment):
    from . import campaign as c
    from .amendments import validate_job_binding
    from .input_amendments import resolve_task_input
    root = Path(protocol_path).parent
    protocol_hash = digest(Path(protocol_path).read_bytes())
    rows = registered_rows(protocol, budget, assignment)
    by_job = {r["job_id"]: r for r in rows}
    archives = {"attempts": [], "qualification_attempts": [], "unfinalized_attempts": []}
    predictions = {cell["id"]: [] for cell in protocol["cells"]}
    registered = {c.job_name(t["instance_id"], cell["id"], phase)
                  for phase, tasks in (("main", protocol["tasks"]), ("qualification", protocol["qualification_tasks"]))
                  for t in tasks for cell in protocol["cells"]}
    if not set(budget["jobs"]) <= registered:
        raise ValueError("Unregistered claimed job cannot disappear from a seal")
    reserved = sum(j["remaining_reservation_nanodollars"] for j in budget["jobs"].values())
    if (budget["spent_nanodollars"] != sum(j["spent_nanodollars"] for j in budget["jobs"].values())
            or not 0 <= budget["spent_nanodollars"] + reserved <= budget["limits"]["campaign_nanodollars"] <= 500_000_000_000):
        raise ValueError("Sealed spending and retained liabilities do not reconcile")
    for phase, tasks in (("main", protocol["tasks"]), ("qualification", protocol["qualification_tasks"])):
        for task in tasks:
            complete = all(budget["jobs"].get(c.job_name(task["instance_id"], cell["id"], phase), {}).get("status") == "completed"
                           for cell in protocol["cells"])
            for cell in protocol["cells"]:
                name = c.job_name(task["instance_id"], cell["id"], phase)
                job = budget["jobs"].get(name)
                if not job or job["status"] == "unattempted":
                    continue
                binding = validate_job_binding(root, protocol, task, cell, phase, job, chain, assignment)
                directory = root / "runs" / name
                if job["status"] == "running":
                    raise ValueError("Cannot seal active generation")
                eligible = phase == "main" and by_job[name]["prediction_eligible"]
                if job["status"] in ("completed", "infrastructure_fault"):
                    archive, prediction = c._finalized_archive(root, protocol_hash, task,
                                                               cell, phase, job, complete, prediction_eligible=eligible)
                    _verify_prediction_bytes(root, directory, resolve_task_input(task, assignment), prediction)
                    archive["generation_identity"] = binding
                    if phase == "main":
                        archive.update({k: by_job[name][k] for k in ("input_valid", "input_eligibility_reason", "input_stratum", "input_protocol", "missing_reason")})
                    result = read(directory / "result.json")
                    if eligible:
                        if result["infrastructure_error"] or result["usage"]["unknown_or_fault_receipts"]:
                            raise ValueError("A completed prediction has unmeasured provider evidence")
                        predictions[cell["id"]].append(prediction)
                    archives["attempts" if phase == "main" else "qualification_attempts"].append(archive)
                elif job["status"] == "interrupted":
                    if c._receipt_cost_nanodollars(directory) != job["spent_nanodollars"]:
                        raise ValueError("Interrupted known fees differ from the ledger")
                    archives["unfinalized_attempts"].append({
                        "instance_id": task["instance_id"], "condition": cell["id"], "replicate": 0,
                        "phase": phase, "status": job["status"], "directory": directory.relative_to(root).as_posix(),
                        "sha256": c._archive_hashes(directory), "usage": c.receipt_totals(directory),
                        "known_receipt_nanodollars": c._receipt_cost_nanodollars(directory),
                        "ledger_spent_nanodollars": job["spent_nanodollars"],
                        "remaining_reservation_nanodollars": job["remaining_reservation_nanodollars"],
                        "pending_request": job["pending"], "in_complete_block": False,
                        "generation_identity": binding, **({k: by_job[name][k] for k in
                            ("input_valid", "input_eligibility_reason", "input_stratum", "input_protocol", "missing_reason")} if phase == "main" else {})})
                else:
                    raise ValueError("Unsupported claimed generation status")
    return rows, archives, predictions


def seal_campaign(protocol_path, *, implementation_chain, input_assignment,
                  allow_partial=False, allow_synthetic=False):
    from . import campaign as c
    path = Path(protocol_path).absolute();root = path.parent
    protocol = c.validate_campaign(path, allow_synthetic=allow_synthetic, check_implementation=False,
                                   implementation_chain=implementation_chain)
    chain_record, assignment_record = _reference(root, implementation_chain), _reference(root, input_assignment)
    if (root / "generation_seal.json").exists() and (root / "generation_seal.sha256").exists():
        raise FileExistsError("Campaign already sealed")
    ledger = c._ledger(root, protocol)
    with (root / "dispatch.lock").open("a") as dispatch:
        fcntl.flock(dispatch, fcntl.LOCK_EX | fcntl.LOCK_NB)
        budget = ledger.snapshot()
        chain, assignment = context(path, chain_record, assignment_record, budget)
        rows, archives, predictions = _panel(path, protocol, budget, chain, assignment)
        complete = [t["instance_id"] for t in protocol["tasks"] if all(r["prediction_eligible"] for r in rows if r["instance_id"] == t["instance_id"])]
        operational_complete = [t["instance_id"] for t in protocol["tasks"] if all(r["operational_status"] == "completed" for r in rows if r["instance_id"] == t["instance_id"])]
        pending = [r for r in rows if not r["prediction_eligible"]]
        if pending and not allow_partial:
            raise ValueError("Input-ineligible or missing endpoints require an explicit partial seal")
        control_sources = controls(protocol, root, assignment)
        with ledger.transaction() as state:state["sealing"] = True
        budget = ledger.snapshot();hashes = {}
        for cell, values in predictions.items():
            output = root / "predictions" / "r0" / (cell + ".jsonl")
            c._seal_bytes(output, "".join(json.dumps(p) + "\n" for p in values).encode())
            hashes[output.relative_to(root).as_posix()] = digest(output.read_bytes())
        c._seal_json(root / "sealed_budget.json", budget)
        seal = {"schema": SCHEMA, "status": "all_generation_outputs_frozen_before_evaluator_scoring",
                "synthetic": protocol["synthetic"], "partial": bool(pending),
                "operational_partial": len(operational_complete) != len(protocol["tasks"]),
                "prediction_eligibility": POLICY, "implementation_chain": chain_record,
                "input_assignment": assignment_record, "protocol_sha256": digest(path.read_bytes()),
                **archives, "registered_rows": rows, "prediction_sha256": hashes,
                "pending": pending, "complete_target_ids": complete,
                "operational_complete_target_ids": operational_complete,
                "registered_target_ids": [t["instance_id"] for t in protocol["tasks"]],
                "control_sources": control_sources,
                "corrected_target_ids": [t["instance_id"] for t in protocol["tasks"] if t["instance_id"] in assignment["tasks"]],
                "budget_sha256": digest((root / "sealed_budget.json").read_bytes()),
                "qualification": {"attempts": protocol["maximum_qualification_attempts"], "cost_is_included_in_campaign_budget": True},
                "mutation": {"measured": False, "state": "not_measured"}}
        c._seal_json(root / "generation_seal.json", seal)
        c._seal_bytes(root / "generation_seal.sha256", (digest((root / "generation_seal.json").read_bytes()) + "\n").encode())
        with ledger.transaction() as state:state["sealed"] = True
        return seal


def verify_campaign_seal(seal_path):
    from . import campaign as c
    path = Path(seal_path).absolute();root = path.parent
    if digest(path.read_bytes()) != path.with_suffix(".sha256").read_text().strip():
        raise ValueError("Generation seal changed")
    seal = read(path)
    if (seal.get("schema") != SCHEMA or seal.get("synthetic") or seal.get("prediction_eligibility") != POLICY
            or seal.get("status") != "all_generation_outputs_frozen_before_evaluator_scoring"):
        raise ValueError("A real input-aware generation seal is required")
    protocol = c.validate_campaign(root / "protocol.json", verify_blobs=False, check_implementation=False,
                                   implementation_chain=c._inside(root, seal["implementation_chain"]["path"]))
    if seal["protocol_sha256"] != digest((root / "protocol.json").read_bytes()) or seal["budget_sha256"] != digest((root / "sealed_budget.json").read_bytes()):
        raise ValueError("Sealed registration or budget changed")
    budget = read(root / "sealed_budget.json")
    if not budget.get("sealing") or budget["spent_nanodollars"] != sum(j["spent_nanodollars"] for j in budget["jobs"].values()):
        raise ValueError("Sealed budget does not close or reconcile generation")
    chain, assignment = context(root / "protocol.json", seal["implementation_chain"], seal["input_assignment"], budget)
    rows, archives, predictions = _panel(root / "protocol.json", protocol, budget, chain, assignment)
    complete = [t["instance_id"] for t in protocol["tasks"] if all(r["prediction_eligible"] for r in rows if r["instance_id"] == t["instance_id"])]
    operational = [t["instance_id"] for t in protocol["tasks"] if all(r["operational_status"] == "completed" for r in rows if r["instance_id"] == t["instance_id"])]
    expected = {**archives, "registered_rows": rows, "pending": [r for r in rows if not r["prediction_eligible"]],
                "complete_target_ids": complete, "operational_complete_target_ids": operational,
                "registered_target_ids": [t["instance_id"] for t in protocol["tasks"]],
                "control_sources": controls(protocol, root, assignment),
                "corrected_target_ids": [t["instance_id"] for t in protocol["tasks"] if t["instance_id"] in assignment["tasks"]]}
    if any(seal.get(k) != value for k, value in expected.items()) or seal["partial"] != bool(expected["pending"]) or seal["operational_partial"] != (len(operational) != len(protocol["tasks"])):
        raise ValueError("Sealed registered population, eligibility, controls or evidence changed")
    exports = {"predictions/r0/" + cell["id"] + ".jsonl" for cell in protocol["cells"]}
    if set(seal["prediction_sha256"]) != exports:
        raise ValueError("A registered prediction export cell is missing")
    for name, expected_hash in seal["prediction_sha256"].items():
        output = c._inside(root, name)
        if digest(output.read_bytes()) != expected_hash or [json.loads(line) for line in output.read_text().splitlines() if line.strip()] != predictions[output.stem]:
            raise ValueError("Input-valid prediction export changed")
    return protocol, seal
