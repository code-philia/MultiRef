#!/usr/bin/env python3
"""Run every test module of this folder in its own process and print the counts.

    MULREF_TEST_ROOT=<empty scratch folder> python3 -I -B tests/run_all.py [test_module ...]

The tests are offline: a stub agent in the real bubblewrap sandbox, a fake provider on 127.0.0.1, scratch registries.  Tests that need the
pinned OpenCode, rg and bwrap binaries (MULREF_RUNTIME_BIN, see README.md) are skipped when those are absent.  Exit code 0 = all passed.
"""
import os
import re
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
MODULES = ["test_paths", "test_A1_bank", "test_A1_check", "test_A1_execute", "test_A2_basic", "test_A2_crash", "test_A2_flow",
           "test_A2_realbank", "test_B_collect", "test_B_eval", "test_e2e"]


def main(argv):
    if not os.environ.get("MULREF_TEST_ROOT"):
        print("MULREF_TEST_ROOT is not set: point it at an empty scratch folder (not below /tmp).")
        return 2
    total = {"ran": 0, "skipped": 0, "failed": 0}
    bad = 0
    for name in argv or MODULES:
        started = time.time()
        done = subprocess.run([sys.executable, "-I", "-B", os.path.join(HERE, name + ".py")], capture_output=True, text=True)
        ran = re.search(r"^Ran (\d+) tests? in", done.stderr, re.M)
        verdict = re.search(r"^(OK|FAILED)(?: \((.*)\))?$", done.stderr, re.M)
        count = int(ran.group(1)) if ran else 0
        detail = verdict.group(2) or "" if verdict else ""
        skipped = int(re.search(r"skipped=(\d+)", detail).group(1)) if "skipped=" in detail else 0
        failed = sum(int(n) for n in re.findall(r"(?:failures|errors)=(\d+)", detail))
        total["ran"] += count
        total["skipped"] += skipped
        total["failed"] += failed
        ok = done.returncode == 0 and verdict is not None and verdict.group(1) == "OK"
        bad += 0 if ok else 1
        print("%-18s %s  ran %3d  skipped %2d  failed %d  (%.0f s)" % (name, "ok    " if ok else "FAILED", count, skipped, failed, time.time() - started))
        if not ok:
            print(done.stderr[-3000:] if verdict else (done.stderr + done.stdout)[-3000:])
    print("total: ran %(ran)d, skipped %(skipped)d, failed %(failed)d; modules failed: " % total + str(bad))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
