"""Versioned four-cell native-agent campaign with bounded, resumable dispatch.

Preparation uses content-addressed source files. Only disposable per-attempt
copies are removed after their final accepted files and complete deltas are
archived. Original inputs and prior study outputs are never deleted.
"""
from concurrent.futures import ThreadPoolExecutor
import copy
import fcntl
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlparse

from ..campaign_funding import ParentFundingRegistry, _decode, _raw, _sha
from .accounting import TARIFF, receipt_totals
from .artifacts import digest, freeze, inventory, read, relative_path, save, symlinks
from .amendments import verify_implementation, verify_implementation_chain, implementation_identity
from .input_amendments import resolve_task_input, generation_binding, task_sha256
from .backends import CELLS, VERSIONS, check_backends, inspect_first_request, invocation, parse_backend_events, sandbox
from .campaign_budget import CampaignLedger, LedgerBudget, usage_cost
from .budget import valid_usage
from .native_transport import NativeForwarder
from .protocol import DEFAULT_LIMITS, code_inventory, resolve, validate_limits
from .workspace import accepted, collect_workspace, validate_acceptance

SCHEMA = "mulref.campaign/2"


def job_name(instance, cell, phase="main"):
    return phase + "_" + digest(instance)[:16] + "_" + cell + "_r0"


def _inside(root, value):
    relative_path(value)
    path = Path(root) / value
    if path.is_symlink() or not path.resolve().is_relative_to(Path(root).resolve()):
        raise ValueError("Frozen path escapes campaign")
    return path


def _registered_schedule(value, panels):
    """Authenticate complete phase permutations, including the four-cell order."""
    if not isinstance(value, dict) or set(value) - {"main", "qualification"}:
        raise ValueError("Invalid registered schedule phases")
    arm_ids = {cell["id"] for cell in CELLS}
    for phase, entries in value.items():
        if not isinstance(entries, list):
            raise ValueError("Registered schedule must be an ordered list")
        identities = []
        for entry in entries:
            if (not isinstance(entry, dict) or set(entry) != {"instance_id", "cells"}
                    or not isinstance(entry["instance_id"], str)
                    or not isinstance(entry["cells"], list)
                    or any(not isinstance(cell, str) for cell in entry["cells"])
                    or len(entry["cells"]) != 4 or set(entry["cells"]) != arm_ids):
                raise ValueError("Registered schedule requires each of the four arms exactly once")
            identities.append(entry["instance_id"])
        if (len(identities) != len(set(identities))
                or set(identities) != {task["instance_id"] for task in panels[phase]}):
            raise ValueError("Registered schedule must cover its entire target panel exactly once")
    return copy.deepcopy(value)


def _funding_config(value, base=None):
    fields = {"registry_path", "legacy_ledger", "legacy_sha256", "namespace"}
    if not isinstance(value, dict) or set(value) != fields or any(not isinstance(value[k], str) for k in fields):
        raise ValueError("Invalid parent funding configuration")
    result = dict(value)
    for key in ("registry_path", "legacy_ledger"):
        path = Path(value[key])
        if base is not None:
            path = Path(os.path.abspath(Path(base) / path))
        if (not path.is_absolute() or str(path) != os.path.abspath(path)
                or any(p.is_symlink() for p in (path, *path.parents))):
            raise ValueError("Parent funding paths must be absolute and symlink-free")
        result[key] = str(path)
    if (len(value["legacy_sha256"]) != 64
            or any(c not in "0123456789abcdef" for c in value["legacy_sha256"])
            or not value["namespace"] or len(value["namespace"]) > 256
            or not value["namespace"][0].isascii() or not value["namespace"][0].isalnum()
            or any(not (c.isascii() and (c.isalnum() or c in "._-")) for c in value["namespace"])):
        raise ValueError("Invalid parent funding identity")
    return result


def _funding_registry(config):
    """Open an existing authority; campaign setup never creates new funding."""
    config = _funding_config(config)
    registry_path = Path(config["registry_path"])
    if not registry_path.is_file():
        raise ValueError("Parent funding registry must already exist")
    limits = read(registry_path)["limits"]
    return ParentFundingRegistry(registry_path, legacy_ledger=config["legacy_ledger"],
        legacy_sha256=config["legacy_sha256"],
        campaign_nanodollars=limits["campaign_nanodollars"],
        qualification_nanodollars=limits["qualification_nanodollars"])


def _campaign_funding(path, protocol):
    if "parent_funding" not in protocol:
        return None
    config = protocol["parent_funding"]
    parent = _funding_registry(config)
    study = parent.snapshot()["studies"].get(config["namespace"])
    expected = {"protocol_sha256": digest(path.read_bytes()),
                "ledger_path": str(path.parent / "campaign_budget.json"),
                "model": protocol["provider"]["model"]}
    if study is None or {k: v for k, v in study.items() if k != "blocks"} != expected:
        raise ValueError("Campaign is not registered under this parent funding identity")
    return parent


def _verify_settled_evidence(block):
    """Re-verify one already-settled block exactly as settle_block's settled branch does.

    The settlement file must still be the registered bytes and every result/receipt it
    names must still hash to the settled value; any contradiction raises as before.
    """
    evidence = block["settlement"]
    raw = _raw(evidence["path"])
    if _sha(raw) != evidence["sha256"]:
        raise ValueError("Funding settlement evidence changed")
    for path, expected in _decode(raw)["files_sha256"].items():
        if _sha(_raw(path)) != expected:
            raise ValueError("Settled result/receipt evidence changed")


def _reconcile_funding(parent, protocol, current):
    """Reconcile finalized work, never revive a reserved or claimed attempt.

    One registry snapshot (a single full registry validation) and one local-ledger check
    serve every already-settled block, whose immutable evidence is still re-hashed in full.
    Calling parent.settle_block() per settled block re-validated the whole registry twice
    each, which made every call O(completed blocks x registry size). Only a claimed,
    fully finalized block still goes through settle_block(): under the registry lock,
    with the complete checks, and exactly once.
    """
    namespace = protocol["parent_funding"]["namespace"]
    study = parent.snapshot()["studies"][namespace]
    expected = {phase + "_" + digest(task["instance_id"])[:16]: {
                    "jobs": [job_name(task["instance_id"], cell["id"], phase) for cell in cells],
                    "phase": phase,
                    "wires": {job_name(task["instance_id"], cell["id"], phase):
                              "chat" if cell["backend"] == "opencode" else "responses" for cell in cells}}
                for phase in ("main", "qualification") for task, cells in schedule_campaign(protocol, phase)}
    funded_jobs = {name for block in study["blocks"].values() for name in block["jobs"]}
    if set(current["jobs"]) - funded_jobs or set(current["blocks"]) - set(study["blocks"]):
        raise ValueError("Unfunded campaign claims or blocks")
    unresolved = []
    local_verified = False
    for block_id in list(study["blocks"]):
        block = study["blocks"][block_id]
        if block_id not in expected or any(block[k] != v for k, v in expected[block_id].items()):
            raise ValueError("Funded block differs from the registered schedule")
        if (block_id in current["blocks"] and any(current["blocks"][block_id][k] != block[k]
                                                   for k in ("jobs", "phase"))):
            raise ValueError("Local block differs from parent funding")
        if (block["status"] in ("claimed", "settled")
                and all(current["jobs"].get(name, {}).get("status") in ("completed", "infrastructure_fault")
                        for name in block["jobs"])):
            if block["status"] == "settled":
                if not local_verified:
                    parent._local(study)
                    local_verified = True
                _verify_settled_evidence(block)
            else:
                parent.settle_block(namespace, block_id)
                # Settling changed the registry: judge the remaining blocks against a fresh,
                # fully validated snapshot, as the per-block transactions used to.
                study = parent.snapshot()["studies"][namespace]
                local_verified = False
        else:
            unresolved.append(block_id)
    return unresolved


def freeze_campaign(spec_path, output, *, synthetic=False):
    """Freeze legacy-compatible prepared task inputs without any model request."""
    spec_path, output = Path(spec_path).resolve(), Path(output).resolve()
    spec = read(spec_path)
    if output.exists():
        raise FileExistsError("Never overwrite a frozen campaign")
    limits = {**DEFAULT_LIMITS, **spec.get("generation_limits", {})}
    validate_limits(limits)
    if (limits["requests"] > 60 or limits["seconds"] > 900 or limits["usd"] > 1.45
            or spec.get("repetitions", 1) != 1 or spec.get("maximum_parallel_attempts", 4) != 4):
        raise ValueError("This campaign permits one draw, four workers, and the frozen attempt limits")
    cells = spec.get("cells", CELLS)
    if cells != CELLS:
        raise ValueError("The four native-agent/reference cells are fixed")
    if spec.get("metrics", "exec") != "exec" or spec.get("mutation", False):
        raise ValueError("This campaign measures exec/API/coverage only; no mutation")
    storage_floor = spec.get("storage_floor_bytes", 10 * 1024 ** 3)
    if type(storage_floor) is not int or storage_floor < 10 * 1024 ** 3:
        raise ValueError("At least 10 GiB must remain before a complete block")
    provider = spec.get("provider", {"base_url": "https://api.deepseek.com", "model": "deepseek-flash"})
    parsed = urlparse(provider["base_url"])
    if (provider["model"] != "deepseek-flash" or parsed.scheme != "https"
            or parsed.hostname != "api.deepseek.com" or parsed.path.rstrip("/")
            or parsed.port not in (None, 443) or parsed.username or parsed.password
            or parsed.query or parsed.fragment):
        raise ValueError("Only the frozen official DeepSeek model/provider is permitted")
    campaign_usd = spec.get("campaign_usd", 500)
    qualification_usd = spec.get("qualification_usd", 20)
    if not (isinstance(campaign_usd, (int, float)) and not isinstance(campaign_usd, bool)
            and 0 < campaign_usd <= 500 and isinstance(qualification_usd, (int, float))
            and not isinstance(qualification_usd, bool) and 0 < qualification_usd <= 20
            and qualification_usd <= campaign_usd):
        raise ValueError("Invalid campaign or qualification ceiling")
    runtime = {key: str(resolve(spec_path.parent, value)) for key, value in spec.get("runtime", {}).items()}
    if not synthetic:
        check_backends(runtime)
    panels = {"main": spec["tasks"], "qualification": spec.get("qualification_tasks", [])}
    registered_schedule = (_registered_schedule(spec["registered_schedule"], panels)
                           if "registered_schedule" in spec else None)
    parent_config = (_funding_config(spec["parent_funding"], spec_path.parent)
                     if "parent_funding" in spec else None)
    parent = _funding_registry(parent_config) if parent_config else None
    if parent and parent.limits["attempt_uncached_nanodollars"] != round(limits["usd"] * 1_000_000_000):
        raise ValueError("Campaign attempt allowance differs from parent funding")
    if not panels["main"]:
        raise ValueError("A prospective main panel is required")
    if not synthetic and not panels["qualification"]:
        raise ValueError("A real campaign requires a frozen native-tool qualification panel")
    if spec.get("preparation", {}).get("complete") is False:
        raise ValueError("Incomplete source preparation cannot freeze a campaign")
    cohort_path = None
    if isinstance(spec.get("cohort"), str):
        cohort_path = resolve(spec_path.parent, spec["cohort"])
        if digest(cohort_path.read_bytes()) != spec.get("cohort_sha256"):
            raise ValueError("Cohort differs from its registered digest")
        cohort = read(cohort_path)
        if set(cohort.get("target_ids", [])) != {t["instance_id"] for t in panels["main"]}:
            raise ValueError("Prepared main panel differs from the registered cohort")
    receipts = {}
    for source_name, expected in spec.get("preparation_receipts", {}).items():
        source = resolve(spec_path.parent, source_name)
        if digest(source.read_bytes()) != expected:
            raise ValueError("Preparation receipt changed")
        receipts[str(source)] = expected
    for phase, tasks in panels.items():
        identities = [t["instance_id"] for t in tasks]
        if len(identities) != len(set(identities)):
            raise ValueError("Duplicate target in " + phase)
        for task in tasks:
            if task.get("view", "th") != "th":
                raise ValueError("Only target-hidden source is supported")
            validate_acceptance(task["acceptance"])
            required = task.get("qualification_required_changed_paths", [])
            if (not isinstance(required, list) or len(set(required)) != len(required)
                    or any(not accepted(str(relative_path(name)), task["acceptance"]) for name in required)
                    or (required and phase != "qualification")):
                raise ValueError("Qualification writes must name unique accepted paths")
            source = resolve(spec_path.parent, task["source"])
            if not source.is_dir() or symlinks(source):
                raise ValueError("Prepared source must be a symlink-free directory")
            if source == output or source in output.parents:
                raise ValueError("Output cannot be inside a source")
            for field in ("prompt", "metadata"):
                if field in task and not resolve(spec_path.parent, task[field]).is_file():
                    raise ValueError("Missing prepared " + field)
            packet_path = task.get("packet", task.get("packets", {}).get("G"))
            if not packet_path or not resolve(spec_path.parent, packet_path).is_file():
                raise ValueError("A prepared MulRef packet is required")
            metadata = read(resolve(spec_path.parent, task["metadata"])) if "metadata" in task else {}
            method = metadata.get("methods", {}).get("G")
            if method:
                packet_hash = digest(resolve(spec_path.parent, packet_path).read_bytes())
                if (("packet_sha256" in method and method["packet_sha256"] != packet_hash)
                        or ("packet_sha256" in method.get("trace", {})
                            and method["trace"]["packet_sha256"] != packet_hash)):
                    raise ValueError("MulRef packet differs from the prepared method provenance")
    output.mkdir(parents=True)
    (output / "blobs").mkdir()
    provenance = {}
    if cohort_path:
        destination = output / "inputs" / "cohort.json"
        destination.parent.mkdir(parents=True)
        shutil.copyfile(cohort_path, destination)
        provenance["cohort"] = {"path": "inputs/cohort.json", "sha256": digest(destination.read_bytes())}
    frozen_receipts = {}
    for source, expected in receipts.items():
        destination = output / "inputs" / "receipts" / (expected + ".json")
        destination.parent.mkdir(parents=True, exist_ok=True)
        if not destination.exists():
            shutil.copyfile(source, destination)
        frozen_receipts[source] = {"path": destination.relative_to(output).as_posix(), "sha256": expected}
    provenance["preparation_receipts"] = frozen_receipts
    frozen_panels = {}
    for phase, tasks in panels.items():
        records = []
        for task in tasks:
            source = resolve(spec_path.parent, task["source"])
            directory = output / "inputs" / phase / digest(task["instance_id"])[:16]
            directory.mkdir(parents=True)
            source_inventory, modes = {}, {}
            directories = []
            for path in sorted(source.rglob("*")):
                name = path.relative_to(source).as_posix()
                if path.is_dir():
                    directories.append(name)
                    continue
                if not path.is_file():
                    raise ValueError("Unsupported source file type")
                raw = path.read_bytes()
                sha = digest(raw)
                source_inventory[name] = sha
                modes[name] = path.stat().st_mode & 0o777
                blob = output / "blobs" / sha
                if not blob.exists():
                    with blob.open("xb") as stream:
                        stream.write(raw)
                elif digest(blob.read_bytes()) != sha:
                    raise ValueError("Content-addressed source corruption")
            manifest = {"files": source_inventory, "modes": modes, "directories": directories}
            freeze(directory / "source.json", manifest)
            record = {key: copy.deepcopy(value) for key, value in task.items()
                      if key not in ("source", "prompt", "packet", "packets", "metadata")}
            record.update(view="th", source_inventory=source_inventory,
                          source_manifest=(directory / "source.json").relative_to(output).as_posix(),
                          source_manifest_sha256=digest((directory / "source.json").read_bytes()))
            packet_path = task.get("packet", task.get("packets", {}).get("G"))
            for field, value in (("prompt", task["prompt"]), ("packet", packet_path),
                                 *([("metadata", task["metadata"])] if "metadata" in task else [])):
                destination = directory / (field + (".json" if field == "metadata" else ".txt"))
                shutil.copyfile(resolve(spec_path.parent, value), destination)
                record[field] = destination.relative_to(output).as_posix()
                record[field + "_sha256"] = digest(destination.read_bytes())
            records.append(record)
        frozen_panels[phase] = records
    protocol = {
        "schema": SCHEMA, "version": SCHEMA, "status": "frozen_before_generation",
        "synthetic": synthetic, "cells": copy.deepcopy(CELLS),
        "arms": [cell["id"] for cell in CELLS], "repetitions": 1,
        "tasks": frozen_panels["main"], "qualification_tasks": frozen_panels["qualification"],
        "generation_limits": limits, "maximum_parallel_attempts": 4,
        "campaign_usd": campaign_usd, "qualification_usd": qualification_usd,
        "storage_floor_bytes": storage_floor,
        "maximum_main_attempts": len(frozen_panels["main"]) * 4,
        "maximum_qualification_attempts": len(frozen_panels["qualification"]) * 4,
        "budget_interpretation": "Attempt count is a target, not a completion guarantee under the hard total fee ceiling.",
        "schedule_seed": spec.get("schedule_seed", "mulref-schedule-seed-1"),
        "common_guidance": spec.get("common_guidance", ""),
        "provider": provider, "runtime": runtime, "runtime_versions": VERSIONS,
        "agent_profile": {"native_system_and_tools": True, "custom_system_prompt": False,
                          "subagents": False, "tool_network_access": False,
                          "model_context_window": 1_000_000,
                          "reasoning_effort": "none", "temperature": 0,
                          "provider_retries": 0},
        "runtime_sha256": {} if synthetic else {key: digest(Path(value).read_bytes())
                                               for key, value in runtime.items()},
        "tariff": TARIFF, "code_sha256": code_inventory(), "spec_sha256": digest(spec_path.read_bytes()),
        "cohort": provenance.get("cohort"), "preparation": spec.get("preparation", {}),
        "input_provenance": provenance, "metrics": "exec",
        "mutation": False,
    }
    if registered_schedule is not None:
        protocol["registered_schedule"] = registered_schedule
    if parent_config is not None:
        protocol["parent_funding"] = parent_config
    freeze(output / "protocol.json", protocol)
    (output / "protocol.sha256").write_text(digest((output / "protocol.json").read_bytes()) + "\n")
    CampaignLedger(output / "campaign_budget.json", campaign_usd=campaign_usd,
                   qualification_usd=qualification_usd, attempt_usd=limits["usd"])
    if parent:
        parent.register_study(parent_config["namespace"], digest((output / "protocol.json").read_bytes()),
                              output / "campaign_budget.json", model=provider["model"])
    return protocol


def validate_campaign(protocol_path, *, allow_synthetic=False, verify_blobs=True,
                      check_implementation=True, implementation_chain=None):
    path = Path(protocol_path).resolve()
    if digest(path.read_bytes()) != path.with_suffix(".sha256").read_text().strip():
        raise ValueError("Frozen campaign changed")
    protocol = read(path)
    if (protocol.get("schema") != SCHEMA or protocol.get("status") != "frozen_before_generation"
            or protocol["cells"] != CELLS or protocol["repetitions"] != 1):
        raise ValueError("Unsupported campaign")
    if protocol["synthetic"] and not allow_synthetic:
        raise ValueError("Synthetic campaigns cannot dispatch provider requests")
    if implementation_chain is None:
        verify_implementation(path, protocol, current=code_inventory() if check_implementation else None)
    else:
        context = verify_implementation_chain(path, implementation_chain,
                    current=code_inventory() if check_implementation else None)
        protocol["_implementation_chain"] = context
        protocol["_input_assignment"] = context["_assignment"]
    if protocol["tariff"] != TARIFF:
        raise ValueError("Frozen tariff changed")
    if "registered_schedule" in protocol:
        _registered_schedule(protocol["registered_schedule"],
                             {"main": protocol["tasks"], "qualification": protocol["qualification_tasks"]})
    if "parent_funding" in protocol:
        _funding_config(protocol["parent_funding"])
    for record in ([protocol["cohort"]] if protocol.get("cohort") else []) + list(
            protocol.get("input_provenance", {}).get("preparation_receipts", {}).values()):
        if digest(_inside(path.parent, record["path"]).read_bytes()) != record["sha256"]:
            raise ValueError("Frozen cohort or preparation receipt changed")
    validate_limits(protocol["generation_limits"])
    for key, expected in protocol["runtime_sha256"].items():
        if digest(Path(protocol["runtime"][key]).read_bytes()) != expected:
            raise ValueError("Runtime executable changed: " + key)
    seen_blobs = set()
    for phase, tasks in (("main", protocol["tasks"]), ("qualification", protocol["qualification_tasks"])):
        ids = [t["instance_id"] for t in tasks]
        if len(ids) != len(set(ids)):
            raise ValueError("Duplicate frozen target")
        for task in tasks:
            validate_acceptance(task["acceptance"])
            for field in ("source_manifest", "prompt", "packet",
                          *(["metadata"] if "metadata" in task else [])):
                candidate = _inside(path.parent, task[field])
                if digest(candidate.read_bytes()) != task[field + "_sha256"]:
                    raise ValueError("Frozen task input changed")
            source = read(path.parent / task["source_manifest"])
            if source["files"] != task["source_inventory"] or set(source["modes"]) != set(source["files"]):
                raise ValueError("Frozen source manifest disagrees")
            for name, sha in source["files"].items():
                relative_path(name)
                if len(sha) != 64 or any(c not in "0123456789abcdef" for c in sha):
                    raise ValueError("Invalid content-addressed identity")
                if verify_blobs and sha not in seen_blobs:
                    if digest(_inside(path.parent, "blobs/" + sha).read_bytes()) != sha:
                        raise ValueError("Frozen source blob changed")
                    seen_blobs.add(sha)
            for name in source["directories"]:
                relative_path(name)
    return protocol


def materialize_source(root, task, output):
    root, output = Path(root), Path(output)
    source = read(_inside(root, task["source_manifest"]))
    if digest((root / task["source_manifest"]).read_bytes()) != task["source_manifest_sha256"]:
        raise ValueError("Task source manifest changed")
    output.mkdir(parents=True, exist_ok=False)
    for name in source["directories"]:
        (output / relative_path(name)).mkdir(parents=True, exist_ok=True)
    for name, sha in source["files"].items():
        raw = _inside(root, "blobs/" + sha).read_bytes()
        if digest(raw) != sha:
            raise ValueError("Task source blob changed")
        destination = output / relative_path(name)
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(raw)
        destination.chmod(source["modes"][name])


def initial_prediction(root, task):
    files = []
    for name, sha in sorted(task["source_inventory"].items()):
        if accepted(name, task["acceptance"]):
            raw = _inside(root, "blobs/" + sha).read_bytes()
            if digest(raw) != sha:
                raise ValueError("Unchanged fixture blob changed")
            files.append({"path": name, "content": raw.decode("utf-8")})
    return {"instance_id": task["instance_id"], "view": "th",
            "model_name_or_path": "unchanged-fixture", "files": files}


def schedule_campaign(protocol, phase="main"):
    if phase not in ("main", "qualification"):
        raise ValueError("Unknown schedule phase")
    tasks = protocol["tasks"] if phase == "main" else protocol["qualification_tasks"]
    if "registered_schedule" in protocol:
        schedule = _registered_schedule(protocol["registered_schedule"],
                     {"main": protocol["tasks"], "qualification": protocol["qualification_tasks"]})
        if phase in schedule:
            by_id = {task["instance_id"]: task for task in tasks}
            by_cell = {cell["id"]: cell for cell in protocol["cells"]}
            return [(by_id[entry["instance_id"]], [by_cell[cell] for cell in entry["cells"]])
                    for entry in schedule[phase]]
    order = sorted(tasks, key=lambda t: digest(protocol["schedule_seed"] + ":" + t["instance_id"]))
    cells = protocol["cells"]
    return [(task, cells[index % 4:] + cells[:index % 4]) for index, task in enumerate(order)]


def _ledger(root, protocol):
    return CampaignLedger(Path(root) / "campaign_budget.json",
                          campaign_usd=protocol["campaign_usd"],
                          qualification_usd=protocol["qualification_usd"],
                          attempt_usd=protocol["generation_limits"]["usd"])


def qualification_passed(task, collected, parsed, exit_code, blocked, infrastructure):
    written = set(collected["model_added_files"] + collected["model_modified_files"])
    return (bool(written) and set(task.get("qualification_required_changed_paths", [])) <= written
            and collected["integrity_valid"] and exit_code == 0 and bool(parsed["session"])
            and not parsed["errors"] and not blocked and not infrastructure)


def _execute(protocol_path, protocol, task, cell, phase, ledger, retain_workspaces=False):
    root, limits = protocol_path.parent, protocol["generation_limits"]
    name = job_name(task["instance_id"], cell["id"], phase)
    binding = None
    if protocol.get("_implementation_chain"):
        original = next(t for t in protocol["tasks"] if t["instance_id"] == task["instance_id"])
        binding = generation_binding(protocol_path, original, protocol["_input_assignment"], protocol["_implementation_chain"])
        if (name not in protocol["_input_assignment"]["allowed_job_ids"]
                or task_sha256(task) != binding["task_sha256"]
                or ledger.snapshot()["jobs"][name].get("generation_binding") != binding):
            raise ValueError("Claimed source/input binding differs before execution")
        for field in ("source_manifest", "prompt", "packet", "metadata"):
            if digest(_inside(root, task[field]).read_bytes()) != task[field + "_sha256"]:
                raise ValueError("Assigned input changed before claim")
    ledger.claim(name)
    directory = root / "runs" / name
    try:
        directory.mkdir(parents=True, exist_ok=False)
        workspace, state = directory / "workspace", directory / "agent_state"
        workspace.mkdir()
        state.mkdir()
        (state / "home").mkdir()
        started_preparation = time.monotonic()
        materialize_source(root, task, workspace / "repo")
        before = inventory(workspace / "repo")
        if before != task["source_inventory"]:
            raise ValueError("Materialized source differs")
        packet = ((root / task["packet"]).read_bytes().decode("utf-8")
                  if cell["reference_policy"] == "multiref" else "")
        prompt = ((root / task["prompt"]).read_bytes().decode("utf-8") + "\n"
                  + protocol["common_guidance"] + "\n\n" + packet)
        (directory / "prompt.txt").write_text(prompt)
        (workspace / "initial_packet.txt").write_text(packet)
        base = sandbox(workspace, state, protocol["runtime"], cell["backend"])
        subprocess.run(base + ["/sandbox/bin/bash", "-c", "true"], check=True, timeout=30,
                       env={"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"},
                       stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        attempt = {
            "instance_id": task["instance_id"], "project": task["project"], "view": "th",
            "condition": cell["id"], "backend": cell["backend"],
            "reference_policy": cell["reference_policy"], "replicate": 0, "phase": phase,
            "started_at": time.time(), "protocol_sha256": digest(protocol_path.read_bytes()),
            "initial_packet_sha256": digest(packet), "initial_packet_bytes": len(packet.encode()),
            "source_inventory_sha256": digest(json.dumps(before, sort_keys=True)),
        }
        if protocol.get("_implementation_amendment"):
            attempt["implementation_amendment"] = protocol["_implementation_amendment"]
        if binding is not None:
            attempt.update(input_protocol=binding["input_protocol"],
                           implementation_version=implementation_identity(protocol["_implementation_chain"]),
                           generation_binding_sha256=task_sha256(binding),
                           source_manifest_sha256=task["source_manifest_sha256"],
                           initial_prompt_sha256=digest(prompt))
        freeze(directory / "attempt.json", attempt)
        budget = LedgerBudget(ledger, name, limits)
        environment = {
            "DEEPSEEK_API_KEY": os.environ["DEEPSEEK_API_KEY"],
            "DEEPSEEK_MODEL": protocol["provider"]["model"],
            "DEEPSEEK_BASE_URL": protocol["provider"]["base_url"],
        }
        preparation_seconds = time.monotonic() - started_preparation
        started = time.monotonic()
        with NativeForwarder(environment, directory / "provider", budget,
                             wire="responses" if cell["backend"] == "codex" else "chat",
                             max_output_tokens=limits["output_tokens_per_request"]) as proxy:
            argv, child = invocation(cell["backend"], protocol["provider"]["model"],
                                     proxy.base_url, limits["requests"])
            with (directory / "events.jsonl").open("x") as stream:
                process = subprocess.Popen(base + argv, env=child, stdin=subprocess.PIPE,
                                           stdout=stream, stderr=subprocess.STDOUT, start_new_session=True)
                try:
                    process.communicate(input=prompt.encode(), timeout=limits["seconds"])
                    exit_code = process.returncode
                except subprocess.TimeoutExpired:
                    os.killpg(process.pid, signal.SIGTERM)
                    try:
                        process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        os.killpg(process.pid, signal.SIGKILL)
                        process.wait()
                    exit_code = 124
            generation_seconds = time.monotonic() - started
        elapsed_with_drain = time.monotonic() - started
        parsed = parse_backend_events(directory / "events.jsonl", cell["backend"])
        collected = collect_workspace(workspace / "repo", before, task["acceptance"])
        prediction = {"instance_id": task["instance_id"], "view": "th",
                      "model_name_or_path": protocol["provider"]["model"] + "-" + cell["id"],
                      "files": collected.pop("files")}
        freeze(directory / "prediction.json", prediction)
        freeze(directory / "fixture_delta.json", collected)
        # Archive all changed bytes, including invalid changes, before deleting
        # this attempt's disposable workspace.
        delta_files = []
        for changed in collected["changed_files"]:
            candidate = workspace / "repo" / changed
            if candidate.is_file() and not candidate.is_symlink():
                raw = candidate.read_bytes()
                target = directory / "delta_blobs" / digest(raw)
                target.parent.mkdir(exist_ok=True)
                if not target.exists():
                    target.write_bytes(raw)
                delta_files.append({"path": changed, "sha256": digest(raw)})
        freeze(directory / "delta_archive.json", {
            "files": delta_files, "deleted_files": collected["deleted_files"],
            "symlinks": collected["symlinks"], "initial_source_manifest": task["source_manifest"]})
        packet_modified = digest((workspace / "initial_packet.txt").read_bytes()) != digest(packet)
        totals = receipt_totals(directory)
        requests = sorted((directory / "provider").glob("*/request.json"))
        first = read(requests[0]) if requests else {}
        inspection = inspect_first_request(first, cell["backend"], packet)
        freeze(directory / "upstream_system.json", inspection.pop("system"))
        deltas = [read(p) for p in (directory / "provider").glob("*/request_delta.json")]
        preserved = bool(deltas) and all(all(d["content_fields_unchanged"].values())
                                        and not d["workflow_injection"] for d in deltas)
        infrastructure = bool(budget.fault or packet_modified or totals["unknown_or_fault_receipts"]
                              or not all(inspection.values()) or not preserved)
        qualified = phase != "qualification" or qualification_passed(
            task, collected, parsed, exit_code, budget.blocked, infrastructure)
        infrastructure |= not qualified
        result = {
            **attempt, "exit_code": exit_code, "provider_fault": budget.fault,
            "upstream_requests": budget.count, "generation_seconds": generation_seconds,
            "elapsed_with_receipt_drain_seconds": elapsed_with_drain,
            "preparation_seconds": preparation_seconds, "agent_usage": parsed,
            "changed_files": collected["changed_files"], "deleted_files": collected["deleted_files"],
            "out_of_scope_modified_files": collected["out_of_scope_modified_files"],
            "fixture_delta": collected, "packet_modified": packet_modified,
            "first_request_validation": inspection, "conversational_fields_preserved": preserved,
            "custom_build_system_override": False, "budget_exhausted": bool(budget.blocked and not budget.fault),
            "budget_stop_reason": budget.blocked,
            "integrity_valid": collected["integrity_valid"] and not packet_modified,
            "infrastructure_error": infrastructure, "usage": totals,
            "qualification_passed": qualified if phase == "qualification" else None,
            "status": "infrastructure_fault_no_retry" if infrastructure else
                      "invalid_source_modification" if not collected["integrity_valid"] else
                      "bounded_output_retained" if budget.blocked or exit_code == 124 else
                      "agent_fault_output_retained" if exit_code or parsed["errors"] or not parsed["session"] else
                      "generated_not_yet_evaluated",
        }
        freeze(directory / "result.json", result)
        ledger.complete(name, result_sha256=digest((directory / "result.json").read_bytes()),
                        infrastructure_error=infrastructure)
        if not retain_workspaces:
            shutil.rmtree(workspace)
            shutil.rmtree(state)
            freeze(directory / "workspace_retirement.json", {
                "retired_at": time.time(), "scope": "Only this attempt's disposable workspace and agent state",
                "retained": ["prediction.json", "fixture_delta.json", "delta_archive.json",
                             "delta_blobs", "events.jsonl", "provider"],
            })
        return result
    except Exception as error:
        # Do not conceal a paid call or accidentally recreate a claimed attempt.
        if ledger.snapshot()["jobs"][name]["status"] == "running":
            ledger.interrupt(name, error)
        raise


# --- DELTA 3 (optional): wait for free disk space BEFORE a block is reserved -------------------------------------------------
# The original code returns the sticky status "storage_floor_before_complete_block" the moment free space is below
# storage_floor_bytes + 4 x the block's source bytes, and the pinned controller turns that status into a permanent
# stopped_for_review.  The helpers below only delay that return while the block holds NOTHING: they run before
# parent.reserve_block, they touch no funding registry, no ledger and no file, and they read only shutil.disk_usage.
# After the bound the original status is returned unchanged.  MULTIREF_STORAGE_WAIT_MAX_SECONDS: digits only, 0 = never wait
# (the original behaviour), 1..86400 = bound in seconds, absent = 1800, anything else = 0 (never worse than the original).
STORAGE_WAIT_ENV = "MULTIREF_STORAGE_WAIT_MAX_SECONDS"
STORAGE_WAIT_DEFAULT_SECONDS = 1800
STORAGE_WAIT_LIMIT_SECONDS = 86400
STORAGE_WAIT_POLL_SECONDS = 60


def _storage_wait_bound(environ=None):
    raw = (os.environ if environ is None else environ).get(STORAGE_WAIT_ENV)
    if raw is None:
        return STORAGE_WAIT_DEFAULT_SECONDS
    if raw.isascii() and raw.isdigit() and len(raw) <= 6 and int(raw) <= STORAGE_WAIT_LIMIT_SECONDS:
        return int(raw)
    print("storage wait: invalid %s=%r ignored (no wait)" % (STORAGE_WAIT_ENV, raw), file=sys.stderr, flush=True)
    return 0


def _await_free_space(root, needed, free, *, bound=None):
    """Return the last observed free bytes: `free` itself when there is nothing to wait for; otherwise poll (every
    STORAGE_WAIT_POLL_SECONDS at most) until free >= needed or `bound` seconds have passed, observing once more after the last sleep."""
    bound = _storage_wait_bound() if bound is None else bound
    if free >= needed or bound <= 0:
        return free
    start = time.monotonic()
    print("storage wait: free %d < needed %d bytes; waiting up to %d s, nothing is reserved meanwhile" % (free, needed, bound),
          file=sys.stderr, flush=True)
    while free < needed:
        remaining = bound - (time.monotonic() - start)
        if remaining <= 0:
            break
        time.sleep(min(STORAGE_WAIT_POLL_SECONDS, remaining))
        free = shutil.disk_usage(root).free
    print("storage wait: %s after %.0f s (free %d, needed %d)" % ("resolved" if free >= needed else "timed out", time.monotonic() - start, free, needed),
          file=sys.stderr, flush=True)
    return free


def run_campaign(protocol_path, *, phase="main", max_blocks=None, retain_workspaces=False, implementation_chain=None):
    """Resume only unattempted jobs; ambiguous/interrupted attempts stop dispatch."""
    path = Path(protocol_path).resolve()
    protocol = validate_campaign(path, implementation_chain=implementation_chain)
    chain = protocol.get("_implementation_chain")
    if chain and phase != "main":
        raise ValueError("Chained input amendment cannot repeat qualification")
    protocol["_implementation_amendment"] = chain["version"] if chain else verify_implementation(path, protocol)
    if phase not in ("main", "qualification"):
        raise ValueError("Unknown phase")
    if max_blocks is not None and (type(max_blocks) is not int or max_blocks < 1):
        raise ValueError("max_blocks must be a positive integer")
    if not os.environ.get("DEEPSEEK_API_KEY"):
        raise ValueError("DEEPSEEK_API_KEY required in parent process")
    # Authenticate the existing registration before opening a mutable local ledger.
    parent = _campaign_funding(path, protocol)
    namespace = protocol["parent_funding"]["namespace"] if parent else None
    root, ledger = path.parent, _ledger(path.parent, protocol)
    if (root / "generation_seal.json").exists():
        raise RuntimeError("A sealed campaign cannot resume generation")
    with (root / "dispatch.lock").open("a") as dispatch:
        fcntl.flock(dispatch, fcntl.LOCK_EX | fcntl.LOCK_NB)
        current = ledger.snapshot()
        if current.get("sealed") or current.get("sealing"):
            raise RuntimeError("Terminal generation seal has started; dispatch cannot resume")
        if parent:
            unresolved = _reconcile_funding(parent, protocol, current)
            if unresolved:
                return {"status": "parent_funding_review_required", "unresolved_blocks": unresolved,
                        "budget": current, "parent_funding": parent.snapshot()["totals"]}
        if current["fault"]:
            return {"status": "infrastructure_review_required", "budget": current}
        # This lock excludes any live dispatcher. A remaining running claim is
        # necessarily an interrupted attempt, not permission to regenerate it.
        if chain:
            unresolved = [key for key, job in current["jobs"].items()
                          if job["status"] not in ("completed", "infrastructure_fault")]
            if unresolved:
                # An admitted but unfinalized v3 block is an ambiguous prior
                # dispatch. Preserve it byte-for-byte; never re-claim a cell.
                return {"status": "infrastructure_review_required", "unresolved_claims": unresolved,
                        "budget": current, "input_assignment_progress": input_assignment_progress(chain, current)}
        stale = [key for key, job in current["jobs"].items() if job["status"] == "running"]
        if stale:
            for key in stale:
                ledger.interrupt(key, "Dispatcher restarted with an unresolved running claim")
            return {"status": "infrastructure_review_required", "budget": ledger.snapshot()}
        if phase == "main":
            qualifications = [job_name(t["instance_id"], c["id"], "qualification")
                              for t in protocol["qualification_tasks"] for c in CELLS]
            if any(current["jobs"].get(key, {}).get("status") != "completed" for key in qualifications):
                raise RuntimeError("Frozen qualification panel must finish before main dispatch")
        blocks = 0
        for registered_task, cells in schedule_campaign(protocol, phase):
            if chain and registered_task["instance_id"] not in chain["_assignment"]["tasks"]:
                continue
            task = resolve_task_input(registered_task, chain["_assignment"]) if chain else registered_task
            binding = generation_binding(path, registered_task, chain["_assignment"], chain) if chain else None
            jobs = [job_name(task["instance_id"], cell["id"], phase) for cell in cells]
            current = ledger.snapshot()
            final_states = ("completed", "infrastructure_fault") if chain or parent else ("completed",)
            if all(current["jobs"].get(key, {}).get("status") in final_states for key in jobs):
                continue
            if (chain or parent) and any(key in current["jobs"] for key in jobs):
                raise ValueError("A partially admitted or unresolved input-assignment block cannot resume")
            required_bytes = sum((root / "blobs" / sha).stat().st_size
                                 for sha in task["source_inventory"].values()) * 4
            floor_needed = required_bytes + protocol["storage_floor_bytes"]
            # delta 3: wait here (nothing reserved yet); the bound passed, the original status below is returned unchanged
            if _await_free_space(root, floor_needed, shutil.disk_usage(root).free) < floor_needed:
                result = {"status": "storage_floor_before_complete_block",
                        "required_workspace_bytes": required_bytes,
                        "storage_floor_bytes": protocol["storage_floor_bytes"], "budget": ledger.snapshot()}
                save(root / "dispatch_state.json", result)
                return result
            block_id = phase + "_" + digest(task["instance_id"])[:16]
            if parent:
                reserved, reason = parent.reserve_block(namespace, block_id, jobs, phase,
                    wires={key: "chat" if cell["backend"] == "opencode" else "responses"
                           for cell, key in zip(cells, jobs)})
                if not reserved:
                    return {"status": reason, "budget": current,
                            "completed_blocks_this_call": blocks,
                            "parent_funding": parent.snapshot()["totals"]}
            if chain:
                admitted, reason = ledger.admit_block(block_id, jobs, phase, generation_binding=binding)
            else:
                admitted, reason = ledger.admit_block(block_id, jobs, phase)
            if not admitted:
                return {"status": reason, "budget": ledger.snapshot(), "completed_blocks_this_call": blocks}
            if parent:
                parent.claim_block(namespace, block_id)
            pending = [(cell, key) for cell, key in zip(cells, jobs)
                       if ledger.snapshot()["jobs"][key]["status"] == "unattempted"]
            errors = []
            with ThreadPoolExecutor(max_workers=4) as pool:
                futures = [pool.submit(_execute, path, protocol, task, cell, phase, ledger,
                                       retain_workspaces) for cell, _ in pending]
                for future in futures:
                    try:
                        result = future.result()
                        if result["infrastructure_error"]:
                            errors.append(result["condition"] + ": infrastructure fault")
                    except Exception as error:
                        errors.append(str(error))
            blocks += 1
            if parent:
                current = ledger.snapshot()
                if not all(current["jobs"][key]["status"] in ("completed", "infrastructure_fault") for key in jobs):
                    return {"status": "parent_funding_review_required", "unresolved_blocks": [block_id],
                            "errors": errors, "budget": current,
                            "parent_funding": parent.snapshot()["totals"]}
                # Includes finalized infrastructure faults: known usage settles,
                # while every ambiguous request keeps its full residual liability.
                parent.settle_block(namespace, block_id)
            if errors:
                return {"status": "infrastructure_review_required", "errors": errors,
                        "budget": ledger.snapshot()}
            if max_blocks is not None and blocks >= max_blocks:
                return {"status": "bounded_dispatch_complete", "completed_blocks_this_call": blocks,
                        "budget": ledger.snapshot()}
    final_budget = ledger.snapshot()
    result = {"status": phase + "_generation_complete", "budget": final_budget}
    if chain: result["input_assignment_progress"] = input_assignment_progress(chain, final_budget)
    return result


def input_assignment_progress(chain, budget):
    """Compact operational status; finalized infrastructure faults stay missing scientifically."""
    allowed = chain["_assignment"]["allowed_job_ids"]
    pending = [name for name in allowed if name not in budget["jobs"]]
    counts = {}
    for name in allowed:
        status = budget["jobs"].get(name, {}).get("status", "unattempted")
        counts[status] = counts.get(status, 0) + 1
    return {"planned": len(allowed), "status_counts": counts,
            "pending_allowed_job_ids": pending,
            "operationally_finished": all(budget["jobs"].get(name, {}).get("status")
                in ("completed", "infrastructure_fault") for name in allowed),
            "unresolved_claims": [name for name in allowed if name in budget["jobs"]
                and budget["jobs"][name]["status"] not in ("completed", "infrastructure_fault")]}


def campaign_status(protocol_path):
    path = Path(protocol_path).resolve()
    protocol = validate_campaign(path, allow_synthetic=True, verify_blobs=False, check_implementation=False)
    budget = _ledger(path.parent, protocol).snapshot()
    counts = {}
    for task in protocol["tasks"]:
        for cell in CELLS:
            state = budget["jobs"].get(job_name(task["instance_id"], cell["id"]), {}).get("status", "unattempted")
            counts[state] = counts.get(state, 0) + 1
    return {"schema": SCHEMA, "main_attempts": protocol["maximum_main_attempts"],
            "main_status_counts": counts, "budget": budget,
            "sealed": (path.parent / "generation_seal.json").exists()}



def _archive_hashes(directory):
    return {p.relative_to(directory).as_posix(): digest(p.read_bytes())
            for p in sorted(directory.rglob("*")) if p.is_file()
            and p.relative_to(directory).parts[0] not in ("workspace", "agent_state")}


def _receipt_cost_nanodollars(directory):
    return sum(usage_cost(row["usage"]) for row in
               (read(p) for p in (directory / "provider").glob("*/receipt.json"))
               if valid_usage(row.get("usage")))


def _seal_bytes(path, raw):
    """Publish once atomically, or verify an identical interrupted seal artifact."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        if path.read_bytes() != raw:
            raise ValueError("An existing terminal seal artifact differs")
        return
    descriptor, temporary = tempfile.mkstemp(prefix=".sealing-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.link(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def _seal_json(path, value):
    _seal_bytes(path, (json.dumps(value, indent=2, ensure_ascii=False) + "\n").encode())


def _finalized_archive(root, protocol_hash, task, cell, phase, job, complete,
                       prediction_eligible=None):
    name = job_name(task["instance_id"], cell["id"], phase)
    directory = root / "runs" / name
    result, prediction = read(directory / "result.json"), read(directory / "prediction.json")
    if (result["instance_id"], result["condition"], result["replicate"], result["phase"]) != (
            task["instance_id"], cell["id"], 0, phase):
        raise ValueError("Attempt identity mismatch")
    if result["protocol_sha256"] != protocol_hash:
        raise ValueError("Attempt generated under a different protocol")
    if prediction["instance_id"] != task["instance_id"] or prediction["view"] != "th":
        raise ValueError("Prediction identity mismatch")
    if digest((directory / "result.json").read_bytes()) != job["result_sha256"]:
        raise ValueError("Completed result differs from budget ledger")
    if phase == "qualification" and job["status"] == "completed" and not result.get("qualification_passed"):
        raise ValueError("Completed qualification lacks a successful native tool write")
    if result["usage"] != receipt_totals(directory):
        raise ValueError("Usage differs from preserved provider receipts")
    if _receipt_cost_nanodollars(directory) != job["spent_nanodollars"]:
        raise ValueError("Known provider fees differ from budget ledger")
    hashes = _archive_hashes(directory)
    required = {"result.json", "prediction.json", "fixture_delta.json", "attempt.json"}
    if not required <= hashes.keys():
        raise ValueError("Finalized attempt lacks its evidence")
    archived = {"instance_id": task["instance_id"], "condition": cell["id"],
            "replicate": 0, "phase": phase, "directory": directory.relative_to(root).as_posix(),
            "sha256": hashes, "in_complete_block": complete}
    if prediction_eligible is not None:
        archived["prediction_eligible"] = prediction_eligible
    return archived, prediction


def legacy_seal_campaign(protocol_path, *, allow_partial=False, allow_synthetic=False):
    """Terminal seal; export each completed attempt independently of its siblings."""
    path = Path(protocol_path).resolve()
    protocol = validate_campaign(path, allow_synthetic=allow_synthetic)
    implementation = verify_implementation(path, protocol)
    root, ledger = path.parent, _ledger(path.parent, protocol)
    if (root / "generation_seal.json").exists() and (root / "generation_seal.sha256").exists():
        raise FileExistsError("Campaign already sealed")
    with (root / "dispatch.lock").open("a") as dispatch:
        fcntl.flock(dispatch, fcntl.LOCK_EX | fcntl.LOCK_NB)
        budget = ledger.snapshot()
        if any(job["status"] == "running" for job in budget["jobs"].values()):
            raise ValueError("Cannot seal active generation")
        attempts, qualifications, unfinalized, pending, eligible = [], [], [], [], []
        predictions = {cell["id"]: [] for cell in CELLS}
        for phase, tasks in (("main", protocol["tasks"]), ("qualification", protocol["qualification_tasks"])):
            for task in tasks:
                names = [job_name(task["instance_id"], cell["id"], phase) for cell in CELLS]
                complete = all(budget["jobs"].get(name, {}).get("status") == "completed" for name in names)
                if phase == "main":
                    if complete:
                        eligible.append(task["instance_id"])
                    else:
                        pending.append({"instance_id": task["instance_id"], "cells": {
                            cell["id"]: budget["jobs"].get(name, {}).get("status", "unattempted")
                            for cell, name in zip(CELLS, names)}})
                for cell, name in zip(CELLS, names):
                    job = budget["jobs"].get(name)
                    if not job or job["status"] == "unattempted":
                        continue
                    directory = root / "runs" / name
                    if job["status"] not in ("completed", "infrastructure_fault"):
                        unfinalized.append({
                            "instance_id": task["instance_id"], "condition": cell["id"],
                            "replicate": 0, "phase": phase, "status": job["status"],
                            "directory": directory.relative_to(root).as_posix(),
                            "sha256": _archive_hashes(directory), "usage": receipt_totals(directory),
                            "known_receipt_nanodollars": _receipt_cost_nanodollars(directory),
                            "ledger_spent_nanodollars": job["spent_nanodollars"],
                            "remaining_reservation_nanodollars": job["remaining_reservation_nanodollars"],
                            "pending_request": job["pending"], "in_complete_block": False,
                        })
                        continue
                    archived, prediction = _finalized_archive(
                        root, digest(path.read_bytes()), task, cell, phase, job, complete,
                        prediction_eligible=phase == "main" and job["status"] == "completed")
                    (attempts if phase == "main" else qualifications).append(archived)
                    if archived["prediction_eligible"]:
                        predictions[cell["id"]].append(prediction)
        if pending and not allow_partial:
            raise ValueError("Incomplete panel: explicit partial terminal seal required")
        # From this point generation can never restart, including after a crash.
        # A repeat seal safely publishes identical already-computed artifacts.
        with ledger.transaction() as state:
            state["sealing"] = True
        budget = ledger.snapshot()
        hashes = {}
        for cell, rows in predictions.items():
            destination = root / "predictions" / "r0" / (cell + ".jsonl")
            _seal_bytes(destination, "".join(json.dumps(row) + "\n" for row in rows).encode())
            hashes[destination.relative_to(root).as_posix()] = digest(destination.read_bytes())
        _seal_json(root / "sealed_budget.json", budget)
        seal = {
            "schema": SCHEMA, "status": "all_generation_outputs_frozen_before_evaluator_scoring",
            "synthetic": protocol["synthetic"], "partial": bool(pending),
            "prediction_eligibility": "completed_attempts",
            "implementation_amendment": implementation,
            "protocol_sha256": digest(path.read_bytes()), "attempts": attempts,
            "qualification_attempts": qualifications, "unfinalized_attempts": unfinalized,
            "prediction_sha256": hashes, "pending": pending, "complete_target_ids": eligible,
            "registered_target_ids": [t["instance_id"] for t in protocol["tasks"]],
            "budget_sha256": digest((root / "sealed_budget.json").read_bytes()),
            "qualification": {"attempts": protocol["maximum_qualification_attempts"],
                              "cost_is_included_in_campaign_budget": True},
        }
        _seal_json(root / "generation_seal.json", seal)
        _seal_bytes(root / "generation_seal.sha256", (digest((root / "generation_seal.json").read_bytes()) + "\n").encode())
        with ledger.transaction() as state:
            state["sealed"] = True
        return seal


def legacy_verify_campaign_seal(seal_path):
    """Evaluation verification independent of subsequent package implementation changes."""
    path = Path(seal_path).resolve()
    if digest(path.read_bytes()) != path.with_suffix(".sha256").read_text().strip():
        raise ValueError("Generation seal changed")
    seal = read(path)
    if (seal.get("schema") != SCHEMA or seal["synthetic"]
            or seal.get("status") != "all_generation_outputs_frozen_before_evaluator_scoring"):
        raise ValueError("Evaluation requires a real campaign seal")
    protocol = validate_campaign(path.parent / "protocol.json", verify_blobs=False, check_implementation=False)
    implementation = verify_implementation(path.parent / "protocol.json", protocol)
    if seal.get("implementation_amendment") != implementation:
        raise ValueError("Sealed implementation amendment changed")
    policy = seal.get("prediction_eligibility", "complete_four_cell_blocks")
    if policy not in ("completed_attempts", "complete_four_cell_blocks"):
        raise ValueError("Unsupported prediction eligibility policy")
    if seal["protocol_sha256"] != digest((path.parent / "protocol.json").read_bytes()):
        raise ValueError("Sealed protocol changed")
    if seal["budget_sha256"] != digest((path.parent / "sealed_budget.json").read_bytes()):
        raise ValueError("Sealed budget changed")
    budget = read(path.parent / "sealed_budget.json")
    if not budget.get("sealing"):
        raise ValueError("Budget does not close generation")
    registered = [task["instance_id"] for task in protocol["tasks"]]
    complete = seal["complete_target_ids"]
    expected_complete = [tid for tid in registered if all(
        budget["jobs"].get(job_name(tid, cell["id"]), {}).get("status") == "completed" for cell in CELLS)]
    expected_pending = [{"instance_id": tid, "cells": {
        cell["id"]: budget["jobs"].get(job_name(tid, cell["id"]), {}).get("status", "unattempted")
        for cell in CELLS}} for tid in registered if tid not in expected_complete]
    if (seal["registered_target_ids"] != registered or complete != expected_complete
            or seal["pending"] != expected_pending or seal["partial"] != bool(expected_pending)):
        raise ValueError("Sealed completion panel differs from registered jobs")
    task_lookup = {phase: {t["instance_id"]: t for t in tasks} for phase, tasks in (
        ("main", protocol["tasks"]), ("qualification", protocol["qualification_tasks"]))}
    seen, exported = set(), {cell["id"]: [] for cell in CELLS}
    for field, phase in (("attempts", "main"), ("qualification_attempts", "qualification"),
                         ("unfinalized_attempts", None)):
        for attempt in seal[field]:
            actual_phase = phase or attempt["phase"]
            key = (actual_phase, attempt["instance_id"], attempt["condition"], attempt["replicate"])
            if (key in seen or key[0] not in task_lookup or key[1] not in task_lookup[key[0]]
                    or key[2] not in protocol["arms"] or key[3] != 0):
                raise ValueError("Duplicate or invalid sealed attempt")
            seen.add(key)
            name = job_name(key[1], key[2], key[0])
            if attempt["directory"] != "runs/" + name:
                raise ValueError("Sealed attempt directory identity differs")
            directory = _inside(path.parent, attempt["directory"])
            if _archive_hashes(directory) != attempt["sha256"]:
                raise ValueError("Sealed output or receipt changed")
            job = budget["jobs"].get(name, {})
            if field == "unfinalized_attempts":
                if (job.get("status") not in ("interrupted",)
                        or attempt["status"] != job["status"]
                        or attempt["usage"] != receipt_totals(directory)
                        or attempt["known_receipt_nanodollars"] != _receipt_cost_nanodollars(directory)
                        or attempt["ledger_spent_nanodollars"] != job["spent_nanodollars"]
                        or attempt["remaining_reservation_nanodollars"] != job["remaining_reservation_nanodollars"]
                        or attempt["pending_request"] != job["pending"]):
                    raise ValueError("Interrupted evidence disagrees with reserved liability")
                continue
            cell = next(cell for cell in CELLS if cell["id"] == key[2])
            archived, prediction = _finalized_archive(
                path.parent, seal["protocol_sha256"], task_lookup[key[0]][key[1]], cell,
                key[0], job, attempt["in_complete_block"],
                prediction_eligible=(key[0] == "main" and job["status"] == "completed")
                if policy == "completed_attempts" else None)
            if archived != attempt:
                raise ValueError("Finalized archive changed")
            result = read(directory / "result.json")
            if key[0] == "main":
                if attempt["in_complete_block"] != (key[1] in complete):
                    raise ValueError("Attempt block eligibility changed")
                eligible = (attempt["prediction_eligible"] if policy == "completed_attempts"
                            else attempt["in_complete_block"])
                if eligible:
                    if result["infrastructure_error"] or result["usage"]["unknown_or_fault_receipts"]:
                        raise ValueError("Unmeasured output in complete block")
                    exported[key[2]].append(prediction)
    expected_seen = {(phase, tid, cell["id"], 0) for phase, tasks in task_lookup.items() for tid in tasks
                     for cell in CELLS if budget["jobs"].get(job_name(tid, cell["id"], phase), {}).get(
                         "status", "unattempted") != "unattempted"}
    if seen != expected_seen:
        raise ValueError("A claimed job is missing preserved evidence")
    expected_exports = {"predictions/r0/" + cell["id"] + ".jsonl" for cell in CELLS}
    if set(seal["prediction_sha256"]) != expected_exports:
        raise ValueError("A prediction export cell is missing")
    for name, expected_hash in seal["prediction_sha256"].items():
        destination = _inside(path.parent, name)
        if digest(destination.read_bytes()) != expected_hash:
            raise ValueError("Sealed prediction export changed")
        rows = [json.loads(line) for line in destination.read_text().splitlines() if line.strip()]
        if rows != exported[destination.stem]:
            raise ValueError("Prediction export differs from sealed attempts")
    if budget["spent_nanodollars"] != sum(j["spent_nanodollars"] for j in budget["jobs"].values()):
        raise ValueError("Budget sum does not reconcile")
    return protocol, seal


def seal_campaign(protocol_path, *, allow_partial=False, allow_synthetic=False,
                  implementation_chain=None, input_assignment=None):
    if implementation_chain is None and input_assignment is None:
        return legacy_seal_campaign(protocol_path, allow_partial=allow_partial, allow_synthetic=allow_synthetic)
    if implementation_chain is None or input_assignment is None:
        raise ValueError("Chained seal requires both implementation and input assignment")
    from .quarantine_seal import seal_campaign as chained_seal
    return chained_seal(protocol_path,implementation_chain=implementation_chain,input_assignment=input_assignment,
                        allow_partial=allow_partial,allow_synthetic=allow_synthetic)


def verify_campaign_seal(seal_path):
    schema=read(seal_path).get("schema")
    if schema == "mulref.campaign/3":
        from .quarantine_seal import verify_campaign_seal as chained_verify
        return chained_verify(seal_path)
    if schema != SCHEMA:
        raise ValueError("Unsupported generation seal schema")
    return legacy_verify_campaign_seal(seal_path)
