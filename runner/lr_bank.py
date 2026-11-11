#!/usr/bin/env python3
"""lr_bank.py: runtime pins, study bank, lane materialisation, lane protocol.

Standard library only.  The runtime snapshot (the runtime_core package next to this file) is imported only by verify_pins(import_check=True).
Contract for the other modules: the docstrings below and README.md.  Locations outside this folder come from lr_paths.py (environment variables).

Public functions used by the lane loop (lr_run.py) and the evaluation (lr_eval.py):
    load_bank(study_dir, *, verify="full", require_plan=True) -> dict
    lane_protocol(study_dir, lane_root, namespace, lane_cap_usd) -> dict
    materialise_lane(study_dir, lane_root, jobs) -> None
    task_for_job(study_dir, job) -> (task, cell)
Helpers: protocol_bytes, lane_blocks, expected_prompt, verify_lane, job_name, h16_of, load_pins, verify_pins.
Bank and study writers (operator, once per study): build_bank, write_study_spec, make_test_plan, make_fixture_bank.

Design rules kept here:
  * nothing is ever overwritten (bank, spec, pins are write-once; lane files are verified, never replaced);
  * the bank is derived ONLY from the final read-only inputs (the prepared study inputs, the packet trees and manifests);
    the frozen protocols of the earlier campaign are read only for their `tasks` list (non-outcome fields) and compared, never linked or written;
  * the source manifest is produced exactly as runtime.campaign.freeze_campaign does (campaign.py:303-336), so it is
    byte-identical to the frozen one (verified by sha256 against `source_manifest_sha256` of the frozen tasks).
"""
from __future__ import annotations

import copy
import csv
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path, PurePosixPath

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
import lr_paths  # noqa: E402  (settings: every location outside this folder comes from the environment)

PINS_PATH = HERE / "lr_pins.json"

UNITS = ("pda", "pdb", "c78", "cd41", "cd68")
UNIT_SET = {"pda": "pydocx116", "pdb": "pydocx116", "c78": "C78", "cd41": "coddy41", "cd68": "coddy68"}

SCHEMA_PINS = "lean-opencode-pins/1"
SCHEMA_SPEC = "lean-opencode-study/1"
SCHEMA_TARGETS = "lean-bank-targets/1"
SCHEMA_JOBS = "lean-bank-jobs/1"
SCHEMA_INVENTORY = "lean-bank-inventory/1"
SCHEMA_VERIFICATION = "lean-bank-verification/1"
SCHEMA_LANE = "lean-opencode-lane/1"
SCHEMA_PLAN = "lean-opencode-plan/1"

EMPTY_SHA256 = hashlib.sha256(b"").hexdigest()
HEX16 = re.compile(r"[0-9a-f]{16}\Z")
HEX64 = re.compile(r"[0-9a-f]{64}\Z")
ARM_ID = re.compile(r"[A-Za-z0-9_-]+\Z")
NAMESPACE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,255}\Z")
STUDY_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")
BLOCK_SIZE = 4
ATTEMPT_USD = 1.45

# Task fields that are copied from the frozen/prepared reference-study task and are the same for every arm.
SHARED_FIELDS = ("acceptance", "exposed_before", "feature_family", "fold", "official_view_manifest_sha256",
                 "previous_fixed_revision_generation", "previous_quality_exposure", "project",
                 "qualified_bank_sha256", "source_bank_dispatch_qualified", "view")
# Fields that differ per arm (path or provenance) and are therefore NOT in the shared task.
ARM_FIELDS = ("metadata", "metadata_sha256", "mulref_variant", "packet", "packet_sha256")

DEFAULT_ARMS = [
    {"id": "none", "reference_policy": "none", "kind": "primary", "packets": {"type": "empty"}},
    {"id": "none_b", "reference_policy": "none", "kind": "control", "packets": {"type": "empty"}},
    {"id": "u3", "reference_policy": "multiref", "kind": "primary", "packets": {"type": "u3"}},
    {"id": "rbu3", "reference_policy": "multiref", "kind": "primary", "packets": {"type": "rbu3"}},
]
PACKET_TYPE_NAMES = ("u3", "rbu3")


def default_packet_types() -> dict:
    """The two named packet trees.  Their locations come from MULREF_PACKET_ROOT (packets/, MANIFEST.csv) and MULREF_PREPARED_ROOT
    (packets_rbu3/); any other tree is an arm of type "dir" with its own root and manifest."""
    packets, prepared = lr_paths.packet_root(), lr_paths.prepared_root()
    _require(packets and prepared, "the named packet trees need MULREF_PACKET_ROOT and MULREF_PREPARED_ROOT (or use arms of type 'dir')")
    packets, prepared = Path(packets), Path(prepared)
    return {
        "u3": {"root": packets / "packets", "manifest": packets / "MANIFEST.csv",
               "sha_col": "sha256", "bytes_col": "bytes", "family": "u3"},
        "rbu3": {"root": prepared / "packets_rbu3", "manifest": prepared / "packets_rbu3" / "MANIFEST_rbu3.csv",
                 "sha_col": "sha256", "bytes_col": "rbu3_bytes", "family": "rbu3"},
    }


class BankError(ValueError):
    """Any contract violation: wrong hash, missing file, malformed bank."""


class PinError(BankError):
    """A runtime pin does not match."""


# ----------------------------------------------------------------------------------------------------------------------
# small helpers
# ----------------------------------------------------------------------------------------------------------------------
def digest(value) -> str:
    return hashlib.sha256(value.encode() if isinstance(value, str) else value).hexdigest()


def sha_file(path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def h16_of(instance_id: str) -> str:
    """Directory/job key of a target: the first 16 hex digits of sha256(instance_id) (campaign.job_name)."""
    return digest(instance_id)[:16]


def job_name(h16: str, arm_id: str) -> str:
    return "main_" + h16 + "_" + arm_id + "_r0"


def jdumps(value) -> str:
    """artifacts.freeze format: indent 2, ensure_ascii False, trailing newline."""
    return json.dumps(value, indent=2, ensure_ascii=False) + "\n"


def cdumps(value) -> str:
    """Canonical compact JSON (sorted keys) plus newline, for the big index files."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False) + "\n"


def protocol_bytes(protocol: dict) -> bytes:
    """The one serialisation of a lane protocol (artifacts.freeze format); everybody hashes these bytes."""
    return jdumps(protocol).encode("utf-8")


def _require(condition, message):
    if not condition:
        raise BankError(message)


def _read_json(path):
    try:
        with open(path, "rb") as stream:
            return json.loads(stream.read().decode("utf-8"))
    except (OSError, ValueError) as error:
        raise BankError("cannot read JSON %s: %s" % (path, error))


def _no_symlink_component(path: Path):
    path = Path(os.path.abspath(path))
    for candidate in (path, *path.parents):
        if candidate.is_symlink():
            raise BankError("symlink in path: %s" % candidate)


def _write_new(path: Path, data: bytes, mode=0o444):
    """Create `path` with exactly `data`; never overwrite.  An identical existing file is accepted (idempotent)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists() or path.is_symlink():
        if path.is_symlink() or not path.is_file() or path.read_bytes() != data:
            raise BankError("refusing to overwrite a different file: %s" % path)
        return False
    tmp = path.with_name(".tmp.%d.%s" % (os.getpid(), path.name))
    with open(tmp, "xb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    os.chmod(tmp, mode)
    try:
        os.link(tmp, path)
    except FileExistsError:
        if path.read_bytes() != data:
            raise BankError("refusing to overwrite a different file: %s" % path)
    finally:
        os.unlink(tmp)
    return True


def _check_study_dir(study_dir) -> Path:
    study = Path(os.path.abspath(study_dir))
    if not study.is_dir():
        raise BankError("study directory does not exist: %s" % study)
    _no_symlink_component(study)
    return study


def ids_sha256(ids) -> str:
    """sha256 of the sorted target ids joined by newline, with a trailing newline (a sorted target-list file)."""
    return digest("\n".join(sorted(ids)) + "\n")


# ----------------------------------------------------------------------------------------------------------------------
# pins
# ----------------------------------------------------------------------------------------------------------------------
def snapshot_inventory(snapshot_dir) -> dict:
    """Exactly runtime.protocol.code_inventory() for the package directory `snapshot_dir`."""
    package = Path(snapshot_dir)
    assets = [p for p in package.rglob("*") if p.is_file()
              and (p.suffix in (".py", ".txt", ".rst", ".md", ".json") or p.name == "sandbox_bash")]
    return {p.relative_to(package).as_posix(): digest(p.read_bytes()) for p in sorted(assets)}


def _canon_sha(value) -> str:
    return digest(json.dumps(value, sort_keys=True, separators=(",", ":")))


def load_pins(path=None) -> dict:
    path = Path(path) if path else PINS_PATH
    pins = _read_json(path)
    _require(pins.get("schema") == SCHEMA_PINS, "unknown pins schema")
    _require(set(pins["runtime"]) == {"opencode", "rg", "bwrap"}, "runtime pins must be exactly opencode, rg, bwrap (no Codex)")
    _require(not any("codex" in json.dumps(pins[k]).lower() for k in pins if k not in ("note", "snapshot")),
             "a Codex path or key appears in the pins")
    return lr_paths.complete_pins(pins)          # adds the locations (binaries, package folder, registry) from the settings


def verify_pins(pins=None, *, scratch_dir=None, probe_version=True, import_check=False,
                check_source_protocol=True) -> dict:
    """Re-verify every pin; raise PinError listing ALL mismatches, or return a report.

    probe_version=True runs `opencode --version` with a clean environment (no credentials) and needs `scratch_dir`
    (XDG dirs live below it; this module never uses /tmp).  import_check=True also imports the snapshot and compares
    runtime.protocol.code_inventory() and validate_limits() (side effect: the snapshot package is imported)."""
    if not isinstance(pins, dict):
        pins = load_pins(pins)
    problems, report = [], {"checked": []}

    def note(name, ok, detail=""):
        report["checked"].append({"pin": name, "ok": bool(ok), "detail": detail})
        if not ok:
            problems.append("%s: %s" % (name, detail))

    for key, entry in sorted(pins["runtime"].items()):
        path = Path(entry["path"])
        if not path.is_file():
            note("runtime." + key, False, "missing %s (set MULREF_%s or MULREF_RUNTIME_BIN)" % (path, key.upper()))
            continue
        note("runtime.%s.sha256" % key, sha_file(path) == entry["sha256"], str(path))
        if not os.access(path, os.X_OK):
            note("runtime.%s.executable" % key, False, str(path))
    if probe_version:
        if scratch_dir is None:
            raise ValueError("verify_pins(probe_version=True) needs scratch_dir (never /tmp)")
        scratch = Path(os.path.abspath(scratch_dir))
        if scratch == Path("/tmp") or Path("/tmp") in scratch.parents:
            raise ValueError("verify_pins: scratch_dir must not be below /tmp")
        probe = scratch / "lr_pin_probe"
        probe.mkdir(parents=True, exist_ok=True)
        env = {"PATH": os.defpath, "LANG": "C.UTF-8"}
        for kind in ("data", "config", "cache", "state"):
            env["XDG_" + kind.upper() + "_HOME"] = str(probe / kind)
        entry = pins["runtime"]["opencode"]
        try:
            result = subprocess.run([entry["path"], "--version"], env=env, capture_output=True, text=True,
                                    timeout=30, cwd=str(probe), stdin=subprocess.DEVNULL)
            note("runtime.opencode.version", result.returncode == 0 and result.stdout.strip() == entry["version"],
                 "got %r" % result.stdout.strip())
        except (OSError, subprocess.SubprocessError) as error:
            note("runtime.opencode.version", False, str(error))
    snap = pins["snapshot"]
    if not Path(snap["path"]).is_dir():
        note("snapshot.path", False, "missing " + snap["path"])
    else:
        inventory = snapshot_inventory(snap["path"])
        note("snapshot.code_sha256", inventory == snap["code_sha256"], "%d files on disk, %d pinned" % (len(inventory), len(snap["code_sha256"])))
        note("snapshot.code_inventory_sha256", _canon_sha(snap["code_sha256"]) == snap["code_inventory_sha256"], "pins file internally consistent")
    if import_check:
        sys.dont_write_bytecode = True
        if snap["import_root"] not in sys.path:
            sys.path.insert(0, snap["import_root"])
        try:
            from runtime_core.runtime.protocol import DEFAULT_LIMITS, code_inventory, validate_limits  # noqa: E402
            note("snapshot.import.code_inventory()", code_inventory() == snap["code_sha256"], "real function vs pins")
            validate_limits(pins["generation_limits"])
            note("limits.validate_limits", True)
            note("limits.equal DEFAULT_LIMITS", dict(DEFAULT_LIMITS) == pins["generation_limits"], "")
        except Exception as error:  # noqa: BLE001 - report every kind of import problem as a pin problem
            note("snapshot.import", False, repr(error))
    note("provider", pins["provider"] == {"base_url": "https://api.deepseek.com", "model": "deepseek-flash"}, json.dumps(pins["provider"]))
    note("common_guidance", digest(pins["common_guidance"]) == pins["common_guidance_sha256"] and pins["common_guidance"] == "", "")
    limits = pins["generation_limits"]
    note("limits.values", limits == {"requests": 60, "seconds": 900, "usd": 1.45, "input_tokens": 10_000_000,
                                      "output_tokens": 1_000_000, "output_tokens_per_request": 16384}, json.dumps(limits))
    source = (pins.get("source_protocol") or {}).get("path")          # MULREF_SOURCE_PROTOCOL; the cross-check runs only when it is given
    if check_source_protocol and source and Path(source).is_file():
        src = Path(source)
        note("source_protocol.sha256", sha_file(src) == pins["source_protocol"]["sha256"], str(src))
        protocol = _read_json(src)
        for name in ("generation_limits", "provider", "common_guidance", "tariff", "agent_profile", "storage_floor_bytes"):
            note("source_protocol." + name, protocol[name] == pins[name], "")
        # the shipped package is a subset of the frozen one: every pinned file must carry the hash the protocol records for it
        note("source_protocol.code_sha256", all(protocol["code_sha256"].get(name) == sha for name, sha in snap["code_sha256"].items()), "")
        for key in pins["runtime"]:
            note("source_protocol.runtime_sha256." + key, protocol["runtime_sha256"][key] == pins["runtime"][key]["sha256"], "")
        note("source_protocol.opencode_version", protocol["runtime_versions"]["opencode"] == pins["runtime"]["opencode"]["version"], "")
        del protocol
    report["ok"] = not problems
    if problems:
        raise PinError("pin mismatch: " + "; ".join(problems))
    return report


# ----------------------------------------------------------------------------------------------------------------------
# source manifests (exactly freeze_campaign, campaign.py:303-336)
# ----------------------------------------------------------------------------------------------------------------------
def scan_source_dir(source: Path):
    """Return (source_json_bytes, inventory, blob_paths) for a prepared source directory.

    The loop is the one in freeze_campaign: `sorted(source.rglob("*"))`, directories listed apart, mode = st_mode & 0o777,
    manifest = {"files", "modes", "directories"} dumped with indent 2, ensure_ascii False plus a newline."""
    source = Path(source)
    if not source.is_dir():
        raise BankError("source is not a directory: %s" % source)
    links = sorted(p.relative_to(source).as_posix() for p in source.rglob("*") if p.is_symlink())
    if links:
        raise BankError("prepared source must be symlink-free: %s" % links[:3])
    inventory, modes, directories, blob_paths = {}, {}, [], {}
    for path in sorted(source.rglob("*")):
        name = path.relative_to(source).as_posix()
        if path.is_dir():
            directories.append(name)
            continue
        if not path.is_file():
            raise BankError("unsupported source file type: %s" % name)
        raw = path.read_bytes()
        sha = digest(raw)
        inventory[name] = sha
        modes[name] = path.stat().st_mode & 0o777
        blob_paths.setdefault(sha, path)
    manifest = {"files": inventory, "modes": modes, "directories": directories}
    return jdumps(manifest).encode("utf-8"), inventory, blob_paths


def scan_source_memory(files: dict):
    """The same manifest for an in-memory tree {posix_name: (bytes, mode)} (fixture banks).  Returns
    (source_json_bytes, inventory, blob_bytes) with blob_bytes {sha: bytes}."""
    names = set(files)
    dirs = set()
    for name in names:
        for parent in PurePosixPath(name).parents:
            if str(parent) != ".":
                dirs.add(str(parent))
    entries = sorted(PurePosixPath(n) for n in names | dirs)
    inventory, modes, directories, blobs = {}, {}, [], {}
    for entry in entries:
        name = entry.as_posix()
        if name in dirs:
            directories.append(name)
            continue
        raw, mode = files[name]
        sha = digest(raw)
        inventory[name] = sha
        modes[name] = mode
        blobs.setdefault(sha, raw)
    manifest = {"files": inventory, "modes": modes, "directories": directories}
    return jdumps(manifest).encode("utf-8"), inventory, blobs


# ----------------------------------------------------------------------------------------------------------------------
# arms, schedule, jobs
# ----------------------------------------------------------------------------------------------------------------------
def normalise_arms(arms):
    arms = copy.deepcopy(arms)
    _require(isinstance(arms, list) and arms, "arm table must be a non-empty list")
    seen = set()
    for arm in arms:
        _require(set(arm) >= {"id", "reference_policy", "kind", "packets"}, "arm needs id, reference_policy, kind, packets")
        _require(isinstance(arm["id"], str) and ARM_ID.match(arm["id"]), "bad arm id %r" % (arm.get("id"),))
        _require(arm["id"] not in seen, "duplicate arm id " + arm["id"])
        seen.add(arm["id"])
        _require(arm["reference_policy"] in ("none", "multiref"), "reference_policy must be none or multiref")
        _require(arm["kind"] in ("primary", "control"), "kind must be primary or control (filler arms are added by the bank)")
        kind = arm["packets"].get("type")
        _require(kind in ("empty", "dir") or kind in PACKET_TYPE_NAMES, "unknown packet source type %r" % (kind,))
        _require((kind == "empty") == (arm["reference_policy"] == "none"), "empty packets <=> reference_policy none")
    return arms


def schedule_order(instance_ids, seed: str):
    """campaign.schedule_campaign: sorted by sha256(seed + ':' + instance_id)."""
    return sorted(instance_ids, key=lambda iid: digest(seed + ":" + iid))


def make_jobs(order, arms, lanes: int):
    """Jobs in execution order; blocks of exactly 4 distinct jobs; fillers pad the last block (design 1.2)."""
    _require(isinstance(lanes, int) and lanes >= 1, "lanes must be a positive integer")
    base = [a for a in arms if a["kind"] != "filler"]
    n = len(base)
    flat = []
    for index, iid in enumerate(order):
        rotated = base[index % n:] + base[:index % n]          # campaign.py:483
        for arm in rotated:
            flat.append((index, iid, arm))
    pad = (-len(flat)) % BLOCK_SIZE
    fillers = []
    for k in range(1, pad + 1):
        arm = {"id": "fill%d" % k, "reference_policy": "none", "kind": "filler", "packets": {"type": "empty"}}
        fillers.append(arm)
        index = len(order) - 1 - ((k - 1) % len(order))
        flat.append((index, order[index], arm))
    jobs = []
    for position, (index, iid, arm) in enumerate(flat):
        block = position // BLOCK_SIZE
        h16 = h16_of(iid)
        jobs.append({"job": job_name(h16, arm["id"]), "target": iid, "h16": h16, "arm": arm["id"], "kind": arm["kind"],
                     "reference_policy": arm["reference_policy"], "block": "b%04d" % (block + 1),
                     "lane": block % lanes, "pos": position % BLOCK_SIZE, "target_index": index})
    return jobs, fillers


def _jobs_text(header: dict, jobs: list) -> str:
    head = json.dumps(header, sort_keys=True, ensure_ascii=False)[:-1]
    body = ",\n".join("  " + json.dumps(job, sort_keys=True, ensure_ascii=False) for job in jobs)
    return head + ',"jobs":[\n' + body + "\n]}\n"


def _blocks_of(jobs):
    blocks, index = [], {}
    for job in jobs:
        if job["block"] not in index:
            index[job["block"]] = len(blocks)
            blocks.append({"block": job["block"], "lane": job["lane"], "jobs": []})
        blocks[index[job["block"]]]["jobs"].append(job)
    return blocks


def lane_blocks(bank: dict, lane: int):
    """[(block_id, [4 jobs]), ...] of PLANNED lane `lane`, in execution order."""
    return [(b["block"], b["jobs"]) for b in bank["blocks"] if b["lane"] == lane]


# ----------------------------------------------------------------------------------------------------------------------
# writing a bank (shared by the real build and the fixture builder)
# ----------------------------------------------------------------------------------------------------------------------
def _csv_text(rows, header):
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(header)
    writer.writerows(rows)
    return out.getvalue()


def _write_bank_files(study: Path, items, arms, *, schedule_seed, lanes, verification, source_note):
    """items: list of dicts (see build_bank / make_fixture_bank).  Writes bank/* (all read-only) and returns a report."""
    bank = study / "bank"
    if bank.exists():
        raise BankError("bank already exists; never overwrite: %s" % bank)
    ids = [it["instance_id"] for it in items]
    _require(len(ids) == len(set(ids)), "duplicate target")
    h16s = [h16_of(i) for i in ids]
    _require(len(set(h16s)) == len(h16s), "h16 collision")
    arms = normalise_arms(arms)
    order = schedule_order(ids, schedule_seed)
    by_id = {it["instance_id"]: it for it in items}
    jobs, fillers = make_jobs(order, arms, lanes)
    all_arms = arms + fillers
    study.mkdir(parents=True, exist_ok=True)
    # blobs (each content-addressed file once)
    done_blobs = set()
    for it in items:
        for sha, origin in it["blobs"].items():
            if sha in done_blobs:
                continue
            raw = origin if isinstance(origin, bytes) else Path(origin).read_bytes()
            _require(digest(raw) == sha, "source file changed while building the bank: %s" % sha)
            _write_new(bank / "blobs" / sha, raw)
            done_blobs.add(sha)
    # per target files
    tasks = []
    for iid in order:
        it = by_id[iid]
        h16 = h16_of(iid)
        sources = bank / "sources" / h16 / "source.json"
        _write_new(sources, it["source_json"])
        _write_new(bank / "prompts" / h16 / "prompt.txt", it["prompt"])
        task = {key: copy.deepcopy(value) for key, value in it["fields"].items()}
        task.update(instance_id=iid, h16=h16, unit=it["unit"], set=it["set"], view="th",
                    source_inventory=it["inventory"],
                    source_manifest="inputs/main/%s/source.json" % h16, source_manifest_sha256=digest(it["source_json"]),
                    prompt="inputs/main/%s/prompt.txt" % h16, prompt_sha256=digest(it["prompt"]),
                    target_index=len(tasks))
        tasks.append(task)
    for arm in all_arms:
        rows = []
        for iid in order:
            it = by_id[iid]
            h16 = h16_of(iid)
            data = b"" if arm["packets"]["type"] == "empty" else it["packets"][arm["id"]]
            _write_new(bank / "packets" / arm["id"] / h16 / "packet.txt", data)
            if arm["id"] in it.get("metadata", {}):
                _write_new(bank / "metadata" / arm["id"] / h16 / "metadata.json", it["metadata"][arm["id"]])
            rows.append([h16, iid, digest(data), len(data)])
        _write_new(bank / "packets" / arm["id"] / "manifest.csv",
                   _csv_text(rows, ["h16", "instance_id", "sha256", "bytes"]).encode("utf-8"))
    targets_doc = {"schema": SCHEMA_TARGETS, "schedule_seed": schedule_seed, "n": len(tasks), "source": source_note, "tasks": tasks}
    _write_new(bank / "targets.json", cdumps(targets_doc).encode("utf-8"))
    header = {"schema": SCHEMA_JOBS, "n_arms": len([a for a in arms]), "n_blocks": len(jobs) // BLOCK_SIZE, "lanes": lanes,
              "arms": [a["id"] for a in all_arms], "schedule_seed": schedule_seed}
    _write_new(bank / "jobs.json", _jobs_text(header, jobs).encode("utf-8"))
    _write_new(bank / "verification.json", jdumps(verification).encode("utf-8"))
    inventory = {}
    for path in sorted(bank.rglob("*")):
        if path.is_file():
            inventory[path.relative_to(bank).as_posix()] = {"sha256": sha_file(path), "bytes": path.stat().st_size}
    _write_new(bank / "inventory.json", cdumps({"schema": SCHEMA_INVENTORY, "files": inventory}).encode("utf-8"))
    return {"bank": str(bank), "n_targets": len(tasks), "n_jobs": len(jobs), "n_blocks": len(jobs) // BLOCK_SIZE,
            "n_files": len(inventory) + 1, "bytes": sum(v["bytes"] for v in inventory.values()),
            "n_blobs": len([k for k in inventory if k.startswith("blobs/")]), "fillers": [a["id"] for a in fillers],
            "arms": [a["id"] for a in all_arms], "order_head": order[:3]}


# ----------------------------------------------------------------------------------------------------------------------
# the real bank (prepared inputs + packet trees), compared with the frozen tasks of the earlier campaign
# ----------------------------------------------------------------------------------------------------------------------
def _read_sums(path: Path) -> dict:
    sums = {}
    for line in Path(path).read_text().splitlines():
        if line.strip():
            sha, name = line.split("  ", 1)
            sums[name] = sha
    return sums


def _final_marker(inputs_root: Path, name: str):
    text = (inputs_root / (name + ".FINAL")).read_text()
    m = re.search(r"inputs_manifest\.json sha256 ([0-9a-f]{64})", text)
    _require(m, "no manifest sha in %s.FINAL" % name)
    manifest = inputs_root / name / "inputs_manifest.json"
    _require(sha_file(manifest) == m.group(1), "%s: inputs_manifest.json differs from its FINAL marker" % name)
    return m.group(1)


def _frozen_tasks(campaign_root: Path, campaign: str):
    """Only the `tasks` list of the frozen protocol (non-outcome fields) and the file digest."""
    path = campaign_root / campaign / "frozen" / "protocol.json"
    protocol = _read_json(path)
    tasks = protocol["tasks"]
    del protocol
    return {t["instance_id"]: t for t in tasks}, sha_file(path)


def _load_manifest_csv(path, key="target_id"):
    with open(path, newline="", encoding="utf-8") as stream:
        rows = list(csv.DictReader(stream))
    index = {}
    for row in rows:
        _require(row[key] not in index, "duplicate manifest row for " + row[key])
        index[row[key]] = row
    return index


def _packet_configs(arms, packet_types):
    """{arm_id: cfg} for every arm with packets.  "u3" / "rbu3" are the named trees of default_packet_types(); "dir" is any
    <root>/[<set>/]<h>/packet.txt tree plus a manifest CSV (a new baseline): packets {"type": "dir", "root", "manifest",
    optional "sha_column" (sha256), "bytes_column" (bytes), "key_column" (target_id), "set_column" (none), "h_column" (h)}."""
    configs = {}
    for arm in arms:
        kind = arm["packets"]["type"]
        if kind == "empty":
            continue
        if kind in packet_types:
            cfg = dict(packet_types[kind], type=kind, key_col="target_id", set_col="set", h_col="h")
        elif kind == "dir":
            c = arm["packets"]
            _require("root" in c and "manifest" in c, "arm %s: dir packets need root and manifest" % arm["id"])
            cfg = {"type": "dir", "root": Path(c["root"]), "manifest": Path(c["manifest"]), "family": None,
                   "sha_col": c.get("sha_column", "sha256"), "bytes_col": c.get("bytes_column", "bytes"),
                   "key_col": c.get("key_column", "target_id"), "set_col": c.get("set_column"), "h_col": c.get("h_column", "h")}
        else:
            raise BankError("arm %s: unknown packet type %r" % (arm["id"], kind))
        configs[arm["id"]] = cfg
    return configs


def build_bank(study_dir, *, schedule_seed, lanes=7, arms=None, units=UNITS, inputs_root=None, campaigns_root=None,
               compare_frozen=True, packet_types=None):
    """Build `study_dir/bank` from the FINAL read-only inputs.  Nothing is written unless every check passes.

    For each unit: <prepared>/inputs/u3_<unit> (source tree, base prompt, MulRef packet, metadata) is read, its SHA256SUMS and FINAL marker
    checked; <prepared>/inputs/rbu3_<unit> too when an arm uses the comparison-family packets (its source/prompt must equal the u3 family's).  Packets are
    compared with the packet manifests (MulRef: <packet root>/MANIFEST.csv, comparison-family: <prepared>/packets_rbu3/MANIFEST_rbu3.csv; a "dir" arm:
    its own manifest) and every field with the frozen tasks (<prepared>/campaigns/u3s_u3_<unit>_r0 and, with comparison-family arms,
    u3s_rbu3_<unit>_r0; `tasks` only).  <prepared> is MULREF_PREPARED_ROOT, <packet root> is MULREF_PACKET_ROOT.
    Returns the writer report plus the verification counts."""
    study = Path(os.path.abspath(study_dir))
    prepared = lr_paths.prepared_root()
    if inputs_root is None:
        _require(prepared, "the prepared study inputs are not configured: set MULREF_PREPARED_ROOT or pass inputs_root")
        inputs_root = Path(prepared) / "inputs"
    if campaigns_root is None and compare_frozen:
        _require(prepared, "the frozen campaigns are not configured: set MULREF_PREPARED_ROOT, pass campaigns_root or use compare_frozen=False")
        campaigns_root = Path(prepared) / "campaigns"
    inputs_root = Path(inputs_root)
    campaigns_root = Path(campaigns_root) if campaigns_root is not None else None
    arms = normalise_arms(arms or DEFAULT_ARMS)
    if packet_types is None:
        packet_types = default_packet_types() if any(a["packets"]["type"] in PACKET_TYPE_NAMES for a in arms) else {}
    if (study / "bank").exists():
        raise BankError("bank already exists; never overwrite")
    configs = _packet_configs(arms, packet_types)
    families = ("u3",) + (("rbu3",) if any(c["family"] == "rbu3" for c in configs.values()) else ())
    manifests = {a: _load_manifest_csv(c["manifest"], key=c["key_col"]) for a, c in configs.items()}
    manifest_sha = {a: sha_file(c["manifest"]) for a, c in configs.items()}
    items, per_unit, rows, mismatches = [], {}, [], []
    frozen_files = {}
    for unit in units:
        fam_dirs = {fam: inputs_root / (fam + "_" + unit) for fam in families}
        for fam in families:
            _final_marker(inputs_root, fam + "_" + unit)
        sums = {fam: _read_sums(inputs_root / ("SHA256SUMS_" + fam + "_" + unit)) for fam in families}
        summaries = {"u3": _read_json(fam_dirs["u3"] / "summary_u3.json")}
        if "rbu3" in families:
            summaries["rbu3"] = _read_json(fam_dirs["rbu3"] / "summary_rbu3.json")
        prepared = {e["instance_id"]: e for e in summaries["u3"]["prepared"]}
        _require(len(prepared) == len(summaries["u3"]["prepared"]), "%s: duplicate target in the u3 summary" % unit)
        if "rbu3" in summaries:
            _require(set(prepared) == {e["instance_id"] for e in summaries["rbu3"]["prepared"]},
                     "%s: u3 and rbu3 summaries list different targets" % unit)
        frozen = {}
        if compare_frozen:
            for fam in families:
                frozen[fam], sha = _frozen_tasks(campaigns_root, "u3s_%s_%s_r0" % (fam, unit))
                frozen_files["u3s_%s_%s_r0" % (fam, unit)] = sha
                _require(set(frozen[fam]) == set(prepared), "%s/%s: frozen campaign lists different targets" % (fam, unit))
        counts = {"targets": len(prepared)}

        def count(name, ok):
            counts[name] = counts.get(name, 0) + (1 if ok else 0)

        for iid, e in sorted(prepared.items()):
            h16 = h16_of(iid)
            tdir = fam_dirs["u3"] / "targets" / h16
            _require(tdir.is_dir(), "no input directory for %s" % iid)
            _require(e["source"] == str(tdir / "view" / "repo") and e["prompt"] == str(tdir / "base_prompt.txt")
                     and e["packet"] == str(tdir / "u3" / "packet.txt") and e["metadata"] == str(tdir / "u3" / "metadata.json"),
                     "unexpected input layout for %s" % iid)
            source_json, inventory, blob_paths = scan_source_dir(tdir / "view" / "repo")
            prompt = (tdir / "base_prompt.txt").read_bytes()
            if "rbu3" in families:
                tdir_rb = fam_dirs["rbu3"] / "targets" / h16
                _require(tdir_rb.is_dir(), "no rbu3 input directory for %s" % iid)
                _, inventory_rb, _ = scan_source_dir(tdir_rb / "view" / "repo")
                count("rbu3_input_tree_equals_u3", inventory == inventory_rb)
                count("rbu3_input_prompt_equals_u3", prompt == (tdir_rb / "base_prompt.txt").read_bytes())
                if inventory != inventory_rb or prompt != (tdir_rb / "base_prompt.txt").read_bytes():
                    mismatches.append({"target": iid, "issue": "rbu3 input tree/prompt differs from the u3 family's"})
            rel = "u3_%s/targets/%s/" % (unit, h16)
            ok_sums = (sums["u3"].get(rel + "base_prompt.txt") == digest(prompt)
                       and all(sums["u3"].get(rel + "view/repo/" + n) == s for n, s in inventory.items()))
            count("inputs_match_SHA256SUMS", ok_sums)
            if not ok_sums:
                mismatches.append({"target": iid, "issue": "u3 inputs do not match SHA256SUMS"})
            packets, metadata, pk_info = {}, {}, {}
            for arm_id, cfg in configs.items():
                row = manifests[arm_id].get(iid)
                _require(row is not None, "%s: no manifest row for %s" % (arm_id, iid))
                _require(row[cfg["h_col"]] == h16 and (cfg["set_col"] is None or row[cfg["set_col"]] == UNIT_SET[unit]),
                         "%s: manifest row mismatch for %s" % (arm_id, iid))
                pdir = cfg["root"] / (row[cfg["set_col"]] if cfg["set_col"] else "") / h16
                raw = (pdir / "packet.txt").read_bytes()
                ok_manifest = digest(raw) == row[cfg["sha_col"]] and len(raw) == int(row[cfg["bytes_col"]])
                count(arm_id + "_packet_equals_builder_manifest", ok_manifest)
                info = {"family": cfg["family"], "sha256": digest(raw)}
                ok_all = ok_manifest
                if cfg["family"]:
                    fam = cfg["family"]
                    inp = (fam_dirs[fam] / "targets" / h16 / fam / "packet.txt").read_bytes()
                    meta = (fam_dirs[fam] / "targets" / h16 / fam / "metadata.json").read_bytes()
                    ok_inputs = raw == inp
                    ok_sums_p = (sums[fam].get("%s_%s/targets/%s/%s/packet.txt" % (fam, unit, h16, fam)) == digest(raw)
                                 and sums[fam].get("%s_%s/targets/%s/%s/metadata.json" % (fam, unit, h16, fam)) == digest(meta))
                    count(arm_id + "_packet_equals_inputs_copy", ok_inputs)
                    count(arm_id + "_inputs_match_SHA256SUMS", ok_sums_p)
                    metadata[arm_id] = meta
                    info["metadata_sha256"] = digest(meta)
                    ok_all = ok_all and ok_inputs and ok_sums_p
                if not raw.strip():
                    counts[arm_id + "_empty_packets"] = counts.get(arm_id + "_empty_packets", 0) + 1
                packets[arm_id] = raw
                pk_info[arm_id] = info
                if not ok_all:
                    mismatches.append({"target": iid, "arm": arm_id, "issue": "packet differs from manifest/inputs/sums"})
            fields = {k: copy.deepcopy(e[k]) for k in SHARED_FIELDS}
            row = {"h16": h16, "instance_id": iid, "unit": unit, "source_manifest_sha256": digest(source_json),
                   "source_inventory_sha256": _canon_sha(inventory), "prompt_sha256": digest(prompt),
                   "packet_sha256": {a: v["sha256"] for a, v in pk_info.items()}, "frozen_equal": {}}
            for fam in families if compare_frozen else ():
                f = frozen[fam][iid]
                checks = {
                    "source_inventory": f["source_inventory"] == inventory,
                    "source_manifest_sha256": f["source_manifest_sha256"] == digest(source_json),
                    "prompt_sha256": f["prompt_sha256"] == digest(prompt),
                    "layout": f["source_manifest"] == "inputs/main/%s/source.json" % h16 and f["prompt"] == "inputs/main/%s/prompt.txt" % h16,
                    "shared_fields": all(f[k] == fields[k] for k in SHARED_FIELDS),
                }
                for arm_id, info in pk_info.items():
                    if info["family"] == fam:
                        checks["packet_sha256"] = f["packet_sha256"] == info["sha256"]
                        checks["metadata_sha256"] = f["metadata_sha256"] == info["metadata_sha256"]
                for name, ok in checks.items():
                    count("frozen_%s_%s_equal" % (fam, name), ok)
                    if not ok:
                        mismatches.append({"target": iid, "frozen": fam, "check": name})
                row["frozen_equal"][fam] = all(checks.values())
            rows.append(row)
            items.append({"instance_id": iid, "unit": unit, "set": UNIT_SET[unit], "fields": fields,
                          "source_json": source_json, "inventory": inventory, "blobs": blob_paths,
                          "prompt": prompt, "packets": packets, "metadata": metadata})
        per_unit[unit] = counts
    verification = {
        "schema": SCHEMA_VERIFICATION,
        "compared_with_frozen": bool(compare_frozen), "frozen_protocols_sha256": frozen_files,
        "packet_manifests_sha256": manifest_sha,
        "n_targets": len(items), "per_unit": per_unit, "mismatches": mismatches, "rows": rows,
        "note": "frozen protocols were read for their `tasks` list only; an empty mismatch list means every compared field was byte/hash equal",
    }
    if mismatches:
        raise BankError("%d mismatches against the frozen/finalized inputs, first: %s" % (len(mismatches), mismatches[:3]))
    report = _write_bank_files(study, items, arms, schedule_seed=schedule_seed, lanes=lanes, verification=verification,
                               source_note="S/inputs/{u3,rbu3}_<unit> (FINAL), compared with u3s_{u3,rbu3}_<unit>_r0 frozen tasks")
    report["verification_counts"] = per_unit
    return report


# ----------------------------------------------------------------------------------------------------------------------
# fixture banks (synthetic data for the fake-tree tests)
# ----------------------------------------------------------------------------------------------------------------------
def make_fixture_bank(study_dir, *, n_targets=8, arms=None, schedule_seed="fixture-seed", lanes=2, seed=1,
                      project="fixproj", write_spec=True, registry=None, runtime=None, lane_cap_usd=None,
                      study_max_usd=None, plan=True, provider=None, limits=None, prompt_extra=""):
    """Synthetic bank for a TEST study (id must start with t_): n_targets tiny python-like sources, a base prompt, and a
    non-empty packet for every multiref arm.  Same writer and formats as the real bank.  When write_spec is true the
    spec is written too (with a test plan unless plan=False).  `registry` = {registry_path, legacy_ledger, legacy_sha256} and
    `runtime` = {opencode, rg, bwrap: {path, sha256[, version]}}, `provider` = {base_url, model} and `limits` override those spec
    sections (recorded in spec["overrides"]; a fake provider needs `provider`).  `prompt_extra` is appended to every base prompt (the stub agent
    of the tests is steered by markers in the prompt)."""
    study = Path(os.path.abspath(study_dir))
    _require(study.name.startswith("t_"), "fixture banks are only allowed for studies named t_*")
    arms = normalise_arms(arms or [
        {"id": "none", "reference_policy": "none", "kind": "primary", "packets": {"type": "empty"}},
        {"id": "none_b", "reference_policy": "none", "kind": "control", "packets": {"type": "empty"}},
        {"id": "u3", "reference_policy": "multiref", "kind": "primary", "packets": {"type": "dir"}},
        {"id": "rbu3", "reference_policy": "multiref", "kind": "primary", "packets": {"type": "dir"}}])
    items = []
    acceptance = {"extra_names": [], "ignore_python_runtime_caches": True, "protected_files": [],
                  "protected_prefixes": ["features/steps/test_files/"], "root": "features/steps", "suffixes": [".py"]}
    for i in range(n_targets):
        iid = "%s/features/f%02d.feature:%d" % (project, i % max(1, n_targets // 2), 7 + i)
        files = {
            "src/pkg/__init__.py": (("# package %d\n" % i).encode(), 0o644),
            "src/pkg/core.py": (("def value():\n    return %d\n" % (seed * 100 + i)).encode(), 0o644),
            "features/steps/steps.py": (("# steps for %d\n" % i).encode(), 0o644),
            "features/steps/test_files/data.txt": (("shared data\n").encode(), 0o644),
            "features/f.feature": (("Feature: f%d\n" % i).encode(), 0o664),
        }
        source_json, inventory, blobs = scan_source_memory(files)
        packets = {a["id"]: ("PACKET %s for %s\n" % (a["id"], iid)).encode() for a in arms if a["reference_policy"] == "multiref"}
        items.append({"instance_id": iid, "unit": "fx", "set": "fixture",
                      "fields": {"acceptance": acceptance, "exposed_before": False, "feature_family": "features/f%02d.feature" % (i % max(1, n_targets // 2)),
                                 "fold": i % 4, "official_view_manifest_sha256": "0" * 64, "previous_fixed_revision_generation": False,
                                 "previous_quality_exposure": False, "project": project, "qualified_bank_sha256": "1" * 64,
                                 "source_bank_dispatch_qualified": True, "view": "th"},
                      "source_json": source_json, "inventory": inventory, "blobs": blobs,
                      "prompt": ("Write a test for target %d.\n%s" % (i, prompt_extra)).encode(), "packets": packets, "metadata": {}})
    verification = {"schema": SCHEMA_VERIFICATION, "fixture": True, "mismatches": [], "n_targets": n_targets}
    report = _write_bank_files(study, items, arms, schedule_seed=schedule_seed, lanes=lanes, verification=verification,
                               source_note="synthetic fixture")
    if write_spec:
        plan_path = make_test_plan(study, lanes=lanes, lane_cap_usd=lane_cap_usd, study_max_usd=study_max_usd) if plan else None
        write_study_spec(study, plan_path=plan_path, registry=registry, runtime=runtime, provider=provider, limits=limits)
    return report


# ----------------------------------------------------------------------------------------------------------------------
# plan (test fixture) and study spec
# ----------------------------------------------------------------------------------------------------------------------
def make_test_plan(study_dir, *, lanes=7, lane_cap_usd=None, study_max_usd=None, leave_slots_for_legacy=1):
    """registration/plan.json for a TEST study (t_*): targets, arms, schedule_seed, limits, funding, evaluation, analysis, filled from the bank.  A real plan is
    written by the operator; this one is marked test.  Returns the path."""
    study = _check_study_dir(study_dir)
    _require(study.name.startswith("t_"), "make_test_plan is only for studies named t_*")
    targets = _read_json(study / "bank" / "targets.json")
    jobs = _read_json(study / "bank" / "jobs.json")
    ids = [t["instance_id"] for t in targets["tasks"]]
    blocks_per_lane = -(-jobs["n_blocks"] // lanes)
    pins = load_pins()
    plan = {
        "schema": SCHEMA_PLAN, "study_id": study.name, "test": True,
        "targets": {"ids": ids, "ids_sha256": ids_sha256(ids), "source": targets["source"], "n": len(ids)},
        "arms": [{"id": a["arm"], "reference_policy": a["reference_policy"], "kind": a["kind"],
                  "packets_manifest": {"path": "bank/packets/%s/manifest.csv" % a["arm"],
                                       "sha256": sha_file(study / "bank" / "packets" / a["arm"] / "manifest.csv")}}
                 for a in [next(j for j in jobs["jobs"] if j["arm"] == arm_id) for arm_id in jobs["arms"]] if a["kind"] != "filler"],
        "schedule_seed": targets["schedule_seed"], "limits": pins["generation_limits"],
        "funding": {"lanes": lanes,
                    "lane_cap_usd": lane_cap_usd if lane_cap_usd is not None else round(5.80 + 4 * blocks_per_lane * 0.10, 2),
                    "study_max_usd": study_max_usd if study_max_usd is not None else 100.0,
                    "leave_slots_for_legacy": leave_slots_for_legacy},
        "evaluation": {"config": None, "workers": 2, "parallel_plans": 4, "z_controls": True},
        "analysis": {"note": "test plan; the analysis section is defined by the analysis script"},
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
    }
    path = study / "registration" / "plan.json"
    _write_new(path, jdumps(plan).encode("utf-8"), mode=0o444)
    return path


def write_study_spec(study_dir, *, plan_path=None, registry=None, evaluation=None, runtime=None, runner_files=None,
                     provider=None, limits=None):
    """study_spec.json (design Appendix B), write-once.  Records the sha256 of the plan, of targets/jobs/inventory/packet
    manifests and of the runner files.  `registry` ({registry_path, legacy_ledger, legacy_sha256}), `runtime`, `provider`
    and `limits` (each value <= the pinned one) intentionally differ from lr_pins.json and are allowed for studies named
    t_* only (fake-tree tests); they are listed in spec["overrides"]."""
    study = _check_study_dir(study_dir)
    path = study / "study_spec.json"
    _require(not path.exists(), "study_spec.json exists; it is written once")
    is_test = study.name.startswith("t_")
    overrides = sorted(name for name, value in (("funding", registry), ("runtime", runtime), ("provider", provider),
                                                 ("limits", limits)) if value)
    _require(is_test or not overrides, "overrides are only allowed for studies named t_*")
    _require(STUDY_ID.match(study.name), "bad study id")
    pins = load_pins()
    bank = study / "bank"
    targets = _read_json(bank / "targets.json")
    jobs = _read_json(bank / "jobs.json")
    inventory_path = bank / "inventory.json"
    plan = None
    plan_doc = {}
    if plan_path is not None:
        plan_path = Path(plan_path)
        _require(plan_path.resolve() == (study / "registration" / "plan.json").resolve(), "plan must be registration/plan.json of this study")
        plan_doc = _read_json(plan_path)
        _require(plan_doc.get("schema") == SCHEMA_PLAN and plan_doc.get("study_id") == study.name, "plan schema/study_id mismatch")
        ids = [t["instance_id"] for t in targets["tasks"]]
        _require(plan_doc["targets"]["ids_sha256"] == ids_sha256(ids), "plan target ids differ from the bank")
        _require(plan_doc["targets"].get("ids") in (None, ids), "plan.targets.ids must list the targets in the registered order of bank/targets.json")
        _require(plan_doc["schedule_seed"] == targets["schedule_seed"], "plan schedule_seed differs from the bank")
        plan = {"path": "registration/plan.json", "sha256": sha_file(plan_path)}
        if not limits and plan_doc.get("limits") is not None:
            _require(plan_doc["limits"] == pins["generation_limits"], "plan limits differ from the pinned generation limits")
        bank_arms = {}
        for arm_id in jobs["arms"]:
            job = next(j for j in jobs["jobs"] if j["arm"] == arm_id)
            bank_arms[arm_id] = job
        plan_arms = {a["id"]: a for a in plan_doc.get("arms", [])}
        non_filler = {a: j for a, j in bank_arms.items() if j["kind"] != "filler"}
        _require(set(non_filler) <= set(plan_arms), "plan lacks arms of the bank: %s" % sorted(set(non_filler) - set(plan_arms)))
        for arm_id, entry in plan_arms.items():
            if arm_id not in bank_arms:
                _require(entry.get("kind") == "filler", "plan names an arm the bank does not have: " + arm_id)
                continue
            job = bank_arms[arm_id]
            for key, want in (("reference_policy", job["reference_policy"]), ("kind", job["kind"])):
                _require(key not in entry or entry[key] == want, "plan arm %s: %s differs from the bank" % (arm_id, key))
            manifest = entry.get("packets_manifest")
            if manifest:
                _require(sha_file(study / manifest["path"]) == manifest["sha256"] and
                         sha_file(bank / "packets" / arm_id / "manifest.csv") == manifest["sha256"],
                         "plan arm %s: packet manifest sha256 differs from the bank" % arm_id)
    else:
        _require(is_test, "a real study needs registration/plan.json before its spec")
    if not is_test:
        verify_pins(pins, probe_version=False)                       # a real spec is only written while every pinned file matches
    arms = []
    for arm_id in jobs["arms"]:
        job = next(j for j in jobs["jobs"] if j["arm"] == arm_id)
        manifest = bank / "packets" / arm_id / "manifest.csv"
        arms.append({"id": arm_id, "reference_policy": job["reference_policy"], "kind": job["kind"],
                     "packets": {"manifest": "bank/packets/%s/manifest.csv" % arm_id, "sha256": sha_file(manifest)}})
    f = dict(plan_doc.get("funding", {})) if plan_doc else {"lanes": jobs["lanes"], "lane_cap_usd": 23.4,
                                                              "study_max_usd": 100.0, "leave_slots_for_legacy": 1}
    f.update(registry if registry else pins["parent_funding"])
    _require(f["lanes"] == jobs["lanes"], "plan lanes differ from the bank's lanes")
    rt = copy.deepcopy(runtime if runtime else pins["runtime"])
    if limits:
        _require(set(limits) == set(pins["generation_limits"]) and all(0 < limits[k] <= pins["generation_limits"][k] for k in limits),
                 "limit overrides must keep the key set and never exceed the pinned values")
    files = runner_files
    if files is None:
        files = sorted(HERE.glob("lr_*.py")) + [PINS_PATH]
        if (HERE / "stub_agent").is_dir():
            files += sorted(p for p in (HERE / "stub_agent").rglob("*") if p.is_file())
    runner = {str(Path(p).resolve().relative_to(HERE)): sha_file(p) for p in files if Path(p).is_file()}
    spec = {
        "schema": SCHEMA_SPEC, "study_id": study.name, "test": is_test, "overrides": overrides,
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "plan": plan,
        "targets": {"path": "bank/targets.json", "sha256": sha_file(bank / "targets.json"), "n": targets["n"],
                    "ids_sha256": ids_sha256([t["instance_id"] for t in targets["tasks"]])},
        "arms": arms, "n_arms": jobs["n_arms"], "schedule_seed": targets["schedule_seed"],
        "jobs": {"path": "bank/jobs.json", "sha256": sha_file(bank / "jobs.json"), "n_jobs": len(jobs["jobs"]),
                 "n_blocks": jobs["n_blocks"], "lanes": jobs["lanes"]},
        "bank": {"inventory": {"path": "bank/inventory.json", "sha256": sha_file(inventory_path),
                               "n_files": len(_read_json(inventory_path)["files"]) + 1},
                 "verification": {"path": "bank/verification.json", "sha256": sha_file(bank / "verification.json")}},
        "limits": copy.deepcopy(limits if limits else pins["generation_limits"]), "common_guidance": pins["common_guidance"],
        "provider": copy.deepcopy(provider if provider else pins["provider"]),
        "runtime": rt,
        "code": {"snapshot": pins["snapshot"]["import_root"], "package": pins["snapshot"]["path"],
                 "code_sha256": pins["snapshot"]["code_sha256"],
                 "code_inventory_sha256": pins["snapshot"]["code_inventory_sha256"], "runner_sha256": runner,
                 "pins": {"path": str(PINS_PATH), "sha256": sha_file(PINS_PATH)}},
        "funding": f,
        "evaluation": evaluation or plan_doc.get("evaluation") or {"config": None, "workers": 2, "parallel_plans": 4, "z_controls": True},
    }
    data = jdumps(spec).encode("utf-8")
    _write_new(path, data, mode=0o444)
    return spec


# ----------------------------------------------------------------------------------------------------------------------
# loading a bank
# ----------------------------------------------------------------------------------------------------------------------
_CACHE: dict = {}
_CACHE_LOCK = threading.Lock()


def _stat_key(paths):
    key = []
    for p in paths:
        try:
            st = os.stat(p)
        except OSError as error:
            raise BankError("missing bank index file: %s" % error)
        key.append((st.st_ino, st.st_mtime_ns, st.st_size))
    return tuple(key)


def _parse_packet_manifest(path: Path):
    with open(path, newline="", encoding="utf-8") as stream:
        reader = csv.DictReader(stream)
        _require(reader.fieldnames == ["h16", "instance_id", "sha256", "bytes"], "packet manifest columns differ: %s" % path)
        return {row["h16"]: {"instance_id": row["instance_id"], "sha256": row["sha256"], "bytes": int(row["bytes"])} for row in reader}


def _load(study_dir, *, verify, require_plan, check_pins=True) -> dict:
    study = _check_study_dir(study_dir)
    spec_path = study / "study_spec.json"
    _require(spec_path.is_file(), "no study_spec.json in %s" % study)
    spec_raw = spec_path.read_bytes()
    spec = json.loads(spec_raw.decode("utf-8"))
    _require(spec.get("schema") == SCHEMA_SPEC and spec["study_id"] == study.name, "study_spec schema/study_id mismatch")
    bank = study / "bank"
    # index files vs spec
    for name, entry in (("targets", spec["targets"]), ("jobs", spec["jobs"]), ("inventory", spec["bank"]["inventory"]),
                        ("verification", spec["bank"]["verification"])):
        _require(sha_file(study / entry["path"]) == entry["sha256"], "%s differs from study_spec.json" % entry["path"])
    if require_plan or spec["plan"] is not None:
        _require(spec["plan"] is not None, "study_spec.json records no plan (registration/plan.json is required before a real run)")
        _require(sha_file(study / spec["plan"]["path"]) == spec["plan"]["sha256"], "registration/plan.json differs from study_spec.json")
    for arm in spec["arms"]:
        _require(sha_file(study / arm["packets"]["manifest"]) == arm["packets"]["sha256"], "packet manifest of %s differs" % arm["id"])
    inventory = _read_json(bank / "inventory.json")["files"]
    if verify == "full":
        on_disk = {}
        for path in bank.rglob("*"):
            _require(not path.is_symlink(), "symlink inside the bank: %s" % path)
            if path.is_file():
                on_disk[path.relative_to(bank).as_posix()] = path
        on_disk.pop("inventory.json", None)
        _require(set(on_disk) == set(inventory), "bank files differ from inventory.json: extra %s missing %s" % (
            sorted(set(on_disk) - set(inventory))[:3], sorted(set(inventory) - set(on_disk))[:3]))
        for name, path in on_disk.items():
            _require(path.stat().st_size == inventory[name]["bytes"] and sha_file(path) == inventory[name]["sha256"],
                     "bank file changed: %s" % name)
    else:
        _require(verify == "fast", "verify must be 'full' or 'fast'")
    targets_doc = _read_json(bank / "targets.json")
    jobs_doc = _read_json(bank / "jobs.json")
    _require(targets_doc["schema"] == SCHEMA_TARGETS and jobs_doc["schema"] == SCHEMA_JOBS, "bank schema mismatch")
    tasks = targets_doc["tasks"]
    ids = [t["instance_id"] for t in tasks]
    _require(len(ids) == spec["targets"]["n"] == len(set(ids)) and ids_sha256(ids) == spec["targets"]["ids_sha256"],
             "target list differs from study_spec.json")
    by_h16 = {}
    for t in tasks:
        h16 = t["h16"]
        _require(h16 == h16_of(t["instance_id"]) and h16 not in by_h16, "bad h16 for " + t["instance_id"])
        _require(t["source_manifest"] == "inputs/main/%s/source.json" % h16 and t["prompt"] == "inputs/main/%s/prompt.txt" % h16,
                 "task paths are not lane-relative for " + t["instance_id"])
        for key in ("source_manifest_sha256", "prompt_sha256"):
            _require(HEX64.match(t[key]), "bad " + key)
        by_h16[h16] = t
    arms = spec["arms"]
    arms_by_id = {a["id"]: a for a in arms}
    _require(len(arms_by_id) == len(arms), "duplicate arm")
    packets = {}
    for arm in arms:
        table = _parse_packet_manifest(study / arm["packets"]["manifest"])
        _require(set(table) == set(by_h16), "packet manifest of %s does not cover the targets" % arm["id"])
        for h16, row in table.items():
            _require(row["instance_id"] == by_h16[h16]["instance_id"], "packet manifest instance mismatch")
            if arm["reference_policy"] == "none":
                _require(row["sha256"] == EMPTY_SHA256 and row["bytes"] == 0, "bare arm %s has a non-empty packet" % arm["id"])
        packets[arm["id"]] = {h: {"sha256": r["sha256"], "bytes": r["bytes"]} for h, r in table.items()}
    jobs = jobs_doc["jobs"]
    _require(len(jobs) == spec["jobs"]["n_jobs"] and jobs_doc["lanes"] == spec["jobs"]["lanes"], "jobs differ from study_spec.json")
    _require(jobs_doc["arms"] == [a["id"] for a in arms] and jobs_doc["n_arms"] == spec["n_arms"] == len([a for a in arms if a["kind"] != "filler"]),
             "arm table differs between jobs.json and study_spec.json")
    _require(ids == schedule_order(ids, spec["schedule_seed"]) and targets_doc["schedule_seed"] == spec["schedule_seed"]
             == jobs_doc["schedule_seed"], "targets are not in the registered schedule order")
    expected_jobs, _ = make_jobs(ids, [{"id": a["id"], "reference_policy": a["reference_policy"], "kind": a["kind"]}
                                       for a in arms if a["kind"] != "filler"], jobs_doc["lanes"])
    _require(jobs == expected_jobs, "jobs.json is not the registered schedule (rotation, blocks, fillers) of the bank")
    by_name = {}
    for job in jobs:
        _require(job["job"] not in by_name, "duplicate job " + job["job"])
        by_name[job["job"]] = job
        _require(job["arm"] in arms_by_id and job["h16"] in by_h16, "job refers to an unknown arm/target: " + job["job"])
        _require(job["job"] == job_name(job["h16"], job["arm"]) and job["target"] == by_h16[job["h16"]]["instance_id"],
                 "job identity mismatch " + job["job"])
        _require(job["reference_policy"] == arms_by_id[job["arm"]]["reference_policy"] and job["kind"] == arms_by_id[job["arm"]]["kind"],
                 "job policy/kind differs from its arm: " + job["job"])
        _require(0 <= job["lane"] < jobs_doc["lanes"], "lane out of range")
    blocks = _blocks_of(jobs)
    for b in blocks:
        _require(len(b["jobs"]) == BLOCK_SIZE and len({j["job"] for j in b["jobs"]}) == BLOCK_SIZE
                 and [j["pos"] for j in b["jobs"]] == list(range(BLOCK_SIZE)) and len({j["lane"] for j in b["jobs"]}) == 1,
                 "block %s is not exactly 4 distinct jobs of one lane" % b["block"])
    base_arms = [a["id"] for a in arms if a["kind"] != "filler"]
    for h16 in by_h16:
        _require(all(job_name(h16, a) in by_name for a in base_arms), "target %s lacks a job for some arm" % h16)
    if check_pins:
        _check_spec_against_pins(spec)
    return {
        "study_dir": str(study), "study_id": study.name, "spec": spec, "spec_sha256": digest(spec_raw),
        "arms": arms, "arms_by_id": arms_by_id, "targets": tasks, "targets_by_id": {t["instance_id"]: t for t in tasks},
        "targets_by_h16": by_h16, "jobs": jobs, "jobs_by_name": by_name, "blocks": blocks, "lanes": jobs_doc["lanes"],
        "packets": packets, "limits": spec["limits"], "common_guidance": spec["common_guidance"], "provider": spec["provider"],
        "runtime": spec["runtime"], "funding": spec["funding"], "evaluation": spec["evaluation"],
        "paths": {"bank": str(bank), "blobs": str(bank / "blobs"), "targets": str(bank / "targets.json"),
                  "jobs": str(bank / "jobs.json"), "spec": str(spec_path),
                  "plan": str(study / spec["plan"]["path"]) if spec["plan"] else None},
    }


def _check_spec_against_pins(spec):
    pins = load_pins()
    overrides = set(spec.get("overrides", []))
    problems = []
    for name, pinned in (("limits", pins["generation_limits"]), ("provider", pins["provider"]),
                         ("common_guidance", pins["common_guidance"])):
        if name in overrides:
            continue
        if spec[name] != pinned:
            problems.append(name)
    if "limits" in overrides and not (set(spec["limits"]) == set(pins["generation_limits"])
                                      and all(0 < spec["limits"][k] <= pins["generation_limits"][k] for k in spec["limits"])):
        problems.append("limits (override looser than the pins)")
    if "runtime" not in overrides and spec["runtime"] != pins["runtime"]:
        problems.append("runtime")
    if (spec["code"]["code_sha256"] != pins["snapshot"]["code_sha256"] or spec["code"]["snapshot"] != pins["snapshot"]["import_root"]
            or spec["code"]["package"] != pins["snapshot"]["path"]):
        problems.append("code")
    if "funding" not in overrides:
        for k in ("registry_path", "legacy_ledger", "legacy_sha256"):
            if pins["parent_funding"][k] is not None and spec["funding"].get(k) != pins["parent_funding"][k]:       # the setting, when given
                problems.append("funding." + k)
    _require(not problems, "study_spec.json differs from lr_pins.json in: " + ", ".join(problems))
    if spec.get("test") is not True and overrides:
        raise BankError("overrides in a non-test study")


def load_bank(study_dir, *, verify="full", require_plan=True) -> dict:
    """Load and verify a study bank (spec, plan, targets, jobs, packets, blobs).  Raises BankError on any mismatch."""
    bank = _load(study_dir, verify=verify, require_plan=require_plan)
    study = Path(bank["study_dir"])
    key = _stat_key([study / "study_spec.json", study / "bank" / "targets.json", study / "bank" / "jobs.json"])
    with _CACHE_LOCK:
        _CACHE[bank["study_dir"]] = (key, bank)
    return copy.deepcopy(bank)


def _bank_fast(study_dir) -> dict:
    """Cached parsed bank (verified at first use with verify='fast'); invalidated when an index file changes."""
    study = str(Path(os.path.abspath(study_dir)))
    key = _stat_key([Path(study) / "study_spec.json", Path(study) / "bank" / "targets.json", Path(study) / "bank" / "jobs.json"])
    with _CACHE_LOCK:
        hit = _CACHE.get(study)
        if hit and hit[0] == key:
            return hit[1]
    bank = _load(study, verify="fast", require_plan=False)
    with _CACHE_LOCK:
        _CACHE[study] = (key, bank)
    return bank


def _resolve_job(bank, job) -> dict:
    if isinstance(job, str):
        _require(job in bank["jobs_by_name"], "unknown job " + job)
        return bank["jobs_by_name"][job]
    _require(isinstance(job, dict) and job.get("job") in bank["jobs_by_name"], "unknown job")
    registered = bank["jobs_by_name"][job["job"]]
    _require(all(job.get(k) == v for k, v in registered.items()), "job record differs from the bank: " + job["job"])
    return registered


# ----------------------------------------------------------------------------------------------------------------------
# task_for_job, materialise_lane, lane_protocol, expected_prompt, verify_lane
# ----------------------------------------------------------------------------------------------------------------------
def _packet_rel(h16, arm_id):
    return "inputs/main/%s/packet.%s.txt" % (h16, arm_id)


def task_for_job(study_dir, job):
    bank = _bank_fast(study_dir)
    job = _resolve_job(bank, job)
    task = copy.deepcopy(bank["targets_by_h16"][job["h16"]])
    arm = bank["arms_by_id"][job["arm"]]
    task["packet"] = _packet_rel(job["h16"], arm["id"])
    task["packet_sha256"] = bank["packets"][arm["id"]][job["h16"]]["sha256"]
    cell = {"id": arm["id"], "backend": "opencode", "reference_policy": arm["reference_policy"]}
    _require(job_name(h16_of(task["instance_id"]), cell["id"]) == job["job"], "job name mismatch")
    return task, cell


def _lane_root_check(lane_root) -> Path:
    root = Path(os.path.abspath(lane_root))
    _require(root.is_dir(), "lane_root must exist: %s" % root)
    _no_symlink_component(root)
    return root


def _place(src: Path, dst: Path, sha: str, *, link: bool):
    """Put the bank file `src` at `dst` (hard link, or a real copy) unless `dst` already holds exactly these bytes."""
    if dst.is_symlink():
        raise BankError("symlink in lane: %s" % dst)
    if dst.exists():
        if link:
            try:
                if os.path.samefile(src, dst):
                    return
            except OSError:
                pass
        _require(dst.is_file() and sha_file(dst) == sha, "lane file differs from the bank: %s" % dst)
        return
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(".tmp.%d.%s" % (os.getpid(), dst.name))
    if link:
        try:
            os.link(src, tmp)
        except OSError:
            shutil.copyfile(src, tmp)
            os.chmod(tmp, 0o444)
    else:
        shutil.copyfile(src, tmp)
        os.chmod(tmp, 0o444)
    try:
        _require(sha_file(tmp) == sha, "bank file changed under materialisation: %s" % src)
        try:
            os.link(tmp, dst)
        except FileExistsError:
            _require(sha_file(dst) == sha, "lane file differs from the bank: %s" % dst)
    finally:
        os.unlink(tmp)


def materialise_lane(study_dir, lane_root, jobs):
    bank = _bank_fast(study_dir)
    root = _lane_root_check(lane_root)
    study = Path(bank["study_dir"])
    resolved = [_resolve_job(bank, j) for j in jobs]
    needed = {}
    for job in resolved:
        needed.setdefault(job["h16"], set()).add(job["arm"])
    blobs = set()
    for h16 in needed:
        blobs.update(bank["targets_by_h16"][h16]["source_inventory"].values())
    for sha in sorted(blobs):
        _require(HEX64.match(sha), "bad blob name")
        _place(study / "bank" / "blobs" / sha, root / "blobs" / sha, sha, link=True)
    for h16 in sorted(needed):
        task = bank["targets_by_h16"][h16]
        base = root / "inputs" / "main" / h16
        _place(study / "bank" / "sources" / h16 / "source.json", base / "source.json", task["source_manifest_sha256"], link=False)
        _place(study / "bank" / "prompts" / h16 / "prompt.txt", base / "prompt.txt", task["prompt_sha256"], link=False)
        for arm_id in sorted(needed[h16]):
            _place(study / "bank" / "packets" / arm_id / h16 / "packet.txt", base / ("packet.%s.txt" % arm_id),
                   bank["packets"][arm_id][h16]["sha256"], link=False)


def verify_lane(study_dir, lane_root, jobs) -> dict:
    """Check that the lane root holds exactly the bank bytes for `jobs` (no symlink, no differing file).  Returns counts."""
    bank = _bank_fast(study_dir)
    root = _lane_root_check(lane_root)
    resolved = [_resolve_job(bank, j) for j in jobs]
    seen = {"blobs": 0, "files": 0}
    for job in resolved:
        task = bank["targets_by_h16"][job["h16"]]
        base = root / "inputs" / "main" / job["h16"]
        for rel, sha in (("source.json", task["source_manifest_sha256"]), ("prompt.txt", task["prompt_sha256"]),
                         ("packet.%s.txt" % job["arm"], bank["packets"][job["arm"]][job["h16"]]["sha256"])):
            path = base / rel
            _require(path.is_file() and not path.is_symlink() and sha_file(path) == sha, "lane file missing or different: %s" % path)
            seen["files"] += 1
        for sha in set(task["source_inventory"].values()):
            path = root / "blobs" / sha
            _require(path.is_file() and not path.is_symlink() and sha_file(path) == sha, "lane blob missing or different: %s" % sha)
            seen["blobs"] += 1
    return seen


def expected_prompt(study_dir, job, lane_root=None) -> str:
    """prompt_file + "\\n" + common_guidance + "\\n\\n" + packet  (campaign.py:527-530); the packet only for multiref arms."""
    bank = _bank_fast(study_dir)
    job = _resolve_job(bank, job)
    arm = bank["arms_by_id"][job["arm"]]
    if lane_root is not None:
        base = Path(lane_root) / "inputs" / "main" / job["h16"]
        prompt = (base / "prompt.txt").read_bytes()
        packet = (base / ("packet.%s.txt" % job["arm"])).read_bytes()
    else:
        bank_dir = Path(bank["study_dir"]) / "bank"
        prompt = (bank_dir / "prompts" / job["h16"] / "prompt.txt").read_bytes()
        packet = (bank_dir / "packets" / job["arm"] / job["h16"] / "packet.txt").read_bytes()
    packet_text = packet.decode("utf-8") if arm["reference_policy"] == "multiref" else ""
    return prompt.decode("utf-8") + "\n" + bank["common_guidance"] + "\n\n" + packet_text


def lane_protocol(study_dir, lane_root, namespace, lane_cap_usd) -> dict:
    bank = _bank_fast(study_dir)
    root = _lane_root_check(lane_root)
    _require(isinstance(namespace, str) and NAMESPACE.match(namespace), "invalid funding namespace")
    _require(isinstance(lane_cap_usd, (int, float)) and not isinstance(lane_cap_usd, bool) and 0 < lane_cap_usd <= 500,
             "lane_cap_usd must be a number with 0 < cap <= 500")
    spec = bank["spec"]
    pins = load_pins()
    runtime = {k: v["path"] for k, v in spec["runtime"].items()}
    _require(set(runtime) == {"opencode", "rg", "bwrap"}, "runtime must be exactly opencode, rg, bwrap")
    funding = spec["funding"]
    cells = [{"id": a["id"], "backend": "opencode", "reference_policy": a["reference_policy"]} for a in bank["arms"]]
    return {
        "schema": SCHEMA_LANE, "version": SCHEMA_LANE, "status": "frozen_before_generation", "synthetic": False,
        "study_id": bank["study_id"], "study_spec": {"path": bank["paths"]["spec"], "sha256": bank["spec_sha256"]},
        "lane": {"namespace": namespace, "root": str(root)},
        "cells": cells, "arms": [c["id"] for c in cells], "repetitions": 1,
        "generation_limits": copy.deepcopy(spec["limits"]), "common_guidance": spec["common_guidance"],
        "provider": copy.deepcopy(spec["provider"]),
        "runtime": runtime,
        "runtime_sha256": {k: v["sha256"] for k, v in spec["runtime"].items()},
        "runtime_versions": {"opencode": spec["runtime"]["opencode"]["version"]},
        "agent_profile": copy.deepcopy(pins["agent_profile"]), "tariff": copy.deepcopy(pins["tariff"]),
        "code_sha256": copy.deepcopy(spec["code"]["code_sha256"]),
        "campaign_usd": lane_cap_usd, "qualification_usd": min(20, lane_cap_usd),
        "maximum_parallel_attempts": 4, "storage_floor_bytes": pins["storage_floor_bytes"],
        "parent_funding": {"registry_path": funding["registry_path"], "legacy_ledger": funding["legacy_ledger"],
                           "legacy_sha256": funding["legacy_sha256"], "namespace": namespace},
        "schedule_seed": spec["schedule_seed"], "metrics": "exec", "mutation": False,
        "tasks_manifest": {"path": bank["paths"]["targets"], "sha256": spec["targets"]["sha256"]},
        "jobs_manifest": {"path": bank["paths"]["jobs"], "sha256": spec["jobs"]["sha256"]},
    }


# ----------------------------------------------------------------------------------------------------------------------
# command line
# ----------------------------------------------------------------------------------------------------------------------
def _main(argv=None):
    import argparse
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("build", help="build bank/ from the final inputs (test studies: name must start with t_)")
    p.add_argument("--study-dir", required=True)
    p.add_argument("--schedule-seed", required=True)
    p.add_argument("--lanes", type=int, default=7)
    p.add_argument("--units", default=",".join(UNITS))
    p.add_argument("--no-frozen-compare", action="store_true")
    p = sub.add_parser("plan-test", help="write registration/plan.json for a t_* study")
    p.add_argument("--study-dir", required=True)
    p.add_argument("--lanes", type=int, default=7)
    p = sub.add_parser("spec", help="write study_spec.json (once)")
    p.add_argument("--study-dir", required=True)
    p.add_argument("--plan")
    p = sub.add_parser("verify", help="load_bank(study) and print counts")
    p.add_argument("--study-dir", required=True)
    p.add_argument("--fast", action="store_true")
    p = sub.add_parser("pins", help="verify all pins")
    p.add_argument("--scratch", required=True)
    p.add_argument("--no-probe", action="store_true")
    p.add_argument("--import-check", action="store_true")
    args = parser.parse_args(argv)
    if args.cmd == "build":
        report = build_bank(args.study_dir, schedule_seed=args.schedule_seed, lanes=args.lanes, units=tuple(args.units.split(",")),
                            compare_frozen=not args.no_frozen_compare)
        print(json.dumps(report, indent=1, sort_keys=True))
    elif args.cmd == "plan-test":
        print(make_test_plan(args.study_dir, lanes=args.lanes))
    elif args.cmd == "spec":
        spec = write_study_spec(args.study_dir, plan_path=args.plan)
        print(json.dumps({"study_id": spec["study_id"], "plan": spec["plan"], "targets": spec["targets"], "jobs": spec["jobs"]}, indent=1))
    elif args.cmd == "verify":
        bank = load_bank(args.study_dir, verify="fast" if args.fast else "full", require_plan=False)
        print(json.dumps({"study_id": bank["study_id"], "targets": len(bank["targets"]), "jobs": len(bank["jobs"]),
                          "blocks": len(bank["blocks"]), "lanes": bank["lanes"], "arms": [a["id"] for a in bank["arms"]]}, indent=1))
    elif args.cmd == "pins":
        print(json.dumps(verify_pins(scratch_dir=args.scratch, probe_version=not args.no_probe, import_check=args.import_check), indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(_main())
