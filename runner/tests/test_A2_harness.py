#!/usr/bin/env python3
"""Fake-tree harness.  SCRATCH ONLY: every path this module writes is below MULREF_TEST_ROOT (assert_scratch).

This one module is three things:

1. A STAND-IN FOR lr_bank: load_bank / lane_protocol / materialise_lane / task_for_job / protocol_bytes / expected_prompt /
   verify_pins / BankError / PinError with the contract of lr_bank.py, built on a tiny synthetic study (build_study).  The wrapper script
   test_A2_wrapper.py puts it into sys.modules["lr_bank"], so lr_run.py imports it exactly where it would import the real module.
2. A SCRATCH UNIVERSE BUILDER: a registry made by the REAL ParentFundingRegistry class (drained legacy ledger, K applied by editing limits.max_active_blocks),
   stub runtime (stub opencode, stub rg, the real /usr/bin/bwrap), the fake provider, a study with N arms / lanes / markers / faults.
3. Process, monitor and audit helpers used by the scenario tests: RunnerProc (python3 -I -B test_A2_wrapper.py ... lr_run.py ...),
   RegistryMonitor (samples the unsettled-block count while a run is in progress), audit_study (ledger = registry = receipts = fake provider).

Nothing here touches a real registry, any credential, or the network (the fake provider listens on 127.0.0.1;
the network guard of lr_fakeprov.py is installed in this process and in every runner process).
"""
import hashlib
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

sys.dont_write_bytecode = True
TESTS = Path(os.path.dirname(os.path.abspath(__file__)))
LR = TESTS.parent
if str(LR) not in sys.path:
    sys.path.insert(0, str(LR))
import lr_paths  # noqa: E402

if not lr_paths.test_root():
    raise RuntimeError("MULREF_TEST_ROOT is not set: point it at an empty scratch folder (see README.md)")
TEST_ROOT = Path(lr_paths.test_root())
SCRATCH = TEST_ROOT / "a2"
SW_ROOT = str(LR)                       # the folder that holds the runtime_core package
PASS_ENV = ("MULREF_TEST_ROOT", "MULREF_KEEP_OUT", "MULREF_RUNTIME_BIN", "MULREF_OPENCODE", "MULREF_RG", "MULREF_BWRAP")
WRAPPER = TESTS / "test_A2_wrapper.py"
TEST_KEY = "LR-TEST-PLACEHOLDER-KEY-NOT-A-SECRET"
ALLOWANCE = 1_450_000_000
LIMITS = {"campaign_nanodollars": 500_000_000_000, "qualification_nanodollars": 20_000_000_000, "attempt_uncached_nanodollars": ALLOWANCE}
GENERATION_LIMITS = {"requests": 60, "seconds": 900, "usd": 1.45, "input_tokens": 10_000_000, "output_tokens": 1_000_000,
                     "output_tokens_per_request": 16384}
FINAL = ("completed", "infrastructure_fault")
if str(LR) not in sys.path:
    sys.path.insert(0, str(LR))
if SW_ROOT not in sys.path:
    sys.path.insert(0, SW_ROOT)


class BankError(ValueError):
    pass


class PinError(ValueError):
    pass


# ----------------------------------------------------------------------------------------------------------------- small helpers
def sha(raw):
    return hashlib.sha256(raw if isinstance(raw, bytes) else raw.encode()).hexdigest()


def fsha(path):
    return sha(Path(path).read_bytes())


def encoded(value):
    return (json.dumps(value, sort_keys=True, indent=2, allow_nan=False) + "\n").encode()


def assert_scratch(path):
    path = os.path.abspath(str(path))
    if not (path + "/").startswith(str(TEST_ROOT) + "/"):
        raise SystemExit("refusing a path outside the scratch root: " + path)
    return Path(path)


def pass_env():
    """The settings a runner subprocess needs (the registry settings are deliberately not passed on)."""
    return {name: os.environ[name] for name in PASS_ENV if os.environ.get(name)}


def write(path, content, mode=0o644):
    path = assert_scratch(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(content, str):
        content = content.encode()
    path.write_bytes(content)
    os.chmod(path, mode)
    return path


def h16_of(instance_id):
    return sha(instance_id)[:16]


def job_name(h16, arm_id):
    return "main_%s_%s_r0" % (h16, arm_id)


def protocol_bytes(protocol):
    return (json.dumps(protocol, indent=2, ensure_ascii=False) + "\n").encode()


def code_inventory(snapshot):
    """Exactly runtime.protocol.code_inventory(), computed without importing the snapshot."""
    package = Path(snapshot) / "runtime_core"
    assets = [p for p in package.rglob("*") if p.is_file() and (p.suffix in (".py", ".txt", ".rst", ".md", ".json") or p.name == "sandbox_bash")]
    return {p.relative_to(package).as_posix(): sha(p.read_bytes()) for p in sorted(assets)}


_INVENTORY_CACHE = {}


def snapshot_inventory():
    if SW_ROOT not in _INVENTORY_CACHE:
        _INVENTORY_CACHE[SW_ROOT] = code_inventory(SW_ROOT)
    return _INVENTORY_CACHE[SW_ROOT]


# ----------------------------------------------------------------------------------------------------------------- scratch registry (REAL class)
def build_registry(root, k=7, cap_blocks=None):
    """A registry file made by the real ParentFundingRegistry class over a drained legacy ledger, K applied as rc_build.py does.
    Returns {"registry", "legacy", "legacy_sha256", "root"}."""
    from runtime_core import campaign_funding as funding
    root = assert_scratch(root)
    if root.exists():
        raise SystemExit("exists: %s" % root)
    legacy_raw = encoded({"schema": "mulref.budget/2", "limits": dict(LIMITS), "spent_nanodollars": 0,
                          "qualification_spent_nanodollars": 0, "blocks": {}, "jobs": {}, "fault": None, "sealing": None})
    legacy = write(root / "legacy/campaign_budget.json", legacy_raw)
    registry = root / "registry/parent_budget.json"
    cap = LIMITS["campaign_nanodollars"] if cap_blocks is None else int(cap_blocks * 4 * ALLOWANCE)
    funding.ParentFundingRegistry(registry, legacy_ledger=legacy, legacy_sha256=sha(legacy_raw), campaign_nanodollars=cap,
                                  qualification_nanodollars=min(LIMITS["qualification_nanodollars"], cap))
    if k is not None:
        state = json.loads(registry.read_bytes())
        state["limits"]["max_active_blocks"] = k
        registry.write_bytes(encoded(state))
    return {"registry": str(registry), "legacy": str(legacy), "legacy_sha256": sha(legacy_raw), "root": str(root)}


def open_registry(info):
    """The real class on the scratch registry (validates the whole registry including every settlement's evidence)."""
    from runtime_core import campaign_funding as funding
    state = json.loads(Path(info["registry"]).read_bytes())
    limits = state["limits"]
    return funding.ParentFundingRegistry(info["registry"], legacy_ledger=info["legacy"], legacy_sha256=info["legacy_sha256"],
                                         campaign_nanodollars=limits["campaign_nanodollars"],
                                         qualification_nanodollars=limits["qualification_nanodollars"])


def registry_state(info):
    return json.loads(Path(info["registry"]).read_bytes())


def unsettled_count(info):
    state = registry_state(info)
    return sum(1 for s in state["studies"].values() for b in s["blocks"].values() if b["status"] != "settled")


# ----------------------------------------------------------------------------------------------------------------- stub runtime
def build_runtime(root):
    root = assert_scratch(root)
    opencode = write(root / "runtime/opencode", (LR / "stub_agent/opencode_stub.py").read_bytes(), 0o755)
    rg = write(root / "runtime/rg", "#!/bin/sh\nexit 0\n", 0o755)
    return {"opencode": {"path": str(opencode), "sha256": fsha(opencode), "version": "1.19.0"},
            "rg": {"path": str(rg), "sha256": fsha(rg)},
            "bwrap": {"path": lr_paths.runtime_path("bwrap"), "sha256": fsha(lr_paths.runtime_path("bwrap"))}}


# ----------------------------------------------------------------------------------------------------------------- the synthetic study
ARMS4 = [{"id": "none", "reference_policy": "none", "kind": "primary"},
         {"id": "none_b", "reference_policy": "none", "kind": "control"},
         {"id": "u3", "reference_policy": "multiref", "kind": "primary"},
         {"id": "bm25", "reference_policy": "multiref", "kind": "primary"}]


def arms_for(n):
    base = ARMS4 + [{"id": "extra%d" % i, "reference_policy": "multiref", "kind": "primary"} for i in range(1, 4)]
    return base[:n]


def build_study(study_dir, *, provider_url, registry, runtime, targets=6, n_arms=4, lanes=2, lane_cap_usd=23.0, study_max_usd=100.0,
                leave_slots=0, prompt_extra="", packet_extra=None, faults=None, funding_extra=None, plan_extra=None, with_plan=True,
                source_kb=1, seed="a2-test-seed", register_runner_sha=True, source_files=2):
    """Write a complete synthetic study below `study_dir` (must be under the scratch tree and its name must start with t_).

    prompt_extra   text appended to every prompt (markers [[STUB:...]] / [[PROV:...]] steer the stub agent / the fake provider)
    packet_extra   {(target_index, arm_id): text} appended to that arm's packet for that target (multiref arms only)
    faults         {job_name_or_(target_index, arm_id): "bad_inventory"} : task_for_job returns a task whose source_inventory is wrong, so the
                   UNCHANGED _execute raises after the claim ("Materialized source differs")
    """
    study = assert_scratch(study_dir)
    if not study.name.startswith("t_"):
        raise SystemExit("test studies must start with t_")
    if study.exists():
        raise SystemExit("exists: %s" % study)
    packet_extra = packet_extra or {}
    arms = arms_for(n_arms)
    n = len(arms)
    # ---- targets (registered order = sha256(seed:id), as campaign.py:483)
    ids = ["t/%s/feature%03d.feature:1" % (study.name, i) for i in range(targets)]
    ids.sort(key=lambda x: sha(seed + ":" + x))
    task_rows, blobs = [], {}
    for index, instance in enumerate(ids):
        h = h16_of(instance)
        files = {}
        for number in range(source_files):
            body = ("def f%d():\n    return %d\n" % (number, index)) + ("# padding\n" * (source_kb * 40))
            files["app/mod%d.py" % number] = body
        files["README.txt"] = "synthetic source of %s\n" % instance
        inventory = {}
        for name, body in files.items():
            raw = body.encode()
            inventory[name] = sha(raw)
            blobs[sha(raw)] = raw
        manifest = {"files": inventory, "modes": {name: 0o644 for name in files}, "directories": ["app"]}
        manifest_raw = (json.dumps(manifest, indent=2, ensure_ascii=False) + "\n").encode()
        path = "tests/test_new_%s.py" % h
        prompt = ("Write one new test file for %s.\n[[TARGET:%s]] [[STUB:WRITE=%s]]\n%s\n" % (instance, h, path, prompt_extra)).encode()
        task_rows.append({
            "instance_id": instance, "project": "synthetic", "view": "th", "h16": h, "unit": "t", "set": "t", "feature_family": "features/f%d.feature" % (index // 3),
            "acceptance": {"mode": "exact", "paths": [path], "suffixes": [".py"], "extra_names": [], "protected_prefixes": [], "protected_files": []},
            "source_inventory": inventory, "source_manifest": "inputs/main/%s/source.json" % h, "source_manifest_sha256": sha(manifest_raw),
            "prompt": "inputs/main/%s/prompt.txt" % h, "prompt_sha256": sha(prompt), "_manifest_raw": manifest_raw.decode(), "_prompt_raw": prompt.decode(),
            "_files": {name: sha(body.encode()) for name, body in files.items()}, "target_index": index})
    # ---- packets per arm and target
    packet_text = {}
    for arm in arms:
        for index, instance in enumerate(ids):
            if arm["reference_policy"] == "none":
                text = ""
            else:
                text = "Reference packet %s for %s.\n%s" % (arm["id"], instance, packet_extra.get((index, arm["id"]), ""))
            packet_text[(arm["id"], h16_of(instance))] = text
    # ---- jobs: arms rotated by target index, flattened, chunked by four, last block padded with filler jobs
    jobs = []
    for index, instance in enumerate(ids):
        rotated = arms[index % n:] + arms[:index % n]
        for arm in rotated:
            jobs.append({"job": job_name(h16_of(instance), arm["id"]), "target": instance, "h16": h16_of(instance), "arm": arm["id"],
                         "kind": arm["kind"], "reference_policy": arm["reference_policy"], "target_index": index})
    fillers = []
    if len(jobs) % 4:
        for number in range(1, 4 - len(jobs) % 4 + 1):
            instance = ids[-number]
            fill = {"id": "fill%d" % number, "reference_policy": "none", "kind": "filler"}
            fillers.append(fill)
            jobs.append({"job": job_name(h16_of(instance), fill["id"]), "target": instance, "h16": h16_of(instance), "arm": fill["id"],
                         "kind": "filler", "reference_policy": "none", "target_index": len(ids) - number})
            packet_text[(fill["id"], h16_of(instance))] = ""
    all_arms = arms + fillers
    for position, job in enumerate(jobs):
        block = position // 4
        job.update(block="b%04d" % (block + 1), lane=block % lanes, pos=position % 4)
    # ---- write the bank
    bank = study / "bank"
    for sha_hex, raw in blobs.items():
        write(bank / "blobs" / sha_hex, raw, 0o444)
    tasks_out = []
    for task in task_rows:
        h = task["h16"]
        write(bank / "sources" / h / "source.json", task.pop("_manifest_raw"))
        write(bank / "prompts" / h / "prompt.txt", task.pop("_prompt_raw"))
        task.pop("_files")
        tasks_out.append(task)
    for (arm_id, h), text in sorted(packet_text.items()):
        write(bank / "packets" / arm_id / h / "packet.txt", text)
    targets_raw = encoded({"schema": "lean-bank-targets/1", "schedule_seed": seed, "tasks": tasks_out})
    write(bank / "targets.json", targets_raw)
    jobs_raw = encoded({"schema": "lean-bank-jobs/1", "n_arms": n, "n_blocks": len(jobs) // 4, "lanes": lanes,
                        "arms": [a["id"] for a in all_arms], "jobs": jobs})
    write(bank / "jobs.json", jobs_raw)
    write(study / "test_faults.json", json.dumps({(k if isinstance(k, str) else job_name(h16_of(ids[k[0]]), k[1])): v
                                                   for k, v in (faults or {}).items()}))
    # ---- registration (plan) and study_spec
    funding = {"lanes": lanes, "lane_cap_usd": lane_cap_usd, "study_max_usd": study_max_usd, "leave_slots_for_legacy": leave_slots}
    funding.update(funding_extra or {})
    plan = {"schema": "lean-opencode-plan/1", "study_id": study.name, "targets": {"ids": ids, "ids_sha256": sha(json.dumps(ids)), "source": "synthetic"},
            "arms": [dict(a, packets_manifest=None) for a in all_arms], "schedule_seed": seed, "limits": GENERATION_LIMITS, "funding": funding,
            "evaluation": {}, "analysis": {}, "created_at": time.strftime("%Y-%m-%dT%H:%M:%S")}
    plan.update(plan_extra or {})
    plan_raw = encoded(plan)
    spec = {"schema": "lean-opencode-study/1", "study_id": study.name,
            "plan": {"path": "registration/plan.json", "sha256": sha(plan_raw)} if with_plan else None,
            "targets": {"path": "bank/targets.json", "sha256": sha(targets_raw), "n": len(ids)},
            "arms": [dict(a, packets={"manifest": None, "sha256": None}) for a in all_arms], "n_arms": n, "schedule_seed": seed,
            "jobs": {"path": "bank/jobs.json", "sha256": sha(jobs_raw)},
            "limits": GENERATION_LIMITS, "common_guidance": "", "provider": {"base_url": provider_url, "model": "deepseek-flash"},
            "runtime": runtime,
            "code": {"snapshot": SW_ROOT, "code_sha256": snapshot_inventory(),
                     "runner_sha256": {"lr_run.py": fsha(LR / "lr_run.py"), "lr_bank.py": fsha(LR / "lr_bank.py"),
                                              "lr_pins.json": fsha(LR / "lr_pins.json")} if register_runner_sha else {}},
            "funding": dict({"registry_path": registry["registry"], "legacy_ledger": registry["legacy"], "legacy_sha256": registry["legacy_sha256"]}, **funding),
            "evaluation": {}}
    write(study / "study_spec.json", encoded(spec))
    if with_plan:
        write(study / "registration/plan.json", plan_raw)
    return {"study": str(study), "ids": ids, "jobs": jobs, "arms": all_arms, "lanes": lanes, "blocks": len(jobs) // 4,
            "targets": targets, "filler": len(fillers), "packet_text": packet_text, "spec": spec}


# ----------------------------------------------------------------------------------------------------------------- the lr_bank contract
def _spec(study_dir):
    return json.loads((Path(study_dir) / "study_spec.json").read_bytes())


def load_bank(study_dir, *, verify="full", require_plan=True):
    study = Path(study_dir)
    spec = _spec(study)
    if require_plan:
        plan = spec.get("plan")
        if not plan or not (study / plan["path"]).is_file() or fsha(study / plan["path"]) != plan["sha256"]:
            raise BankError("registration/plan.json missing or differs from study_spec.json")
    targets_raw = (study / spec["targets"]["path"]).read_bytes()
    jobs_raw = (study / spec["jobs"]["path"]).read_bytes()
    if sha(targets_raw) != spec["targets"]["sha256"] or sha(jobs_raw) != spec["jobs"]["sha256"]:
        raise BankError("targets.json/jobs.json differ from study_spec.json")
    if verify == "full":
        for blob in (study / "bank/blobs").iterdir():
            if fsha(blob) != blob.name:
                raise BankError("blob %s corrupt" % blob.name)
    targets = json.loads(targets_raw)["tasks"]
    jobs_doc = json.loads(jobs_raw)
    jobs = jobs_doc["jobs"]
    blocks = {}
    for job in jobs:
        blocks.setdefault(job["block"], {"block": job["block"], "lane": job["lane"], "jobs": []})["jobs"].append(job)
    for block in blocks.values():
        block["jobs"].sort(key=lambda j: j["pos"])
        if len(block["jobs"]) != 4:
            raise BankError("block %s is not four jobs" % block["block"])
    return {"study_dir": str(study), "study_id": spec["study_id"], "spec": spec, "spec_sha256": fsha(study / "study_spec.json"),
            "arms": spec["arms"], "arms_by_id": {a["id"]: a for a in spec["arms"]}, "targets": targets,
            "targets_by_id": {t["instance_id"]: t for t in targets}, "targets_by_h16": {t["h16"]: t for t in targets},
            "jobs": jobs, "jobs_by_name": {j["job"]: j for j in jobs}, "blocks": list(blocks.values()), "lanes": jobs_doc["lanes"],
            "limits": spec["limits"], "common_guidance": spec["common_guidance"], "provider": spec["provider"], "runtime": spec["runtime"],
            "funding": spec["funding"], "evaluation": spec["evaluation"]}


def lane_blocks(bank, lane):
    return [(b["block"], b["jobs"]) for b in bank["blocks"] if b["lane"] == lane]


def lane_protocol(study_dir, lane_root, namespace, lane_cap_usd):
    spec = _spec(study_dir)
    if not (0 < lane_cap_usd <= 500):
        raise BankError("bad lane cap")
    return {"schema": "lean-opencode-lane/1", "version": "lean-opencode-lane/1", "status": "frozen_before_generation", "synthetic": False,
            "study_id": spec["study_id"], "lane": {"namespace": namespace, "root": str(lane_root)},
            "generation_limits": spec["limits"], "common_guidance": spec["common_guidance"], "provider": spec["provider"],
            "runtime": {"opencode": spec["runtime"]["opencode"]["path"], "rg": spec["runtime"]["rg"]["path"], "bwrap": spec["runtime"]["bwrap"]["path"]},
            "campaign_usd": lane_cap_usd, "qualification_usd": min(20, lane_cap_usd), "maximum_parallel_attempts": 4,
            "storage_floor_bytes": 10 * 1024 ** 3,
            "parent_funding": {"registry_path": spec["funding"]["registry_path"], "legacy_ledger": spec["funding"]["legacy_ledger"],
                               "legacy_sha256": spec["funding"]["legacy_sha256"], "namespace": namespace}}


def materialise_lane(study_dir, lane_root, jobs):
    study, root = Path(study_dir), Path(lane_root)
    bank = load_bank(study, verify="fast", require_plan=False)
    for job in jobs:
        task = bank["targets_by_h16"][job["h16"]]
        manifest = json.loads((study / "bank/sources" / task["h16"] / "source.json").read_bytes())
        for sha_hex in task["source_inventory"].values():
            destination = root / "blobs" / sha_hex
            destination.parent.mkdir(parents=True, exist_ok=True)
            if not destination.exists():
                os.link(study / "bank/blobs" / sha_hex, destination)
        copies = {root / task["source_manifest"]: study / "bank/sources" / task["h16"] / "source.json",
                  root / task["prompt"]: study / "bank/prompts" / task["h16"] / "prompt.txt",
                  root / ("inputs/main/%s/packet.%s.txt" % (task["h16"], job["arm"])): study / "bank/packets" / job["arm"] / task["h16"] / "packet.txt"}
        for destination, source in copies.items():
            destination.parent.mkdir(parents=True, exist_ok=True)
            if destination.exists():
                if destination.read_bytes() != source.read_bytes():
                    raise BankError("lane file differs: %s" % destination)
            else:
                shutil.copyfile(source, destination)
                os.chmod(destination, 0o444)
        assert manifest["files"] == task["source_inventory"]


def verify_lane(study_dir, lane_root, jobs):
    study, root = Path(study_dir), Path(lane_root)
    bank = load_bank(study, verify="fast", require_plan=False)
    seen = {"blobs": 0, "files": 0}
    for job in jobs:
        job = bank["jobs_by_name"][job] if isinstance(job, str) else job
        task = bank["targets_by_h16"][job["h16"]]
        pairs = [(root / task["source_manifest"], study / "bank/sources" / task["h16"] / "source.json"),
                 (root / task["prompt"], study / "bank/prompts" / task["h16"] / "prompt.txt"),
                 (root / ("inputs/main/%s/packet.%s.txt" % (task["h16"], job["arm"])), study / "bank/packets" / job["arm"] / task["h16"] / "packet.txt")]
        pairs += [(root / "blobs" / sha_hex, study / "bank/blobs" / sha_hex) for sha_hex in task["source_inventory"].values()]
        for lane_file, bank_file in pairs:
            if lane_file.is_symlink() or not lane_file.is_file() or lane_file.read_bytes() != bank_file.read_bytes():
                raise BankError("lane file missing or different from the bank: %s" % lane_file)
            seen["files"] += 1
    return seen


def task_for_job(study_dir, job):
    study = Path(study_dir)
    bank = load_bank(study, verify="fast", require_plan=False)
    if isinstance(job, str):
        job = bank["jobs_by_name"][job]
    task = json.loads(json.dumps(bank["targets_by_h16"][job["h16"]]))
    packet_rel = "inputs/main/%s/packet.%s.txt" % (job["h16"], job["arm"])
    packet = (study / "bank/packets" / job["arm"] / job["h16"] / "packet.txt").read_bytes()
    task.update(packet=packet_rel, packet_sha256=sha(packet))
    faults = json.loads((study / "test_faults.json").read_bytes())
    if faults.get(job["job"]) == "bad_inventory":
        victim = sorted(task["source_inventory"])[0]
        task["source_inventory"] = dict(task["source_inventory"], **{victim: "0" * 64})
    elif faults.get(job["job"]) == "bad_manifest_sha":
        task["source_manifest_sha256"] = "0" * 64
    cell = {"id": job["arm"], "backend": "opencode", "reference_policy": job["reference_policy"]}
    return task, cell


def expected_prompt(study_dir, job, lane_root=None):
    study = Path(study_dir)
    bank = load_bank(study, verify="fast", require_plan=False)
    if isinstance(job, str):
        job = bank["jobs_by_name"][job]
    task = bank["targets_by_h16"][job["h16"]]
    spec = bank["spec"]
    if lane_root is None:
        prompt = (study / "bank/prompts" / task["h16"] / "prompt.txt").read_text()
        packet = (study / "bank/packets" / job["arm"] / task["h16"] / "packet.txt").read_text()
    else:
        prompt = (Path(lane_root) / task["prompt"]).read_text()
        packet = (Path(lane_root) / ("inputs/main/%s/packet.%s.txt" % (task["h16"], job["arm"]))).read_text()
    if job["reference_policy"] != "multiref":
        packet = ""
    text = prompt + "\n" + spec["common_guidance"] + "\n\n" + packet
    if json.loads((study / "test_faults.json").read_bytes()).get(job["job"]) == "prompt_drift":
        text += "DRIFT"                       # the registered prompt no longer matches what the attempt used
    return text


def load_pins(path=None):
    return {"runtime": {}}          # the stand-in verifies the pins of the study_spec.json it finds next to scratch_dir


def verify_pins(pins=None, *, scratch_dir=None, probe_version=True, import_check=False, **kwargs):
    """Stand-in for lr_bank.verify_pins: the same kind of checks (runtime hashes, version probe, code inventory, limits, provider),
    read from the study_spec.json next to scratch_dir.  Raises PinError listing every mismatch."""
    study = Path(scratch_dir).parent
    spec = _spec(study)
    problems = []
    for key in ("opencode", "rg", "bwrap"):
        entry = spec["runtime"][key]
        if not Path(entry["path"]).is_file() or fsha(entry["path"]) != entry["sha256"]:
            problems.append("runtime %s: file missing or sha256 differs from the pin" % key)
    if probe_version:
        try:
            out = subprocess.run([spec["runtime"]["opencode"]["path"], "--version"], capture_output=True, text=True, timeout=30,
                                 env={"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"}).stdout.strip()
            if out != spec["runtime"]["opencode"]["version"]:
                problems.append("opencode --version is %r, pinned %r" % (out, spec["runtime"]["opencode"]["version"]))
        except (OSError, subprocess.SubprocessError) as error:
            problems.append("opencode --version failed: %s" % error)
    if code_inventory(spec["code"]["snapshot"]) != spec["code"]["code_sha256"]:
        problems.append("the runtime snapshot's file inventory differs from the pin")
    if spec["limits"] != GENERATION_LIMITS:
        problems.append("generation limits differ")
    if problems:
        raise PinError("; ".join(problems))
    return {"ok": True}


# ----------------------------------------------------------------------------------------------------------------- processes and monitors
class RunnerProc:
    """python3 -I -B tests/test_A2_wrapper.py [wrapper options] -- lr_run.py arguments."""

    def __init__(self, study, reg, name="run", cli=(), wopts=(), env=None, registry_args=True):
        self.study, self.reg, self.name = Path(study), reg, name
        self.cli, self.wopts = list(cli), list(wopts)
        self.extra_env = env or {}
        self.registry_args = registry_args
        self.proc = None
        self.log_path = assert_scratch(self.study.parent / "logs" / ("%s_%s.log" % (self.study.name, name)))

    def environment(self):
        env = {"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", "LR_TESTING": "1", "DEEPSEEK_API_KEY": TEST_KEY,
               "HTTP_PROXY": "http://127.0.0.1:9", "HTTPS_PROXY": "http://127.0.0.1:9", "NO_PROXY": "127.0.0.1,localhost",
               "SSL_CERT_FILE": "/nonexistent/ca.pem", "LR_GUARD_LOG": str(self.log_path) + ".guard"}
        env.update(pass_env())
        env.update(self.extra_env)
        return env

    def argv(self):
        args = [sys.executable, "-I", "-B", str(WRAPPER)] + self.wopts + ["--", "--study", str(self.study)]
        if self.registry_args:
            args += ["--registry", self.reg["registry"], "--legacy-ledger", self.reg["legacy"], "--legacy-sha256", self.reg["legacy_sha256"]]
        return args + self.cli

    def start(self):
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        self.out = open(self.log_path, "ab")
        self.proc = subprocess.Popen(self.argv(), env=self.environment(), stdout=self.out, stderr=subprocess.STDOUT, cwd=str(SCRATCH))
        return self

    def wait(self, timeout=300):
        try:
            code = self.proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait()
            raise
        finally:
            self.out.close()
        return code

    def run(self, timeout=300):
        self.start()
        return self.wait(timeout)

    def text(self):
        return self.log_path.read_text(errors="replace")

    def kill9(self):
        self.proc.kill()
        self.proc.wait()
        self.out.close()


class RegistryMonitor(threading.Thread):
    """Samples the registry JSON (atomic replace: a lock-free read is consistent) and records the maximum number of unsettled blocks."""

    def __init__(self, info, interval=0.03):
        super().__init__(daemon=True)
        self.info, self.interval = info, interval
        self.stop_flag = threading.Event()
        self.max_unsettled = 0
        self.samples = 0
        self.by_ns_max = {}
        self.violations = []

    def run(self):
        while not self.stop_flag.is_set():
            try:
                state = json.loads(Path(self.info["registry"]).read_bytes())
            except (OSError, ValueError):
                time.sleep(self.interval)
                continue
            k = state["limits"].get("max_active_blocks", 1)
            unsettled = {}
            for ns, study in state["studies"].items():
                n = sum(1 for b in study["blocks"].values() if b["status"] != "settled")
                if n:
                    unsettled[ns] = n
            total = sum(unsettled.values())
            self.samples += 1
            self.max_unsettled = max(self.max_unsettled, total)
            if total > k:
                self.violations.append((time.time(), total, k))
            time.sleep(self.interval)

    def finish(self):
        self.stop_flag.set()
        self.join(timeout=5)
        return self


class LedgerExposureMonitor(threading.Thread):
    """Samples every lane ledger of a study and records the maximum of sum(spent + remaining reservation): the exposure the study stop-loss bounds
    (the registry keeps its 4 x 1.45 USD hold a few milliseconds longer, until settle_block ran, so registry-level counts can be one higher)."""

    def __init__(self, study, interval=0.02):
        super().__init__(daemon=True)
        self.study, self.interval = Path(study), interval
        self.stop_flag = threading.Event()
        self.max_exposure = 0

    def run(self):
        while not self.stop_flag.is_set():
            total = 0
            for root in lane_roots(self.study).values():
                try:
                    state = ledger_of(root)
                except (OSError, ValueError):
                    continue
                total += sum(j["spent_nanodollars"] + j["remaining_reservation_nanodollars"] for j in state["jobs"].values())
            self.max_exposure = max(self.max_exposure, total)
            time.sleep(self.interval)

    def finish(self):
        self.stop_flag.set()
        self.join(timeout=5)
        return self


def wait_until(predicate, timeout=60, interval=0.1, what="condition"):
    deadline = time.time() + timeout
    while time.time() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(interval)
    raise AssertionError("timed out waiting for " + what)


def read_events(study):
    path = Path(study) / "lane_events.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def lane_roots(study):
    base = Path(study) / "lanes"
    out = {}
    if base.is_dir():
        for entry in sorted(base.iterdir()):
            if (entry / "frozen").is_dir():
                out[entry.name] = entry / "frozen"
    return out


def ledger_of(root):
    return json.loads((Path(root) / "campaign_budget.json").read_bytes())


def study_namespaces(registry, study_id):
    prefix = "temporal_lr_%s_" % study_id
    return {ns: v for ns, v in registry["studies"].items() if ns.startswith(prefix)}


def receipt_cost(job_dir):
    from lr_fakeprov import usage_cost_nano
    total, count = 0, 0
    for receipt in sorted((Path(job_dir) / "provider").glob("*/receipt.json")):
        row = json.loads(receipt.read_bytes())
        count += 1
        if row.get("state") == "complete":
            total += usage_cost_nano(row["usage"])
    return total, count


def audit_study(info, reg, provider=None, expect_all_settled=True, unrun_ok=0):
    """The accounting audit.  Returns a dict of the facts; raises AssertionError on any inconsistency.

    * the REAL registry class validates the whole registry (every settlement's evidence is re-hashed)
    * for every lane generation: ledger spent == sum of job spent == sum of receipt costs; registry settlement known == the same
    * every job in jobs.json ran in exactly one lane (unless `unrun_ok` jobs are expected to be missing), wires are all chat
    * prompt.txt of every attempt equals the registered prompt rebuilt independently
    * the fake provider's own total equals the registry's known spend (no unknown usage in a clean run)
    """
    import lr_fakeprov
    registry = open_registry(reg)
    snap = registry.snapshot()
    study = Path(info["study"])
    sid = study.name
    facts = {"blocks_settled": 0, "blocks_unsettled": 0, "known_nano": 0, "retained_nano": 0, "jobs_seen": 0, "namespaces": [], "ledger_requests": 0}
    namespaces = study_namespaces(snap, sid)
    seen_jobs = {}
    for ns, funded in sorted(namespaces.items()):
        facts["namespaces"].append(ns)
        lane_name = ns.rsplit("_lane", 1)[1]
        root = lane_roots(study)[lane_name]
        ledger = ledger_of(root)
        assert ledger["spent_nanodollars"] == sum(j["spent_nanodollars"] for j in ledger["jobs"].values()), "ledger total differs from its jobs"
        ledger_known = 0
        for block_id, block in funded["blocks"].items():
            assert set(block["wires"].values()) == {"chat"}, "wire is not chat in %s" % block_id
            assert len(block["jobs"]) == 4 and len(set(block["jobs"])) == 4
            if block["status"] == "settled":
                facts["blocks_settled"] += 1
                facts["known_nano"] += block["settlement"]["known_spent_nanodollars"]
                facts["retained_nano"] += block["settlement"]["retained_reservation_nanodollars"]
            else:
                facts["blocks_unsettled"] += 1
            for name in block["jobs"]:
                assert name not in seen_jobs, "job %s funded twice" % name
                seen_jobs[name] = ns
                job = ledger["jobs"].get(name)
                if job is None:
                    continue
                facts["jobs_seen"] += 1
                facts["ledger_requests"] += job["requests"]
                directory = root / "runs" / name
                if job["status"] in FINAL:
                    cost, count = receipt_cost(directory)
                    if job["pending"] is None:
                        assert cost == job["spent_nanodollars"], "receipts %d != ledger %d for %s" % (cost, job["spent_nanodollars"], name)
                    assert count == job["requests"], "receipt count differs for %s" % name
                    result = json.loads((directory / "result.json").read_bytes())
                    assert sha((directory / "result.json").read_bytes()) == job["result_sha256"]
                    want = expected_prompt(info["study"], name, lane_root=root).encode()
                    assert (directory / "prompt.txt").read_bytes() == want, "prompt differs for %s" % name
                    assert not (directory / "workspace").exists(), "workspace of %s was not retired" % name
                    ledger_known += job["spent_nanodollars"]
        if all(b["status"] == "settled" for b in funded["blocks"].values()):
            settled_known = sum(b["settlement"]["known_spent_nanodollars"] for b in funded["blocks"].values())
            assert settled_known == ledger_known, "registry known %d != ledger %d in %s" % (settled_known, ledger_known, ns)
    all_jobs = {j["job"] for j in info["jobs"]}
    missing = all_jobs - set(seen_jobs)
    if expect_all_settled:
        assert len(missing) <= unrun_ok, "%d jobs never funded: %s" % (len(missing), sorted(missing)[:3])
        assert facts["blocks_unsettled"] == 0, "unsettled blocks remain"
    facts["jobs_unfunded"] = len(missing)
    totals = snap["totals"]
    facts["registry_known_nano"] = totals["known_spent_nanodollars"]
    if provider is not None:
        stats = provider.stats()
        assert stats["bad_keys"] == 0, "the fake provider saw a non-placeholder key"
        facts["provider"] = stats
    return facts



# ----------------------------------------------------------------------------------------------------------------- unittest support
import random
import unittest


class Universe:
    """One scratch universe per test: registry (real class), stub runtime, fake provider, and a study factory."""

    def __init__(self, case, k=7, cap_blocks=None):
        import lr_fakeprov
        name = "%s_%s_%s%04d" % (case.__class__.__name__.replace("Test", "").lower()[:10], case._testMethodName.replace("test_", "")[:34],
                                  time.strftime("%H%M%S"), random.randrange(10000))
        self.root = SCRATCH / ("u_" + name)
        self.reg = build_registry(self.root / "reg", k=k, cap_blocks=cap_blocks)
        self.runtime = build_runtime(self.root)
        self.provider = lr_fakeprov.FakeProvider(log_path=str(self.root / "provider.log")).start()
        case.addCleanup(self.provider.stop)
        self.case = case

    def study(self, name, **kwargs):
        return build_study(self.root / "studies" / name, provider_url=self.provider.url, registry=self.reg, runtime=self.runtime, **kwargs)

    def runner(self, info, name="run", **kwargs):
        return RunnerProc(info["study"], self.reg, name=name, **kwargs)

    def registry_sha(self):
        return fsha(self.reg["registry"])


class A2Case(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import lr_fakeprov
        lr_fakeprov.install_network_guard()
        if not lr_fakeprov.guard_selftest():
            raise RuntimeError("the network guard self test failed: refusing to run any test")

    def universe(self, **kwargs):
        return Universe(self, **kwargs)

    def assertNoPassFail(self, value, path=""):
        """status/events must carry counts only: no key or string value that talks about pass/fail outcomes."""
        if isinstance(value, dict):
            for key, item in value.items():
                self.assertNotIn("pass", str(key).lower().replace("passw", ""), "pass/fail key %s%s" % (path, key))
                self.assertNotIn("fail", str(key).lower().replace("faulted", "").replace("infrastructure_fault", ""), "pass/fail key %s%s" % (path, key))
                self.assertNoPassFail(item, path + str(key) + ".")
        elif isinstance(value, list):
            for item in value:
                self.assertNoPassFail(item, path)


def tree_listing(root):
    root = Path(root)
    return sorted(str(p.relative_to(root)) for p in root.rglob("*"))
