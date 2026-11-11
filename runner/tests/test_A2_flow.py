#!/usr/bin/env python3
"""Scenarios of the lane loop on the fake tree (real registry/ledger classes, unchanged _execute, stub agent, fake provider):
happy path and call order, packing and filler for N = 2..6, K exhausted -> wait, leave-slots rule, foreign block holds the slot, stop-loss,
lane cap, registry cap, faulted attempt -> fresh lane, fault breaker, exception after claim -> HOLD, STOP file / SIGTERM, disk guard,
two studies sharing one registry, a second runner on the same study.        python3 -B test_A2_flow.py -v"""
import json
import os
import signal
import sys
import time
import unittest
from pathlib import Path

sys.dont_write_bytecode = True
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import test_A2_harness as H  # noqa: E402

BIG = "[[PROV:TOKENS=900000,16000]]"          # 289,200,000 nanodollars (USD 0.2892) per attempt, 1.1568 per block


def status_of(study):
    try:
        return json.loads((Path(study) / "status.json").read_text())
    except (OSError, ValueError):
        return None


def lane_states(study):
    status = status_of(study)
    return {} if not status else {row["lane"]: row["state"] for row in status["lanes"]}


class FlowTests(H.A2Case):
    # ------------------------------------------------------------------------------------------------------------ helpers
    def run_to_end(self, u, info, timeout=300, **kwargs):
        rp = u.runner(info, **kwargs)
        monitor = H.RegistryMonitor(u.reg)
        monitor.start()
        try:
            code = rp.run(timeout)
        finally:
            monitor.finish()
        return rp, code, monitor

    def assertSettled(self, u, info, rp, code, expected_code=0, **audit):
        self.assertEqual(code, expected_code, rp.text()[-2500:])
        return H.audit_study(info, u.reg, u.provider, **audit)

    # ------------------------------------------------------------------------------------------------------------ happy path
    def test_happy_path_call_order_layout_and_resume(self):
        u = self.universe(k=7)
        info = u.study("t_happy", targets=8, n_arms=4, lanes=3)
        log = Path(info["study"]).parent / "calls.jsonl"
        rp, code, monitor = self.run_to_end(u, info, wopts=["--call-log", str(log)])
        facts = self.assertSettled(u, info, rp, code)
        self.assertEqual(facts["blocks_settled"], 8)
        self.assertEqual(facts["jobs_seen"], 32)
        self.assertEqual(facts["known_nano"], u.provider.stats()["total_cost_nano"])
        self.assertEqual(facts["ledger_requests"], u.provider.stats()["requests"], "every request the provider saw is in a ledger, once")
        self.assertEqual(facts["retained_nano"], 0)
        self.assertEqual(monitor.violations, [])
        self.assertLessEqual(monitor.max_unsettled, 3)
        # same calls in the same order as run_campaign, once per block
        rows = [json.loads(line) for line in log.read_text().splitlines()]
        by_block = {}
        for row in rows:
            by_block.setdefault(row["block"], []).append(row)
        self.assertEqual(len(by_block), 8)
        for block, items in by_block.items():
            self.assertEqual([i["call"] for i in sorted(items, key=lambda i: i["t"])], ["reserve_block", "admit_block", "claim_block", "settle_block"], block)
        # state files
        study = Path(info["study"])
        status = json.loads((study / "status.json").read_text())
        self.assertEqual(status["state"], "finished")
        self.assertEqual(status["counts"]["blocks_settled"], 8)
        self.assertEqual(status["counts"]["jobs_by_status"], {"completed": 32})
        self.assertNoPassFail(status)
        events = H.read_events(study)
        self.assertEqual(sum(1 for e in events if e["event"] == "block_settled"), 8)
        for e in events:
            self.assertNoPassFail(e)
        state = H.registry_state(u.reg)
        for ns, funded in H.study_namespaces(state, "t_happy").items():
            root = H.lane_roots(study)[ns.rsplit("_lane", 1)[1]]
            proto = (root / "protocol.json").read_bytes()
            self.assertEqual(funded["protocol_sha256"], H.sha(proto))
            self.assertEqual((root / "protocol.sha256").read_text().strip(), H.sha(proto))
            self.assertEqual(funded["ledger_path"], str(root / "campaign_budget.json"))
            self.assertTrue((root / "dispatch.lock").is_file() and (root / "campaign_budget.lock").is_file())
        # a second run is a no-op: nothing reserved, registry byte-identical
        before = u.registry_sha()
        rp2, code2, _ = self.run_to_end(u, info, name="again")
        self.assertEqual(code2, 0, rp2.text()[-1500:])
        self.assertEqual(u.registry_sha(), before)
        self.assertEqual(sum(1 for e in H.read_events(study) if e["event"] == "lane_open"), 3)       # only the first run opened lanes
        rp3 = u.runner(info, name="status", cli=["--status"], registry_args=False)
        self.assertEqual(rp3.run(60), 0)
        self.assertEqual(json.loads(rp3.text())["jobs_by_status"], {"completed": 32})

    # ------------------------------------------------------------------------------------------------------------ packing and filler
    def test_packing_and_filler_for_n_2_to_6(self):
        expected = {2: (12, 2), 3: (16, 1), 4: (20, 0), 5: (28, 3), 6: (32, 2)}      # targets = 5: (jobs, filler)
        for n, (jobs, filler) in expected.items():
            with self.subTest(n_arms=n):
                u = self.universe(k=7)
                info = u.study("t_pack%d" % n, targets=5, n_arms=n, lanes=2)
                self.assertEqual((len(info["jobs"]), info["filler"]), (jobs, filler))
                rp, code, monitor = self.run_to_end(u, info)
                facts = self.assertSettled(u, info, rp, code)
                self.assertEqual(facts["blocks_settled"], jobs // 4)
                self.assertEqual(facts["jobs_seen"], jobs)
                targets_in_block = {}
                for job in info["jobs"]:
                    targets_in_block.setdefault(job["block"], set()).add(job["target"])
                if n != 4:
                    self.assertTrue(any(len(t) > 1 for t in targets_in_block.values()), "no block spans two targets for N=%d" % n)
                kinds = [job["kind"] for job in info["jobs"]]
                self.assertEqual(kinds.count("filler"), filler)
                events = [e for e in H.read_events(info["study"]) if e["event"] == "block_settled"]
                self.assertEqual(len(events), jobs // 4)
                for e in events:
                    self.assertEqual(len(e["statuses"]), 4)

    # ------------------------------------------------------------------------------------------------------------ K exhausted / leave slots
    def test_k_exhausted_lanes_wait_and_registry_never_exceeds_k(self):
        u = self.universe(k=2)
        info = u.study("t_k2", targets=8, lanes=4, prompt_extra="[[STUB:SLEEP=0.8]]")
        rp = u.runner(info)
        monitor = H.RegistryMonitor(u.reg)
        monitor.start()
        rp.start()
        seen_waiting = False
        while rp.proc.poll() is None:
            seen_waiting |= "waiting_slot" in lane_states(info["study"]).values()
            time.sleep(0.05)
        rp.wait(10)
        monitor.finish()
        self.assertTrue(seen_waiting, "no lane was ever seen waiting for a slot")
        facts = self.assertSettled(u, info, rp, rp.proc.returncode)
        self.assertEqual(monitor.violations, [])
        self.assertEqual(monitor.max_unsettled, 2)
        self.assertEqual(facts["blocks_settled"], 8)

    def test_leave_slots_for_legacy_are_never_taken(self):
        u = self.universe(k=3)
        info = u.study("t_leave", targets=8, lanes=4, leave_slots=1, prompt_extra="[[STUB:SLEEP=0.6]]")
        rp, code, monitor = self.run_to_end(u, info)
        self.assertSettled(u, info, rp, code)
        self.assertEqual(monitor.violations, [])
        self.assertEqual(monitor.max_unsettled, 2, "lean blocks may use K - leave = 2 slots, no more")

    def test_foreign_block_holds_the_only_slot_nothing_is_reserved_while_waiting(self):
        from runtime_core.runtime.campaign_budget import CampaignLedger
        u = self.universe(k=1)
        registry = H.open_registry(u.reg)
        ledger = CampaignLedger(u.root / "foreign/frozen/campaign_budget.json", campaign_usd=23, qualification_usd=20, attempt_usd=1.45)
        registry.register_study("foreign_legacy_ns", H.sha("foreign"), ledger.path)
        names = ["fj%d" % i for i in range(4)]
        self.assertEqual(registry.reserve_block("foreign_legacy_ns", "fb1", names, "main", wires={n: "chat" for n in names}), (True, "reserved"))
        info = u.study("t_foreign", targets=4, lanes=2, funding_extra={"canary_first_block": False})
        rp = u.runner(info)
        rp.start()
        H.wait_until(lambda: set(lane_states(info["study"]).values()) == {"waiting_slot"}, 60, what="both lanes waiting for a slot")
        time.sleep(1.0)
        state = H.registry_state(u.reg)
        mine = H.study_namespaces(state, "t_foreign")
        self.assertTrue(all(not v["blocks"] for v in mine.values()), "a lean block was reserved although K was exhausted")
        self.assertEqual(H.unsettled_count(u.reg), 1)
        (Path(info["study"]) / "STOP").write_text("")
        code = rp.wait(60)
        self.assertEqual(code, 10, rp.text()[-1500:])
        self.assertEqual(json.loads((Path(info["study"]) / "status.json").read_text())["stop_reason"], "STOP file")
        self.assertEqual(H.unsettled_count(u.reg), 1)

    # ------------------------------------------------------------------------------------------------------------ stop-loss, caps
    def test_stop_loss_waits_for_in_flight_reservations_then_completes(self):
        u = self.universe(k=7)
        info = u.study("t_slwait", targets=6, lanes=3, study_max_usd=12.0, prompt_extra="[[STUB:SLEEP=0.6]]")
        exposure = H.LedgerExposureMonitor(info["study"])
        exposure.start()
        rp, code, monitor = self.run_to_end(u, info)
        exposure.finish()
        self.assertSettled(u, info, rp, code)
        # the exposure the stop-loss bounds (spend + reservations of the lane ledgers) never exceeded study_max_usd, and two blocks did overlap
        self.assertLessEqual(exposure.max_exposure, 12_000_000_000)
        self.assertGreaterEqual(exposure.max_exposure, 2 * 4 * H.ALLOWANCE)
        self.assertLessEqual(monitor.max_unsettled, 3, "the registry holds a finished block for a few ms until settle_block ran")
        self.assertEqual(monitor.violations, [])

    # ------------------------------------------------------------------------------------------------------------ canary
    def test_canary_first_block_runs_alone_then_the_other_lanes_start(self):
        u = self.universe(k=7)
        info = u.study("t_canary", targets=6, lanes=3, prompt_extra="[[STUB:SLEEP=0.6]]")
        rp, code, _ = self.run_to_end(u, info)
        self.assertSettled(u, info, rp, code)
        kinds = [(e["event"], e.get("lane")) for e in H.read_events(info["study"]) if e["event"] in ("block_start", "block_settled", "canary_passed")]
        self.assertEqual(kinds[0], ("block_start", 0))
        self.assertEqual(kinds[1], ("block_settled", 0))
        self.assertEqual(kinds[2], ("canary_passed", 0))
        self.assertEqual({lane for kind, lane in kinds[3:6] if kind == "block_start"}, {0, 1, 2}, "all lanes started after the canary")
        self.assertIn("canary: lane 0 runs the first block alone", rp.text())

    def test_canary_fault_costs_one_block_and_no_other_lane_ever_starts(self):
        u = self.universe(k=7)
        info = u.study("t_canaryf", targets=8, lanes=4, packet_extra={(0, "u3"): "[[PROV:NOUSAGE]]"})
        rp, code, _ = self.run_to_end(u, info)
        self.assertEqual(code, 10, rp.text()[-1500:])
        facts = H.audit_study(info, u.reg, u.provider, unrun_ok=999)
        self.assertEqual(facts["blocks_settled"], 1, "only the canary block was ever reserved")
        self.assertEqual(facts["retained_nano"], 1_450_000_000, "one attempt lost its usage: USD 1.45 retained, not 28 x 1.45")
        status = json.loads((Path(info["study"]) / "status.json").read_text())
        self.assertIn("canary block b0001 did not end clean", status["stop_reason"])
        self.assertEqual(sum(1 for e in H.read_events(info["study"]) if e["event"] == "block_start"), 1)
        self.assertEqual(sum(1 for lane in status["lanes"] if lane["state"] == "waiting_canary"), 0)
        # a restart has no clean block yet: the canary runs again (lane 0, fresh generation) and, being clean now, releases the others
        rp2, code2, _ = self.run_to_end(u, info, name="restart")
        facts = self.assertSettled(u, info, rp2, code2)
        self.assertEqual(facts["blocks_settled"], 8)
        self.assertIn("canary: lane 0 runs the first block alone", rp2.text())

    def test_canary_can_be_switched_off_in_the_registered_plan(self):
        u = self.universe(k=7)
        info = u.study("t_nocanary", targets=6, lanes=3, prompt_extra="[[STUB:SLEEP=0.8]]", funding_extra={"canary_first_block": False})
        rp, code, _ = self.run_to_end(u, info)
        self.assertSettled(u, info, rp, code)
        events = [e["event"] for e in H.read_events(info["study"]) if e["event"] in ("block_start", "block_settled")]
        self.assertEqual(events[:3], ["block_start"] * 3, "all three lanes started their first block at once")
        self.assertNotIn("canary: lane", rp.text())
        self.assertNotIn("canary_passed", {e["event"] for e in H.read_events(info["study"])})

    def test_stop_loss_stops_the_study_when_spend_plus_one_block_exceeds_the_maximum(self):
        u = self.universe(k=7)
        info = u.study("t_stoploss", targets=6, lanes=1, study_max_usd=8.0, prompt_extra=BIG)
        rp, code, monitor = self.run_to_end(u, info)
        self.assertEqual(code, 10, rp.text()[-1500:])
        facts = H.audit_study(info, u.reg, u.provider, expect_all_settled=True, unrun_ok=999)
        self.assertEqual(facts["blocks_settled"], 2)             # 0 + 5.80 <= 8, 1.1568 + 5.80 <= 8, 2.3136 + 5.80 > 8
        self.assertEqual(facts["blocks_unsettled"], 0)
        self.assertEqual(facts["known_nano"], 2 * 4 * 289_200_000)
        self.assertEqual(facts["known_nano"], u.provider.stats()["total_cost_nano"])
        status = json.loads((Path(info["study"]) / "status.json").read_text())
        self.assertIn("stop-loss", status["stop_reason"])
        self.assertEqual(status["counts"]["holds"], 0)
        self.assertEqual(H.unsettled_count(u.reg), 0)

    def test_lane_cap_stops_a_lane_before_anything_is_reserved(self):
        u = self.universe(k=7)
        info = u.study("t_lanecap", targets=8, lanes=2, lane_cap_usd=6.0, prompt_extra=BIG)
        rp, code, monitor = self.run_to_end(u, info)
        self.assertEqual(code, 10, rp.text()[-1500:])
        facts = H.audit_study(info, u.reg, u.provider, unrun_ok=999)
        self.assertEqual(facts["blocks_settled"], 2, "one block per lane: 1.1568 spent + 5.80 > the lane cap 6.00")
        self.assertEqual(facts["blocks_unsettled"], 0, "no R0 orphan: the cap was tested before reserve_block")
        stops = [e for e in H.read_events(info["study"]) if e["event"] == "lane_stop"]
        self.assertEqual(sorted(e["reason"] for e in stops), ["lane_cap", "lane_cap"])
        self.assertEqual(set(lane_states(info["study"]).values()), {"stopped_lane_cap"})
        self.assertFalse((Path(info["study"]) / "HOLD.json").exists())

    def test_registry_cap_and_unknown_refusal(self):
        u = self.universe(k=7)
        info = u.study("t_regcap", targets=4, lanes=1)
        rp, code, _ = self.run_to_end(u, info, wopts=["--reserve-says", "b0002:campaign_cap_before_complete_block"])
        self.assertEqual(code, 10, rp.text()[-1500:])
        self.assertEqual(set(lane_states(info["study"]).values()), {"stopped_registry_cap"})
        self.assertEqual(H.unsettled_count(u.reg), 0)
        u2 = self.universe(k=7)
        info2 = u2.study("t_regother", targets=4, lanes=1)
        rp2, code2, _ = self.run_to_end(u2, info2, wopts=["--reserve-says", "b0002:already_reserved_no_dispatch_authorization"])
        self.assertEqual(code2, 20, rp2.text()[-1500:])
        hold = json.loads((Path(info2["study"]) / "HOLD.json").read_text())["holds"][0]
        self.assertEqual((hold["reason"], hold["block"], hold["phase"]), ("reserve_refused", "b0002", "reserve"))
        self.assertEqual(H.unsettled_count(u2.reg), 0)

    # ------------------------------------------------------------------------------------------------------------ faults
    def test_faulted_attempt_closes_the_lane_and_a_fresh_lane_takes_over(self):
        u = self.universe(k=7)
        info = u.study("t_fault", targets=6, lanes=1, packet_extra={(1, "u3"): "[[STUB:FAULT_NO_SYSTEM]]"})
        rp, code, monitor = self.run_to_end(u, info)
        facts = self.assertSettled(u, info, rp, code)
        study = Path(info["study"])
        self.assertEqual(facts["blocks_settled"], 6)
        self.assertEqual(sorted(facts["namespaces"]), ["temporal_lr_t_fault_lane0", "temporal_lr_t_fault_lane0_g1"])
        state = H.registry_state(u.reg)
        spaces = H.study_namespaces(state, "t_fault")
        self.assertEqual(sorted(spaces["temporal_lr_t_fault_lane0"]["blocks"]), ["b0001", "b0002"])
        self.assertEqual(sorted(spaces["temporal_lr_t_fault_lane0_g1"]["blocks"]), ["b0003", "b0004", "b0005", "b0006"])
        roots = H.lane_roots(study)
        self.assertEqual(sorted(roots), ["0", "0_g1"])
        self.assertTrue(H.ledger_of(roots["0"])["fault"])
        self.assertFalse(H.ledger_of(roots["0_g1"])["fault"])
        jobs = H.ledger_of(roots["0"])["jobs"]
        faulted = [n for n, j in jobs.items() if j["status"] == "infrastructure_fault"]
        self.assertEqual(len(faulted), 1)
        self.assertTrue(faulted[0].endswith("_u3_r0"))
        events = H.read_events(study)
        self.assertEqual(sum(1 for e in events if e["event"] == "lane_rotate"), 1)
        settled = {e["block"]: e for e in events if e["event"] == "block_settled"}
        self.assertEqual(settled["b0002"]["faulted_jobs"], faulted)
        status = json.loads((study / "status.json").read_text())
        self.assertEqual(status["counts"]["faulted_blocks"], 1)
        self.assertEqual(facts["retained_nano"], 0, "the stub fault has known usage: nothing is retained")
        self.assertEqual(facts["known_nano"], u.provider.stats()["total_cost_nano"])

    def test_a_fault_in_the_last_block_of_a_lane_opens_no_fresh_lane(self):
        u = self.universe(k=7)
        info = u.study("t_lastfault", targets=4, lanes=1, packet_extra={(3, "u3"): "[[STUB:FAULT_NO_SYSTEM]]"})
        rp, code, _ = self.run_to_end(u, info)
        facts = self.assertSettled(u, info, rp, code)
        self.assertEqual(facts["blocks_settled"], 4)
        self.assertEqual(sorted(H.lane_roots(info["study"])), ["0"])
        self.assertEqual(sum(1 for e in H.read_events(info["study"]) if e["event"] == "lane_rotate"), 0)
        self.assertEqual(json.loads((Path(info["study"]) / "status.json").read_text())["counts"]["faulted_blocks"], 1)

    def test_provider_fault_without_usage_retains_the_full_liability(self):
        u = self.universe(k=7)
        info = u.study("t_nousage", targets=4, lanes=1, packet_extra={(1, "u3"): "[[PROV:NOUSAGE]]"})
        rp, code, _ = self.run_to_end(u, info)
        facts = self.assertSettled(u, info, rp, code)
        self.assertEqual(facts["retained_nano"], 1_450_000_000, "unknown usage keeps the whole attempt allowance as retained liability")
        self.assertEqual(facts["known_nano"], u.provider.stats()["total_cost_nano"])
        self.assertEqual(sorted(facts["namespaces"]), ["temporal_lr_t_nousage_lane0", "temporal_lr_t_nousage_lane0_g1"])

    def test_fault_breaker_stops_the_study_after_consecutive_faulted_blocks(self):
        u = self.universe(k=7)
        faults = {(i, "u3"): "[[STUB:FAULT_NO_SYSTEM]]" for i in (1, 2, 3)}
        info = u.study("t_breaker", targets=8, lanes=1, packet_extra=faults, funding_extra={"max_consecutive_fault_blocks": 2})
        rp, code, _ = self.run_to_end(u, info)
        self.assertEqual(code, 10, rp.text()[-1500:])
        facts = H.audit_study(info, u.reg, u.provider, unrun_ok=999)
        self.assertEqual(facts["blocks_settled"], 3)             # b0001 clean, b0002 and b0003 faulted: the second consecutive one trips it
        status = json.loads((Path(info["study"]) / "status.json").read_text())
        self.assertIn("fault breaker", status["stop_reason"])
        self.assertEqual(H.unsettled_count(u.reg), 0)

    def test_exception_after_claim_holds_the_lane_and_the_others_continue(self):
        u = self.universe(k=7)
        info = u.study("t_hold", targets=8, lanes=2, faults={(2, "none"): "bad_manifest_sha"})     # target 2 = block b0003 = lane 0
        rp, code, monitor = self.run_to_end(u, info)
        self.assertEqual(code, 20, rp.text()[-2500:])
        study = Path(info["study"])
        holds = json.loads((study / "HOLD.json").read_text())["holds"]
        self.assertEqual(len(holds), 1)
        self.assertEqual((holds[0]["lane"], holds[0]["block"], holds[0]["reason"]), (0, "b0003", "block_not_final"))
        self.assertIn("interrupted", holds[0]["detail"])
        state = H.registry_state(u.reg)
        spaces = H.study_namespaces(state, "t_hold")
        self.assertEqual(spaces["temporal_lr_t_hold_lane0"]["blocks"]["b0003"]["status"], "claimed")
        self.assertEqual(sorted(spaces["temporal_lr_t_hold_lane0"]["blocks"]), ["b0001", "b0003"])
        self.assertEqual(sorted(b for b, v in spaces["temporal_lr_t_hold_lane1"]["blocks"].items() if v["status"] == "settled"),
                         ["b0002", "b0004", "b0006", "b0008"])
        self.assertEqual(H.unsettled_count(u.reg), 1)
        self.assertEqual(json.loads((study / "lanes/0/controller/state/state.json").read_text())["status"], "stopped_for_review")
        self.assertEqual(lane_states(study), {0: "hold", 1: "done"})
        ledger = H.ledger_of(H.lane_roots(study)["0"])
        self.assertIn("interrupted", {j["status"] for j in ledger["jobs"].values()})
        # a restart changes nothing: the lane stays held, nothing new is reserved, the registry is byte-identical
        before, ledger_before = u.registry_sha(), H.fsha(H.lane_roots(study)["0"] / "campaign_budget.json")
        rp2, code2, _ = self.run_to_end(u, info, name="restart")
        self.assertEqual(code2, 20, rp2.text()[-1500:])
        self.assertEqual(u.registry_sha(), before)
        self.assertEqual(H.fsha(H.lane_roots(study)["0"] / "campaign_budget.json"), ledger_before)
        self.assertEqual(json.loads((study / "HOLD.json").read_text())["holds"][0]["reason"], "unresolved_block")
        facts = H.audit_study(info, u.reg, u.provider, expect_all_settled=False)
        self.assertEqual(facts["blocks_unsettled"], 1)

    def test_inconsistent_task_is_caught_before_anything_is_reserved(self):
        u = self.universe(k=7)
        info = u.study("t_prep", targets=6, lanes=1, faults={(2, "none"): "bad_inventory"})
        rp, code, _ = self.run_to_end(u, info)
        self.assertEqual(code, 20, rp.text()[-1500:])
        hold = json.loads((Path(info["study"]) / "HOLD.json").read_text())["holds"][0]
        self.assertEqual((hold["reason"], hold["block"], hold["phase"]), ("source_blob_missing", "b0003", "prepare"))
        spaces = H.study_namespaces(H.registry_state(u.reg), "t_prep")
        self.assertEqual(sorted(spaces["temporal_lr_t_prep_lane0"]["blocks"]), ["b0001", "b0002"])
        self.assertEqual(H.unsettled_count(u.reg), 0, "nothing was reserved for the inconsistent block")

    def test_prompt_mismatch_is_settled_then_holds_the_lane_and_stops_the_study(self):
        u = self.universe(k=7)
        info = u.study("t_drift", targets=8, lanes=2, prompt_extra="[[STUB:SLEEP=0.4]]")
        study = Path(info["study"])
        faults = study / "test_faults.json"
        victim = next(j["job"] for j in info["jobs"] if j["block"] == "b0002" and j["arm"] == "u3")
        faults.write_text(json.dumps({victim: "prompt_drift"}))
        rp, code, _ = self.run_to_end(u, info)
        self.assertEqual(code, 20, rp.text()[-2000:])
        holds = json.loads((study / "HOLD.json").read_text())["holds"]
        self.assertEqual([(h["lane"], h["block"], h["reason"]) for h in holds], [(1, "b0002", "attempt_check_failed")])
        self.assertIn("prompt.txt differs", holds[0]["detail"])
        status = json.loads((study / "status.json").read_text())
        self.assertIn("attempt check failed in b0002", status["stop_reason"])
        self.assertEqual(H.unsettled_count(u.reg), 0, "the money is spent, so the block is settled; the HOLD is about the data")
        self.assertEqual(self.block_status(u, "t_drift", "b0002"), "settled")
        # a restart with the discrepancy still there: the resume re-check finds it again, nothing is written to the registry
        before = u.registry_sha()
        rp2, code2, _ = self.run_to_end(u, info, name="restart")
        self.assertEqual(code2, 20, rp2.text()[-1500:])
        self.assertEqual(u.registry_sha(), before)
        self.assertTrue(list(study.glob("HOLD_before_*.json")), "the old HOLD.json was archived, not overwritten")
        self.assertEqual(json.loads((study / "HOLD.json").read_text())["holds"][0]["reason"], "attempt_check_failed")
        # the operator fixes the registered text; the next start continues and finishes
        faults.write_text("{}")
        rp3, code3, _ = self.run_to_end(u, info, name="fixed")
        facts = self.assertSettled(u, info, rp3, code3)
        self.assertEqual(facts["blocks_settled"], 8)

    def block_status(self, u, study_id, block):
        for ns, study in H.study_namespaces(H.registry_state(u.reg), study_id).items():
            if block in study["blocks"]:
                return study["blocks"][block]["status"]
        return None

    def test_a_tampered_lane_copy_is_caught_before_anything_is_reserved(self):
        u = self.universe(k=7)
        info = u.study("t_tamper", targets=6, lanes=1)
        rp, code, _ = self.run_to_end(u, info, wopts=["--tamper-prompt-copy", "b0003"])
        self.assertEqual(code, 20, rp.text()[-1500:])
        hold = json.loads((Path(info["study"]) / "HOLD.json").read_text())["holds"][0]
        self.assertEqual((hold["reason"], hold["block"], hold["phase"]), ("lane_files_differ_from_bank", "b0003", "prepare"))
        spaces = H.study_namespaces(H.registry_state(u.reg), "t_tamper")
        self.assertEqual(sorted(spaces["temporal_lr_t_tamper_lane0"]["blocks"]), ["b0001", "b0002"])
        self.assertEqual(H.unsettled_count(u.reg), 0)

    def test_admit_refused_after_reserve_is_an_r0_hold(self):
        u = self.universe(k=7)
        info = u.study("t_r0", targets=6, lanes=1)
        rp, code, _ = self.run_to_end(u, info, wopts=["--refuse-admit", "b0003"])
        self.assertEqual(code, 20, rp.text()[-1500:])
        hold = json.loads((Path(info["study"]) / "HOLD.json").read_text())["holds"][0]
        self.assertEqual((hold["reason"], hold["block"], hold["phase"]), ("admit_refused_after_reserve", "b0003", "admit"))
        spaces = H.study_namespaces(H.registry_state(u.reg), "t_r0")
        self.assertEqual(spaces["temporal_lr_t_r0_lane0"]["blocks"]["b0003"]["status"], "reserved")
        ledger = H.ledger_of(H.lane_roots(info["study"])["0"])
        self.assertNotIn("b0003", ledger["blocks"])
        self.assertEqual(H.unsettled_count(u.reg), 1)

    def test_after_an_r0_release_the_lane_goes_on_with_the_same_block(self):
        """orphan_block_k's R0 action deletes the reserved registry entry (SIMULATED here on the scratch registry: the tool itself is only ever dry-run).
        The lane's ledger never saw the block, so the next start reserves it again and finishes the study."""
        u = self.universe(k=7)
        info = u.study("t_r0go", targets=6, lanes=1)
        rp, code, _ = self.run_to_end(u, info, wopts=["--refuse-admit", "b0003"])
        self.assertEqual(code, 20, rp.text()[-1500:])
        state = H.registry_state(u.reg)
        del state["studies"]["temporal_lr_t_r0go_lane0"]["blocks"]["b0003"]
        Path(u.reg["registry"]).write_bytes(H.encoded(state))
        H.open_registry(u.reg).snapshot()                        # the real class accepts the edited registry
        rp2, code2, _ = self.run_to_end(u, info, name="after_release")
        facts = self.assertSettled(u, info, rp2, code2)
        self.assertEqual(facts["blocks_settled"], 6)
        self.assertEqual(facts["jobs_seen"], 24)

    # ------------------------------------------------------------------------------------------------------------ STOP / SIGTERM
    def _stop_and_resume(self, how):
        u = self.universe(k=7)
        info = u.study("t_stop_" + how, targets=12, lanes=3, prompt_extra="[[STUB:SLEEP=0.8]]", funding_extra={"canary_first_block": False})
        study = Path(info["study"])
        rp = u.runner(info)
        rp.start()
        H.wait_until(lambda: any(e["event"] == "block_start" for e in H.read_events(study)), 60, what="a block to start")
        if how == "file":
            (study / "STOP").write_text("")
        else:
            rp.proc.send_signal(signal.SIGTERM)
        code = rp.wait(120)
        self.assertEqual(code, 10, rp.text()[-1500:])
        status = json.loads((study / "status.json").read_text())
        self.assertEqual(status["stop_reason"], "STOP file" if how == "file" else "signal %d" % signal.SIGTERM)
        self.assertEqual(H.unsettled_count(u.reg), 0, "every lane finished its current block")
        facts = H.audit_study(info, u.reg, u.provider, unrun_ok=999)
        self.assertTrue(3 <= facts["blocks_settled"] < 12, facts)
        for e in H.read_events(study):
            if e["event"] == "block_settled":
                self.assertEqual(set(e["statuses"].values()), {"completed"}, "no attempt was killed mid-way")
        (study / "STOP").unlink(missing_ok=True)
        rp2, code2, _ = self.run_to_end(u, info, name="resume")
        facts = self.assertSettled(u, info, rp2, code2)
        self.assertEqual(facts["blocks_settled"], 12)

    def test_stop_file_finishes_blocks_and_resumes(self):
        self._stop_and_resume("file")

    def test_sigterm_finishes_blocks_and_resumes(self):
        self._stop_and_resume("sigterm")

    # ------------------------------------------------------------------------------------------------------------ disk guard
    def test_disk_guard(self):
        u = self.universe(k=7)
        info = u.study("t_disk", targets=4, lanes=1)
        disk = u.root / "free_bytes"
        study = Path(info["study"])
        disk.write_text(str(1 * 1024 ** 3))
        rp = u.runner(info, name="low_start", wopts=["--disk-file", str(disk)])
        self.assertEqual(rp.run(120), 2)
        self.assertIn("start minimum", rp.text())
        self.assertFalse((study / "lanes").exists())
        # enough at the start, not enough before the second block: the lane waits and reserves nothing, then continues
        disk.write_text(str(200 * 1024 ** 3))
        info2 = u.study("t_disk2", targets=4, lanes=1, prompt_extra="[[STUB:SLEEP=0.8]]")
        study2 = Path(info2["study"])
        rp2 = u.runner(info2, name="wait", wopts=["--disk-file", str(disk), "--disk-total", "60"])
        rp2.start()
        H.wait_until(lambda: any(e["event"] == "block_start" for e in H.read_events(study2)), 60, what="first block")
        disk.write_text(str(1 * 1024 ** 3))
        H.wait_until(lambda: "waiting_disk" in lane_states(study2).values(), 60, what="waiting_disk")
        time.sleep(1.0)
        spaces = H.study_namespaces(H.registry_state(u.reg), "t_disk2")
        self.assertEqual(sum(len(v["blocks"]) for v in spaces.values()), 1, "nothing was reserved while the disk was short")
        self.assertEqual(H.unsettled_count(u.reg), 0)
        disk.write_text(str(200 * 1024 ** 3))
        code = rp2.wait(120)
        self.assertEqual(code, 0, rp2.text()[-1500:])
        H.audit_study(info2, u.reg, u.provider)
        # still short after the bound: the lane stops cleanly and a later start continues
        info3 = u.study("t_disk3", targets=4, lanes=1, prompt_extra="[[STUB:SLEEP=0.8]]")
        study3 = Path(info3["study"])
        disk.write_text(str(200 * 1024 ** 3))
        rp3 = u.runner(info3, name="giveup", wopts=["--disk-file", str(disk), "--disk-total", "1.5"])
        rp3.start()
        H.wait_until(lambda: any(e["event"] == "block_start" for e in H.read_events(study3)), 60, what="first block")
        disk.write_text(str(1 * 1024 ** 3))
        code = rp3.wait(120)
        self.assertEqual(code, 10, rp3.text()[-1500:])
        self.assertEqual(set(lane_states(study3).values()), {"stopped_disk"})
        self.assertEqual(H.unsettled_count(u.reg), 0)
        disk.write_text(str(200 * 1024 ** 3))
        rp4 = u.runner(info3, name="after", wopts=["--disk-file", str(disk)])
        self.assertEqual(rp4.run(120), 0, rp4.text()[-1500:])
        H.audit_study(info3, u.reg, u.provider)

    # ------------------------------------------------------------------------------------------------------------ sharing
    def test_two_studies_share_one_registry(self):
        u = self.universe(k=3)
        a = u.study("t_share_a", targets=6, lanes=2, prompt_extra="[[STUB:SLEEP=0.5]]")
        b = u.study("t_share_b", targets=6, lanes=2, prompt_extra="[[STUB:SLEEP=0.5]]")
        monitor = H.RegistryMonitor(u.reg)
        monitor.start()
        ra, rb = u.runner(a, name="a").start(), u.runner(b, name="b").start()
        codes = (ra.wait(300), rb.wait(300))
        monitor.finish()
        self.assertEqual(codes, (0, 0), ra.text()[-800:] + rb.text()[-800:])
        self.assertEqual(monitor.violations, [])
        self.assertLessEqual(monitor.max_unsettled, 3)
        fa = H.audit_study(a, u.reg, u.provider)
        fb = H.audit_study(b, u.reg, u.provider)
        self.assertEqual(fa["blocks_settled"] + fb["blocks_settled"], 12)
        self.assertEqual(set(fa["namespaces"]) & set(fb["namespaces"]), set())
        self.assertEqual(fa["known_nano"] + fb["known_nano"], u.provider.stats()["total_cost_nano"])
        self.assertEqual(fa["known_nano"] + fb["known_nano"], H.open_registry(u.reg).snapshot()["totals"]["known_spent_nanodollars"])

    def test_many_lanes_stress_with_a_status_reader_and_a_fault(self):
        u = self.universe(k=6)
        info = u.study("t_stress", targets=40, lanes=8, prompt_extra="[[STUB:SLEEP=0.3]] [[STUB:REQUESTS=2]]",
                       packet_extra={(7, "u3"): "[[STUB:FAULT_NO_SYSTEM]]", (23, "bm25"): "[[PROV:NOUSAGE]]"})
        rp = u.runner(info)
        monitor = H.RegistryMonitor(u.reg)
        monitor.start()
        rp.start()
        reads = 0
        while rp.proc.poll() is None:                       # --status from another process while 8 lanes run: read-only, never blocks
            reader = u.runner(info, name="status%d" % reads, cli=["--status"], registry_args=False)
            self.assertEqual(reader.run(60), 0, reader.text()[-500:])
            json.loads(reader.text())
            reads += 1
            time.sleep(0.5)
        rp.wait(10)
        monitor.finish()
        self.assertGreaterEqual(reads, 2)
        facts = self.assertSettled(u, info, rp, rp.proc.returncode)
        self.assertEqual(monitor.violations, [])
        self.assertLessEqual(monitor.max_unsettled, 6)
        self.assertEqual(facts["blocks_settled"], 40)
        self.assertEqual(facts["retained_nano"], 1_450_000_000, "exactly one attempt lost its usage")
        self.assertEqual(facts["known_nano"], u.provider.stats()["total_cost_nano"])
        self.assertEqual(facts["ledger_requests"], u.provider.stats()["requests"])
        self.assertEqual(len([n for n in facts["namespaces"] if "_g" in n]), 2, "two faulted blocks -> two fresh lanes")

    def test_peak_concurrency_of_the_production_shape_28_attempts_at_once(self):
        u = self.universe(k=7)
        info = u.study("t_peak28", targets=14, lanes=7, prompt_extra="[[STUB:SLEEP=2.5]]")
        monitor = H.RegistryMonitor(u.reg)
        monitor.start()
        rp = u.runner(info)
        rp.start()
        peak_blocks = peak_running = 0
        while rp.proc.poll() is None:
            peak_blocks = max(peak_blocks, sum(1 for s in lane_states(info["study"]).values() if s == "running_block"))
            running = 0
            for root in H.lane_roots(info["study"]).values():
                try:
                    running += sum(1 for j in H.ledger_of(root)["jobs"].values() if j["status"] == "running")
                except (OSError, ValueError):
                    pass
            peak_running = max(peak_running, running)
            time.sleep(0.05)
        rp.wait(10)
        monitor.finish()
        facts = self.assertSettled(u, info, rp, rp.proc.returncode)
        self.assertEqual(facts["blocks_settled"], 14)
        self.assertEqual(monitor.max_unsettled, 7)
        self.assertEqual(peak_blocks, 7, "seven blocks were in flight together")
        self.assertGreaterEqual(peak_running, 24, "about 28 attempts were running at the same moment (7 lanes x 4)")
        self.assertEqual(facts["ledger_requests"], 56)

    def test_second_runner_on_the_same_study_is_refused(self):
        u = self.universe(k=7)
        info = u.study("t_twice", targets=4, lanes=2, prompt_extra="[[STUB:SLEEP=1.0]]")
        first = u.runner(info, name="first").start()
        H.wait_until(lambda: any(e["event"] == "block_start" for e in H.read_events(info["study"])), 60, what="first block")
        second = u.runner(info, name="second")
        self.assertEqual(second.run(60), 2)
        self.assertIn("another runner holds", second.text())
        self.assertEqual(first.wait(120), 0, first.text()[-800:])
        H.audit_study(info, u.reg, u.provider)


if __name__ == "__main__":
    unittest.main(verbosity=2)
