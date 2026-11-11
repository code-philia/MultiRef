#!/usr/bin/env python3
"""Test wrapper around lr_run.py.  TEST USE ONLY.

    python3 -I -B test_A2_wrapper.py [wrapper options] -- <lr_run.py arguments>

It does what a test needs and a production run must not have: it puts the synthetic bank (test_A2_harness) in place of lr_bank, shortens the
poll intervals, simulates a low-disk condition from a file, writes a call log of the registry/ledger calls, and kills the process with
SIGKILL at a chosen point of the money path (the only deterministic way to test the crash windows).  All of it is done by monkeypatching
AFTER lr_run.prepare() verified everything, so lr_run.py itself contains no test hooks.
"""
import argparse
import importlib
import json
import os
import shutil
import signal
import sys
import time
from pathlib import Path

sys.dont_write_bytecode = True
HERE = os.path.dirname(os.path.abspath(__file__))
LR = os.path.dirname(HERE)
for path in (LR, HERE):
    if path not in sys.path:
        sys.path.insert(0, path)


def kill_self():
    os.kill(os.getpid(), signal.SIGKILL)


def main():
    argv = sys.argv[1:]
    split = argv.index("--")
    wrapper_args, runner_argv = argv[:split], argv[split + 1:]
    ap = argparse.ArgumentParser()
    ap.add_argument("--real-bank", action="store_true", help="use the real lr_bank instead of the synthetic stand-in")
    ap.add_argument("--poll", default="0.05,0.15")
    ap.add_argument("--status-interval", type=float, default=0.3)
    ap.add_argument("--disk-file", default=None, help="file holding the free bytes to report (absent file = real value)")
    ap.add_argument("--disk-step", type=float, default=0.3)
    ap.add_argument("--disk-total", type=float, default=3.0)
    ap.add_argument("--call-log", default=None)
    ap.add_argument("--kill-after-reserve", default=None)
    ap.add_argument("--kill-after-admit", default=None)
    ap.add_argument("--kill-after-claim", default=None)
    ap.add_argument("--kill-before-settle", default=None)
    ap.add_argument("--kill-after-settle", default=None)
    ap.add_argument("--refuse-admit", default=None)
    ap.add_argument("--raise-in-settle", default=None, help="raise inside settle_block for this block id (simulates an evidence mismatch)")
    ap.add_argument("--tamper-prompt-copy", default=None, help="block id: change the lane's copy of the prompt of this block's first job right after materialise_lane")
    ap.add_argument("--kill-after-evidence", default=None, help="block id: SIGKILL right after settle_block published the immutable settlement evidence, before the registry was replaced")
    ap.add_argument("--kill-before-register", default=None, help="namespace suffix: SIGKILL just before register_study of a matching namespace")
    ap.add_argument("--reserve-says", default=None, help="BLOCK:REASON  reserve_block returns (False, REASON) for this block, reserving nothing")
    opts = ap.parse_args(wrapper_args)

    harness = importlib.import_module("test_A2_harness")
    if not opts.real_bank:
        sys.modules["lr_bank"] = harness
    import lr_run
    low, high = (float(x) for x in opts.poll.split(","))
    lr_run.POLL_RANGE = (low, high)
    lr_run.STATUS_INTERVAL = opts.status_interval
    lr_run.DISK_STEP_SECONDS = opts.disk_step
    lr_run.DISK_TOTAL_SECONDS = opts.disk_total

    if opts.disk_file:
        real = shutil.disk_usage
        fake = type(real(os.getcwd()))

        def disk_usage(path):
            usage = real(path)
            try:
                free = int(open(opts.disk_file).read().strip())
            except (OSError, ValueError):
                return usage
            return fake(usage.total, usage.used, free)
        shutil.disk_usage = disk_usage

    if opts.tamper_prompt_copy:
        original_materialise = harness.materialise_lane

        def materialise_lane(study_dir, lane_root, jobs):
            original_materialise(study_dir, lane_root, jobs)
            for job in jobs:
                if job["block"] == opts.tamper_prompt_copy and job["pos"] == 0:
                    task = harness.load_bank(study_dir, verify="fast", require_plan=False)["targets_by_h16"][job["h16"]]
                    path = Path(lane_root) / task["prompt"]
                    os.chmod(path, 0o644)
                    path.write_bytes(path.read_bytes() + b"tampered\n")
        harness.materialise_lane = materialise_lane

    original_prepare = lr_run.prepare

    def prepare(args, env):
        ctx = original_prepare(args, env)
        funding, budget = ctx.campaign_funding.ParentFundingRegistry, ctx.campaign_budget.CampaignLedger
        ctx.campaign.STORAGE_WAIT_POLL_SECONDS = 0.1

        def logged(cls, name, trigger_after=None, trigger_before=None, refuse=None, raise_in=None, says=None):
            original = getattr(cls, name)

            def wrapper(self, *a, **k):
                block = a[1] if cls is funding else a[0]
                namespace = a[0] if cls is funding else None
                if opts.call_log:
                    with open(opts.call_log, "a") as stream:
                        stream.write(json.dumps({"t": time.time(), "call": name, "ns": namespace, "block": block}) + "\n")
                if trigger_before and block == trigger_before:
                    kill_self()
                if refuse and block == refuse:
                    return False, "campaign_cap_before_complete_block"
                if says and block == says[0]:
                    return False, says[1]
                if raise_in and block == raise_in:
                    raise ValueError("injected settlement failure")
                result = original(self, *a, **k)
                if trigger_after and block == trigger_after and (not isinstance(result, tuple) or result[0]):
                    kill_self()
                return result
            setattr(cls, name, wrapper)

        if opts.kill_after_evidence:
            original_publish = ctx.campaign_funding._publish

            def publish(path, raw, *, immutable=False):
                original_publish(path, raw, immutable=immutable)
                if immutable and Path(path).name == opts.kill_after_evidence + ".json" and "_orphan_resolutions" not in str(path) \
                        and "legacy" not in Path(path).name:
                    kill_self()
            ctx.campaign_funding._publish = publish
        if opts.kill_before_register:
            original_register = funding.register_study

            def register_study(self, namespace, *a, **k):
                if namespace.endswith(opts.kill_before_register):
                    kill_self()
                return original_register(self, namespace, *a, **k)
            funding.register_study = register_study
        logged(funding, "reserve_block", trigger_after=opts.kill_after_reserve,
               says=tuple(opts.reserve_says.split(":", 1)) if opts.reserve_says else None)
        logged(budget, "admit_block", trigger_after=opts.kill_after_admit, refuse=opts.refuse_admit)
        logged(funding, "claim_block", trigger_after=opts.kill_after_claim)
        logged(funding, "settle_block", trigger_before=opts.kill_before_settle, raise_in=opts.raise_in_settle, trigger_after=opts.kill_after_settle)
        return ctx

    lr_run.prepare = prepare
    sys.exit(lr_run.main(runner_argv))


if __name__ == "__main__":
    main()
