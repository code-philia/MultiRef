"""Durable campaign admissions, native request reservations and immutable claims.

All monetary arithmetic is integral nanodollars. A block reserves four complete
attempt allowances before any attempt starts. Known receipts settle at the frozen
cache-aware tariff; unknown receipts retain liability and stop further dispatch.
"""
from contextlib import contextmanager
from copy import deepcopy
import fcntl
import os
from pathlib import Path
import threading
import time

from .artifacts import read, save
from .budget import INPUT_RESERVATION, OUTPUT_RESERVATION, valid_usage

REQUEST_RESERVATION = INPUT_RESERVATION * 300 + OUTPUT_RESERVATION * 1200


def usage_cost(usage, *, cached=True):
    if not valid_usage(usage):
        raise ValueError("Missing provider usage")
    inputs, outputs = usage["prompt_tokens"], usage["completion_tokens"]
    hits = usage.get("prompt_cache_hit_tokens", 0) if cached else 0
    return (inputs - hits) * 300 + hits * 6 + outputs * 1200


class CampaignLedger:
    def __init__(self, path, *, campaign_usd=500, qualification_usd=20, attempt_usd=1.45):
        self.path = Path(path)
        self.lock_path = self.path.with_suffix(".lock")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.expected_limits = {
            "campaign_nanodollars": round(campaign_usd * 1_000_000_000),
            "qualification_nanodollars": round(qualification_usd * 1_000_000_000),
            "attempt_uncached_nanodollars": round(attempt_usd * 1_000_000_000),
        }
        if not (0 < self.expected_limits["qualification_nanodollars"] <= 20_000_000_000
                and self.expected_limits["qualification_nanodollars"]
                <= self.expected_limits["campaign_nanodollars"] <= 500_000_000_000
                and REQUEST_RESERVATION <= self.expected_limits["attempt_uncached_nanodollars"]
                <= 1_450_000_000):
            raise ValueError("Campaign limits exceed the authorized profile")
        with self.transaction() as state:
            if not state:
                state.update(schema="mulref.budget/2", limits=self.expected_limits,
                             spent_nanodollars=0, qualification_spent_nanodollars=0,
                             blocks={}, jobs={}, fault=None, sealed=False)
            if state["limits"] != self.expected_limits:
                raise ValueError("Existing campaign budget limits differ")

    @contextmanager
    def transaction(self):
        # flock also coordinates independently created ledger objects/processes.
        with self.lock_path.open("a") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            state = read(self.path) if self.path.exists() else {}
            yield state
            save(self.path, state)

    @staticmethod
    def reserved(state, phase=None):
        return sum(job["remaining_reservation_nanodollars"] for job in state["jobs"].values()
                   if phase is None or job["phase"] == phase)

    def snapshot(self):
        with self.transaction() as state:
            result = read(self.path)
            result["reserved_nanodollars"] = self.reserved(state)
            result["committed_plus_reserved_nanodollars"] = (
                state["spent_nanodollars"] + self.reserved(state))
            return result

    def admit_block(self, block_id, jobs, phase, *, generation_binding=None):
        if phase not in ("main", "qualification") or len(jobs) != 4 or len(set(jobs)) != 4:
            raise ValueError("A phase block requires four distinct jobs")
        if generation_binding is not None:
            if (not isinstance(generation_binding, dict) or generation_binding.get("schema") != "mulref.generation-binding/1"
                    or not isinstance(generation_binding.get("input_protocol"), dict)
                    or not isinstance(generation_binding.get("implementation"), dict)):
                raise ValueError("Invalid atomic generation binding")
            generation_binding = deepcopy(generation_binding)
        with self.transaction() as state:
            if state["sealed"] or state.get("sealing") or state["fault"]:
                return False, "sealed_or_faulted"
            if block_id in state["blocks"]:
                block = state["blocks"][block_id]
                if (block["jobs"] != jobs or block["phase"] != phase
                        or block.get("generation_binding") != generation_binding):
                    raise ValueError("Existing block identity differs")
                if any(state["jobs"][name].get("generation_binding") != generation_binding for name in jobs):
                    raise ValueError("Existing job input binding differs")
                return True, "already_admitted"
            if any(job in state["jobs"] for job in jobs):
                raise ValueError("A job cannot belong to two blocks")
            allocation = 4 * state["limits"]["attempt_uncached_nanodollars"]
            if state["spent_nanodollars"] + self.reserved(state) + allocation > state["limits"]["campaign_nanodollars"]:
                return False, "campaign_cap_before_complete_block"
            if phase == "qualification" and (
                    state["qualification_spent_nanodollars"] + self.reserved(state, phase) + allocation
                    > state["limits"]["qualification_nanodollars"]):
                return False, "qualification_cap_before_complete_block"
            state["blocks"][block_id] = {"jobs": jobs, "phase": phase, "admitted_at": time.time()}
            if generation_binding is not None:
                state["blocks"][block_id]["generation_binding"] = deepcopy(generation_binding)
            for job in jobs:
                state["jobs"][job] = {
                    "status": "unattempted", "phase": phase, "block": block_id,
                    "remaining_reservation_nanodollars": state["limits"]["attempt_uncached_nanodollars"],
                    "spent_nanodollars": 0, "uncached_nanodollars": 0,
                    "prompt_tokens": 0, "completion_tokens": 0, "requests": 0, "pending": None,
                }
                if generation_binding is not None:
                    state["jobs"][job]["generation_binding"] = deepcopy(generation_binding)
            return True, "admitted"

    def claim(self, job_id):
        with self.transaction() as state:
            if state["sealed"] or state.get("sealing") or state["fault"]:
                raise RuntimeError("Campaign is sealed or faulted")
            job = state["jobs"][job_id]
            if job["status"] != "unattempted":
                raise RuntimeError("Attempt already claimed; never rerun: " + job_id)
            active = [j for j in state["jobs"].values() if j["status"] == "running"]
            if len(active) >= 4:
                raise RuntimeError("All four campaign worker slots are active")
            job.update(status="running", pid=os.getpid(), started_at=time.time())

    def reserve_request(self, job_id, limits):
        with self.transaction() as state:
            job = state["jobs"][job_id]
            if state["fault"] or state["sealed"] or state.get("sealing"):
                return None, "campaign_fault_or_sealed"
            if job["status"] != "running" or job["pending"]:
                return None, "attempt_not_ready"
            checks = (
                (job["requests"] + 1, limits["requests"], "request_cap"),
                (job["prompt_tokens"] + INPUT_RESERVATION, limits["input_tokens"], "input_token_reservation_cap"),
                (job["completion_tokens"] + OUTPUT_RESERVATION, limits["output_tokens"], "output_token_reservation_cap"),
                (job["uncached_nanodollars"] + REQUEST_RESERVATION,
                 state["limits"]["attempt_uncached_nanodollars"], "attempt_uncached_reservation_cap"),
            )
            for value, maximum, reason in checks:
                if value > maximum:
                    return None, reason
            job["requests"] += 1
            job["pending"] = {"request": job["requests"], "upper_nanodollars": REQUEST_RESERVATION,
                              "reserved_at": time.time()}
            return job["requests"], None

    def settle_request(self, job_id, number, fault, usage):
        with self.transaction() as state:
            job = state["jobs"][job_id]
            if not job["pending"] or job["pending"]["request"] != number:
                raise RuntimeError("Unbalanced campaign request receipt")
            if valid_usage(usage):
                actual, conservative = usage_cost(usage), usage_cost(usage, cached=False)
                job["spent_nanodollars"] += actual
                job["uncached_nanodollars"] += conservative
                job["prompt_tokens"] += usage["prompt_tokens"]
                job["completion_tokens"] += usage["completion_tokens"]
                job["remaining_reservation_nanodollars"] -= actual
                state["spent_nanodollars"] += actual
                if job["phase"] == "qualification":
                    state["qualification_spent_nanodollars"] += actual
                job["pending"] = None
                if usage["prompt_tokens"] > INPUT_RESERVATION or usage["completion_tokens"] > OUTPUT_RESERVATION:
                    fault = {"type": "ProviderUsageExceedsReservation"}
            else:
                fault = fault or {"type": "MissingUsage"}
                job["pending"]["unknown_liability"] = True
            if fault:
                state["fault"] = {"job": job_id, "request": number, **fault}
            return state["fault"]

    def complete(self, job_id, *, result_sha256, infrastructure_error=False):
        with self.transaction() as state:
            job = state["jobs"][job_id]
            if job["status"] != "running":
                raise RuntimeError("Only a running job can complete")
            job.update(status="infrastructure_fault" if infrastructure_error else "completed",
                       result_sha256=result_sha256, finished_at=time.time())
            if not job["pending"]:
                job["remaining_reservation_nanodollars"] = 0
            if infrastructure_error and not state["fault"]:
                state["fault"] = {"type": "AttemptInfrastructureError", "job": job_id}

    def interrupt(self, job_id, error):
        with self.transaction() as state:
            job = state["jobs"][job_id]
            job.update(status="interrupted", error=str(error), finished_at=time.time())
            # A crash may have happened after upstream acceptance; no liability
            # is released and no retry is authorized by this state transition.
            state["fault"] = {"type": "InterruptedAttempt", "job": job_id}


class LedgerBudget:
    """Serial request adapter consumed by NativeForwarder."""
    def __init__(self, ledger, job_id, limits):
        self.ledger, self.job_id, self.limits = ledger, job_id, limits
        self.started = time.monotonic()
        self.condition = threading.Condition()
        self.inflight = False
        self.count = 0
        self.blocked = self.fault = self.number = None

    def admit(self):
        with self.condition:
            while self.inflight:
                self.condition.wait(.1)
            if time.monotonic() - self.started >= self.limits["seconds"]:
                self.blocked = "deadline"
                return None
            number, reason = self.ledger.reserve_request(self.job_id, self.limits)
            if reason:
                self.blocked = reason
                return None
            self.inflight, self.number = True, number
            self.count += 1
            return number, "generation"

    def finish(self, fault=None, usage=None):
        with self.condition:
            try:
                self.fault = self.ledger.settle_request(self.job_id, self.number, fault, usage)
            finally:
                self.inflight = False
                self.condition.notify_all()
