#!/usr/bin/env python3
"""lr_eval.py - native evaluation of a lean-runner (LR) study.

Run it as a separate process WITHOUT any API key in its environment:

    python3 -I -B lr_eval.py --study <study dir> [--parallel-plans 4] [--final]

For one study it
  1. finds the completed, non-faulted attempts of all lanes (lanes/*/frozen/runs/<job>/),
  2. groups them by (project, arm) into batches of at least --min-batch (default 20) and at most
     --max-batch (default 60) targets, in the registered panel order,
  3. writes each batch's predictions and calls the UNCHANGED evaluation/native.py of the runtime package
     prepare_plan / run_plan / inspect_plan directly (the 4-cell campaign layer is bypassed: a small
     lean batch manifest is the "generation seal" path and a ten-line callable verifies it),
  4. adds one unchanged-fixture control (arm "Z") plan per project over every registered target,
  5. runs up to --parallel-plans plans at once (bounded pool, workers = 2, identical evaluator command line),
  6. writes eval/<project>__<arm>__<batch>/ (the native plan directory), eval/_inputs/<same name>/
     (predictions + batch manifest) and eval/index.json.

Resume-safe: the file system is the state. A plan with complete.json is never run again; an interrupted
plan is resumed with run_plan(resume=True); a half-prepared plan directory is parked under eval/_partial/.
Faulted attempts (infrastructure_error, ledger infrastructure_fault / interrupted) are left out of plans.

Nothing here prints or stores pass/fail figures. The official evaluation config must equal the
reference config (--reference-config, default $MULREF_EVAL_CONFIG) byte for byte except the run_prefix string (checked on every start).

Checked before any plan runs: credential-like variables are removed from the environment; the snapshot code equals
lr_pins.json; the config equals the reference config except run_prefix and covers every project; the bank equals
study_spec.json (when the spec exists); project kapua is refused unless --allow-kapua is given (the evaluator's record-count check rejects its passes). Before every plan: free disk
>= --min-free-gb (40) and host load <= --max-load (48). Other modes: --write-config, --dry-run, --status,
--reevaluate-unmeasured (opt-in).
Exit codes: 0 every plan complete; 1 configuration or evidence error; 2 a plan failed or needs review;
4 stopped by a guard or a signal.
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import datetime as dt
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import signal
import sys
import threading
import time
import traceback

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import lr_paths  # noqa: E402  (settings: every location outside this folder comes from the environment)

TOOL_SHA256 = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()  # of the code that was loaded, not of the file later
SCHEMA_INDEX = "lean-eval-index/1"
SCHEMA_BATCH = "lean-eval-batch/1"
CONTROL_ARM = "Z"
SNAPSHOT_PARENT = str(Path(__file__).resolve().parent)       # the folder that holds the runtime_core package
SIMPLE_ID = re.compile(r"[A-Za-z0-9_-]+")
# Rough seconds per target (measured on the finished reference-study study, workers 2) and per-plan fixed cost;
# only used to start the slow plans first.
COST_PER_TARGET = {"python-docx": 0.7, "algorand-sdk": 9.0, "coddy-agent": 16.0}
COST_DEFAULT = 10.0
COST_FIXED = 35.0
RANK = {"completed": 3, "infrastructure_fault": 2, "in_progress": 1, "unattempted": 0}


class LeanError(Exception):
    """A configuration or evidence problem that must stop the run."""


# ----------------------------------------------------------------------------------------------- helpers
def now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).astimezone().isoformat(timespec="seconds")


def sha256_file(path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for block in iter(lambda: stream.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def read_json_if(path):
    """None when the file is absent or (still being written and) not valid JSON."""
    try:
        return read_json(path)
    except (FileNotFoundError, NotADirectoryError, json.JSONDecodeError):
        return None


def write_json_atomic(path, value) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp-%d-%d" % (os.getpid(), threading.get_ident()))
    with open(temporary, "w", encoding="utf-8") as stream:
        json.dump(value, stream, indent=2, ensure_ascii=False, sort_keys=False)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)


def log(message: str) -> None:
    print(time.strftime("%Y-%m-%d %H:%M:%S ") + message, file=sys.stderr, flush=True)


# --------------------------------------------------------------------------------------- environment hygiene
SECRET_EXACT = {"DEEPSEEK_API_KEY", "OPENAI_API_KEY", "OPENAI_AUTH_TOKEN", "CODEX_API_KEY",
                "ANTHROPIC_API_KEY", "AZURE_OPENAI_API_KEY"}
SECRET_PREFIX = ("DEEPSEEK_", "OPENAI_", "ANTHROPIC_", "CODEX_", "AZURE_OPENAI_")
SECRET_PATTERN = re.compile(r"(API_?KEY|SECRET|TOKEN|PASSWORD|PASSWD|CREDENTIAL)", re.IGNORECASE)


def is_secret_name(name: str) -> bool:
    """Names only: the same set as campaign_driver.py:199-202 (which strips them before evaluation), widened."""
    return name in SECRET_EXACT or name.startswith(SECRET_PREFIX) or bool(SECRET_PATTERN.search(name))


def scrub_environment(environ=None, *, strict: bool = False) -> list:
    """Remove every provider-credential-like variable from the environment (run_plan copies os.environ into the
    evaluator). Returns the removed NAMES (never values). strict=True refuses instead of removing."""
    environ = os.environ if environ is None else environ
    found = sorted(name for name in list(environ) if is_secret_name(name))
    if found and strict:
        raise LeanError("credential-like variables in the evaluation environment: " + ", ".join(found))
    for name in found:
        environ.pop(name, None)
    return found


# ------------------------------------------------------------------------------------------ evaluation config
RUN_PREFIX_RE = re.compile(rb'("run_prefix"\s*:\s*)"(?:[^"\\]|\\.)*"')


def normalised_config_bytes(raw: bytes) -> bytes:
    """The config bytes with the run_prefix string replaced by a placeholder."""
    normalised, count = RUN_PREFIX_RE.subn(rb'\1"<run_prefix>"', raw)
    if count != 1:
        raise LeanError("evaluation config must contain exactly one run_prefix string")
    return normalised


def check_config_against_reference(config_path, reference_path) -> dict:
    """Byte-compare two evaluation configs ignoring only the run_prefix string."""
    own, reference = Path(config_path).read_bytes(), Path(reference_path).read_bytes()
    a, b = normalised_config_bytes(own), normalised_config_bytes(reference)
    return {"equal_except_run_prefix": a == b, "normalised_sha256": hashlib.sha256(a).hexdigest(),
            "reference_normalised_sha256": hashlib.sha256(b).hexdigest(), "reference": str(reference_path)}


def load_official(config_path):
    """(config, official) exactly as evaluation/campaign.py:prepare_campaign_study resolves them (lines 121-125)."""
    config_path = Path(config_path).resolve()
    config = read_json(config_path)
    official = dict(config["official"])
    for key in ("source_root", "home", "python_executable"):
        if official.get(key):
            official[key] = str((config_path.parent / official[key]).resolve())
    official["dependency_paths"] = [str((config_path.parent / p).resolve())
                                    for p in official.get("dependency_paths", [])]
    return config, official


# ------------------------------------------------------------------------------------------- the native API
class NativeApi:
    """The unchanged runtime functions (nothing is wrapped or patched). the package is imported read-only."""

    def __init__(self, snapshot_parent=SNAPSHOT_PARENT):
        if str(snapshot_parent) not in sys.path:
            sys.path.insert(0, str(snapshot_parent))
        from runtime_core.evaluation import native
        from runtime_core.runtime.campaign import initial_prediction
        if not Path(native.__file__).resolve().is_relative_to(Path(snapshot_parent).resolve()):
            raise ImportError("runtime_core was loaded from %s, not from the requested %s" % (Path(native.__file__).parent, snapshot_parent))
        self.native, self._initial_prediction = native, initial_prediction

    def configure_official(self, official):
        return self.native.configure_official(official)

    def prepare_plan(self, *args, **kwargs):
        return self.native.prepare_plan(*args, **kwargs)

    def run_plan(self, plan_path, *, resume=False):
        return self.native.run_plan(plan_path, resume=resume)

    def initial_prediction(self, root, task):
        return self._initial_prediction(root, task)

    def inspect_plan(self, plan):
        return self.native.inspect_plan(plan)

    def verify_hashes(self, hashes):
        from runtime_core.evaluation.provenance import verify_hashes
        return verify_hashes(hashes)


PINS_PATH = Path(__file__).resolve().parent / "lr_pins.json"


def snapshot_code_inventory(package_dir) -> dict:
    """runtime.protocol.code_inventory() for a package directory (same file selection and hashing)."""
    package = Path(package_dir)
    files = [p for p in package.rglob("*") if p.is_file()
             and (p.suffix in (".py", ".txt", ".rst", ".md", ".json") or p.name == "sandbox_bash")]
    return {p.relative_to(package).as_posix(): sha256_file(p) for p in sorted(files)}


def resolve_snapshot(explicit=None, pins_path=PINS_PATH):
    """(import root of the runtime_core package, pins or None): --snapshot, else lr_pins.json, else the default."""
    pins = read_json_if(pins_path)
    if pins:
        pins = lr_paths.complete_pins(pins)         # adds the locations (package folder, binaries) from this folder and the settings
    if explicit:
        return str(explicit), pins
    root = ((pins or {}).get("snapshot") or {}).get("import_root")
    return (root or SNAPSHOT_PARENT), pins


def check_snapshot(import_root, pins) -> dict:
    """The evaluator wrapper code that is about to run must be the pinned snapshot (lr_pins.json)."""
    snap = (pins or {}).get("snapshot")
    if not snap:
        return {"checked": False, "reason": "no lr_pins.json"}
    if Path(import_root).resolve() != Path(snap["import_root"]).resolve():
        raise LeanError("snapshot import root %s differs from the pinned %s" % (import_root, snap["import_root"]))
    inventory = snapshot_code_inventory(snap["path"])
    if inventory != snap["code_sha256"]:
        changed = sorted(k for k in set(inventory) | set(snap["code_sha256"]) if inventory.get(k) != snap["code_sha256"].get(k))
        raise LeanError("snapshot code differs from lr_pins.json: %s" % changed[:5])
    return {"checked": True, "files": len(inventory), "code_inventory_sha256": snap.get("code_inventory_sha256"),
            "import_root": str(import_root)}


# ------------------------------------------------------------------------------------------------- the study
class Study:
    """Read-only view of a study directory: registration plan, bank tables, lanes."""

    def __init__(self, root, config_override=None):
        self.root = Path(root).resolve()
        self.config_override = config_override
        if not self.root.is_dir():
            raise LeanError("study directory not found: %s" % root)
        self.plan_path = self.root / "registration" / "plan.json"
        if not self.plan_path.is_file():
            raise LeanError("registration/plan.json is missing (a study is never evaluated unregistered)")
        self.plan = read_json(self.plan_path)
        self.study_id = self.plan.get("study_id") or self.root.name
        self.tasks = read_json(self.root / "bank" / "targets.json")["tasks"]
        self.jobs = read_json(self.root / "bank" / "jobs.json")["jobs"]
        self.order = {}
        for index, task in enumerate(self.tasks):
            if task["instance_id"] in self.order:
                raise LeanError("duplicate target in bank/targets.json: " + task["instance_id"])
            self.order[task["instance_id"]] = index
        # The arm table comes from the bank (jobs.json lists every arm, fillers last, with reference_policy and kind);
        # registration/plan.json may carry fewer fields per arm (the test plans of lr_bank do).
        jobs_doc = read_json(self.root / "bank" / "jobs.json")
        planned = {a["id"]: a for a in self.plan.get("arms") or []}
        arm_ids = list(jobs_doc.get("arms") or [])
        for job in self.jobs:
            if job["arm"] not in arm_ids:
                arm_ids.append(job["arm"])
        self.arms = {}
        for arm_id in arm_ids:
            if not SIMPLE_ID.fullmatch(arm_id) or "__" in arm_id or arm_id == CONTROL_ARM:
                raise LeanError("arm id not usable in plan names: %r" % arm_id)
            first = next((j for j in self.jobs if j["arm"] == arm_id), {})
            arm = dict(planned.get(arm_id, {}))
            arm.update(id=arm_id)
            for key in ("reference_policy", "kind"):
                arm.setdefault(key, first.get(key))
            if arm["reference_policy"] not in ("none", "multiref"):
                raise LeanError("arm %s has no reference_policy" % arm_id)
            self.arms[arm_id] = arm
        self.arm_order = {arm: index for index, arm in enumerate(self.arms)}
        seen = set()
        for job in self.jobs:
            key = (job["target"], job["arm"])
            if key in seen:
                raise LeanError("duplicate job for target/arm %r" % (key,))
            seen.add(key)
            if job["target"] not in self.order or job["arm"] not in self.arms:
                raise LeanError("job outside the registered targets/arms: %r" % (job.get("job"),))
        ids = self.plan.get("targets", {}).get("ids")
        if ids is not None and list(ids) != [t["instance_id"] for t in self.tasks]:
            raise LeanError("registered target ids differ from bank/targets.json")
        for task in self.tasks:
            project = self.project_of(task["instance_id"])
            if not SIMPLE_ID.fullmatch(project) or "__" in project:
                raise LeanError("project name not usable in plan names: %r" % project)

    def task(self, tid):
        return self.tasks[self.order[tid]]

    def project_of(self, tid) -> str:
        return self.task(tid).get("project") or tid.split("/", 1)[0]

    def feature_family(self, tid) -> str:
        """<project>|<feature file>: the task's own feature_family, else derived from the id."""
        task = self.task(tid)
        family = task.get("feature_family")
        if not family:
            rest = tid.split("/", 1)[1] if "/" in tid else tid
            family = rest.rsplit(":", 1)[0] if ":" in rest else rest
        return self.project_of(tid) + "|" + family

    @property
    def evaluation(self) -> dict:
        return self.plan.get("evaluation") or {}

    @property
    def projects(self) -> list:
        seen = []
        for task in self.tasks:
            project = self.project_of(task["instance_id"])
            if project not in seen:
                seen.append(project)
        return seen

    def config_path(self, override=None) -> Path:
        """The evaluation config: --config, else plan.json evaluation.config.path (relative = to the study)."""
        override = override or self.config_override
        if override:
            return Path(override).resolve()
        record = self.evaluation.get("config") or {}
        if not record.get("path"):
            raise LeanError("plan.json registers no evaluation config (evaluation.config is empty); "
                            "write one with --write-config and register its path and sha256, or pass --config")
        path = Path(record["path"])
        return path if path.is_absolute() else (self.root / path)


def lane_roots(study_root) -> list:
    """lanes/<name>/frozen directories, sorted by lane name."""
    base = Path(study_root) / "lanes"
    if not base.is_dir():
        return []
    return [p for p in sorted(base.glob("*/frozen")) if p.is_dir() and not p.is_symlink()]


def _classify(job, directory, ledger_job):
    result = read_json_if(directory / "result.json")
    attempt = read_json_if(directory / "attempt.json")
    ledger_status = (ledger_job or {}).get("status")
    note = None
    if ledger_status == "running":
        status = "in_progress"
    elif result is not None:
        status = "infrastructure_fault" if result.get("infrastructure_error") else "completed"
        if status == "completed" and ledger_status in ("infrastructure_fault", "interrupted"):
            status, note = "infrastructure_fault", "ledger status " + ledger_status
        if status == "completed" and result.get("budget_stop_reason") == "campaign_fault_or_sealed":
            # a request of this attempt was refused because ANOTHER attempt of its block latched the ledger: the run was cut short, it is not a measurement
            status, note = "infrastructure_fault", "cut short by the ledger latch of a sibling attempt (campaign_fault_or_sealed)"
    elif ledger_status in ("infrastructure_fault", "interrupted"):
        status = "infrastructure_fault"
    elif ledger_status == "unattempted" or (ledger_status is None and not directory.is_dir()):
        status = "unattempted"
    else:
        status = "in_progress"
    return {"job": job, "dir": directory, "status": status, "result": result, "attempt": attempt,
            "ledger_status": ledger_status, "note": note}


def gather_attempts(study: Study) -> dict:
    """job name -> every attempt record of that job found in the lanes (one per lane that holds the job in its
    ledger or its runs/ directory), sorted by lane name; an empty list when no lane has it."""
    candidates = {}
    for frozen in lane_roots(study.root):
        lane = frozen.parent.name
        ledger = read_json_if(frozen / "campaign_budget.json") or {}
        ledger_jobs = ledger.get("jobs", {})
        runs = frozen / "runs"
        names = set(ledger_jobs)
        if runs.is_dir():
            names |= {p.name for p in runs.iterdir() if p.is_dir()}
        for name in names:
            candidate = _classify(name, runs / name, ledger_jobs.get(name))
            candidate["lane"] = lane
            candidates.setdefault(name, []).append(candidate)
    found = {}
    for job in study.jobs:
        options = sorted(candidates.get(job["job"], []), key=lambda o: o["lane"])
        for option in options:
            option.update(target=job["target"], arm=job["arm"])
        found[job["job"]] = options
    return found


def choose_attempt(job: dict, options: list) -> dict:
    """The attempt a job stands for: the completed one wins, then a fault, then in-progress, then unattempted.
    (Several lanes hold the same job only after a registered make-up pass re-ran a faulted/unattempted pair.)"""
    if not options:
        return {"job": job["job"], "target": job["target"], "arm": job["arm"], "lane": None, "dir": None,
                "status": "unattempted", "result": None, "attempt": None, "ledger_status": None, "note": None}
    top = max(RANK[o["status"]] for o in options)
    best = [o for o in options if RANK[o["status"]] == top]
    if top == RANK["completed"] and len(best) > 1:
        raise LeanError("job %s completed in several lanes: %s" % (job["job"], [o["lane"] for o in best]))
    best.sort(key=lambda o: ((o["attempt"] or {}).get("started_at") or 0, o["lane"]))
    return best[-1]


def find_attempts(study: Study) -> dict:
    """job name -> the chosen attempt record (see choose_attempt)."""
    gathered = gather_attempts(study)
    return {job["job"]: choose_attempt(job, gathered[job["job"]]) for job in study.jobs}


def eligible(attempt) -> bool:
    return attempt["status"] == "completed" and (attempt["dir"] / "prediction.json").is_file()


# ----------------------------------------------------------------------------------- batches and work items
def split_even(items, parts):
    base, extra = divmod(len(items), parts)
    out, start = [], 0
    for index in range(parts):
        size = base + (1 if index < extra else 0)
        out.append(items[start:start + size])
        start += size
    return out


def batch_name(project, arm, batch) -> str:
    return "%s__%s__%s" % (project, arm, batch)


def parse_batch_name(name):
    parts = name.split("__")
    return tuple(parts) if len(parts) == 3 and all(parts) else None


def scan_plans(eval_dir: Path) -> dict:
    """name -> {state, project, arm, batch, target_ids, started} from the files of eval/<name>/ only."""
    found = {}
    if not eval_dir.is_dir():
        return found
    for directory in sorted(eval_dir.iterdir()):
        parsed = parse_batch_name(directory.name)
        if not directory.is_dir() or directory.name.startswith("_") or parsed is None:
            continue
        project, arm, batch = parsed
        info = {"name": directory.name, "dir": directory, "project": project, "arm": arm, "batch": batch,
                "target_ids": [], "started": 0, "finished_ok": 0}
        plan_file, complete_file = directory / "plan.json", directory / "complete.json"
        started = sorted(directory.glob("attempt-*.started.json"))
        finished = [read_json_if(p.with_name(p.name.replace(".started.", ".finished."))) for p in started]
        info["started"] = len(started)
        info["finished_ok"] = sum(1 for f in finished if f and f.get("returncode") == 0)
        if complete_file.is_file():
            complete = read_json_if(complete_file) or {}
            info["state"] = "complete" if complete.get("status") == "complete" and not complete.get("issues") \
                else "review_required"
            info["issues"] = len(complete.get("issues") or [])
        elif not plan_file.is_file():
            info["state"] = "partial_prepare"
        elif not started:
            info["state"] = "prepared"
        elif all(f is not None for f in finished) and any(f.get("returncode") not in (0, None) for f in finished if f):
            info["state"] = "failed"
        else:
            info["state"] = "interrupted"
        plan = read_json_if(plan_file) if plan_file.is_file() else None
        if plan:
            info["target_ids"] = list(plan.get("target_ids", []))
            info["run_id"] = plan.get("run_id")
        seconds = [f.get("seconds") for f in finished if f and f.get("seconds") is not None]
        info["native_seconds"] = seconds[-1] if seconds else None
        found[directory.name] = info
    return found


def live_evaluator_pids(run_id) -> list:
    """PIDs of running processes whose command line carries `--run-id <run_id>` (an evaluator that outlived its
    lr_eval, e.g. after a kill -9). Read-only scan of /proc; nothing is signalled."""
    needle, found = [b"--run-id", run_id.encode()], []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit() or int(entry.name) == os.getpid():
            continue
        try:
            argv = (entry / "cmdline").read_bytes().split(b"\0")
        except OSError:
            continue
        if any(argv[i:i + 2] == needle for i in range(len(argv) - 1)):
            found.append(int(entry.name))
    return found


class Item:
    """One plan to run: a new batch of attempts / the control, or an existing plan to finish."""

    def __init__(self, *, name, project, arm, batch, kind, attempts=None, existing=None, n_targets=None):
        self.name, self.project, self.arm, self.batch, self.kind = name, project, arm, batch, kind
        self.attempts, self.existing = attempts or [], existing
        self.n_targets = n_targets if n_targets is not None else (
            len(existing["target_ids"]) if existing else len(self.attempts))
        self.est = COST_FIXED + COST_PER_TARGET.get(project, COST_DEFAULT) * self.n_targets

    def describe(self):
        return {"name": self.name, "project": self.project, "arm": self.arm, "batch": self.batch,
                "kind": self.kind, "targets": self.n_targets, "estimated_seconds": round(self.est),
                "action": ("finish_existing:" + self.existing["state"]) if self.existing else "prepare_and_run"}


def verify_completed_plan(api, plan_dir: Path) -> dict:
    """Authenticate a finished plan the way campaign_driver.run_sealed_pipeline.completed_plan does: frozen and result
    hashes still match, the process receipts belong to this plan and command, the last process ended with return code 0,
    and the unchanged inspect_plan on the current native evidence reproduces complete.json exactly.
    Earlier processes that never wrote a finished receipt (killed, then resumed) are counted, not rejected."""
    plan_dir = Path(plan_dir)
    plan, complete = read_json(plan_dir / "plan.json"), read_json(plan_dir / "complete.json")
    api.verify_hashes(plan["artifact_hashes"])
    api.verify_hashes(complete["artifact_hashes"])
    starts = sorted(plan_dir.glob("attempt-*.started.json"))
    if not starts:
        raise ValueError("completion lacks a process start receipt")
    plan_sha = sha256_file(plan_dir / "plan.json")
    last, unfinished = None, 0
    for start_path in starts:
        if not re.fullmatch(r"attempt-[0-9]+\.started\.json", start_path.name):
            raise ValueError("malformed process receipt name: " + start_path.name)
        start = read_json(start_path)
        if start.get("plan_sha256") != plan_sha or start.get("command") != plan["command"]:
            raise ValueError("process receipt differs from its frozen plan: " + start_path.name)
        finish_path = start_path.with_name(start_path.name.replace(".started.", ".finished."))
        if not finish_path.is_file():
            unfinished += 1
            continue
        last = read_json(finish_path)
        if any(last.get(k) != v for k, v in start.items()) or type(last.get("returncode")) is not int:
            raise ValueError("finished receipt differs from its start receipt: " + finish_path.name)
    if last is None or last["returncode"] != 0 or not starts[-1].with_name(
            starts[-1].name.replace(".started.", ".finished.")).is_file():
        raise ValueError("the last evaluator process did not finish with return code 0")
    if api.inspect_plan(plan) != complete:
        raise ValueError("complete.json differs from the current native evidence")
    return {"processes": len(starts), "interrupted_processes": unfinished}


def verify_bank(study: Study, mode: str = "fast") -> dict:
    """With study_spec.json present, check the bank against it through lr_bank.load_bank (read only).
    Studies without a spec (fake trees) are reported as skipped."""
    if mode == "off" or not (study.root / "study_spec.json").is_file():
        return {"mode": "skipped", "reason": "off" if mode == "off" else "no study_spec.json"}
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    try:
        import lr_bank
        bank = lr_bank.load_bank(str(study.root), verify=mode, require_plan=True)
    except Exception as error:  # noqa: BLE001 - any bank problem stops the evaluation
        raise LeanError("bank verification failed: %s: %s" % (type(error).__name__, error))
    return {"mode": mode, "spec_sha256": bank.get("spec_sha256"), "targets": len(bank["targets"]),
            "jobs": len(bank["jobs"])}


def reference_config_path(explicit=None) -> str:
    """The reference evaluation config: the option, else $MULREF_EVAL_CONFIG; a LeanError when neither is given."""
    value = explicit or lr_paths.eval_config()
    if not value:
        raise LeanError("no reference evaluation config: set MULREF_EVAL_CONFIG or pass --reference-config "
                        "(--no-reference-check only for tests)")
    return str(value)


def write_config(out, run_prefix, reference=None) -> dict:
    """Write the study's evaluation config: the reference bytes with only the run_prefix string replaced."""
    if not SIMPLE_ID.fullmatch(run_prefix or ""):
        raise LeanError("run_prefix must match [A-Za-z0-9_-]+")
    reference = reference_config_path(reference)
    raw = Path(reference).read_bytes()
    replaced, count = RUN_PREFIX_RE.subn(lambda m: m.group(1) + json.dumps(run_prefix).encode(), raw)
    if count != 1:
        raise LeanError("reference config must contain exactly one run_prefix string")
    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    with open(out, "xb") as stream:
        stream.write(replaced)
    comparison = check_config_against_reference(out, reference)
    if not comparison["equal_except_run_prefix"]:
        raise LeanError("written config differs from the reference beyond run_prefix")
    return {"path": str(out), "sha256": sha256_file(out), "run_prefix": run_prefix, "reference": str(reference)}


# --------------------------------------------------------------------------------------------- the evaluator
class Evaluator:
    load_patience = 1800.0  # seconds to wait for the host load to drop before giving up (exit code 4)
    load_step = 10.0

    def __init__(self, study: Study, api, official: dict, config: dict, *, workers: int, parallel: int,
                 min_batch: int, max_batch: int, final: bool, include_z: bool = True, z_only: bool = False,
                 projects=None, arms=None, skip_kinds=(), min_free_gb: float = 40.0, max_load: float = 48.0,
                 max_attempts: int = 3, poll_seconds: float = 2.0, env_removed=(), config_check=None,
                 bank_check=None, snapshot_check=None, reevaluate_unmeasured: bool = False, max_reeval: int = 1):
        if min_batch < 1 or max_batch < min_batch:
            raise LeanError("need 1 <= min-batch <= max-batch")
        if not 1 <= parallel <= 8:
            raise LeanError("parallel-plans must be 1..8")
        self.study, self.api, self.official, self.config = study, api, official, config
        self.workers, self.parallel = workers, parallel
        self.min_batch, self.max_batch, self.final = min_batch, max_batch, final
        self.include_z, self.z_only = include_z, z_only
        self.projects, self.arms, self.skip_kinds = projects, arms, set(skip_kinds)
        self.min_free_gb, self.max_load, self.max_attempts = min_free_gb, max_load, max_attempts
        self.poll_seconds = poll_seconds
        self.run_prefix = config["run_prefix"]
        self.eval_dir = study.root / "eval"
        self.inputs_dir = self.eval_dir / "_inputs"
        self.bank_root = study.root / "bank"
        self.lock = threading.RLock()
        self.prepare_lock = threading.Lock()
        self.stop = threading.Event()
        self.stop_reason = None
        self.env_removed = list(env_removed)
        self.config_check = config_check or {}
        self.bank_check = bank_check or {}
        self.snapshot_check = snapshot_check or {}
        self.reeval, self.max_reeval = reevaluate_unmeasured, max_reeval
        self.index_path = self.eval_dir / "index.json"
        self.index = {}
        self.run_info = {"max_concurrent_plans": 0, "load1_max": 0.0, "load1_min": None}
        self.attempts = None

    # ------------------------------------------------------------------------------------ bookkeeping
    def event(self, kind, **fields):
        record = {"time": now_iso(), "event": kind, **fields}
        self.eval_dir.mkdir(parents=True, exist_ok=True)
        with open(self.eval_dir / "events.jsonl", "a", encoding="utf-8") as stream:
            stream.write(json.dumps(record, ensure_ascii=False) + "\n")

    def flush_index(self):
        with self.lock:
            self.index["updated_at"] = now_iso()
            write_json_atomic(self.index_path, self.index)

    def set_plan(self, name, **fields):
        with self.lock:
            entry = self.index.setdefault("plans", {}).setdefault(name, {})
            entry.update(fields)
            self.flush_index()

    def reconcile(self):
        """Rebuild the plan table from the files; keep timing/error notes of earlier runs."""
        previous = {}
        if self.index_path.is_file():
            previous = (read_json_if(self.index_path) or {}).get("plans", {})
        plans = {}
        for name, info in scan_plans(self.eval_dir).items():
            old = previous.get(name, {})
            plans[name] = {"project": info["project"], "arm": info["arm"], "batch": info["batch"],
                           "plan_type": "unchanged_fixture_control" if info["arm"] == CONTROL_ARM else "arm",
                           "state": info["state"], "targets": len(info["target_ids"]),
                           "run_id": info.get("run_id"), "dir": "eval/" + name,
                           "native_seconds": info.get("native_seconds"),
                           "issues": info.get("issues", 0), "attempts_started": info["started"],
                           "wall_seconds": old.get("wall_seconds"), "error": old.get("error")
                           if info["state"] not in ("complete", "review_required") else None}
        with self.lock:
            self.index = {"schema": SCHEMA_INDEX, "study_id": self.study.study_id,
                          "tool": {"file": "lr_eval.py", "sha256": TOOL_SHA256}, "plans": plans,
                          "config": {"path": str(self.study.config_path()), **self.config_check,
                                     "run_prefix": self.run_prefix},
                          "workers": self.workers, "parallel_plans": self.parallel, "bank": self.bank_check,
                          "snapshot": self.snapshot_check,
                          "environment": {"credential_like_variables_removed_at_start": self.env_removed,
                                          "credential_like_variables_present_now":
                                              sorted(n for n in os.environ if is_secret_name(n))},
                          "runs": (read_json_if(self.index_path) or {}).get("runs", []),
                          "verification": (read_json_if(self.index_path) or {}).get("verification")}
            self.flush_index()

    # --------------------------------------------------------------------------------------- planning
    def _selected(self, project, arm):
        return ((self.projects is None or project in self.projects)
                and (self.arms is None or arm in self.arms))

    def plan_items(self) -> list:
        """Existing plans to finish + new batches + missing controls, slow plans first. Reads only."""
        existing = scan_plans(self.eval_dir)
        items, numbers = [], {}
        if not self.z_only:
            self.attempts = find_attempts(self.study)
            groups = {}
            for job in self.study.jobs:
                attempt = self.attempts[job["job"]]
                if attempt["status"] == "completed" and not eligible(attempt):
                    raise LeanError("completed attempt without prediction.json: " + job["job"])
                if not eligible(attempt) or job.get("kind") in self.skip_kinds:
                    continue
                project = self.study.project_of(job["target"])
                if self._selected(project, job["arm"]):
                    groups.setdefault((project, job["arm"]), []).append(attempt)
            assigned = {}
            for name, info in existing.items():
                if info["arm"] == CONTROL_ARM or info["state"] == "partial_prepare":
                    continue  # a half-prepared directory owns nothing; its name is reused and the leftover parked
                for tid in info["target_ids"]:
                    assigned[(tid, info["arm"])] = name
                match = re.fullmatch(r"b(\d+)", info["batch"])
                if match:
                    key = (info["project"], info["arm"])
                    numbers[key] = max(numbers.get(key, 0), int(match.group(1)))
            for (project, arm), group in sorted(groups.items()):
                group.sort(key=lambda a: self.study.order[a["target"]])
                pending = [a for a in group if (a["target"], arm) not in assigned]
                if not pending or (len(pending) < self.min_batch and not self.final):
                    continue
                for chunk in split_even(pending, max(1, math.ceil(len(pending) / self.max_batch))):
                    numbers[(project, arm)] = numbers.get((project, arm), 0) + 1
                    batch = "b%02d" % numbers[(project, arm)]
                    items.append(Item(name=batch_name(project, arm, batch), project=project, arm=arm,
                                      batch=batch, kind="arm", attempts=chunk))
        if self.reeval and not self.z_only:
            items += self._reeval_items(existing, numbers)
        if self.include_z:
            for project in self.study.projects:
                if not self._selected(project, CONTROL_ARM):
                    continue
                if any(i["project"] == project and i["arm"] == CONTROL_ARM and i["state"] != "partial_prepare"
                       for i in existing.values()):
                    continue
                count = sum(1 for t in self.study.tasks if self.study.project_of(t["instance_id"]) == project)
                items.append(Item(name=batch_name(project, CONTROL_ARM, "b01"), project=project,
                                  arm=CONTROL_ARM, batch="b01", kind="control", n_targets=count))
        for name, info in existing.items():
            if info["state"] in ("complete", "review_required", "partial_prepare"):
                continue
            if not self._selected(info["project"], info["arm"]) or (self.z_only and info["arm"] != CONTROL_ARM):
                continue
            if info["arm"] == CONTROL_ARM and not self.include_z:
                continue
            items.append(Item(name=name, project=info["project"], arm=info["arm"], batch=info["batch"],
                              kind="control" if info["arm"] == CONTROL_ARM else "arm", existing=info))
        items.sort(key=lambda i: (-i.est, i.name))
        return items

    def _reeval_items(self, existing, numbers) -> list:
        """Opt-in: a new batch for the attempts whose newest record is infrastructure-unmeasured (never chosen by
        outcome). Each cell is evaluated at most 1 + --max-reeval times."""
        groups = {}
        for info in existing.values():
            if info["arm"] != CONTROL_ARM and info["state"] in ("complete", "review_required"):
                groups.setdefault((info["project"], info["arm"]), []).append(info)
        by_cell = {(a["target"], a["arm"]): a for a in self.attempts.values()}
        items = []
        for (project, arm), infos in sorted(groups.items()):
            if not self._selected(project, arm):
                continue
            infos.sort(key=lambda i: (int(re.sub(r"\D", "", i["batch"]) or 0), i["name"]))
            newest, rounds = {}, {}
            for info in infos:
                for record in (read_json_if(info["dir"] / "complete.json") or {}).get("records", []):
                    rounds[record["instance_id"]] = rounds.get(record["instance_id"], 0) + 1
                    newest[record["instance_id"]] = record.get("infrastructure_measured") is True
            again = [t for t, measured in newest.items() if not measured and rounds[t] <= self.max_reeval]
            attempts = [by_cell[(t, arm)] for t in sorted(again, key=self.study.order.get)
                        if (t, arm) in by_cell and eligible(by_cell[(t, arm)])]
            if attempts:
                numbers[(project, arm)] = numbers.get((project, arm), 0) + 1
                batch = "b%02d" % numbers[(project, arm)]
                items.append(Item(name=batch_name(project, arm, batch), project=project, arm=arm, batch=batch,
                                  kind="arm", attempts=attempts))
        return items

    # ----------------------------------------------------------------------------------- preparation
    def verifier(self):
        study_root = self.study.root

        def verify_batch_manifest(path):
            manifest = read_json(path)
            if manifest.get("schema") != SCHEMA_BATCH:
                raise ValueError("Not a lean batch manifest")
            predictions = Path(path).with_name("predictions.jsonl")
            if sha256_file(predictions) != manifest["predictions_sha256"]:
                raise ValueError("Batch predictions changed")
            for record in manifest["attempts"]:
                directory = study_root / record["dir"]
                if (sha256_file(directory / "result.json") != record["result_sha256"]
                        or sha256_file(directory / "prediction.json") != record["prediction_sha256"]):
                    raise ValueError("Generation evidence changed: " + record["job"])
            if manifest["kind"] == "control" and manifest["attempts"]:
                raise ValueError("A control batch has no generation attempts")
            return {"schema": SCHEMA_BATCH, "cells": manifest["cells"]}, manifest

        return verify_batch_manifest

    def park(self, path: Path):
        destination = self.eval_dir / "_partial" / ("%s.%d" % (path.name, time.time_ns()))
        destination.parent.mkdir(parents=True, exist_ok=True)
        os.rename(path, destination)
        self.event("parked", source=str(path), destination=str(destination))

    def build_inputs(self, item: Item):
        """(predictions, records, ids, manifest) for the item, in panel order."""
        study = self.study
        if item.kind == "control":
            tasks = [t for t in study.tasks if study.project_of(t["instance_id"]) == item.project]
            predictions = [self.api.initial_prediction(self.bank_root, t) for t in tasks]
            records = [{"instance_id": t["instance_id"], "integrity_valid": True, "infrastructure_error": False}
                       for t in tasks]
            ids = [t["instance_id"] for t in tasks]
            attempts_meta, cells = [], []
        else:
            predictions, records, ids, attempts_meta = [], [], [], []
            for attempt in item.attempts:
                directory = attempt["dir"]
                predictions.append(read_json(directory / "prediction.json"))
                records.append(read_json(directory / "result.json"))
                ids.append(attempt["target"])
                attempts_meta.append({"instance_id": attempt["target"], "job": attempt["job"],
                                      "lane": attempt["lane"],
                                      "dir": directory.relative_to(study.root).as_posix(),
                                      "result_sha256": sha256_file(directory / "result.json"),
                                      "prediction_sha256": sha256_file(directory / "prediction.json")})
            policy = study.arms[item.arm]["reference_policy"]
            cells = [{"id": item.arm, "backend": "opencode", "reference_policy": policy}]
        if not ids or len(set(ids)) != len(ids):
            raise LeanError("empty or duplicated batch: " + item.name)
        if ids != sorted(ids, key=lambda t: study.order[t]):
            raise LeanError("batch is not in panel order: " + item.name)
        return predictions, records, ids, attempts_meta, cells

    def prepare(self, item: Item) -> Path:
        inputs, plan_dir = self.inputs_dir / item.name, self.eval_dir / item.name
        for leftover in (plan_dir, inputs):
            if leftover.exists():
                self.park(leftover)
        predictions, records, ids, attempts_meta, cells = self.build_inputs(item)
        inputs.mkdir(parents=True)
        prediction_path = inputs / "predictions.jsonl"
        # exactly the bytes prepare_campaign_study writes (evaluation/campaign.py:195)
        prediction_path.write_text("".join(json.dumps(p) + "\n" for p in predictions), encoding="utf-8")
        manifest = {"schema": SCHEMA_BATCH, "study_id": self.study.study_id, "name": item.name,
                    "project": item.project, "arm": item.arm, "batch": item.batch, "kind": item.kind,
                    "cells": cells, "target_ids": ids, "attempts": attempts_meta,
                    "predictions_sha256": sha256_file(prediction_path),
                    "registration_plan_sha256": sha256_file(self.study.plan_path),
                    "evaluation_config_sha256": sha256_file(self.study.config_path()),
                    "bank_targets_sha256": sha256_file(self.bank_root / "targets.json"),
                    "created_at": now_iso()}
        manifest_path = inputs / "batch_manifest.json"
        write_json_atomic(manifest_path, manifest)
        run_id = "%s-%s-%s-%s" % (self.run_prefix, item.project, item.arm, item.batch)
        if not SIMPLE_ID.fullmatch(run_id):
            raise LeanError("run id not simple: " + run_id)
        plan = self.api.prepare_plan(self.official, prediction_path, records, ids, plan_dir,
                                     project=item.project, arm=item.arm, run_id=run_id,
                                     generation_seal=manifest_path, verify_generation_seal=self.verifier(),
                                     workers=self.workers, metrics="exec")
        self.check_plan(plan, item, ids, run_id)
        self.event("prepared", name=item.name, targets=len(ids), run_id=run_id)
        return plan_dir / "plan.json"

    def check_plan(self, plan, item, ids, run_id):
        """The frozen command must be the identical official one: exec metrics, workers, split eval, view th."""
        command = plan["command"]
        expected_tail = ["evaluate", "--project", item.project, "--split", "eval", "--view", "th", "--metrics",
                         "exec", "--workers", str(self.workers)]
        if (command[3:3 + len(expected_tail)] != expected_tail or command[-2:] != ["--run-id", run_id]
                or plan["metrics"] != "exec" or plan["workers"] != self.workers or plan["arm"] != item.arm
                or plan["project"] != item.project or list(plan["target_ids"]) != list(ids)):
            raise LeanError("frozen plan differs from the lean contract: " + item.name)

    # -------------------------------------------------------------------------------------- running
    def process(self, item: Item) -> dict:
        started = time.monotonic()
        name = item.name
        outcome = {"name": name, "state": None, "error": None}
        try:
            if item.existing is None or item.existing["state"] == "partial_prepare":
                with self.prepare_lock:
                    plan_path = self.prepare(item)
                resume = False
            else:
                plan_path = item.existing["dir"] / "plan.json"
                resume = item.existing["state"] in ("interrupted", "failed")
                if item.existing["started"] >= self.max_attempts:
                    raise LeanError("plan already started %d times (--max-attempts); inspect and raise the limit"
                                    % item.existing["started"])
                alive = live_evaluator_pids(item.existing.get("run_id") or "") if resume else []
                if alive:
                    raise LeanError("an evaluator for run id %s is still running (pid %s): wait for it, or stop it "
                                    "yourself, before resuming this plan" % (item.existing["run_id"], alive))
            self.set_plan(name, state="running", resumed=resume, error=None,
                          project=item.project, arm=item.arm, batch=item.batch, targets=item.n_targets,
                          plan_type="unchanged_fixture_control" if item.kind == "control" else "arm",
                          started_at=now_iso())
            self.event("run_started", name=name, resume=resume)
            report = self.api.run_plan(plan_path, resume=resume)
            clean = report["status"] == "complete" and not report["issues"]
            outcome["state"] = "complete" if clean else "review_required"
            outcome["issues"] = len(report["issues"])
        except BaseException as error:  # noqa: BLE001 - a plan failure must not kill the other plans
            outcome["state"] = "failed"
            outcome["error"] = "%s: %s" % (type(error).__name__, error)
            self.event("run_failed", name=name, error=outcome["error"], trace=traceback.format_exc()[-1500:])
            if isinstance(error, (KeyboardInterrupt, SystemExit)):
                raise
        outcome["wall_seconds"] = round(time.monotonic() - started, 1)
        info = scan_plans(self.eval_dir).get(name, {})
        self.set_plan(name, state=outcome["state"], error=outcome["error"], wall_seconds=outcome["wall_seconds"],
                      native_seconds=info.get("native_seconds"), finished_at=now_iso(),
                      issues=outcome.get("issues", 0), attempts_started=info.get("started"))
        self.event("run_finished", **outcome)
        return outcome

    def verify_plans(self) -> dict:
        """verify_completed_plan for every finished plan; the result goes to index.json ("verification")."""
        results = {}
        for name, info in sorted(scan_plans(self.eval_dir).items()):
            if info["state"] not in ("complete", "review_required"):
                continue
            try:
                results[name] = {"ok": True, **verify_completed_plan(self.api, info["dir"])}
            except Exception as error:  # noqa: BLE001 - report every kind of failure per plan
                results[name] = {"ok": False, "error": "%s: %s" % (type(error).__name__, error)}
        record = {"at": now_iso(), "ok": all(r["ok"] for r in results.values()), "checked": len(results),
                  "plans": results}
        with self.lock:
            self.index["verification"] = record
            self.flush_index()
        self.event("verified", ok=record["ok"], checked=record["checked"],
                   failed=[n for n, r in results.items() if not r["ok"]])
        return record

    def resources_ok(self) -> bool:
        free_gb = shutil.disk_usage("/").free / 1e9
        free_study = shutil.disk_usage(self.study.root).free / 1e9
        if min(free_gb, free_study) < self.min_free_gb:
            self.stop_reason = "free disk %.1f GB below %.1f GB" % (min(free_gb, free_study), self.min_free_gb)
            self.stop.set()
            return False
        load = os.getloadavg()[0]
        self.run_info["load1_max"] = max(self.run_info["load1_max"], load)
        return load <= self.max_load

    def run(self, items: list) -> int:
        """Bounded pool: at most self.parallel plans in flight; slow plans first. Returns the exit code."""
        started = time.monotonic()
        started_at = now_iso()
        self.api.configure_official(self.official)  # one warm-up import + frozen-input check in the main thread
        queue = list(items)
        outcomes = []
        waited = 0.0
        with cf.ThreadPoolExecutor(max_workers=self.parallel) as pool:
            futures = {}
            while queue or futures:
                while queue and len(futures) < self.parallel and not self.stop.is_set():
                    if not self.resources_ok():
                        break
                    item = queue.pop(0)
                    futures[pool.submit(self.process, item)] = item
                    self.run_info["max_concurrent_plans"] = max(self.run_info["max_concurrent_plans"], len(futures))
                    log("started %s (%d running, %d queued)" % (item.name, len(futures), len(queue)))
                if not futures:
                    if self.stop.is_set() or not queue:
                        break
                    waited += self.load_step
                    if waited > self.load_patience:
                        self.stop_reason = self.stop_reason or "host load stayed above %.0f" % self.max_load
                        break
                    time.sleep(self.load_step)
                    continue
                done, _ = cf.wait(list(futures), timeout=self.poll_seconds, return_when=cf.FIRST_COMPLETED)
                load = os.getloadavg()[0]
                self.run_info["load1_max"] = max(self.run_info["load1_max"], load)
                low = self.run_info["load1_min"]
                self.run_info["load1_min"] = load if low is None else min(low, load)
                for future in done:
                    item = futures.pop(future)
                    outcomes.append(future.result())
                    log("finished %s: %s%s" % (item.name, outcomes[-1]["state"],
                                              (" (" + outcomes[-1]["error"] + ")") if outcomes[-1]["error"] else ""))
        record = {"started_at": started_at, "finished_at": now_iso(),
                  "wall_seconds": round(time.monotonic() - started, 1), "parallel_plans": self.parallel,
                  "max_concurrent_plans": self.run_info["max_concurrent_plans"],
                  "load1_max": round(self.run_info["load1_max"], 2),
                  "load1_min": None if self.run_info["load1_min"] is None else round(self.run_info["load1_min"], 2),
                  "plans": {o["name"]: {"state": o["state"], "wall_seconds": o["wall_seconds"]} for o in outcomes},
                  "sum_plan_wall_seconds": round(sum(o["wall_seconds"] for o in outcomes), 1),
                  "stopped_because": self.stop_reason, "not_started": [i.name for i in queue]}
        with self.lock:
            self.index.setdefault("runs", []).append(record)
            self.flush_index()
        self.event("run_summary", **record)
        if self.stop_reason:
            return 4
        bad = [o for o in outcomes if o["state"] != "complete"]
        return 2 if bad else 0


# ------------------------------------------------------------------------------------------------------ main
def build_parser():
    p = argparse.ArgumentParser(description="Native evaluation of a lean-runner study (separate process, no API key).")
    p.add_argument("--study", default=None, help="study directory")
    p.add_argument("--config", default=None, help="evaluation config to use instead of plan.json evaluation.config.path")
    p.add_argument("--write-config", default=None, metavar="OUT",
                   help="write the reference config with --run-prefix replaced to OUT, print its sha256, and exit")
    p.add_argument("--run-prefix", default=None, help="with --write-config: the study's run_prefix")
    p.add_argument("--bank-verify", choices=("fast", "full", "off"), default="fast",
                   help="check the bank against study_spec.json (lr_bank.load_bank) when the spec exists")
    p.add_argument("--parallel-plans", type=int, default=None, help="plans at once (default: plan.json, else 4)")
    p.add_argument("--min-batch", type=int, default=20)
    p.add_argument("--max-batch", type=int, default=60)
    p.add_argument("--final", action="store_true", help="also evaluate groups with fewer than --min-batch attempts")
    p.add_argument("--no-z", action="store_true", help="do not create the unchanged-fixture control plans")
    p.add_argument("--z-only", action="store_true", help="only the unchanged-fixture control plans")
    p.add_argument("--projects", default=None, help="comma list")
    p.add_argument("--arms", default=None, help="comma list (arm ids; Z for the controls)")
    p.add_argument("--skip-kinds", default="", help="comma list of job kinds to leave out (e.g. filler)")
    p.add_argument("--dry-run", action="store_true", help="print the plans that would run; write nothing")
    p.add_argument("--status", action="store_true", help="print counts of the plan directories; write nothing")
    p.add_argument("--snapshot", default=None,
                   help="parent directory of the runtime_core package (default: lr_pins.json import_root)")
    p.add_argument("--no-pin-check", action="store_true", help="skip the comparison of the snapshot code with lr_pins.json")
    p.add_argument("--allow-kapua", action="store_true",
                   help="evaluate kapua anyway (the evaluator's record-count check rejects its passes)")
    p.add_argument("--verify", action="store_true",
                   help="only authenticate the finished plans (receipts, hashes, inspect_plan == complete.json); writes index.json")
    p.add_argument("--no-verify", action="store_true", help="skip the automatic verification at the end of a run")
    p.add_argument("--reevaluate-unmeasured", action="store_true",
                   help="new batch for attempts whose newest record is infrastructure-unmeasured (never by outcome)")
    p.add_argument("--max-reeval", type=int, default=1, help="re-evaluation rounds per cell (default 1)")
    p.add_argument("--reference-config", default=None, help="reference evaluation config (default: $MULREF_EVAL_CONFIG)")
    p.add_argument("--no-reference-check", action="store_true")
    p.add_argument("--strict-env", action="store_true", help="refuse to start if a credential-like variable exists")
    p.add_argument("--min-free-gb", type=float, default=40.0)
    p.add_argument("--max-load", type=float, default=48.0)
    p.add_argument("--max-attempts", type=int, default=3)
    return p


def run_locked(evaluator: Evaluator, parallel: int, removed: list, verify: bool = True) -> int:
    evaluator.reconcile()
    items = evaluator.plan_items()
    log("%d plan(s) to run, %d at a time; credential-like variables removed at start: %s"
        % (len(items), parallel, removed or "none"))
    for item in items:
        log("  " + json.dumps(item.describe()))

    def on_signal(number, _frame):
        if evaluator.stop.is_set():
            os._exit(130)  # every file this process writes is replaced atomically
        log("signal %d: no new plans; running plans finish (send again to exit now)" % number)
        evaluator.stop_reason = evaluator.stop_reason or "signal %d" % number
        evaluator.stop.set()

    previous = {number: signal.signal(number, on_signal) for number in (signal.SIGINT, signal.SIGTERM)}
    try:
        code = evaluator.run(items)
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)
    evaluator.reconcile()
    if verify and code in (0, 2):
        record = evaluator.verify_plans()
        log("verification of finished plans: %d checked, %s" % (record["checked"], "all ok" if record["ok"] else
            "FAILED: " + ", ".join(n for n, r in record["plans"].items() if not r["ok"])))
        if not record["ok"]:
            code = 2
    counts = {}
    for entry in evaluator.index["plans"].values():
        counts[entry["state"]] = counts.get(entry["state"], 0) + 1
    log("plans by state: %s; exit %d" % (json.dumps(counts, sort_keys=True), code))
    return code


def main(argv=None, *, api=None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.write_config:
            if not args.run_prefix:
                raise LeanError("--write-config needs --run-prefix")
            print(json.dumps(write_config(args.write_config, args.run_prefix, args.reference_config), indent=2))
            return 0
        if not args.study:
            raise LeanError("--study is required")
        removed = scrub_environment(strict=args.strict_env)
        study = Study(args.study, args.config)
        if "kapua" in study.projects and not args.allow_kapua:
            raise LeanError("kapua is in this study: the evaluator's record-count check rejects its passes "
                            "(record_count_anomaly); pass --allow-kapua to evaluate it anyway")
        bank_check = verify_bank(study, args.bank_verify)
        evaluation = study.evaluation
        config_path = study.config_path()
        recorded = (evaluation.get("config") or {}).get("sha256")
        if recorded and not args.config and recorded != sha256_file(config_path):
            raise LeanError("evaluation config differs from the registered sha256")
        config, official = load_official(config_path)
        unconfigured = [p for p in study.projects if p not in (config.get("projects") or {})]
        if unconfigured:  # prepare_campaign_study: "Missing evaluator configuration for <project>"
            raise LeanError("Missing evaluator configuration for: " + ", ".join(unconfigured))
        check = {"registered_sha256": sha256_file(config_path)}
        if not args.no_reference_check:
            reference = reference_config_path(args.reference_config)
            if not Path(reference).is_file():
                raise LeanError("reference config not found: %s (use --no-reference-check only for tests)" % reference)
            comparison = check_config_against_reference(config_path, reference)
            check.update(comparison)
            if not comparison["equal_except_run_prefix"]:
                raise LeanError("evaluation config differs from the reference config beyond run_prefix")
        workers = int(config.get("workers", 2))
        if evaluation.get("workers") not in (None, workers):
            raise LeanError("plan.json evaluation.workers differs from the config workers")
        parallel = args.parallel_plans or int(evaluation.get("parallel_plans") or 4)
        include_z = bool(evaluation.get("z_controls", True)) and not args.no_z
        if args.z_only and not include_z:
            raise LeanError("--z-only with controls disabled")
        def listed(value):
            return [x for x in value.split(",") if x] if value else None

        evaluator_args = dict(workers=workers, parallel=parallel, min_batch=args.min_batch,
                              max_batch=args.max_batch, final=args.final, include_z=include_z,
                              z_only=args.z_only, projects=listed(args.projects), arms=listed(args.arms),
                              skip_kinds=listed(args.skip_kinds) or (), min_free_gb=args.min_free_gb,
                              max_load=args.max_load, max_attempts=args.max_attempts,
                              env_removed=removed, config_check=check, bank_check=bank_check,
                              reevaluate_unmeasured=args.reevaluate_unmeasured, max_reeval=args.max_reeval)
        if args.status:
            evaluator = Evaluator(study, api or object(), official, config, **evaluator_args)
            counts = {}
            for info in scan_plans(evaluator.eval_dir).values():
                counts[info["state"]] = counts.get(info["state"], 0) + 1
            print(json.dumps({"study": study.study_id, "plans_by_state": counts}, indent=2))
            return 0
        if args.dry_run:
            evaluator = Evaluator(study, api or object(), official, config, **evaluator_args)
            items = evaluator.plan_items()
            print(json.dumps({"study": study.study_id, "run_prefix": config["run_prefix"], "workers": workers,
                              "parallel_plans": parallel, "plans": [i.describe() for i in items]}, indent=2))
            return 0
        if api is None:
            import_root, pins = resolve_snapshot(args.snapshot)
            evaluator_args["snapshot_check"] = ({"checked": False, "reason": "--no-pin-check"} if args.no_pin_check
                                                else check_snapshot(import_root, pins))
            try:
                api = NativeApi(import_root)
            except Exception as error:  # noqa: BLE001 - a missing or broken snapshot is a configuration error
                raise LeanError("cannot import runtime_core from %s: %s: %s" % (import_root, type(error).__name__, error))
        evaluator = Evaluator(study, api, official, config, **evaluator_args)
        evaluator.eval_dir.mkdir(parents=True, exist_ok=True)
        with open(evaluator.eval_dir / "lr_eval.lock", "a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise LeanError("another lr_eval process holds eval/lr_eval.lock")
            if args.verify:  # authenticate the finished plans only; no plan is prepared or run
                evaluator.reconcile()
                record = evaluator.verify_plans()
                print(json.dumps({"verified_plans": record["checked"], "ok": record["ok"],
                                  "failed": {n: r["error"] for n, r in record["plans"].items() if not r["ok"]},
                                  "interrupted_processes": sum(r.get("interrupted_processes", 0)
                                                               for r in record["plans"].values())}, indent=2))
                return 0 if record["ok"] else 2
            return run_locked(evaluator, parallel, removed, verify=not args.no_verify)
    except LeanError as error:
        log("error: %s" % error)
        return 1


if __name__ == "__main__":
    sys.exit(main())
