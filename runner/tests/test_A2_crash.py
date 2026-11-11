#!/usr/bin/env python3
"""Crash windows: kill -9 (SIGKILL of the runner itself, at a chosen call of the money path or at a random moment) and what a restart does.
The registry, the ledgers and the run directories are inspected after every kill and after every restart.     python3 -B test_A2_crash.py -v"""
import json
import os
import sys
import time
import unittest
from pathlib import Path

sys.dont_write_bytecode = True
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import test_A2_harness as H  # noqa: E402


def processes_naming(text):
    """pids (other than ours) whose command line mentions `text` (the stub agents / bwrap of a killed run would show up here)."""
    found = []
    for entry in os.listdir("/proc"):
        if entry.isdigit() and int(entry) != os.getpid():
            try:
                cmd = Path("/proc", entry, "cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace")
            except OSError:
                continue
            if text in cmd:
                found.append((int(entry), cmd[:120]))
    return found


class CrashTests(H.A2Case):
    def block_status(self, u, study_id, block):
        for ns, study in H.study_namespaces(H.registry_state(u.reg), study_id).items():
            if block in study["blocks"]:
                return study["blocks"][block]["status"]
        return None

    def killed_run(self, u, info, option, block, **kw):
        rp = u.runner(info, name="killed", wopts=[option, block], **kw)
        code = rp.run(120)
        self.assertEqual(code, -9, "the runner was expected to die by SIGKILL: %s" % rp.text()[-1200:])
        return rp

    def test_kill9_before_settle_is_settled_on_restart_without_rerunning_anything(self):
        u = self.universe(k=7)
        info = u.study("t_f2", targets=4, lanes=1)
        study = Path(info["study"])
        self.killed_run(u, info, "--kill-before-settle", "b0002")
        self.assertEqual(self.block_status(u, "t_f2", "b0001"), "settled")
        self.assertEqual(self.block_status(u, "t_f2", "b0002"), "claimed")
        self.assertEqual(H.unsettled_count(u.reg), 1)
        root = H.lane_roots(study)["0"]
        ledger = H.ledger_of(root)
        self.assertTrue(all(ledger["jobs"][j["job"]]["status"] == "completed" for j in info["jobs"] if j["block"] in ("b0001", "b0002")))
        results = {n: H.fsha(root / "runs" / n / "result.json") for n in ledger["jobs"]}
        rp = u.runner(info, name="restart")
        self.assertEqual(rp.run(180), 0, rp.text()[-2000:])
        self.assertIn("settled on resume (F2)", rp.text())
        facts = H.audit_study(info, u.reg, u.provider)
        self.assertEqual(facts["blocks_settled"], 4)
        root = H.lane_roots(study)["0"]
        for name, digest in results.items():
            self.assertEqual(H.fsha(root / "runs" / name / "result.json"), digest, "a finished attempt was touched by the restart")
        events = H.read_events(study)
        self.assertEqual([e["block"] for e in events if e["event"] == "block_settled_on_resume"], ["b0002"])
        self.assertEqual(sum(1 for e in events if e["event"] == "block_settled"), 3)      # b0001 (run 1), b0003 and b0004 (run 2)
        self.assertEqual(u.provider.stats()["requests"], 16, "exactly one request per job: nothing was replayed")

    def test_kill9_inside_settle_after_the_evidence_was_written_settles_again_on_restart(self):
        u = self.universe(k=7)
        info = u.study("t_evidence", targets=4, lanes=1)
        rp = u.runner(info, name="killed", wopts=["--kill-after-evidence", "b0002"])
        self.assertEqual(rp.run(120), -9, rp.text()[-1200:])
        self.assertEqual(self.block_status(u, "t_evidence", "b0002"), "claimed", "the registry was not replaced yet")
        evidence = Path(u.reg["registry"] + ".evidence") / "temporal_lr_t_evidence_lane0" / "b0002.json"
        self.assertTrue(evidence.is_file(), "the immutable settlement evidence exists")
        digest = H.fsha(evidence)
        rp2 = u.runner(info, name="restart")
        self.assertEqual(rp2.run(180), 0, rp2.text()[-1500:])
        self.assertIn("settled on resume (F2)", rp2.text())
        self.assertEqual(H.fsha(evidence), digest, "the same bytes were published again")
        H.audit_study(info, u.reg, u.provider)

    def test_kill9_after_a_faulted_block_settled_rotates_to_a_fresh_lane_on_restart(self):
        u = self.universe(k=7)
        info = u.study("t_rot", targets=6, lanes=1, packet_extra={(1, "u3"): "[[STUB:FAULT_NO_SYSTEM]]"})
        study = Path(info["study"])
        rp = u.runner(info, name="killed", wopts=["--kill-after-settle", "b0002"])
        self.assertEqual(rp.run(120), -9, rp.text()[-1200:])
        self.assertEqual(self.block_status(u, "t_rot", "b0002"), "settled")
        self.assertEqual(sorted(H.lane_roots(study)), ["0"], "the fresh lane was not created yet")
        self.assertTrue(H.ledger_of(H.lane_roots(study)["0"])["fault"])
        rp2 = u.runner(info, name="restart")
        self.assertEqual(rp2.run(180), 0, rp2.text()[-1500:])
        self.assertEqual(sorted(H.lane_roots(study)), ["0", "0_g1"])
        facts = H.audit_study(info, u.reg, u.provider)
        self.assertEqual(facts["blocks_settled"], 6)
        spaces = H.study_namespaces(H.registry_state(u.reg), "t_rot")
        self.assertEqual(sorted(spaces["temporal_lr_t_rot_lane0_g1"]["blocks"]), ["b0003", "b0004", "b0005", "b0006"])

    def test_settle_failure_leaves_a_recoverable_f2_block(self):
        u = self.universe(k=7)
        info = u.study("t_settlefail", targets=4, lanes=1)
        rp = u.runner(info, name="fail", wopts=["--raise-in-settle", "b0002"])
        self.assertEqual(rp.run(120), 20, rp.text()[-1500:])
        hold = json.loads((Path(info["study"]) / "HOLD.json").read_text())["holds"][0]
        self.assertEqual((hold["reason"], hold["block"], hold["phase"]), ("unexpected_ValueError", "b0002", "settle"))
        self.assertEqual(self.block_status(u, "t_settlefail", "b0002"), "claimed")
        rp2 = u.runner(info, name="restart")
        self.assertEqual(rp2.run(180), 0, rp2.text()[-1500:])
        self.assertIn("settled on resume (F2)", rp2.text())
        H.audit_study(info, u.reg, u.provider)

    def test_kill9_in_the_reserve_admit_claim_windows_leaves_holds_and_a_restart_changes_nothing(self):
        for option, expected_registry, ledger_has_block in (("--kill-after-reserve", "reserved", False),
                                                            ("--kill-after-admit", "reserved", True),
                                                            ("--kill-after-claim", "claimed", True)):
            with self.subTest(window=option):
                u = self.universe(k=7)
                info = u.study("t_win", targets=4, lanes=1)
                study = Path(info["study"])
                self.killed_run(u, info, option, "b0002")
                self.assertEqual(self.block_status(u, "t_win", "b0001"), "settled")
                self.assertEqual(self.block_status(u, "t_win", "b0002"), expected_registry)
                root = H.lane_roots(study)["0"]
                ledger = H.ledger_of(root)
                self.assertEqual("b0002" in ledger["blocks"], ledger_has_block)
                self.assertFalse(any((root / "runs" / j["job"]).exists() for j in info["jobs"] if j["block"] == "b0002"))
                before, ledger_before = u.registry_sha(), H.fsha(root / "campaign_budget.json")
                rp = u.runner(info, name="restart")
                self.assertEqual(rp.run(120), 20, rp.text()[-1500:])
                hold = json.loads((study / "HOLD.json").read_text())["holds"][0]
                self.assertEqual((hold["reason"], hold["block"]), ("unresolved_block", "b0002"))
                self.assertEqual(u.registry_sha(), before, "the restart wrote to the registry")
                self.assertEqual(H.fsha(root / "campaign_budget.json"), ledger_before)
                self.assertEqual(H.unsettled_count(u.reg), 1)
                self.assertEqual(json.loads((study / "lanes/0/controller/state/state.json").read_text())["status"], "stopped_for_review")

    def test_kill9_mid_attempt_leaves_no_process_and_a_hold(self):
        u = self.universe(k=7)
        info = u.study("t_mid", targets=6, lanes=2, prompt_extra="[[STUB:SLEEP=6]]", funding_extra={"canary_first_block": False})
        study = Path(info["study"])
        rp = u.runner(info, name="victim").start()
        H.wait_until(lambda: any(p.name == "events.jsonl" for p in study.rglob("events.jsonl")), 60, what="attempts running")
        time.sleep(0.5)
        rp.kill9()
        time.sleep(3.0)
        stray = processes_naming(str(u.root))
        for pid, _ in stray:
            try:
                os.kill(pid, 9)
            except OSError:
                pass
        self.assertEqual(stray, [], "processes survived the kill -9 of the runner (bwrap --die-with-parent should end them)")
        blocks = {b: self.block_status(u, "t_mid", b) for b in ("b0001", "b0002", "b0003", "b0004")}
        self.assertEqual(sorted(v for v in blocks.values() if v), ["claimed", "claimed"], blocks)
        statuses = set()
        for root in H.lane_roots(study).values():
            statuses |= {j["status"] for j in H.ledger_of(root)["jobs"].values()}
        self.assertEqual(statuses, {"running"})
        before = u.registry_sha()
        rp2 = u.runner(info, name="restart")
        self.assertEqual(rp2.run(120), 20, rp2.text()[-1500:])
        holds = json.loads((study / "HOLD.json").read_text())["holds"]
        self.assertEqual(sorted(h["lane"] for h in holds), [0, 1])
        self.assertTrue(all(h["reason"] == "unresolved_block" for h in holds))
        self.assertEqual(u.registry_sha(), before)
        self.assertEqual(H.unsettled_count(u.reg), 2)
        self.assertEqual(sum(1 for _ in H.read_events(study) if _["event"] == "block_settled"), 0)

    def test_kill9_before_registration_resumes_cleanly(self):
        u = self.universe(k=7)
        info = u.study("t_prereg", targets=4, lanes=1)
        study = Path(info["study"])
        rp = u.runner(info, name="killed", wopts=["--kill-before-register", "_lane0"])
        self.assertEqual(rp.run(120), -9, rp.text()[-1200:])
        root = H.lane_roots(study)["0"]
        self.assertTrue((root / "protocol.json").is_file() and (root / "campaign_budget.json").is_file())
        self.assertEqual(H.study_namespaces(H.registry_state(u.reg), "t_prereg"), {})
        rp2 = u.runner(info, name="restart")
        self.assertEqual(rp2.run(180), 0, rp2.text()[-1500:])
        facts = H.audit_study(info, u.reg, u.provider)
        self.assertEqual(facts["blocks_settled"], 4)


if __name__ == "__main__":
    unittest.main(verbosity=2)
