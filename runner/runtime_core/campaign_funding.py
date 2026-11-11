"""One durable funding authority for separately namespaced campaign ledgers.

The existing ``CampaignLedger`` remains responsible for native requests, token
limits and four workers. This registry reserves a whole four-attempt allowance
BEFORE local ledger admission/claim, and reconciles all four finalized attempts
from native receipt files. An unreconciled/crashed block keeps its full reserve.
Funding admission is not permission to replay a claimed attempt or bypass the
campaign's source, fault, qualification, or artifact gates.

The imported ledger is read-only and byte-pinned on every transaction. Its
previously audited fee totals are imported, not independently repriced here.
New fees use the same frozen peak cache-aware tariff as CampaignLedger.
"""
from __future__ import annotations

from contextlib import contextmanager
from copy import deepcopy
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
import time

from .runtime.budget import INPUT_RESERVATION, OUTPUT_RESERVATION, valid_usage
from .runtime.campaign_budget import REQUEST_RESERVATION, usage_cost


SCHEMA = "mulref.parent-funding/1"
FINAL = {"completed", "infrastructure_fault"}
MAX_CAMPAIGN = 500_000_000_000
MAX_QUALIFICATION = 20_000_000_000
MAX_ATTEMPT = 1_450_000_000
TARIFF = {"cache_miss": 300, "cache_hit": 6, "output": 1200}
MAX_ACTIVE_BLOCKS = 16   # hard ceiling for limits.max_active_blocks


def _require(value, message):
    if not value:
        raise ValueError(message)


def _integer(value, *, minimum=0):
    return type(value) is int and value >= minimum


def _name(value):
    _require(isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,255}", value),
             "Invalid funding namespace/block/job identity")
    return value


def _max_active(limits):
    """Concurrent funded four-cell blocks allowed: limits.max_active_blocks; absent means 1 (the original rule)."""
    _require(isinstance(limits, dict), "Parent funding identity/limits changed")
    k = limits.get("max_active_blocks", 1)
    _require(_integer(k, minimum=1) and k <= MAX_ACTIVE_BLOCKS, "Invalid max_active_blocks")
    return k


def _hash(value):
    _require(isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value), "Invalid SHA256")
    return value


def _path(value):
    path = Path(os.path.abspath(value))
    _require(not any(p.is_symlink() for p in (path, *path.parents)), "Symlink funding/evidence path")
    return path


def _raw(path):
    path = _path(path)
    _require(path.is_file(), "Missing funding evidence: " + str(path))
    return path.read_bytes()


def _sha(raw):
    return hashlib.sha256(raw).hexdigest()


def _encoded(value):
    return (json.dumps(value, sort_keys=True, indent=2, allow_nan=False) + "\n").encode()


def _decode(raw):
    def unique(pairs):
        value = {}
        for key, item in pairs:
            _require(key not in value, "Duplicate JSON field")
            value[key] = item
        return value
    return json.loads(raw, object_pairs_hook=unique,
                      parse_constant=lambda _: (_ for _ in ()).throw(ValueError("Nonfinite JSON")))


def _publish(path, raw, *, immutable=False):
    """Atomic, fsynced replacement; an exact immutable replay is harmless."""
    path = _path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix="." + path.name, dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(raw); stream.flush(); os.fsync(stream.fileno())
        if immutable:
            try:
                os.link(name, path)
            except FileExistsError:
                _require(_raw(path) == raw, "Immutable funding evidence differs")
        else:
            os.replace(name, path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        Path(name).unlink(missing_ok=True)


def inspect_legacy_ledger(path, expected_sha256):
    """Authenticate a drained budget/2 snapshot without rewriting it."""
    raw = _raw(path)
    _require(_sha(raw) == _hash(expected_sha256), "Imported ledger bytes changed")
    ledger = _decode(raw)
    _require(ledger.get("schema") == "mulref.budget/2", "Unsupported imported ledger")
    _require(not ledger.get("fault") and not ledger.get("sealing"), "Imported ledger is faulted/in transition")
    limits = ledger["limits"]
    _require(all(_integer(limits.get(k), minimum=1) for k in
                 ("campaign_nanodollars", "qualification_nanodollars", "attempt_uncached_nanodollars")),
             "Invalid imported limits")
    allowance = limits["attempt_uncached_nanodollars"]
    _require(limits["campaign_nanodollars"] <= MAX_CAMPAIGN
             and limits["qualification_nanodollars"] <= min(MAX_QUALIFICATION, limits["campaign_nanodollars"])
             and REQUEST_RESERVATION <= allowance <= MAX_ATTEMPT, "Imported limits exceed authorization")
    jobs, blocks = ledger["jobs"], ledger["blocks"]
    covered = []
    for block_id, block in blocks.items():
        _name(block_id)
        _require(block["phase"] in ("main", "qualification") and len(block["jobs"]) == len(set(block["jobs"])) == 4,
                 "Imported block is not four distinct attempts")
        for name in block["jobs"]:
            _name(name)
            _require(name in jobs and jobs[name]["block"] == block_id
                     and jobs[name]["phase"] == block["phase"], "Imported block/job identity differs")
        covered.extend(block["jobs"])
    _require(len(covered) == len(set(covered)) and set(covered) == set(jobs), "Imported claims/blocks differ")
    spent = qualification = reserve = qualification_reserve = unknown = 0
    for job in jobs.values():
        _require(job["status"] in FINAL, "Imported ledger has nonterminal claims")
        _hash(job["result_sha256"])
        for key in ("spent_nanodollars", "uncached_nanodollars", "remaining_reservation_nanodollars",
                    "prompt_tokens", "completion_tokens", "requests"):
            _require(_integer(job[key]), "Invalid imported accounting")
        actual, remaining = job["spent_nanodollars"], job["remaining_reservation_nanodollars"]
        _require(actual <= job["uncached_nanodollars"] <= allowance and job["requests"] <= 60,
                 "Imported attempt exceeds its accounting profile")
        _require(job["uncached_nanodollars"] == job["prompt_tokens"] * TARIFF["cache_miss"]
                 + job["completion_tokens"] * TARIFF["output"], "Imported uncached estimate differs")
        pending = job.get("pending")
        if pending is not None:
            _require(job["status"] == "infrastructure_fault" and pending.get("unknown_liability") is True
                     and pending.get("request") == job["requests"] and job["requests"] > 0
                     and _integer(pending.get("upper_nanodollars"), minimum=1)
                     and pending["upper_nanodollars"] <= remaining == allowance - actual,
                     "Imported unknown liability is not fully retained")
            unknown += 1
        else:
            _require(remaining == 0, "Imported settled attempt retains unexplained reserve")
        spent += actual; reserve += remaining
        if job["phase"] == "qualification":
            qualification += actual; qualification_reserve += remaining
    _require(_integer(ledger["spent_nanodollars"]) and _integer(ledger["qualification_spent_nanodollars"])
             and ledger["spent_nanodollars"] == spent
             and ledger["qualification_spent_nanodollars"] == qualification,
             "Imported totals differ from finalized jobs")
    _require(spent + reserve <= limits["campaign_nanodollars"]
             and qualification + qualification_reserve <= limits["qualification_nanodollars"],
             "Imported funding exceeds authorization")
    return {"ledger_sha256": expected_sha256, "claims": len(jobs), "blocks": len(blocks),
            "known_spent_nanodollars": spent, "retained_reservation_nanodollars": reserve,
            "qualification_spent_nanodollars": qualification,
            "qualification_reserved_nanodollars": qualification_reserve, "unknown_requests": unknown,
            "jobs_sha256": _sha(_encoded(jobs)), "limits": deepcopy(limits)}


class ParentFundingRegistry:
    """At most limits.max_active_blocks (absent: 1) active four-cell blocks globally, with immutable legacy liabilities.

    Required order: reserve_block -> local admit_block -> claim_block -> native
    local claims/requests -> settle_block. Reopening this object never replays
    any step. An existing reservation is not dispatch authorization. A claimed
    block cannot be claimed again even if no billable receipt is yet visible.
    """
    def __init__(self, path, *, legacy_ledger, legacy_sha256,
                 legacy_namespace="auxiliary_fixed_snapshot", campaign_nanodollars=MAX_CAMPAIGN,
                 qualification_nanodollars=MAX_QUALIFICATION):
        self.path, self.legacy_path = _path(path), _path(legacy_ledger)
        _require(not self.path.is_relative_to(self.legacy_path.parent), "Parent funding must be outside imported campaign")
        self.lock_path = self.path.with_suffix(self.path.suffix + ".lock")
        self.evidence = self.path.with_suffix(self.path.suffix + ".evidence")
        self.legacy_sha256, self.legacy_namespace = _hash(legacy_sha256), _name(legacy_namespace)
        self.imported = inspect_legacy_ledger(self.legacy_path, self.legacy_sha256)
        _require(_integer(campaign_nanodollars, minimum=1)
                 and campaign_nanodollars <= min(MAX_CAMPAIGN, self.imported["limits"]["campaign_nanodollars"])
                 and _integer(qualification_nanodollars, minimum=1)
                 and qualification_nanodollars <= min(MAX_QUALIFICATION, campaign_nanodollars,
                     self.imported["limits"]["qualification_nanodollars"]),
                 "Parent limits exceed authorization")
        self.limits = {"campaign_nanodollars": campaign_nanodollars,
                       "qualification_nanodollars": qualification_nanodollars,
                       "attempt_uncached_nanodollars": self.imported["limits"]["attempt_uncached_nanodollars"]}
        _require(self.imported["known_spent_nanodollars"] + self.imported["retained_reservation_nanodollars"]
                 <= campaign_nanodollars and self.imported["qualification_spent_nanodollars"]
                 + self.imported["qualification_reserved_nanodollars"] <= qualification_nanodollars,
                 "Imported liabilities do not fit parent limits")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._locked():
            snapshot = self.evidence / "legacy-ledger.json"
            _publish(snapshot, _raw(self.legacy_path), immutable=True)
            if not self.path.exists():
                state = {"schema": SCHEMA, "legacy": self._legacy_identity(), "limits": self.limits,
                         "tariff_nanodollars_per_token": TARIFF, "studies": {}}
                self._validate(state); _publish(self.path, _encoded(state))
            else:
                self._validate(_decode(_raw(self.path)))

    def _legacy_identity(self):
        return {"namespace": self.legacy_namespace, "path": str(self.legacy_path),
                "sha256": self.legacy_sha256, "snapshot": str(self.evidence / "legacy-ledger.json"),
                "summary": self.imported}

    @contextmanager
    def _locked(self):
        with _path(self.lock_path).open("a") as stream:
            fcntl.flock(stream, fcntl.LOCK_EX)
            yield

    def _validate(self, state):
        _require(_sha(_raw(self.legacy_path)) == self.legacy_sha256
                 and _sha(_raw(self.evidence / "legacy-ledger.json")) == self.legacy_sha256,
                 "Imported ledger/snapshot bytes changed")
        maximum = _max_active(state["limits"])
        _require(state.get("schema") == SCHEMA and state["legacy"] == self._legacy_identity()
                 and {n: v for n, v in state["limits"].items() if n != "max_active_blocks"} == self.limits
                 and state["tariff_nanodollars_per_token"] == TARIFF, "Parent funding identity/limits changed")
        active = 0; ledger_paths = set()
        for namespace, study in state["studies"].items():
            _name(namespace); _hash(study["protocol_sha256"])
            ledger_path = _path(study["ledger_path"])
            _require(str(ledger_path) == study["ledger_path"] and study["model"] == "deepseek-flash"
                     and not ledger_path.is_relative_to(self.legacy_path.parent) and ledger_path != self.path
                     and namespace != self.legacy_namespace and study["ledger_path"] not in ledger_paths,
                     "Duplicate legacy/study ledger namespace")
            ledger_paths.add(study["ledger_path"]); names = []
            for block_id, block in study["blocks"].items():
                _name(block_id)
                _require(block["status"] in {"reserved", "claimed", "settled"}
                         and block["phase"] in {"main", "qualification"}
                         and len(block["jobs"]) == len(set(block["jobs"])) == 4
                         and set(block["wires"]) == set(block["jobs"])
                         and set(block["wires"].values()) <= {"chat", "responses"}, "Invalid funded block")
                for name in block["jobs"]: _name(name)
                names.extend(block["jobs"])
                if block["status"] != "settled":
                    active += 1
                else:
                    evidence = block["settlement"]
                    _require(_sha(_raw(evidence["path"])) == evidence["sha256"], "Funding settlement evidence changed")
                    saved = _decode(_raw(evidence["path"]))
                    _require(saved["namespace"] == namespace and saved["block_id"] == block_id
                             and saved["jobs"] == block["jobs"] and saved["phase"] == block["phase"]
                             and saved["protocol_sha256"] == study["protocol_sha256"]
                             and saved["ledger_path"] == study["ledger_path"],
                             "Funding settlement identity differs")
                    for key in ("known_spent_nanodollars", "retained_reservation_nanodollars"):
                        _require(_integer(saved[key]) and saved[key] == evidence[key], "Invalid settled accounting")
                    _require(saved["known_spent_nanodollars"] + saved["retained_reservation_nanodollars"]
                             <= 4 * self.limits["attempt_uncached_nanodollars"], "Settled block exceeds its allowance")
            _require(len(names) == len(set(names)), "Job funded in multiple blocks")
        _require(active <= maximum, "More than one active four-cell funding block" if maximum == 1
                 else "More active four-cell funding blocks than limits.max_active_blocks")
        totals = self._totals(state)
        _require(totals["committed_plus_reserved_nanodollars"] <= self.limits["campaign_nanodollars"]
                 and totals["qualification_committed_plus_reserved_nanodollars"] <= self.limits["qualification_nanodollars"],
                 "Parent accounting exceeds ceiling")

    def _totals(self, state):
        spent = self.imported["known_spent_nanodollars"]; reserve = self.imported["retained_reservation_nanodollars"]
        qualification = self.imported["qualification_spent_nanodollars"]; qreserve = self.imported["qualification_reserved_nanodollars"]
        unreconciled = 0
        for study in state["studies"].values():
            for block in study["blocks"].values():
                if block["status"] == "settled":
                    known = block["settlement"]["known_spent_nanodollars"]
                    held = block["settlement"]["retained_reservation_nanodollars"]
                else:
                    known = 0; held = 4 * self.limits["attempt_uncached_nanodollars"]; unreconciled += 1
                spent += known; reserve += held
                if block["phase"] == "qualification": qualification += known; qreserve += held
        return {"known_spent_nanodollars": spent, "reserved_nanodollars": reserve,
                "committed_plus_reserved_nanodollars": spent + reserve,
                "remaining_authorization_nanodollars": self.limits["campaign_nanodollars"] - spent - reserve,
                "qualification_spent_nanodollars": qualification, "qualification_reserved_nanodollars": qreserve,
                "qualification_committed_plus_reserved_nanodollars": qualification + qreserve,
                "unreconciled_blocks": unreconciled}

    @contextmanager
    def _transaction(self):
        with self._locked():
            before = _raw(self.path); state = _decode(before); self._validate(state)
            yield state
            self._validate(state)
            after = _encoded(state)
            if after != before: _publish(self.path, after)

    def snapshot(self):
        """Read-only: unlike CampaignLedger.snapshot(), never rewrites state."""
        with self._locked():
            state = _decode(_raw(self.path)); self._validate(state)
            return {**deepcopy(state), "totals": self._totals(state)}

    def register_study(self, namespace, protocol_sha256, ledger_path, *, model="deepseek-flash"):
        namespace, protocol_sha256, ledger_path = _name(namespace), _hash(protocol_sha256), _path(ledger_path)
        _require(namespace != self.legacy_namespace and not ledger_path.is_relative_to(self.legacy_path.parent)
                 and ledger_path != self.path, "New study overlaps imported campaign or parent registry")
        _require(model == "deepseek-flash", "Unreviewed provider model")
        expected = {"protocol_sha256": protocol_sha256, "ledger_path": str(ledger_path), "model": model, "blocks": {}}
        with self._transaction() as state:
            if namespace in state["studies"]:
                _require({k:v for k,v in state["studies"][namespace].items() if k != "blocks"}
                         == {k:v for k,v in expected.items() if k != "blocks"}, "Existing study identity differs")
                return False
            _require(all(s["ledger_path"] != str(ledger_path) for s in state["studies"].values()), "Study ledger already registered")
            state["studies"][namespace] = expected
            return True

    def _local(self, study, *, require_ready=False):
        path = _path(study["ledger_path"])
        with _path(path.with_suffix(".lock")).open("rb") as lock:
            fcntl.flock(lock, fcntl.LOCK_SH)
            raw = _raw(path)
        ledger = _decode(raw)
        _require(ledger.get("schema") == "mulref.budget/2" and ledger["limits"]["attempt_uncached_nanodollars"]
                 == self.limits["attempt_uncached_nanodollars"], "Wrong per-study ledger/allowance")
        _require(all(_integer(v, minimum=1) for v in ledger["limits"].values())
                 and ledger["limits"]["campaign_nanodollars"] <= MAX_CAMPAIGN
                 and ledger["limits"]["qualification_nanodollars"] <= MAX_QUALIFICATION, "Unreviewed per-study limits")
        if require_ready:
            _require(not ledger.get("fault") and not ledger.get("sealed") and not ledger.get("sealing"), "Study faulted/sealed")
        expected = {j for b in study["blocks"].values() for j in b["jobs"]}
        _require(set(ledger["jobs"]) <= expected and set(ledger["blocks"]) <= set(study["blocks"]), "Unfunded local claims")
        _require(all(_integer(j["spent_nanodollars"]) and _integer(j["remaining_reservation_nanodollars"])
                     for j in ledger["jobs"].values())
                 and _integer(ledger["spent_nanodollars"]) and _integer(ledger["qualification_spent_nanodollars"])
                 and ledger["spent_nanodollars"] == sum(j["spent_nanodollars"] for j in ledger["jobs"].values())
                 and ledger["qualification_spent_nanodollars"] == sum(j["spent_nanodollars"]
                     for j in ledger["jobs"].values() if j["phase"] == "qualification"), "Local ledger totals differ")
        for block_id, block in study["blocks"].items():
            if block["status"] == "settled":
                saved = _decode(_raw(block["settlement"]["path"]))
                actual = {j:ledger["jobs"].get(j) for j in block["jobs"]}
                _require(_sha(_encoded(actual)) == saved["ledger_jobs_sha256"], "Finalized study job changed")
            if block_id in ledger["blocks"]:
                local = ledger["blocks"][block_id]
                _require(local["jobs"] == block["jobs"] and local["phase"] == block["phase"], "Funded/local block identity differs")
        return ledger, raw

    def reserve_block(self, namespace, block_id, jobs, phase, *, wires):
        """Reserve four maximum allowances; return (created, reason), not permission to replay."""
        _name(block_id)
        _require(phase in {"main", "qualification"} and len(jobs) == len(set(jobs)) == 4
                 and set(wires) == set(jobs) and set(wires.values()) <= {"chat", "responses"}, "Four distinct wired jobs required")
        for job in jobs: _name(job)
        with self._transaction() as state:
            study = state["studies"][_name(namespace)]
            if block_id in study["blocks"]:
                existing = study["blocks"][block_id]
                _require(all(existing[k] == v for k,v in {"jobs":list(jobs), "phase":phase, "wires":wires}.items()), "Existing funding block differs")
                return False, "already_" + existing["status"] + "_no_dispatch_authorization"
            if sum(b["status"] != "settled" for s in state["studies"].values()
                   for b in s["blocks"].values()) >= _max_active(state["limits"]):
                return False, "active_parent_block"
            _require(not set(jobs) & {j for b in study["blocks"].values() for j in b["jobs"]}, "Attempt already funded; never repeat")
            self._local(study, require_ready=True)
            # committed_plus_reserved = known spend + retained liabilities + the worst case of EVERY active block,
            # so with several active blocks this bounds all concurrent reservations together with the new one.
            totals = self._totals(state); allocation = 4 * self.limits["attempt_uncached_nanodollars"]
            if totals["committed_plus_reserved_nanodollars"] + allocation > self.limits["campaign_nanodollars"]:
                return False, "campaign_cap_before_complete_block"
            if phase == "qualification" and totals["qualification_committed_plus_reserved_nanodollars"] + allocation > self.limits["qualification_nanodollars"]:
                return False, "qualification_cap_before_complete_block"
            study["blocks"][block_id] = {"jobs":list(jobs), "phase":phase, "wires":deepcopy(wires),
                                          "status":"reserved", "reserved_at_unix":time.time()}
            return True, "reserved"

    def claim_block(self, namespace, block_id):
        """Exactly once after local admission, before any local native claim/request."""
        with self._transaction() as state:
            study = state["studies"][_name(namespace)]; block = study["blocks"][_name(block_id)]
            _require(block["status"] == "reserved", "Funding block already claimed; never replay")
            ledger, _ = self._local(study, require_ready=True)
            _require(block_id in ledger["blocks"], "Local block not yet admitted")
            for name in block["jobs"]:
                job = ledger["jobs"][name]
                _require(job["status"] == "unattempted" and job["phase"] == block["phase"] and job["block"] == block_id
                         and all(type(job[k]) is int and job[k] == 0 for k in
                                 ("requests", "spent_nanodollars", "uncached_nanodollars", "prompt_tokens", "completion_tokens"))
                         and job.get("pending") is None
                         and job["remaining_reservation_nanodollars"] == self.limits["attempt_uncached_nanodollars"],
                         "Local attempt already claimed or incorrectly reserved")
            block.update(status="claimed", claimed_at_unix=time.time(), claimant_pid=os.getpid())

    def _settlement(self, namespace, block_id, study, block):
        ledger, ledger_raw = self._local(study)
        root = Path(study["ledger_path"]).parent; allowance = self.limits["attempt_uncached_nanodollars"]
        job_records = {}; evidence = {}; known = held = unknown = 0
        for name in block["jobs"]:
            job = ledger["jobs"][name]; job_records[name] = job
            _require(job["status"] in FINAL and job["phase"] == block["phase"] and job["block"] == block_id,
                     "Only all four finalized attempts may settle")
            _require(all(_integer(job[k]) for k in ("requests", "spent_nanodollars", "uncached_nanodollars",
                         "prompt_tokens", "completion_tokens", "remaining_reservation_nanodollars")), "Invalid local accounting")
            result = root / "runs" / name / "result.json"
            _require(_sha(_raw(result)) == _hash(job["result_sha256"]), "Final result hash differs")
            evidence[str(result)] = job["result_sha256"]
            _require(_integer(job["requests"]) and job["requests"] <= 60, "Invalid request count")
            paths = sorted((root / "runs" / name / "provider").glob("*/receipt.json"))
            _require([p.parent.name for p in paths] == [f"{n:04d}" for n in range(1,job["requests"]+1)], "Missing/duplicate provider receipt")
            totals = [0,0,0,0]; missing = []
            for number, path in enumerate(paths, 1):
                raw = _raw(path); receipt = _decode(raw); evidence[str(path)] = _sha(raw)
                _require(type(receipt.get("request_number")) is int and receipt["request_number"] == number
                         and receipt.get("model") == study["model"] and receipt.get("wire") == block["wires"][name]
                         and receipt.get("phase") == "generation", "Provider receipt identity differs")
                usage = receipt.get("usage")
                if receipt.get("state") == "complete":
                    _require(valid_usage(usage) and usage["prompt_tokens"] <= INPUT_RESERVATION
                             and usage["completion_tokens"] <= OUTPUT_RESERVATION, "Provider usage missing/exceeds reservation")
                    totals = [a+b for a,b in zip(totals, (usage_cost(usage),usage_cost(usage,cached=False),
                                                         usage["prompt_tokens"],usage["completion_tokens"]))]
                else:
                    _require(receipt.get("state") == "fault_no_retry" and usage is None and number == job["requests"]
                             and job["status"] == "infrastructure_fault", "Unmeasured receipt is not a finalized unknown fault")
                    missing.append(number)
            _require(totals == [job[k] for k in ("spent_nanodollars","uncached_nanodollars","prompt_tokens","completion_tokens")]
                     and all(_integer(v) for v in totals) and totals[1] <= allowance, "Receipt/job accounting differs")
            pending = job.get("pending"); remaining = job["remaining_reservation_nanodollars"]
            if missing:
                _require(isinstance(pending,dict) and pending.get("unknown_liability") is True
                         and pending.get("request") == missing[0] and remaining == allowance - totals[0]
                         and _integer(pending.get("upper_nanodollars"),minimum=1)
                         and pending["upper_nanodollars"] <= remaining, "Unknown liability not fully preserved")
            else:
                _require(pending is None and remaining == 0, "Settled request retains unexplained liability")
            known += totals[0]; held += remaining; unknown += len(missing)
        _require(_raw(study["ledger_path"]) == ledger_raw, "Local ledger moved during reconciliation")
        return {"schema":"mulref.parent-funding-settlement/1", "namespace":namespace,
                "protocol_sha256":study["protocol_sha256"], "block_id":block_id, "jobs":block["jobs"], "phase":block["phase"],
                "ledger_path":study["ledger_path"], "ledger_sha256":_sha(ledger_raw),
                "ledger_jobs_sha256":_sha(_encoded(job_records)), "known_spent_nanodollars":known,
                "retained_reservation_nanodollars":held, "unknown_requests":unknown, "files_sha256":evidence}

    def settle_block(self, namespace, block_id):
        """Authenticate immutable results/receipts; exact duplicate settlement never double-charges."""
        with self._transaction() as state:
            study = state["studies"][_name(namespace)]; block = study["blocks"][_name(block_id)]
            _require(block["status"] in {"claimed","settled"}, "Unclaimed block cannot settle")
            if block["status"] == "settled":
                self._local(study)
                saved = _decode(_raw(block["settlement"]["path"]))
                for path, expected in saved["files_sha256"].items():
                    _require(_sha(_raw(path)) == expected, "Settled result/receipt evidence changed")
                return False
            settlement = self._settlement(namespace, block_id, study, block)
            path = self.evidence / namespace / (block_id + ".json")
            raw = _encoded(settlement); _publish(path, raw, immutable=True)
            block.update(status="settled", settlement={"path":str(path),"sha256":_sha(raw),
                "known_spent_nanodollars":settlement["known_spent_nanodollars"],
                "retained_reservation_nanodollars":settlement["retained_reservation_nanodollars"]})
            return True
