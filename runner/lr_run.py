#!/usr/bin/env python3
"""LR lean runner, generation side: lanes, blocks and the only new money-touching logic.

    python3 -I -B lr_run.py --study DIR --check        # pins, registration, bank, job structure; no money, no registry access
    python3 -I -B lr_run.py --study DIR --plan-only    # blocks, lanes, filler, caps, expected cost, K and headroom; writes nothing
    python3 -I -B lr_run.py --study DIR --status       # counts only (never pass/fail); reads files, takes no lock
    python3 -I -B lr_run.py --study DIR --live         # PRODUCTION: real provider.  needs DEEPSEEK_API_KEY in the environment
    LR_TESTING=1 python3 -I -B lr_run.py --study DIR   # TEST MODE: fake provider on loopback, study root under the scratch tree

A run has two modes and refuses to start in any other state.  Production = `--live`, the production provider URL
(https://api.deepseek.com) in the pinned lane protocol, a study root OUTSIDE the scratch tree (MULREF_TEST_ROOT) and outside every tree
listed in MULREF_KEEP_OUT, and no LR_TESTING.
Test = LR_TESTING=1, a study/registry/legacy-ledger path below the scratch tree MULREF_TEST_ROOT, the placeholder API key only, a loopback
provider URL, and the network guard of lr_fakeprov.py installed.  Neither mode has a built-in registry path: it comes from the pinned
study_spec.json (`funding.registry_path` ...), from the settings (MULREF_REGISTRY, MULREF_LEGACY_LEDGER, MULREF_LEGACY_SHA256; see lr_paths.py)
or from the operator's command line (--registry --legacy-ledger --legacy-sha256).

THE MONEY PATH (per block, same calls in the same order as runtime/campaign.py::run_campaign 776-815, the UNCHANGED `_execute` does the attempts):

    [serialised across lanes by one in-process lock]  lane-cap pre-check -> stop-loss / free-slot rule ->
    parent.reserve_block -> ledger.admit_block -> parent.claim_block  [lock released]
    ThreadPoolExecutor(4): campaign._execute(protocol_path, protocol, task, cell, "main", ledger, False) x 4
    all four jobs final in the ledger -> prompt/protocol check (inline) -> parent.settle_block -> lane_events.jsonl -> status.json

Everything else is bookkeeping around that: lanes (one registered study = namespace + CampaignLedger + dispatch.lock each), the K wait
(`active_parent_block` reserves nothing: sleep and retry), the disk wait before reserving (`_await_free_space`), the study stop-loss,
the leave-slots-for-legacy rule, fault -> fresh lane, HOLD instead of cleverness, resume after a crash, STOP file / SIGTERM.

CRASH WINDOWS (what a kill -9 leaves behind, and what a restart does; the class of the block-resolution procedure in brackets):
    after reserve_block, before admit_block      registry `reserved`, ledger has no block                         HOLD       [R0]
    after admit_block, before claim_block         registry `reserved`, ledger block with four unattempted jobs      HOLD       [class 1]
    after claim_block, before any attempt claim   registry `claimed`, four unattempted jobs                         HOLD       [class 1]
    during attempts                                registry `claimed`, jobs running/interrupted                      HOLD       [HOLD]
    all four jobs final, before settle_block      registry `claimed`, four final jobs                               restart settles it itself [F2]
    inside settle_block                            evidence file written first, registry replaced atomically       restart settles again (same bytes: harmless)
    after settle_block, before lane_events line   registry `settled`                                              restart is silent (the registry is the record)
A HOLD keeps its K slot and USD 5.80 until it is resolved by hand (this folder ships no resolver).  A restart never reruns a claimed job and never starts a
new block in a lane that still has an unresolved block.

EXIT CODES  0 = every planned block settled, no HOLD;  10 = stopped early without HOLD (STOP file, SIGTERM, stop-loss, caps, disk, fault
breaker) and resumable;  20 = at least one HOLD (see HOLD.json);  2 = refused to start (nothing was written to registry or ledgers).
Standard library only, plus the read-only runtime snapshot that study_spec.json names (imported only after its file inventory was verified).
"""
import argparse
import fcntl
import hashlib
import importlib
import json
import os
import random
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path

sys.dont_write_bytecode = True
HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import lr_paths  # noqa: E402  (settings: every location outside this folder comes from the environment)

VERSION = "lr_run/1.0"
GIB = 1 << 30
ALLOWANCE_NANO = 1_450_000_000                      # USD 1.45 per attempt (registry requires exactly this)
BLOCK_NANO = 4 * ALLOWANCE_NANO                     # USD 5.80 held per block from reserve_block until settle_block
FINAL = ("completed", "infrastructure_fault")
PRODUCTION_BASE_URL = "https://api.deepseek.com"
MODEL = "deepseek-flash"
TEST_KEY = "LR-TEST-PLACEHOLDER-KEY-NOT-A-SECRET"
PLAN_SCHEMA = "lean-opencode-plan/1"
START_MIN_FREE = 40 * GIB                           # refuse to start below this much free disk
DEFAULT_STORAGE_FLOOR = 10 * GIB
MAX_GENERATIONS = 8                                 # replacement lanes per planned lane, hard bound

# Tunables.  Tests override them from a wrapper script (never from the command line or the environment).
POLL_RANGE = (30.0, 60.0)                           # seconds between retries while the registry has no free slot (jitter)
STATUS_INTERVAL = 5.0
HEARTBEAT_SECONDS = 600.0                           # one progress line in the log (journal) every ten minutes
DISK_STEP_SECONDS = 60.0                            # one _await_free_space bound
DISK_TOTAL_SECONDS = 7200.0                         # give the lane up after this much waiting for disk (restartable)
HOST_SMOKE_SECONDS = 10.0                           # the bwrap pre-flight of _execute (30 s there) must finish this fast BEFORE a block is reserved
HOST_POLL_SECONDS = 20.0
HOST_TOTAL_SECONDS = 1800.0                         # give the study up after this much waiting for a healthy host (restartable)
DEFAULT_FAULT_CONSECUTIVE = 3                       # plan funding.max_consecutive_fault_blocks
DEFAULT_FAULT_TOTAL = 10                            # plan funding.max_fault_blocks

EXIT_OK, EXIT_REFUSED, EXIT_STOPPED, EXIT_HOLD = 0, 2, 10, 20


class Refusal(Exception):
    """Start-up refusal: nothing was written to the registry, a ledger or a lane."""


class Hold(Exception):
    """A lane stops and leaves everything exactly as it is (HOLD instead of cleverness)."""

    def __init__(self, reason, detail="", block=None):
        super().__init__("%s: %s" % (reason, detail))
        self.reason, self.detail, self.block = reason, str(detail), block


# ---------------------------------------------------------------------------------------------------------------- small helpers
_LOG_LOCK = threading.Lock()


def stamp(value=None):
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(value if value is not None else time.time()))


def redact(text):
    """Defence in depth: never write the API key, even if an exception message ever carried it."""
    key = os.environ.get("DEEPSEEK_API_KEY") or ""
    text = str(text)
    return text.replace(key, "<redacted>") if len(key) >= 8 else text


def log(message):
    with _LOG_LOCK:
        print("%s %s" % (stamp(), redact(message)), flush=True)


def sha256_bytes(raw):
    return hashlib.sha256(raw).hexdigest()


def sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def read_json(path):
    return json.loads(Path(path).read_bytes())


def atomic_json(path, value):
    """tmp + fsync + rename, like runtime/artifacts.save: a reader never sees a partial file."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, name = tempfile.mkstemp(prefix="." + path.name + ".", dir=str(path.parent))
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            json.dump(value, stream, indent=2, sort_keys=True)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
    finally:
        try:
            os.unlink(name)
        except FileNotFoundError:
            pass


def publish_exclusive(path, raw):
    """Create `path` with exactly `raw` or leave an identical file alone: tmp + fsync + link, so a crash never leaves a truncated file."""
    path = Path(path)
    handle, name = tempfile.mkstemp(prefix="." + path.name + ".", dir=str(path.parent))
    try:
        with os.fdopen(handle, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            os.link(name, path)
        except FileExistsError:
            if path.read_bytes() != raw:
                raise
    finally:
        try:
            os.unlink(name)
        except FileNotFoundError:
            pass


def usd(nano):
    return round(nano / 1e9, 6)


def under(path, prefix):
    return (os.path.abspath(str(path)) + "/").startswith(prefix.rstrip("/") + "/")


def symlink_free(path):
    path = Path(os.path.abspath(str(path)))
    return not any(p.is_symlink() for p in (path, *path.parents))


def disk_free_bytes(path):
    return shutil.disk_usage(str(path)).free        # tests replace shutil.disk_usage, nothing else


def read_ledger(path):
    """Read a lane ledger WITHOUT writing: CampaignLedger.snapshot() re-saves the file inside its transaction; this takes only a shared lock."""
    path = Path(path)
    lock = path.with_suffix(".lock")
    try:
        with lock.open("rb") as handle:
            fcntl.flock(handle, fcntl.LOCK_SH)
            return json.loads(path.read_bytes())
    except FileNotFoundError:
        return json.loads(path.read_bytes())


def ledger_view(state):
    """(spent, reserved) nanodollars as CampaignLedger.admit_block computes them."""
    reserved = sum(job["remaining_reservation_nanodollars"] for job in state["jobs"].values())
    return state["spent_nanodollars"], reserved


def registry_readonly(path):
    """Plain read of the registry JSON (no class, no lock): K, unsettled blocks and the totals as ParentFundingRegistry._totals computes them."""
    state = json.loads(Path(path).read_bytes())
    limits = state["limits"]
    allowance = limits["attempt_uncached_nanodollars"]
    summary = state["legacy"]["summary"]
    known, held, unsettled = summary["known_spent_nanodollars"], summary["retained_reservation_nanodollars"], 0
    for study in state["studies"].values():
        for block in study["blocks"].values():
            if block["status"] == "settled":
                known += block["settlement"]["known_spent_nanodollars"]
                held += block["settlement"]["retained_reservation_nanodollars"]
            else:
                held += 4 * allowance
                unsettled += 1
    return {"k": limits.get("max_active_blocks", 1), "unsettled": unsettled, "studies": len(state["studies"]),
            "campaign_cap": limits["campaign_nanodollars"], "allowance": allowance, "known": known, "held": held,
            "committed_plus_reserved": known + held, "remaining": limits["campaign_nanodollars"] - known - held}


# ---------------------------------------------------------------------------------------------------------------- mode and context
def resolve_mode(args, env):
    testing = env.get("LR_TESTING") == "1"
    if args.live and testing:
        raise Refusal("--live and LR_TESTING=1 are mutually exclusive")
    return "test" if testing else "live"


def enforce_paths(mode, study, registry_cfg):
    if not symlink_free(study):
        raise Refusal("the study path contains a symbolic link (the registry requires symlink-free ledger paths)")
    test_root, keep_out = lr_paths.test_root(), lr_paths.keep_out()
    for tree in keep_out:
        if under(study, tree):
            raise Refusal("studies live OUTSIDE the reserved tree %s (MULREF_KEEP_OUT)" % tree)
    if mode == "test":
        if not test_root:
            raise Refusal("test mode needs MULREF_TEST_ROOT (an empty scratch folder)")
        if not under(study, test_root):
            raise Refusal("test mode needs a study root below %s" % test_root)
        for key in ("registry_path", "legacy_ledger"):
            value = registry_cfg.get(key)
            if value is not None and (not under(value, test_root) or any(under(value, tree) for tree in keep_out)):
                raise Refusal("test mode: %s must be below %s and never below a MULREF_KEEP_OUT tree (got %s)" % (key, test_root, value))
    else:
        if test_root and under(study, test_root):
            raise Refusal("production mode refuses a study root inside the scratch tree")
        for key in ("registry_path", "legacy_ledger"):
            value = registry_cfg.get(key)
            if value is not None and test_root and under(value, test_root):
                raise Refusal("production mode refuses a %s inside the scratch tree" % key)


def check_provider(mode, provider):
    from urllib.parse import urlparse
    if not isinstance(provider, dict) or provider.get("model") != MODEL:
        raise Refusal("provider model must be %s" % MODEL)
    try:
        parsed = urlparse(str(provider.get("base_url")))
        port = parsed.port
    except ValueError:
        raise Refusal("the provider base URL is malformed: %r" % (provider.get("base_url"),))
    if mode == "live":
        if (parsed.scheme != "https" or parsed.hostname != "api.deepseek.com" or parsed.path.rstrip("/")
                or port not in (None, 443) or parsed.username or parsed.password or parsed.query or parsed.fragment):
            raise Refusal("production mode needs the provider base URL %s (got %r)" % (PRODUCTION_BASE_URL, provider.get("base_url")))
    else:
        if (parsed.scheme != "http" or parsed.hostname != "127.0.0.1" or parsed.path.rstrip("/") or parsed.username or parsed.password
                or parsed.query or parsed.fragment):
            raise Refusal("test mode needs a loopback provider URL http://127.0.0.1:PORT (got %r)" % (provider.get("base_url"),))


def check_key(mode, env):
    key = env.get("DEEPSEEK_API_KEY", "")
    if mode == "live":
        if not key:
            raise Refusal("DEEPSEEK_API_KEY is not set in the environment")
        if key == TEST_KEY:
            raise Refusal("the test placeholder key is not valid in production mode")
    elif key != TEST_KEY:
        raise Refusal("test mode accepts only the placeholder key %s (a real key must never reach a test run)" % TEST_KEY)


class Context:
    """Everything verified before the first registry or ledger access."""
    pass


def prepare(args, env):
    ctx = Context()
    ctx.args, ctx.env = args, env
    ctx.mode = resolve_mode(args, env)
    ctx.study = Path(os.path.abspath(args.study))
    ctx.notes = []
    if not ctx.study.is_dir():
        raise Refusal("no such study directory: %s" % ctx.study)
    cli_cfg = {k: v for k, v in (("registry_path", args.registry), ("legacy_ledger", args.legacy_ledger),
                                 ("legacy_sha256", args.legacy_sha256)) if v}
    enforce_paths(ctx.mode, ctx.study, {k: os.path.abspath(v) if k != "legacy_sha256" else v for k, v in cli_cfg.items()})
    if ctx.mode == "test":
        try:
            import lr_fakeprov
        except ImportError as error:
            raise Refusal("test mode needs lr_fakeprov.py next to lr_run.py (%s)" % error)
        lr_fakeprov.install_network_guard(log=env.get("LR_GUARD_LOG"))
        ctx.notes.append("test mode: network guard installed (non-loopback connects are refused)")
    # ---- registration BEFORE anything else (design 4.1): plan present and its sha256 recorded in study_spec.json
    spec_path = ctx.study / "study_spec.json"
    if not spec_path.is_file():
        raise Refusal("study_spec.json is missing")
    spec = read_json(spec_path)
    plan_pin = spec.get("plan")
    if not isinstance(plan_pin, dict) or not plan_pin.get("sha256"):
        raise Refusal("study_spec.json records no registration plan sha256 (a run needs the study to be registered first)")
    plan_file = ctx.study / plan_pin.get("path", "registration/plan.json")
    if not plan_file.is_file():
        raise Refusal("registration/plan.json is missing: the study is not registered, nothing may run")
    plan_raw = plan_file.read_bytes()
    if sha256_bytes(plan_raw) != plan_pin["sha256"]:
        raise Refusal("registration/plan.json differs from the sha256 recorded in study_spec.json")
    plan = json.loads(plan_raw)
    if plan.get("schema") != PLAN_SCHEMA or plan.get("study_id") != spec.get("study_id") or ctx.study.name != spec.get("study_id"):
        raise Refusal("plan/spec/directory disagree on the study id or the plan schema")
    ctx.spec, ctx.plan, ctx.plan_sha256 = spec, plan, plan_pin["sha256"]
    ctx.notes.append("registration: plan.json sha256 %s matches study_spec.json" % ctx.plan_sha256[:12])
    ctx.overrides = set(spec.get("overrides") or [])
    if ctx.mode == "live":
        if spec.get("test") or ctx.overrides or ctx.study.name.startswith("t_"):
            raise Refusal("a test study (name t_*, test flag or pin overrides in study_spec.json) cannot run in production mode")
    elif not ctx.study.name.startswith("t_"):
        raise Refusal("test mode runs studies named t_* only")
    # ---- the runner's own files are pinned as well
    runner_pins = (spec.get("code") or {}).get("runner_sha256")
    if not isinstance(runner_pins, dict):
        raise Refusal("study_spec.json pins no runner files")
    for required in ("lr_run.py", "lr_bank.py", "lr_pins.json"):       # everything the money path imports or reads must be pinned, not only the runner itself
        if required not in runner_pins:
            raise Refusal("study_spec.json pins no sha256 for %s" % required)
    for name, want in sorted(runner_pins.items()):
        target = Path(HERE) / name
        if not target.is_file() or sha256_file(target) != want:
            raise Refusal("runner file %s is missing or differs from its pinned sha256" % name)
    ctx.notes.append("runner files match their pins: %s" % ", ".join(sorted(runner_pins)))
    # ---- the bank (lr_bank): verifies every sha256 of the bank files against study_spec.json
    try:
        bank_mod = importlib.import_module("lr_bank")
        ctx.bank_mod = bank_mod
        ctx.bank = bank_mod.load_bank(str(ctx.study), verify="full", require_plan=True)
    except Exception as error:
        raise Refusal("bank: %s: %s" % (type(error).__name__, error))
    bank = ctx.bank
    if bank["study_id"] != spec["study_id"]:
        raise Refusal("bank and spec disagree on the study id")
    # ---- funding section: spec (pinned) and plan (registered) must agree
    funding = dict(bank.get("funding") or {})
    for key, value in (plan.get("funding") or {}).items():
        if key in funding and funding[key] != value:
            raise Refusal("plan and study_spec disagree on funding.%s (%r vs %r)" % (key, funding[key], value))
        funding[key] = value
    ctx.funding = funding
    ctx.lanes = funding.get("lanes")
    ctx.lane_cap_usd = funding.get("lane_cap_usd")
    ctx.study_max_usd = funding.get("study_max_usd")
    ctx.leave_slots = funding.get("leave_slots_for_legacy", 0)
    if type(ctx.lanes) is not int or ctx.lanes < 1 or ctx.lanes != bank["lanes"]:
        raise Refusal("funding.lanes must be a positive integer equal to the planned lanes of the bank")
    for name, value in (("lane_cap_usd", ctx.lane_cap_usd), ("study_max_usd", ctx.study_max_usd)):
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 < value <= 500:
            raise Refusal("funding.%s must be a number in (0, 500]" % name)
    if type(ctx.leave_slots) is not int or ctx.leave_slots < 0:
        raise Refusal("funding.leave_slots_for_legacy must be an integer >= 0")
    ctx.canary_first_block = funding.get("canary_first_block", True)
    if type(ctx.canary_first_block) is not bool:
        raise Refusal("funding.canary_first_block must be true or false")
    ctx.stop_on_unknown_usage = funding.get("stop_on_unknown_usage", False)       # OPTIONAL policy (registered in the plan): default = behaviour as delivered
    if type(ctx.stop_on_unknown_usage) is not bool:
        raise Refusal("funding.stop_on_unknown_usage must be true or false")
    for name, default in (("max_consecutive_fault_blocks", DEFAULT_FAULT_CONSECUTIVE), ("max_fault_blocks", DEFAULT_FAULT_TOTAL)):
        value = funding.get(name, default)
        if type(value) is not int or value < 1:
            raise Refusal("funding.%s must be an integer >= 1" % name)
        setattr(ctx, name, value)
    # registry location: pinned in the spec, or given by the operator; in production both must agree
    reg = {k: funding.get(k) for k in ("registry_path", "legacy_ledger", "legacy_sha256") if funding.get(k)}
    for key, value in cli_cfg.items():
        given = os.path.abspath(value) if key != "legacy_sha256" else value
        if ctx.mode == "live" and key in reg and reg[key] != given:
            raise Refusal("--%s differs from the value pinned in study_spec.json" % key.replace("_", "-"))
        reg[key] = given
    ctx.registry_cfg = reg
    enforce_paths(ctx.mode, ctx.study, reg)
    check_provider(ctx.mode, bank.get("provider"))
    # ---- job structure (cheap, no runtime needed)
    check_structure(ctx)
    # ---- pins (lr_bank) and the runtime snapshot
    tmp = ctx.study / "tmp"
    tmp.mkdir(exist_ok=True)
    snapshot = (spec.get("code") or {}).get("snapshot")
    if not snapshot or not Path(snapshot, "runtime_core", "runtime", "campaign.py").is_file():
        raise Refusal("study_spec.json names no usable runtime snapshot")
    if snapshot not in sys.path:
        sys.path.insert(0, snapshot)
    try:
        pins = bank_mod.load_pins()
        extra = {}
        if "runtime" in ctx.overrides:           # a fake-tree study runs a stub agent: verify the runtime the study itself pins
            pins = dict(pins, runtime=spec["runtime"])
            extra["check_source_protocol"] = False
        # 1. hashes of the runtime files and of the snapshot's file inventory, the opencode version probe, limits, provider: NO import yet
        ctx.pin_report = bank_mod.verify_pins(pins, scratch_dir=str(tmp), probe_version=True, import_check=False, **extra)
    except Exception as error:
        raise Refusal("pins: %s: %s" % (type(error).__name__, error))
    ctx.notes.append("pins verified by lr_bank.verify_pins (runtime hashes, version, code inventory, limits, provider)")
    # 2. only now is the snapshot imported (its files just matched their pinned hashes)
    try:
        from runtime_core.runtime import campaign, campaign_budget, protocol as runtime_protocol, artifacts
        from runtime_core import campaign_funding
    except Exception as error:
        raise Refusal("cannot import the runtime snapshot: %s: %s" % (type(error).__name__, error))
    if not under(campaign.__file__, snapshot):
        raise Refusal("the runtime was loaded from %s, not from the pinned snapshot %s" % (campaign.__file__, snapshot))
    ctx.campaign, ctx.campaign_budget, ctx.campaign_funding, ctx.artifacts = campaign, campaign_budget, campaign_funding, artifacts
    try:                                          # 3. the real code_inventory() and DEFAULT_LIMITS of the imported code against the pins
        bank_mod.verify_pins(pins, scratch_dir=str(tmp), probe_version=False, import_check=True, **extra)
    except Exception as error:
        raise Refusal("pins (imported runtime): %s: %s" % (type(error).__name__, error))
    if bank["limits"] != runtime_protocol.DEFAULT_LIMITS:
        raise Refusal("generation limits differ from the runtime's pinned DEFAULT_LIMITS")
    for job in bank["jobs"]:
        if campaign.job_name(job["target"], job["arm"], "main") != job["job"]:
            raise Refusal("job name %s is not the one campaign.job_name derives from (%s, %s)" % (job["job"], job["target"], job["arm"]))
    ctx.notes.append("job names re-derived with campaign.job_name for all %d jobs" % len(bank["jobs"]))
    return ctx


def check_structure(ctx):
    bank = ctx.bank
    seen_jobs, seen_blocks = set(), set()
    for block in bank["blocks"]:
        names = [job["job"] for job in block["jobs"]]
        if len(names) != 4 or len(set(names)) != 4:
            raise Refusal("block %s is not four distinct jobs" % block["block"])
        if block["block"] in seen_blocks or seen_jobs & set(names):
            raise Refusal("block or job appears twice (%s)" % block["block"])
        seen_blocks.add(block["block"])
        seen_jobs |= set(names)
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,255}", block["block"]):
            raise Refusal("block id %r is not a valid registry name" % block["block"])
        if type(block["lane"]) is not int or not 0 <= block["lane"] < ctx.lanes:
            raise Refusal("block %s names lane %r outside 0..%d" % (block["block"], block["lane"], ctx.lanes - 1))
        for job in block["jobs"]:
            if job["block"] != block["block"] or job["lane"] != block["lane"] or job["reference_policy"] not in ("none", "multiref"):
                raise Refusal("job %s disagrees with its block" % job["job"])
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,255}", job["job"]):
                raise Refusal("job name %r is not a valid registry name" % job["job"])
    if {job["job"] for job in bank["jobs"]} != seen_jobs:
        raise Refusal("jobs.json and the block list disagree")
    ctx.notes.append("structure: %d blocks of 4 distinct jobs over %d planned lanes" % (len(bank["blocks"]), ctx.lanes))


# ---------------------------------------------------------------------------------------------------------------- commands
def cmd_check(ctx):
    for line in ctx.notes:
        print("ok   " + line)
    print("CHECK PASSED (no registry, ledger or lane was opened)")
    return EXIT_OK


def plan_numbers(ctx):
    bank = ctx.bank
    kinds = {}
    for job in bank["jobs"]:
        kinds[job["kind"]] = kinds.get(job["kind"], 0) + 1
    per_lane = {}
    for block in bank["blocks"]:
        per_lane[block["lane"]] = per_lane.get(block["lane"], 0) + 1
    attempts = len(bank["jobs"])
    return {"study_id": bank["study_id"], "mode": ctx.mode, "targets": len(bank["targets"]), "arms": len(bank["arms"]),
            "attempts": attempts, "blocks": len(bank["blocks"]), "jobs_by_kind": kinds, "filler_jobs": kinds.get("filler", 0),
            "lanes": ctx.lanes, "blocks_per_lane": {str(k): v for k, v in sorted(per_lane.items())},
            "lane_cap_usd": ctx.lane_cap_usd, "study_max_usd": ctx.study_max_usd, "leave_slots_for_legacy": ctx.leave_slots,
            "canary_first_block": ctx.canary_first_block,
            "expected_cost_usd": [round(attempts * 0.02, 2), round(attempts * 0.04, 2)],
            "expected_hours_at_3_5_to_4_8_min_per_block": [round(max(per_lane.values()) * 3.5 / 60, 1), round(max(per_lane.values()) * 4.8 / 60, 1)],
            "transient_holds_usd": round(ctx.lanes * 5.80, 2), "worst_case_lane_caps_usd": round(ctx.lanes * ctx.lane_cap_usd, 2)}


def headroom_problems(ctx, view):
    problems = []
    need = (ctx.lanes + 2) * BLOCK_NANO
    if view["remaining"] < need:
        problems.append("registry headroom %.2f USD is below lanes x 5.80 + 11.60 = %.2f USD" % (usd(view["remaining"]), usd(need)))
    if view["allowance"] != ALLOWANCE_NANO:
        problems.append("registry attempt allowance is not USD 1.45")
    if view["k"] - ctx.leave_slots < 1:
        problems.append("K=%d with leave_slots_for_legacy=%d leaves no slot for lean blocks" % (view["k"], ctx.leave_slots))
    return problems


def cmd_plan(ctx):
    numbers = plan_numbers(ctx)
    report = {"plan": numbers, "notes": ctx.notes}
    problems = []
    reg_path = ctx.registry_cfg.get("registry_path")
    if reg_path:
        view = registry_readonly(reg_path)
        report["registry"] = {"k": view["k"], "unsettled_blocks": view["unsettled"], "studies": view["studies"],
                              "committed_plus_reserved_usd": usd(view["committed_plus_reserved"]), "remaining_usd": usd(view["remaining"]),
                              "needed_headroom_usd": usd((ctx.lanes + 2) * BLOCK_NANO),
                              "lean_slots_available": max(0, view["k"] - ctx.leave_slots), "free_slots_now": max(0, view["k"] - view["unsettled"])}
        problems += headroom_problems(ctx, view)
        if ctx.lanes > view["k"] - ctx.leave_slots:
            report["registry"]["warning"] = "more lanes (%d) than lean slots (%d): the extra lanes wait for a free slot" % (
                ctx.lanes, view["k"] - ctx.leave_slots)
    else:
        report["registry"] = "no registry supplied: K and headroom were NOT checked"
    free = disk_free_bytes(ctx.study)
    report["disk"] = {"free_gib": round(free / GIB, 1), "start_minimum_gib": START_MIN_FREE // GIB}
    if free < START_MIN_FREE:
        problems.append("free disk %.1f GiB is below the %d GiB start minimum" % (free / GIB, START_MIN_FREE // GIB))
    report["problems"] = problems
    print(json.dumps(report, indent=2, sort_keys=True))
    return EXIT_OK if not problems else EXIT_REFUSED


def lane_dirs(study):
    """{(k, generation): lane directory} found on disk."""
    found = {}
    base = Path(study) / "lanes"
    if base.is_dir():
        for entry in base.iterdir():
            match = re.fullmatch(r"(\d+)(?:_g(\d+))?", entry.name)
            if match and entry.is_dir():
                found[(int(match.group(1)), int(match.group(2) or 0))] = entry
    return found


def cmd_status(args, env):
    study = Path(os.path.abspath(args.study))
    if not study.is_dir():
        raise Refusal("no such study directory: %s" % study)
    out = {"study": study.name}
    try:
        out["status_file"] = read_json(study / "status.json")
    except (OSError, ValueError):
        out["status_file"] = None
    counts, spent, held = {}, 0, 0
    for (k, g), lane in sorted(lane_dirs(study).items()):
        ledger = lane / "frozen" / "campaign_budget.json"
        if not ledger.is_file():
            continue
        state = read_ledger(ledger)
        for job in state["jobs"].values():
            counts[job["status"]] = counts.get(job["status"], 0) + 1
            spent += job["spent_nanodollars"]
            held += job["remaining_reservation_nanodollars"]
    out["jobs_by_status"] = counts
    out["spent_usd"], out["reserved_or_retained_usd"] = usd(spent), usd(held)
    try:
        out["holds"] = read_json(study / "HOLD.json").get("holds", [])
    except (OSError, ValueError):
        out["holds"] = []
    out["stop_file_present"] = (study / "STOP").exists()
    registry = args.registry
    if not registry:
        try:
            registry = (read_json(study / "study_spec.json").get("funding") or {}).get("registry_path")
        except (OSError, ValueError):
            registry = None
    test_root = lr_paths.test_root()
    if registry and (os.environ.get("LR_TESTING") != "1" or (test_root and under(registry, test_root))):
        try:
            view = registry_readonly(registry)
            out["registry"] = {"k": view["k"], "unsettled_blocks": view["unsettled"], "remaining_usd": usd(view["remaining"])}
        except (OSError, ValueError, KeyError):
            out["registry"] = "unreadable"
    print(json.dumps(out, indent=2, sort_keys=True))
    return EXIT_OK


# ---------------------------------------------------------------------------------------------------------------- the runner
class Runner:
    def __init__(self, ctx, parent):
        self.ctx, self.parent = ctx, parent
        self.study, self.study_s = ctx.study, str(ctx.study)
        self.bank, self.bank_mod, self.campaign = ctx.bank, ctx.bank_mod, ctx.campaign
        self.campaign_budget = ctx.campaign_budget
        self.study_id = ctx.bank["study_id"]
        self.planned = {}
        for block in ctx.bank["blocks"]:
            self.planned.setdefault(block["lane"], []).append((block["block"], block["jobs"]))
        self.lane_cap_usd, self.lane_cap_nano = ctx.lane_cap_usd, round(ctx.lane_cap_usd * 1e9)
        self.study_max_nano = round(ctx.study_max_usd * 1e9)
        self.leave = ctx.leave_slots
        self.max_consecutive_faults, self.max_fault_blocks = ctx.max_consecutive_fault_blocks, ctx.max_fault_blocks
        self.stop_on_unknown = ctx.stop_on_unknown_usage
        self.canary = threading.Event()                  # set once one block of the study ended with four completed jobs
        self.canary_lane = None                          # the lane that runs the first block alone, or None
        self.stop_event = threading.Event()
        self.stop_reason = None
        self.stop_file = self.study / "STOP"
        self.dispatch_lock = threading.Lock()            # serialises: stop-loss check -> reserve -> admit -> claim across lanes
        self.xprocess_path = self.study.parent / ".lean_admission.lock"      # same for every lean runner process of this studies directory
        self.io_lock = threading.Lock()
        self.epoch = 0                                   # bumped after every settle: waiting lanes retry at once
        self.inflight = {}                               # (lane, generation) -> job names between claim and settle
        self.ledger_paths = {}                           # (lane, generation) -> ledger path
        self.holds = []
        self.consecutive_faults = 0
        self.faulted_blocks = 0
        self.started_at = time.time()
        self.runtime_files = [ctx.bank["runtime"][key]["path"] for key in ("opencode", "rg", "bwrap")]
        self.runtime_signature = self.signature_of_runtime()
        self.lanes = []
        self.rng = random.Random(os.getpid() ^ time.time_ns())
        self.run_state = "running"

    def signature_of_runtime(self):
        """(inode, size, mtime) of the three pinned runtime files: an auto-updater that replaces a binary in the middle of a study must not go unnoticed."""
        out = []
        for path in self.runtime_files:
            stat = os.stat(path)
            out.append((path, stat.st_ino, stat.st_size, stat.st_mtime_ns))
        return out

    @contextmanager
    def admission_section(self):
        """check -> reserve -> admit -> claim is atomic across lanes AND across lean runner processes (the registry only guards K itself)."""
        with self.dispatch_lock:
            with open(self.xprocess_path, "a") as handle:
                fcntl.flock(handle, fcntl.LOCK_EX)
                yield

    def lanes_with_work(self):
        """Planned lanes that still own a block no registered study of the lane has funded, or an unsettled block (a HOLD keeps its lane in the list)."""
        pattern = re.compile(re.escape("temporal_lr_%s_lane" % self.study_id) + r"(\d+)(?:_g\d+)?")
        funded, unsettled = {k: set() for k in self.planned}, set()
        for ns, study in self.parent.snapshot()["studies"].items():
            match = pattern.fullmatch(ns)
            if match and int(match.group(1)) in funded:
                funded[int(match.group(1))] |= set(study["blocks"])
                if any(block["status"] != "settled" for block in study["blocks"].values()):
                    unsettled.add(int(match.group(1)))
        return sorted(k for k, blocks in self.planned.items() if k in unsettled or any(block_id not in funded[k] for block_id, _ in blocks))

    # ---- stop handling
    def request_stop(self, reason):
        with self.io_lock:
            if self.stop_reason is None:
                self.stop_reason = reason
                log("STOP requested: %s (lanes finish their current block, no attempt is killed)" % reason)
        self.stop_event.set()

    def stopping(self):
        if not self.stop_event.is_set() and os.path.exists(self.stop_file):
            self.request_stop("STOP file")
        return self.stop_event.is_set()

    def pause(self, seconds, epoch=None):
        """Sleep up to `seconds`; wake early on stop or when another lane settled a block.  True = stop requested."""
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if self.stopping():
                return True
            if epoch is not None and self.epoch != epoch:
                return False
            self.stop_event.wait(min(0.2, max(0.0, deadline - time.monotonic())))
        return self.stopping()

    def poll_seconds(self):
        return self.rng.uniform(*POLL_RANGE)

    # ---- records
    def event(self, kind, **fields):
        row = {"t": stamp(), "event": kind, **fields}
        with self.io_lock:
            with open(self.study / "lane_events.jsonl", "a", encoding="utf-8") as stream:
                stream.write(redact(json.dumps(row, sort_keys=True)) + "\n")

    def add_hold(self, lane, reason, detail, block, phase):
        record = {"at": stamp(), "lane": lane.k, "generation": lane.gen, "namespace": lane.ns, "block": block, "phase": phase,
                  "reason": reason, "detail": redact(detail)[:800]}
        with self.io_lock:
            self.holds.append(record)
            atomic_json(self.study / "HOLD.json", {"schema": "lean-run-hold/1", "study_id": self.study_id, "holds": self.holds})
        log("HOLD lane %s block %s phase %s: %s (%s)" % (lane.k, block, phase, reason, str(detail)[:200]))
        self.event("hold", lane=lane.k, generation=lane.gen, block=block, phase=phase, reason=reason)

    # ---- money
    def exposure(self):
        """(certain, inflight) nanodollars over every lane ledger of the study.  certain = spend + liabilities that will not be released;
        inflight = reservations of blocks that are running right now (they shrink when the block settles)."""
        certain = inflight = 0
        for key, path in list(self.ledger_paths.items()):
            try:
                state = read_ledger(path)
            except FileNotFoundError:
                continue
            names = self.inflight.get(key, ())
            for name, job in state["jobs"].items():
                remaining = job["remaining_reservation_nanodollars"]
                if name in names and job["status"] in ("unattempted", "running"):
                    certain += job["spent_nanodollars"]
                    inflight += remaining
                else:
                    certain += job["spent_nanodollars"] + remaining
        return certain, inflight

    def admission(self):
        """Called with dispatch_lock held, immediately before reserve_block.  'go' | 'stop_loss' | 'wait_stop_loss' | 'wait_slot'."""
        certain, inflight = self.exposure()
        if certain + BLOCK_NANO > self.study_max_nano:
            return "stop_loss"
        if certain + inflight + BLOCK_NANO > self.study_max_nano:
            return "wait_stop_loss"
        if self.leave > 0:
            snapshot = self.parent.snapshot()
            unsettled = sum(1 for s in snapshot["studies"].values() for b in s["blocks"].values() if b["status"] != "settled")
            k = snapshot["limits"].get("max_active_blocks", 1)
            if unsettled + 1 + self.leave > k:
                return "wait_slot"
        return "go"

    def note_block(self, faulted):
        with self.io_lock:
            if faulted:
                self.consecutive_faults += 1
                self.faulted_blocks += 1
            else:
                self.consecutive_faults = 0
            trip = (self.consecutive_faults >= self.max_consecutive_faults or self.faulted_blocks >= self.max_fault_blocks)
        if trip:
            self.request_stop("fault breaker: %d consecutive / %d total faulted blocks" % (self.consecutive_faults, self.faulted_blocks))

    # ---- status
    def status(self, final=False):
        jobs_by_status, spent, held = {}, 0, 0
        for path in list(self.ledger_paths.values()):
            try:
                state = read_ledger(path)
            except (FileNotFoundError, ValueError):
                continue
            for job in state["jobs"].values():
                jobs_by_status[job["status"]] = jobs_by_status.get(job["status"], 0) + 1
                spent += job["spent_nanodollars"]
                held += job["remaining_reservation_nanodollars"]
        lanes = [lane.describe() for lane in self.lanes]
        settled = sum(lane.blocks_settled for lane in self.lanes)
        state = self.run_state
        if state == "running" and self.stop_reason:
            state = "stopping"
        return {"schema": "lean-run-status/1", "version": VERSION, "study_id": self.study_id, "mode": self.ctx.mode, "pid": os.getpid(),
                "started_at": stamp(self.started_at), "updated_at": stamp(), "state": state, "stop_reason": self.stop_reason,
                "lanes": lanes,
                "counts": {"blocks_planned": len(self.bank["blocks"]), "blocks_settled": settled,
                           "blocks_in_flight": sum(1 for lane in self.lanes if lane.current_block and lane.state == "running_block"),
                           "jobs_planned": len(self.bank["jobs"]), "jobs_by_status": jobs_by_status,
                           "faulted_blocks": self.faulted_blocks, "holds": len(self.holds)},
                "money": {"spent_usd": usd(spent), "reserved_or_retained_usd": usd(held), "study_max_usd": self.ctx.study_max_usd}}

    def write_status(self, final=False):
        try:
            atomic_json(self.study / "status.json", self.status(final))
        except Exception as error:               # a status problem must never stop a paid block
            log("status.json not written: %s" % error)

    # ---- the run
    def run(self):
        def handler(signum, frame):
            self.request_stop("signal %d" % signum)
        signal.signal(signal.SIGTERM, handler)
        signal.signal(signal.SIGINT, handler)
        if signal.getsignal(signal.SIGHUP) is not signal.SIG_IGN:                  # `nohup` keeps working; otherwise a closed terminal must not kill a paid block mid-attempt
            signal.signal(signal.SIGHUP, handler)
        self.event("run_start", version=VERSION, mode=self.ctx.mode, pid=os.getpid(), lanes=self.ctx.lanes,
                   plan_sha256=self.ctx.plan_sha256[:16], blocks=len(self.bank["blocks"]))
        for (k, g), directory in lane_dirs(self.study).items():          # the stop-loss must see every ledger from the first admission on
            self.ledger_paths[(k, g)] = directory / "frozen" / "campaign_budget.json"
        clean = 0                                        # blocks of earlier runs that ended with four completed jobs
        for path in list(self.ledger_paths.values()):
            try:
                groups = {}
                for job in read_ledger(path)["jobs"].values():
                    groups.setdefault(job["block"], []).append(job["status"])
                clean += sum(1 for statuses in groups.values() if len(statuses) == 4 and set(statuses) == {"completed"})
            except (OSError, ValueError, KeyError):
                pass
        open_lanes = self.lanes_with_work()               # the canary must be a lane that can still run a block, else a faulted canary stops the study for good
        if self.ctx.canary_first_block and clean == 0 and len(open_lanes) > 1:
            self.canary_lane = open_lanes[0]
            log("canary: lane %d runs the first block alone; the other lanes wait for one clean block (a systemic failure then costs one block, not %d)" % (
                self.canary_lane, len(open_lanes)))
        else:
            self.canary.set()
        self.lanes = [Lane(self, k) for k in sorted(self.planned)]
        for lane in self.lanes:
            lane.start()
        last = beat = -1e9
        while any(lane.is_alive() for lane in self.lanes):
            if time.monotonic() - last >= STATUS_INTERVAL:
                self.write_status()
                last = time.monotonic()
            if time.monotonic() - beat >= HEARTBEAT_SECONDS:
                beat = time.monotonic()
                snap = self.status()
                log("heartbeat: blocks settled %d of %d, in flight %d, jobs %s, spent %.4f USD, lanes %s" % (
                    snap["counts"]["blocks_settled"], snap["counts"]["blocks_planned"], snap["counts"]["blocks_in_flight"],
                    snap["counts"]["jobs_by_status"], snap["money"]["spent_usd"], ",".join("%s:%s" % (l["lane"], l["state"]) for l in snap["lanes"])))
            self.stopping()
            time.sleep(0.2)
        for lane in self.lanes:
            lane.join()
        done = all(lane.state == "done" for lane in self.lanes)
        self.run_state = "finished" if done and not self.holds else ("hold" if self.holds else "stopped")
        self.write_status(final=True)
        self.event("run_end", state=self.run_state, stop_reason=self.stop_reason)
        final = self.status(final=True)
        log("run end: %s%s; blocks settled %d of %d, jobs %s, spent %.4f USD, reserved/retained %.2f USD, holds %d" % (
            self.run_state, " (%s)" % self.stop_reason if self.stop_reason else "", final["counts"]["blocks_settled"],
            final["counts"]["blocks_planned"], final["counts"]["jobs_by_status"], final["money"]["spent_usd"],
            final["money"]["reserved_or_retained_usd"], final["counts"]["holds"]))
        if self.holds:
            return EXIT_HOLD
        return EXIT_OK if done else EXIT_STOPPED


class Lane(threading.Thread):
    """One planned lane: runs its blocks one at a time, replacing itself by a fresh lane after a fault."""

    def __init__(self, runner, k):
        super().__init__(name="lane-%d" % k)
        self.runner, self.k = runner, k
        self.gen = 0
        self.state, self.since = "starting", time.time()
        self.phase = None
        self.current_block = None
        self.blocks_settled = 0
        self.ns = self.root = self.ledger = self.ledger_path = self.dispatch = None
        self.protocol = self.protocol_path = self.protocol_sha = None

    # ---- naming
    def suffix(self, gen):
        return "" if gen == 0 else "_g%d" % gen

    def ns_of(self, gen):
        return "temporal_lr_%s_lane%d%s" % (self.runner.study_id, self.k, self.suffix(gen))

    def root_of(self, gen):
        return self.runner.study / "lanes" / ("%d%s" % (self.k, self.suffix(gen))) / "frozen"

    def describe(self):
        return {"lane": self.k, "generation": self.gen, "namespace": self.ns or self.ns_of(self.gen), "state": self.state,
                "since": stamp(self.since), "current_block": self.current_block, "blocks_planned": len(self.runner.planned[self.k]),
                "blocks_settled": self.blocks_settled}

    def set_state(self, state):
        if state != self.state:
            self.state, self.since = state, time.time()

    def waiting(self, state, seconds, epoch=None):
        self.set_state(state)
        return self.runner.pause(seconds, epoch)

    # ---- thread body
    def run(self):
        r = self.runner
        try:
            self.loop()
        except Hold as hold:
            self.fail(hold.reason, hold.detail, hold.block or self.current_block)
        except BaseException as error:           # noqa: BLE001 - nothing may escape a lane thread unrecorded
            tail = "".join(traceback.format_exception_only(type(error), error)).strip()
            self.fail("unexpected_" + type(error).__name__, tail + " | " + " <- ".join(
                "%s:%d" % (f.name, f.lineno) for f in reversed(traceback.extract_tb(error.__traceback__)[-4:])), self.current_block)
        finally:
            r.inflight.pop((self.k, self.gen), None)
            if self.state != "hold":
                self.write_checkpoint("lean_lane_closed")
            self.release_generation()
            if r.canary_lane == self.k and not r.canary.is_set():
                r.request_stop("the canary lane ended before one clean block")

    def fail(self, reason, detail, block):
        r = self.runner
        r.add_hold(self, reason, detail, block, self.phase)
        self.set_state("hold")
        self.write_checkpoint("stopped_for_review")

    def loop(self):
        r = self.runner
        self.gen = max([g for (k, g) in lane_dirs(r.study) if k == self.k] or [0])
        for g in range(self.gen + 1):
            if self.root_of(g).exists():
                r.ledger_paths[(self.k, g)] = self.root_of(g) / "campaign_budget.json"
        while True:
            if r.stopping():
                self.set_state("stopped")
                return
            self.phase = "open"
            todo, unsettled = self.survey()
            if not todo and not unsettled:
                self.set_state("done")
                return
            self.open_generation(todo)
            unresolved = self.reconcile()
            if unresolved:
                raise Hold("unresolved_block", "registry blocks %s of lane %d need the orphan procedure (statuses: %s)" % (
                    unresolved, self.k, self.describe_blocks(unresolved)), block=unresolved[0])
            todo, _ = self.survey()
            if not todo:
                self.set_state("done")
                return
            outcome = self.run_blocks(todo)
            if outcome == "rotate":
                if not self.survey()[0]:                 # the latched ledger belonged to the last block of this lane: nothing to replace
                    self.set_state("done")
                    return
                if self.gen + 1 >= MAX_GENERATIONS:
                    raise Hold("too_many_replacement_lanes", "lane %d already used %d generations" % (self.k, self.gen + 1))
                r.event("lane_rotate", lane=self.k, from_generation=self.gen, to_generation=self.gen + 1)
                log("lane %d: ledger latched, opening a fresh lane (generation %d)" % (self.k, self.gen + 1))
                self.write_checkpoint("lean_lane_closed")
                self.release_generation()
                self.gen += 1
                continue
            self.set_state(outcome)
            return

    # ---- blocks of this lane that no registered study of the lane has funded yet, and funded blocks that are not settled
    def survey(self):
        snapshot = self.runner.parent.snapshot()
        funded, unsettled, settled = set(), [], 0
        for g in range(self.gen + 1):
            study = snapshot["studies"].get(self.ns_of(g))
            if study:
                funded |= set(study["blocks"])
                settled += sum(1 for b in study["blocks"].values() if b["status"] == "settled")
                unsettled += [b for b, v in study["blocks"].items() if v["status"] != "settled"]
        self.blocks_settled = settled
        return [(block_id, jobs) for block_id, jobs in self.runner.planned[self.k] if block_id not in funded], unsettled

    def describe_blocks(self, block_ids):
        snapshot = self.runner.parent.snapshot()
        rows = []
        for g in range(self.gen + 1):
            study = snapshot["studies"].get(self.ns_of(g), {"blocks": {}})
            for block_id in block_ids:
                if block_id in study["blocks"]:
                    rows.append("%s/%s=%s" % (self.ns_of(g)[-8:], block_id, study["blocks"][block_id]["status"]))
        return ", ".join(rows)

    # ---- generation (= one registered study with its own ledger)
    def open_generation(self, todo):
        r = self.runner
        gen, root, ns = self.gen, self.root_of(self.gen), self.ns_of(self.gen)
        self.ns, self.root = ns, root
        self.ledger_path = root / "campaign_budget.json"
        root.mkdir(parents=True, exist_ok=True)
        jobs = [job for _, block_jobs in todo for job in block_jobs]
        if not jobs and not (root / "protocol.json").exists():
            raise Hold("no_open_generation", "nothing to run in %s and it was never created" % root)
        if jobs:
            r.bank_mod.materialise_lane(r.study_s, str(root), jobs)
        protocol = r.bank_mod.lane_protocol(r.study_s, str(root), ns, r.lane_cap_usd)
        raw = r.bank_mod.protocol_bytes(protocol)
        if protocol.get("generation_limits") != r.bank["limits"] or protocol.get("provider") != r.bank["provider"]:
            raise Hold("lane_protocol_pins", "lane protocol limits/provider differ from the pinned study spec")
        path = root / "protocol.json"
        if path.exists() and path.read_bytes() != raw:
            raise Hold("lane_protocol_differs", "%s exists with different bytes than lr_bank.lane_protocol now returns" % path)
        publish_exclusive(path, raw)
        publish_exclusive(root / "protocol.sha256", (sha256_bytes(raw) + "\n").encode())
        if r.ctx.mode == "live":
            pinned = protocol.get("parent_funding") or {}
            for key in ("registry_path", "legacy_ledger", "legacy_sha256"):
                if pinned.get(key) != r.ctx.registry_cfg.get(key):
                    raise Hold("lane_protocol_registry_differs", "parent_funding.%s in the lane protocol is not the registry this run funds from" % key)
        self.protocol_path, self.protocol_sha = path, sha256_bytes(raw)
        self.protocol = json.loads(raw)
        self.dispatch = open(root / "dispatch.lock", "a")
        try:
            fcntl.flock(self.dispatch, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Hold("dispatch_lock_held", "another process holds %s" % (root / "dispatch.lock"))
        cap = r.lane_cap_usd
        self.ledger = r.campaign_budget.CampaignLedger(self.ledger_path, campaign_usd=cap, qualification_usd=min(20, cap), attempt_usd=1.45)
        r.ledger_paths[(self.k, gen)] = self.ledger_path
        created = r.parent.register_study(ns, self.protocol_sha, self.ledger_path)
        self.write_checkpoint("lean_lane_running")
        r.event("lane_open", lane=self.k, generation=gen, namespace=ns, registered=bool(created), blocks_todo=len(todo))
        log("lane %d generation %d open (%s)%s" % (self.k, gen, ns, " registered" if created else ""))

    def host_ready(self):
        """The pre-flight of campaign._execute (same bwrap argv, scratch workspace) must complete quickly.  _execute gives it 30 s and turns a timeout into an
        INTERRUPTED job, i.e. a HOLD for the whole block although no request was sent; a stalled host (mount storm, saturation) is detected here, with nothing reserved."""
        base = self.root.parent / "host_smoke"
        try:
            (base / "workspace").mkdir(parents=True, exist_ok=True)
            (base / "state" / "home").mkdir(parents=True, exist_ok=True)
            (base / "workspace" / "initial_packet.txt").write_text("")
            command = self.runner.campaign.sandbox(base / "workspace", base / "state", self.protocol["runtime"], "opencode") + ["/sandbox/bin/bash", "-c", "true"]
            subprocess.run(command, check=True, timeout=HOST_SMOKE_SECONDS, env={"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"},
                           stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
            return True
        except (subprocess.SubprocessError, OSError):
            return False

    def release_generation(self):
        if self.dispatch is not None:
            try:
                self.dispatch.close()
            except OSError:
                pass
            self.dispatch = None

    def write_checkpoint(self, status):
        """<lane>/controller/state/state.json: the checkpoint an external block-resolution tool wants to see before it touches a lane's blocks."""
        if self.root is None:
            return
        try:
            atomic_json(self.root.parent / "controller" / "state" / "state.json",
                        {"schema": "lean-lane-checkpoint/1", "status": status, "pid": os.getpid(), "at": stamp(),
                         "note": "written by lr_run.py for an external block-resolution tool; there is no campaign controller in a lean lane"})
        except OSError:
            pass

    # ---- resume: the F2 rule of _reconcile_funding for this lane's namespaces
    def reconcile(self):
        r = self.runner
        unresolved = []
        by_block = {block_id: jobs for block_id, jobs in r.planned[self.k]}
        expected = {block_id: [job["job"] for job in jobs] for block_id, jobs in r.planned[self.k]}
        for g in range(self.gen + 1):
            ns, ledger_path = self.ns_of(g), self.root_of(g) / "campaign_budget.json"
            study = r.parent.snapshot()["studies"].get(ns)
            if study is None:
                continue
            state = read_ledger(ledger_path)
            funded_jobs = {name for block in study["blocks"].values() for name in block["jobs"]}
            if set(state["jobs"]) - funded_jobs or set(state["blocks"]) - set(study["blocks"]):
                raise Hold("unfunded_local_claims", "ledger of %s holds jobs or blocks the registry never funded" % ns)
            verified = False
            for block_id in list(study["blocks"]):
                block = study["blocks"][block_id]
                if (block_id not in expected or block["jobs"] != expected[block_id] or block["phase"] != "main"
                        or set(block["wires"].values()) != {"chat"}):
                    raise Hold("funded_block_differs_from_plan", "%s/%s" % (ns, block_id), block=block_id)
                local = state["blocks"].get(block_id)
                if local is not None and (local["jobs"] != block["jobs"] or local["phase"] != block["phase"]):
                    raise Hold("local_block_differs_from_funding", "%s/%s" % (ns, block_id), block=block_id)
                final = all(state["jobs"].get(name, {}).get("status") in FINAL for name in block["jobs"])
                if block["status"] == "settled":
                    if not verified:
                        r.parent._local(study)
                        verified = True
                    r.campaign._verify_settled_evidence(block)
                elif block["status"] == "claimed" and final:
                    self.phase = "settle"
                    r.parent.settle_block(ns, block_id)               # class F2: claimed, all four final, ledger not interrupted
                    study = r.parent.snapshot()["studies"][ns]
                    verified = False
                    r.event("block_settled_on_resume", lane=self.k, generation=g, block=block_id)
                    log("lane %d: block %s was claimed with four final jobs: settled on resume (F2)" % (self.k, block_id))
                    r.epoch += 1
                else:
                    unresolved.append(block_id)
                    continue
                # the money is accounted; now re-check what the earlier run left (prompt, packet, protocol of every finished attempt)
                done = [job for job in by_block[block_id] if state["jobs"].get(job["job"], {}).get("status") in FINAL]
                problems = self.check_attempts(done, [r.bank_mod.task_for_job(r.study_s, job) for job in done], root=self.root_of(g),
                                               protocol_sha=study["protocol_sha256"]) if done else []
                if problems:
                    r.request_stop("attempt check failed on resume in %s" % block_id)
                    raise Hold("attempt_check_failed", "; ".join(problems[:3]), block=block_id)
        return unresolved

    # ---- the block loop of one generation
    def run_blocks(self, todo):
        r = self.runner
        for block_id, jobs in todo:
            if r.stopping():
                return "stopped"
            if read_ledger(self.ledger_path).get("fault"):
                return "rotate"
            outcome = self.dispatch_block(block_id, jobs)
            if outcome in ("stopped", "lane_cap", "registry_cap", "disk"):
                return {"stopped": "stopped", "lane_cap": "stopped_lane_cap", "registry_cap": "stopped_registry_cap",
                        "disk": "stopped_disk"}[outcome]
            if outcome == "latched":
                return "rotate"
        return "done"

    def dispatch_block(self, block_id, jobs):
        r, parent, campaign = self.runner, self.runner.parent, self.runner.campaign
        names = [job["job"] for job in jobs]
        self.current_block = block_id
        self.phase = "prepare"
        try:
            drift = r.signature_of_runtime() != r.runtime_signature
        except OSError:
            drift = True
        if drift:                                          # nothing is reserved yet: stop the study cleanly, an operator re-verifies the pins
            r.request_stop("a pinned runtime file (opencode, rg or bwrap) changed or vanished since the start")
            return "stopped"
        if r.canary_lane is not None and self.k != r.canary_lane:
            self.set_state("waiting_canary")
            while not r.canary.is_set():
                if r.stopping():
                    return "stopped"
                r.canary.wait(0.2)
        pairs = []
        for job in jobs:
            task, cell = r.bank_mod.task_for_job(r.study_s, job)
            if (cell.get("backend") != "opencode" or cell.get("id") != job["arm"] or cell.get("reference_policy") != job["reference_policy"]
                    or campaign.job_name(task["instance_id"], cell["id"], "main") != job["job"]):
                raise Hold("task_for_job_differs_from_job", job["job"], block=block_id)
            pairs.append((task, cell))
        # (0) the lane's copies of this block's inputs are exactly the bank's bytes (blobs, source.json, prompt, packet): _execute re-hashes only the blobs
        try:
            r.bank_mod.verify_lane(r.study_s, str(self.root), jobs)
        except Exception as error:
            raise Hold("lane_files_differ_from_bank", "%s: %s" % (type(error).__name__, error), block=block_id)
        # (1) lane cap: the exact test of CampaignLedger.admit_block, BEFORE anything is reserved (DEVIATION: Appendix A relied on sizing;
        #     a refusal after reserve_block would leave a reserved, never admitted block = an R0 orphan)
        state = read_ledger(self.ledger_path)
        spent, reserved = ledger_view(state)
        if state.get("fault") or state.get("sealed") or state.get("sealing"):
            return "latched"
        if spent + reserved + BLOCK_NANO > r.lane_cap_nano:
            r.event("lane_stop", lane=self.k, generation=self.gen, reason="lane_cap", block=block_id,
                    spent_usd=usd(spent), reserved_usd=usd(reserved), lane_cap_usd=r.lane_cap_usd)
            log("lane %d: lane cap reached before %s (spent %.4f + reserved %.2f + 5.80 > %.2f USD): stopping this lane cleanly" % (
                self.k, block_id, usd(spent), usd(reserved), r.lane_cap_usd))
            return "lane_cap"
        # (1b) host gate: wait BEFORE reserving until the sandbox pre-flight runs quickly again
        waited_host = 0.0
        while not self.host_ready():
            if r.stopping():
                return "stopped"
            if waited_host >= HOST_TOTAL_SECONDS:
                r.request_stop("host gate: the bwrap pre-flight has not completed within %d s for %.0f s (nothing is reserved)" % (HOST_SMOKE_SECONDS, waited_host))
                return "stopped"
            if self.state != "waiting_host":
                log("lane %d: the sandbox pre-flight is slow or failing; waiting before %s (nothing is reserved meanwhile)" % (self.k, block_id))
            before = time.monotonic()
            if self.waiting("waiting_host", HOST_POLL_SECONDS):
                return "stopped"
            waited_host += time.monotonic() - before + HOST_SMOKE_SECONDS
        # (2) disk: wait BEFORE reserving, nothing is held meanwhile.  Each of the four attempts materialises its own copy of its source.
        try:
            sources = sum((self.root / "blobs" / sha).stat().st_size for task, _ in pairs for sha in task["source_inventory"].values())
        except OSError as error:
            raise Hold("source_blob_missing", "a source blob of this block is not in the lane (%s)" % error, block=block_id)
        needed = self.protocol.get("storage_floor_bytes", DEFAULT_STORAGE_FLOOR) + sources
        waited = 0.0
        while disk_free_bytes(self.root) < needed:
            if r.stopping():
                return "stopped"
            if waited >= DISK_TOTAL_SECONDS:
                r.event("lane_stop", lane=self.k, generation=self.gen, reason="disk", block=block_id, needed_bytes=needed)
                log("lane %d: still not enough free disk for %s after %.0f s: stopping this lane (restart later)" % (self.k, block_id, waited))
                return "disk"
            if self.state != "waiting_disk":
                log("lane %d: waiting for free disk before %s (needs %.1f GiB; nothing is reserved meanwhile)" % (self.k, block_id, needed / GIB))
            self.set_state("waiting_disk")
            before = time.monotonic()
            campaign._await_free_space(self.root, needed, disk_free_bytes(self.root), bound=DISK_STEP_SECONDS)
            waited += time.monotonic() - before
        # (3) stop-loss, free-slot rule, reserve, admit, claim: one lane at a time, so the next lane's check sees this lane's reservation
        seen_epoch = r.epoch
        while True:
            if r.stopping():
                return "stopped"
            with r.admission_section():
                verdict = r.admission()
                if verdict == "go":
                    self.phase = "reserve"
                    reserved_ok, why = parent.reserve_block(self.ns, block_id, names, "main", wires={name: "chat" for name in names})
                    if reserved_ok:
                        self.phase = "admit"
                        admitted, why = self.ledger.admit_block(block_id, names, "main")
                        if not admitted:
                            raise Hold("admit_refused_after_reserve", "%s: the registry holds a reserved, never admitted block (R0)" % why, block=block_id)
                        r.inflight[(self.k, self.gen)] = names
                        self.phase = "claim"
                        parent.claim_block(self.ns, block_id)
                        break
                    if why == "campaign_cap_before_complete_block":
                        r.event("lane_stop", lane=self.k, generation=self.gen, reason="registry_cap", block=block_id)
                        log("lane %d: registry cap reached before %s: stopping this lane cleanly (nothing reserved)" % (self.k, block_id))
                        return "registry_cap"
                    if why != "active_parent_block":
                        raise Hold("reserve_refused", why, block=block_id)
                elif verdict == "stop_loss":
                    r.event("lane_stop", lane=self.k, generation=self.gen, reason="study_stop_loss", block=block_id)
                    r.request_stop("study stop-loss (spend + liabilities + one more block exceed study_max_usd)")
                    return "stopped"
            # nothing was reserved: K exhausted / free-slot rule / in-flight reservations; poll
            if self.state not in ("waiting_slot", "waiting_stop_loss"):
                log("lane %d: %s before %s (nothing is reserved meanwhile)" % (
                    self.k, "no free registry slot" if verdict != "wait_stop_loss" else "stop-loss headroom is held by blocks in flight", block_id))
            if self.waiting({"wait_slot": "waiting_slot", "wait_stop_loss": "waiting_stop_loss"}.get(verdict, "waiting_slot"),
                            r.poll_seconds(), seen_epoch):
                return "stopped"
            seen_epoch = r.epoch
        # (4) the four attempts, unchanged `_execute`
        self.set_state("running_block")
        self.phase = "execute"
        started = time.time()
        pending = [(job, task, cell) for job, (task, cell) in zip(jobs, pairs)
                   if read_ledger(self.ledger_path)["jobs"][job["job"]]["status"] == "unattempted"]
        r.event("block_start", lane=self.k, generation=self.gen, block=block_id, jobs=len(pending))
        errors = []
        with ThreadPoolExecutor(max_workers=4) as pool:
            futures = [(job, pool.submit(campaign._execute, self.protocol_path, self.protocol, task, cell, "main", self.ledger, False))
                       for job, task, cell in pending]
            for job, future in futures:
                try:
                    result = future.result()
                    if result.get("infrastructure_error"):
                        errors.append("%s: infrastructure fault" % job["job"])
                except Exception as error:       # _execute already interrupted the job in the ledger
                    errors.append("%s: %s: %s" % (job["job"], type(error).__name__, str(error)[:200]))
        # (5) all four final?  then check, settle.  Otherwise HOLD: the block stays claimed.
        self.phase = "check"
        state = read_ledger(self.ledger_path)
        statuses = {name: state["jobs"][name]["status"] for name in names}
        if not all(status in FINAL for status in statuses.values()):
            raise Hold("block_not_final", "job statuses %s; errors %s" % (statuses, errors), block=block_id)
        problems = self.check_attempts(jobs, pairs)
        self.phase = "settle"
        parent.settle_block(self.ns, block_id)
        r.inflight.pop((self.k, self.gen), None)
        r.epoch += 1
        self.blocks_settled += 1
        self.current_block = None
        faulted = [name for name, status in statuses.items() if status == "infrastructure_fault"]
        latched = bool(state.get("fault"))
        block_spent = sum(state["jobs"][name]["spent_nanodollars"] for name in names)
        cut = []
        for name in names:
            try:
                if read_json(self.root / "runs" / name / "result.json").get("budget_stop_reason") == "campaign_fault_or_sealed":
                    cut.append(name)
            except (OSError, ValueError):
                pass
        r.event("block_settled", lane=self.k, generation=self.gen, namespace=self.ns, block=block_id, statuses=statuses,
                faulted_jobs=faulted, cut_by_latch=cut, spent_nanodollars=block_spent, seconds=round(time.time() - started, 1),
                check_problems=problems)
        log("lane %d: block %s settled (%s; spent %.6f USD)%s" % (self.k, block_id, ", ".join(sorted(set(statuses.values()))),
                                                                  usd(block_spent), " FAULT -> fresh lane" if latched else ""))
        r.note_block(bool(faulted) or latched)
        if r.canary_lane == self.k and not r.canary.is_set():
            if set(statuses.values()) == {"completed"} and not latched and not problems:
                r.event("canary_passed", lane=self.k, block=block_id)
                log("canary: block %s ended with four completed jobs; the other lanes start now" % block_id)
                r.canary.set()
            else:
                r.request_stop("canary block %s did not end clean (%s): the other lanes were never started" % (
                    block_id, ", ".join(sorted(set(statuses.values())))))
        retained = sum(state["jobs"][name]["remaining_reservation_nanodollars"] for name in names)
        if retained > 0 and r.stop_on_unknown:            # unknown usage: the provider may have charged; no lane starts another block until an operator looked
            r.request_stop("block %s ended with %.2f USD of unknown-usage liability retained in the registry (provider outage? key? credit?)" % (block_id, usd(retained)))
        if problems:
            r.request_stop("attempt check failed in %s" % block_id)
            raise Hold("attempt_check_failed", "; ".join(problems[:3]), block=block_id)
        return "latched" if latched else "settled"

    def check_attempts(self, jobs, pairs, root=None, protocol_sha=None):
        """Cheap checks of what the unchanged `_execute` wrote (design Appendix A): the prompt is the registered one, the packet and the
        protocol are the registered ones.  Inline after every block, and again for every finished attempt when a run resumes.  A failure is
        accounted for normally (the money is spent) and then HOLDs the lane and stops the study."""
        r, problems = self.runner, []
        root = self.root if root is None else root
        protocol_sha = self.protocol_sha if protocol_sha is None else protocol_sha
        for job, (task, cell) in zip(jobs, pairs):
            directory = root / "runs" / job["job"]
            try:
                want = r.bank_mod.expected_prompt(r.study_s, job).encode("utf-8")      # from the hash-verified BANK, not from the lane copy
                if (directory / "prompt.txt").read_bytes() != want:
                    problems.append("%s: prompt.txt differs from the registered prompt" % job["job"])
                attempt = read_json(directory / "attempt.json")
                if attempt.get("initial_packet_sha256") != task["packet_sha256"]:
                    problems.append("%s: initial packet differs from the registered packet" % job["job"])
                if attempt.get("protocol_sha256") != protocol_sha:
                    problems.append("%s: attempt generated under another protocol" % job["job"])
                if attempt.get("condition") != cell["id"] or attempt.get("backend") != "opencode":
                    problems.append("%s: attempt arm/backend differs" % job["job"])
            except (OSError, ValueError, KeyError) as error:
                problems.append("%s: unreadable evidence (%s)" % (job["job"], type(error).__name__))
        return problems


# ---------------------------------------------------------------------------------------------------------------- cmd_run
def cmd_run(ctx):
    args, env = ctx.args, ctx.env
    if ctx.mode == "live" and not args.live:
        raise Refusal("a production run needs the explicit --live flag (or use --check / --plan-only / --status)")
    check_key(ctx.mode, env)
    if (ctx.study / "STOP").exists():
        raise Refusal("a STOP file exists in the study directory; remove it to run")
    if not ctx.registry_cfg.get("registry_path") or not ctx.registry_cfg.get("legacy_ledger") or not ctx.registry_cfg.get("legacy_sha256"):
        raise Refusal("no registry configured: give --registry --legacy-ledger --legacy-sha256, set MULREF_REGISTRY MULREF_LEGACY_LEDGER "
                      "MULREF_LEGACY_SHA256, or pin funding.* in study_spec.json")
    if not Path(ctx.registry_cfg["registry_path"]).is_file():
        raise Refusal("the registry file does not exist (a study never creates funding): %s" % ctx.registry_cfg["registry_path"])
    lock_file = open(ctx.study / "runner.lock", "a")
    try:
        fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise Refusal("another runner holds %s" % (ctx.study / "runner.lock"))
    (ctx.study / "tmp").mkdir(exist_ok=True)
    free = disk_free_bytes(ctx.study)
    if free < START_MIN_FREE:
        raise Refusal("free disk %.1f GiB is below the %d GiB start minimum" % (free / GIB, START_MIN_FREE // GIB))
    cfg = dict(ctx.registry_cfg, namespace="temporal_lr_%s_lane0" % ctx.bank["study_id"])
    try:
        parent = ctx.campaign._funding_registry(cfg)
    except Exception as error:
        raise Refusal("registry: %s: %s" % (type(error).__name__, error))
    if parent.limits["attempt_uncached_nanodollars"] != ALLOWANCE_NANO:
        raise Refusal("the registry's attempt allowance is not USD 1.45")
    snapshot = parent.snapshot()
    totals = snapshot["totals"]
    view = {"remaining": totals["remaining_authorization_nanodollars"], "allowance": parent.limits["attempt_uncached_nanodollars"],
            "k": snapshot["limits"].get("max_active_blocks", 1)}
    problems = headroom_problems(ctx, view)
    if problems:
        raise Refusal("; ".join(problems))
    log("start: %s, %d blocks, %d lanes, K=%d, leave %d slot(s), registry headroom %.2f USD, free disk %.0f GiB" % (
        ctx.bank["study_id"], len(ctx.bank["blocks"]), ctx.lanes, view["k"], ctx.leave_slots, usd(view["remaining"]), free / GIB))
    log("registry: %s" % ctx.registry_cfg["registry_path"])
    for line in ctx.notes:
        log("check: " + line)
    stale = ctx.study / "HOLD.json"
    if stale.exists():                           # holds are re-detected from the registry at every start; keep the old record, never overwrite it
        os.replace(stale, ctx.study / ("HOLD_before_%s_%d.json" % (time.strftime("%Y%m%dT%H%M%S"), os.getpid())))
    runner = Runner(ctx, parent)
    code = runner.run()
    lock_file.close()
    return code


def build_parser():
    ap = argparse.ArgumentParser(description="LR lean runner (generation side)")
    ap.add_argument("--study", required=True)
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="pins, registration, bank, structure; no money")
    mode.add_argument("--plan-only", action="store_true", help="print the plan; write nothing")
    mode.add_argument("--status", action="store_true", help="counts only; read-only")
    ap.add_argument("--live", action="store_true", help="production run (real provider); never used by tests")
    configured = lr_paths.registry()
    ap.add_argument("--registry", default=configured["registry_path"] or "", help="funding registry (default: $MULREF_REGISTRY)")
    ap.add_argument("--legacy-ledger", default=configured["legacy_ledger"] or "", help="legacy ledger (default: $MULREF_LEGACY_LEDGER)")
    ap.add_argument("--legacy-sha256", default=configured["legacy_sha256"] or "", help="its sha256 (default: $MULREF_LEGACY_SHA256)")
    return ap


def main(argv=None):
    args = build_parser().parse_args(argv)
    env = dict(os.environ)
    try:
        if args.status:
            return cmd_status(args, env)
        try:
            ctx = prepare(args, env)
        except Refusal:
            raise
        except Exception as error:               # a start-up check that cannot even be evaluated is a refusal, never a start
            traceback.print_exc()
            raise Refusal("internal error during the start-up checks: %s: %s" % (type(error).__name__, error))
        if args.check:
            return cmd_check(ctx)
        if args.plan_only:
            return cmd_plan(ctx)
        return cmd_run(ctx)
    except Refusal as refusal:
        print("REFUSED: %s" % refusal, flush=True)
        return EXIT_REFUSED


if __name__ == "__main__":
    sys.exit(main())
