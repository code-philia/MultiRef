"""Tests for lr_eval.py (offline: fake study tree + fake native API; no Docker, no model)."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import threading
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.dirname(HERE))
import test_B_support as S  # noqa: E402
import lr_eval  # noqa: E402

COMMON = ["--no-reference-check", "--min-free-gb", "0", "--max-load", "1e9", "--min-batch", "5", "--max-batch", "10"]


def run_eval(root, api, *extra, parallel=3):
    return lr_eval.main(["--study", str(root), "--parallel-plans", str(parallel), *COMMON, *extra], api=api)


def plan_dirs(root):
    return sorted(p.name for p in (Path(root) / "eval").iterdir()
                  if p.is_dir() and not p.name.startswith("_")) if (Path(root) / "eval").is_dir() else []


class Base(unittest.TestCase):
    def setUp(self):
        self.root = S.scratch_dir("ev")
        self.addCleanup(S.trash, self.root)

    def study(self, **kw):
        return S.make_study(self.root / "study", **kw)

    def index(self, root):
        return json.loads((Path(root) / "eval" / "index.json").read_text())


class ConfigAndEnvironment(Base):
    def test_run_prefix_is_the_only_allowed_difference(self):
        a = S.CONFIG
        one = json.dumps({**a, "run_prefix": "alpha"}, indent=2).encode()
        two = json.dumps({**a, "run_prefix": "beta-2"}, indent=2).encode()
        self.assertEqual(lr_eval.normalised_config_bytes(one), lr_eval.normalised_config_bytes(two))
        other = json.dumps({**a, "run_prefix": "alpha", "workers": 3}, indent=2).encode()
        self.assertNotEqual(lr_eval.normalised_config_bytes(one), lr_eval.normalised_config_bytes(other))
        with self.assertRaises(lr_eval.LeanError):
            lr_eval.normalised_config_bytes(b'{"a": 1}')

    def test_config_check_against_reference_file(self):
        for name, prefix, workers in (("ref.json", "ref-run", 2), ("same.json", "other-run", 2),
                                      ("diff.json", "other-run", 3)):
            (self.root / name).write_text(json.dumps({**S.CONFIG, "run_prefix": prefix, "workers": workers}, indent=2))
        ok = lr_eval.check_config_against_reference(self.root / "same.json", self.root / "ref.json")
        bad = lr_eval.check_config_against_reference(self.root / "diff.json", self.root / "ref.json")
        self.assertTrue(ok["equal_except_run_prefix"])
        self.assertFalse(bad["equal_except_run_prefix"])

    def test_main_refuses_a_config_that_differs_from_the_reference(self):
        root = self.study()
        (self.root / "ref.json").write_text(json.dumps({**S.CONFIG, "run_prefix": "ref", "workers": 3}, indent=2))
        code = lr_eval.main(["--study", str(root), "--reference-config", str(self.root / "ref.json"),
                             "--min-free-gb", "0"], api=S.FakeApi())
        self.assertEqual(code, 1)
        self.assertFalse((root / "eval").exists())

    def test_a_project_without_evaluator_configuration_is_refused(self):
        root = self.study(projects=(("pa", 6), ("pz", 6)))
        path = root / "registration" / "evaluation_config.json"
        config = json.loads(path.read_text())
        del config["projects"]["pz"]
        text = json.dumps(config, indent=2) + "\n"
        path.write_text(text)
        plan = json.loads((root / "registration" / "plan.json").read_text())
        plan["evaluation"]["config"]["sha256"] = S.sha(text)
        S.write_json(root / "registration" / "plan.json", plan)
        api = S.FakeApi()
        self.assertEqual(run_eval(root, api, "--final"), 1)
        self.assertEqual(api.prepared, [])

    def test_load_official_resolves_like_prepare_campaign_study(self):
        root = self.study()
        config, official = lr_eval.load_official(root / "registration" / "evaluation_config.json")
        self.assertEqual(official["python_executable"], str(Path("/usr/bin/python3").resolve()))
        self.assertEqual(official["home"], "/nonexistent/home")
        self.assertEqual(config["run_prefix"], "lean-test")

    def test_scrub_removes_credential_names_only_and_never_returns_values(self):
        env = {"DEEPSEEK_API_KEY": "sk-secret-1", "OPENAI_API_KEY": "sk-secret-2", "MY_SERVICE_TOKEN": "t",
               "ANTHROPIC_BASE_URL": "u", "PATH": "/usr/bin", "HOME": "/h", "XDG_RUNTIME_DIR": "/run/user/1000",
               "DBUS_SESSION_BUS_ADDRESS": "unix:path=/x", "DOCKER_HOST": "unix:///x"}
        removed = lr_eval.scrub_environment(env)
        self.assertEqual(removed, ["ANTHROPIC_BASE_URL", "DEEPSEEK_API_KEY", "MY_SERVICE_TOKEN", "OPENAI_API_KEY"])
        self.assertEqual(sorted(env), ["DBUS_SESSION_BUS_ADDRESS", "DOCKER_HOST", "HOME", "PATH", "XDG_RUNTIME_DIR"])
        self.assertNotIn("sk-secret", json.dumps(removed))

    def test_strict_env_refuses(self):
        env = {"DEEPSEEK_API_KEY": "x"}
        with self.assertRaises(lr_eval.LeanError):
            lr_eval.scrub_environment(env, strict=True)
        self.assertIn("DEEPSEEK_API_KEY", env)

    def test_main_scrubs_the_real_environment_before_any_plan_runs(self):
        root = self.study(projects=(("pa", 6),))
        os.environ["DEEPSEEK_API_KEY"] = "sk-test-canary"
        seen = []

        class Spy(S.FakeApi):
            def run_plan(self, plan_path, *, resume=False):
                seen.append(sorted(n for n in os.environ if lr_eval.is_secret_name(n)))
                return super().run_plan(plan_path, resume=resume)

        try:
            code = run_eval(root, Spy(), "--final")
        finally:
            os.environ.pop("DEEPSEEK_API_KEY", None)
        self.assertEqual(code, 0)
        self.assertTrue(seen and all(not names for names in seen))
        index = self.index(root)
        self.assertIn("DEEPSEEK_API_KEY", index["environment"]["credential_like_variables_removed_at_start"])
        self.assertEqual(index["environment"]["credential_like_variables_present_now"], [])
        self.assertNotIn("sk-test-canary", (root / "eval" / "index.json").read_text())


class ArmsAndConfig(Base):
    def test_arm_table_comes_from_jobs_when_plan_arms_are_minimal(self):
        root = self.study(projects=(("pa", 6),), kinds={"mref": "control"})
        study = lr_eval.Study(root)
        self.assertEqual({a: (v["reference_policy"], v["kind"]) for a, v in study.arms.items()},
                         {"none": ("none", "primary"), "mref": ("multiref", "control")})
        self.assertEqual(list(study.arms), ["none", "mref"])

    def test_full_plan_arms_work_too(self):
        root = self.study(projects=(("pa", 6),), minimal_plan_arms=False)
        self.assertEqual(lr_eval.Study(root).arms["mref"]["reference_policy"], "multiref")
        self.assertEqual(run_eval(root, S.FakeApi(), "--final"), 0)

    def test_filler_arms_listed_in_jobs_json_only_are_evaluated_like_any_arm(self):
        root = self.study(projects=(("pa", 6),), arms=(("none", "none"), ("fill1", "none")),
                          kinds={"fill1": "filler"})
        self.assertEqual(run_eval(root, S.FakeApi(), "--final", "--no-z"), 0)
        self.assertEqual(plan_dirs(root), ["pa__fill1__b01", "pa__none__b01"])

    def test_unregistered_config_needs_the_config_option(self):
        root = self.study(projects=(("pa", 6),), register_config=False)
        self.assertEqual(run_eval(root, S.FakeApi(), "--final"), 1)
        config = root / "registration" / "evaluation_config.json"
        self.assertEqual(run_eval(root, S.FakeApi(), "--final", "--config", str(config)), 0)
        self.assertEqual(self.index(root)["config"]["path"], str(config.resolve()))

    def test_write_config_copies_the_reference_with_only_the_run_prefix_changed(self):
        reference = self.root / "ref.json"
        reference.write_text(json.dumps({**S.CONFIG, "run_prefix": "ref-prefix-1"}, indent=2) + "\n")
        out = self.root / "out" / "evaluation_config.json"
        info = lr_eval.write_config(out, "lean-study-7", reference)
        self.assertEqual(info["sha256"], lr_eval.sha256_file(out))
        self.assertEqual(json.loads(out.read_text())["run_prefix"], "lean-study-7")
        self.assertEqual(out.read_bytes().replace(b"lean-study-7", b"ref-prefix-1"), reference.read_bytes())
        self.assertTrue(lr_eval.check_config_against_reference(out, reference)["equal_except_run_prefix"])
        with self.assertRaises(FileExistsError):
            lr_eval.write_config(out, "lean-study-8", reference)
        with self.assertRaises(lr_eval.LeanError):
            lr_eval.write_config(self.root / "bad.json", "has space", reference)

    def test_write_config_through_main(self):
        import contextlib
        import io
        reference = self.root / "ref.json"
        reference.write_text(json.dumps({**S.CONFIG, "run_prefix": "ref-prefix-1"}, indent=2) + "\n")
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            code = lr_eval.main(["--write-config", str(self.root / "c.json"), "--run-prefix", "lean-x",
                                 "--reference-config", str(reference)])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(buffer.getvalue())["run_prefix"], "lean-x")
        self.assertEqual(lr_eval.main(["--write-config", str(self.root / "d.json")]), 1)



class PinsAndGuards(Base):
    def make_package(self):
        package = self.root / "pkg" / "runtime_core"
        (package / "runtime").mkdir(parents=True)
        (package / "__init__.py").write_text("x = 1\n")
        (package / "runtime" / "sandbox_bash").write_text("#!/bin/sh\n")
        (package / "runtime" / "notes.txt").write_text("n\n")
        (package / "runtime" / "data.bin").write_bytes(b"\0")  # not part of the inventory
        return package

    def test_snapshot_inventory_selects_the_same_files_as_code_inventory(self):
        package = self.make_package()
        inventory = lr_eval.snapshot_code_inventory(package)
        self.assertEqual(sorted(inventory), ["__init__.py", "runtime/notes.txt", "runtime/sandbox_bash"])
        self.assertEqual(inventory["__init__.py"], S.sha("x = 1\n"))

    def test_check_snapshot_accepts_the_pinned_code_and_names_changed_files(self):
        package = self.make_package()
        pins = {"snapshot": {"path": str(package), "import_root": str(package.parent),
                             "code_sha256": lr_eval.snapshot_code_inventory(package), "code_inventory_sha256": "z"}}
        report = lr_eval.check_snapshot(package.parent, pins)
        self.assertTrue(report["checked"])
        self.assertEqual(report["files"], 3)
        (package / "__init__.py").write_text("x = 2\n")
        with self.assertRaises(lr_eval.LeanError) as caught:
            lr_eval.check_snapshot(package.parent, pins)
        self.assertIn("__init__.py", str(caught.exception))
        with self.assertRaises(lr_eval.LeanError):
            lr_eval.check_snapshot(self.root / "elsewhere", pins)
        self.assertFalse(lr_eval.check_snapshot(package.parent, None)["checked"])

    def test_resolve_snapshot_prefers_the_option_then_the_pins(self):
        pins_path = self.root / "pins.json"
        pins_path.write_text(json.dumps({"snapshot": {"import_root": "/pinned/root"}}))
        self.assertEqual(lr_eval.resolve_snapshot("/x", pins_path)[0], "/x")
        self.assertEqual(lr_eval.resolve_snapshot(None, pins_path)[0], "/pinned/root")
        self.assertEqual(lr_eval.resolve_snapshot(None, self.root / "missing.json")[0], lr_eval.SNAPSHOT_PARENT)

    def test_project_with_known_gate_issue_is_refused(self):
        root = self.study(projects=(("kapua", 6),))
        api = S.FakeApi()
        self.assertEqual(run_eval(root, api, "--final"), 1)
        self.assertEqual(api.prepared, [])
        self.assertEqual(run_eval(root, api, "--final", "--allow-kapua"), 0)

    def test_missing_snapshot_is_a_clean_error_not_a_traceback(self):
        import subprocess
        root = self.study(projects=(("pa", 6),))
        script = ("import sys\nsys.path.insert(0, %r)\nimport lr_eval\n"
                  "sys.exit(lr_eval.main(['--study', %r, '--no-reference-check', '--min-free-gb', '0', '--final', "
                  "'--snapshot', %r, '--no-pin-check']))\n") % (os.path.dirname(HERE), str(root), str(self.root / "nope"))
        done = subprocess.run([sys.executable, "-I", "-B", "-c", script], capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 1)
        self.assertIn("cannot import runtime_core", done.stderr)
        self.assertNotIn("Traceback", done.stderr)


class Reevaluation(Base):
    def test_unmeasured_records_get_one_new_batch_and_never_a_second_unless_asked(self):
        tid = "pa/features/f00.feature:10"
        root = self.study(projects=(("pa", 8),))
        self.assertEqual(run_eval(root, S.FakeApi(unmeasured={(tid, "none")}), "--final", "--no-z"), 2)
        api = S.FakeApi()
        self.assertEqual(run_eval(root, api, "--final", "--no-z"), 0)  # without the option nothing is re-run
        self.assertEqual(api.ran, [])
        self.assertEqual(run_eval(root, api, "--final", "--no-z", "--reevaluate-unmeasured"), 0)
        self.assertEqual(plan_dirs(root), ["pa__mref__b01", "pa__none__b01", "pa__none__b02"])
        second = json.loads((root / "eval" / "pa__none__b02" / "plan.json").read_text())
        self.assertEqual(second["target_ids"], [tid])
        states = {n: p["state"] for n, p in self.index(root)["plans"].items()}
        self.assertEqual(states, {"pa__mref__b01": "complete", "pa__none__b01": "review_required",
                                  "pa__none__b02": "complete"})
        # once measured it is never evaluated again
        api2 = S.FakeApi()
        run_eval(root, api2, "--final", "--no-z", "--reevaluate-unmeasured")
        self.assertEqual(api2.ran, [])

    def test_still_unmeasured_after_the_registered_number_of_rounds_stays_unmeasured(self):
        tid = "pa/features/f00.feature:10"
        root = self.study(projects=(("pa", 8),))
        stubborn = S.FakeApi(unmeasured={(tid, "none")})
        run_eval(root, stubborn, "--final", "--no-z")
        run_eval(root, stubborn, "--final", "--no-z", "--reevaluate-unmeasured")
        self.assertEqual(len(plan_dirs(root)), 3)
        run_eval(root, stubborn, "--final", "--no-z", "--reevaluate-unmeasured")
        self.assertEqual(len(plan_dirs(root)), 3)  # --max-reeval 1: evaluated at most twice
        run_eval(root, stubborn, "--final", "--no-z", "--reevaluate-unmeasured", "--max-reeval", "2")
        self.assertEqual(len(plan_dirs(root)), 4)


class Guards(Base):
    def test_high_host_load_delays_and_then_stops_scheduling(self):
        root = self.study(projects=(("pa", 6),))
        api = S.FakeApi()
        original = (lr_eval.Evaluator.load_patience, lr_eval.Evaluator.load_step)
        lr_eval.Evaluator.load_patience, lr_eval.Evaluator.load_step = 0.3, 0.1
        try:
            code = lr_eval.main(["--study", str(root), "--no-reference-check", "--min-free-gb", "0", "--max-load", "-1",
                                 "--final", "--min-batch", "5"], api=api)
        finally:
            lr_eval.Evaluator.load_patience, lr_eval.Evaluator.load_step = original
        self.assertEqual(code, 4)
        self.assertEqual(api.ran, [])
        run = self.index(root)["runs"][-1]
        self.assertIn("host load", run["stopped_because"])
        self.assertEqual(len(run["not_started"]), 3)

    def test_sigterm_lets_the_running_plan_finish_starts_no_new_one_and_resumes_later(self):
        import signal
        import subprocess
        import time
        root = self.study(projects=(("pa", 6), ("pb", 6)))
        script = (
            "import sys\n"
            "sys.path.insert(0, %r); sys.path.insert(0, %r)\n"
            "import test_B_support as S, lr_eval\n"
            "api = S.FakeApi(delay=1.5)\n"
            "code = lr_eval.main(['--study', %r, '--no-reference-check', '--min-free-gb', '0', '--max-load', '1e9', "
            "'--final', '--min-batch', '5', '--parallel-plans', '1'], api=api)\n"
            "print('RAN', len(api.ran), flush=True)\n"
            "sys.exit(code)\n") % (os.path.dirname(HERE), HERE, str(root))
        process = subprocess.Popen([sys.executable, "-I", "-B", "-c", script], stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, text=True)
        deadline = time.time() + 20
        while time.time() < deadline and not list((root / "eval").glob("*/attempt-*.started.json")):
            time.sleep(0.05)
        process.send_signal(signal.SIGTERM)
        out, err = process.communicate(timeout=60)
        self.assertEqual(process.returncode, 4, err[-800:])
        self.assertIn("RAN 1", out)
        index = self.index(root)
        self.assertEqual(sorted(p["state"] for p in index["plans"].values()).count("complete"), 1)
        self.assertTrue(index["runs"][-1]["stopped_because"].startswith("signal"))
        self.assertEqual(len(index["runs"][-1]["not_started"]), 5)
        api = S.FakeApi()
        self.assertEqual(run_eval(root, api, "--final"), 0)  # the next invocation does the rest
        self.assertEqual(len(api.ran), 5)
        self.assertEqual({p["state"] for p in self.index(root)["plans"].values()}, {"complete"})


class ProductionScale(Base):
    def test_default_batching_of_a_303_target_four_arm_study(self):
        import contextlib
        import io
        arms = (("none", "none"), ("none_b", "none"), ("u3", "multiref"), ("rbu3", "multiref"))
        root = self.study(projects=(("python-docx", 172), ("algorand-sdk", 22), ("coddy-agent", 109)), arms=arms,
                          kinds={"none_b": "control"})
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            code = lr_eval.main(["--study", str(root), "--no-reference-check", "--dry-run", "--final"])
        self.assertEqual(code, 0)
        plans = json.loads(buffer.getvalue())["plans"]
        sizes = {}
        for plan in plans:
            sizes.setdefault((plan["project"], plan["arm"]), []).append(plan["targets"])
        for arm, _ in arms:
            self.assertEqual(sorted(sizes[("python-docx", arm)]), [57, 57, 58])
            self.assertEqual(sizes[("algorand-sdk", arm)], [22])
            self.assertEqual(sorted(sizes[("coddy-agent", arm)]), [54, 55])
        self.assertEqual(sizes[("python-docx", "Z")], [172])
        self.assertEqual(sizes[("algorand-sdk", "Z")], [22])
        self.assertEqual(sizes[("coddy-agent", "Z")], [109])
        self.assertEqual(len(plans), 4 * (3 + 1 + 2) + 3)
        self.assertTrue(all(20 <= p["targets"] <= 60 for p in plans if p["arm"] != "Z"))
        self.assertEqual(plans[0]["project"], "coddy-agent")  # the slowest start first


class Batching(Base):
    def test_batches_by_project_and_arm_in_panel_order_with_z_per_project(self):
        root = self.study(projects=(("pa", 25), ("pb", 12)))
        api = S.FakeApi()
        self.assertEqual(run_eval(root, api), 0)
        names = plan_dirs(root)
        # pa: 25 per arm, max-batch 10 -> 3 batches of 9/8/8 ; pb: 12 per arm -> 2 batches of 6 ; one Z per project
        self.assertEqual([n for n in names if n.startswith("pa__none")], ["pa__none__b01", "pa__none__b02", "pa__none__b03"])
        self.assertEqual([n for n in names if n.startswith("pb__mref")], ["pb__mref__b01", "pb__mref__b02"])
        self.assertEqual([n for n in names if "__Z__" in n], ["pa__Z__b01", "pb__Z__b01"])
        tasks = json.loads((root / "bank" / "targets.json").read_text())["tasks"]
        order = {t["instance_id"]: i for i, t in enumerate(tasks)}
        covered = {}
        for name in names:
            plan = json.loads((root / "eval" / name / "plan.json").read_text())
            ids = plan["target_ids"]
            self.assertEqual(ids, sorted(ids, key=order.get), name)
            self.assertTrue(all(i.startswith(plan["project"] + "/") for i in ids))
            self.assertEqual(plan["workers"], 2)
            self.assertEqual(plan["metrics"], "exec")
            if plan["arm"] == "Z":
                self.assertEqual(len(ids), 25 if plan["project"] == "pa" else 12)
            else:
                covered.setdefault((plan["project"], plan["arm"]), []).extend(ids)
        for (project, arm), ids in covered.items():
            self.assertEqual(len(ids), len(set(ids)))
            self.assertEqual(len(ids), 25 if project == "pa" else 12)
        sizes = sorted(len(json.loads((root / "eval" / n / "plan.json").read_text())["target_ids"])
                       for n in names if n.startswith("pa__none"))
        self.assertEqual(sizes, [8, 8, 9])

    def test_run_ids_use_the_config_prefix_and_are_simple(self):
        root = self.study(projects=(("pa", 6),))
        api = S.FakeApi()
        run_eval(root, api, "--final")
        ids = sorted(r[2] for r in api.prepared)
        self.assertEqual(ids, ["lean-test-pa-Z-b01", "lean-test-pa-mref-b01", "lean-test-pa-none-b01"])

    def test_small_groups_wait_for_min_batch_unless_final(self):
        root = self.study(projects=(("pa", 4),))
        api = S.FakeApi()
        self.assertEqual(run_eval(root, api, "--no-z"), 0)
        self.assertEqual(plan_dirs(root), [])
        self.assertEqual(run_eval(root, api, "--no-z", "--final"), 0)
        self.assertEqual(plan_dirs(root), ["pa__mref__b01", "pa__none__b01"])

    def test_new_attempts_form_a_new_batch_and_old_plans_are_not_rerun(self):
        root = self.study(projects=(("pa", 12),), unattempted={("pa/features/f%02d.feature:%d" % (i // 3, 10 + i), a)
                                                                for i in range(6, 12) for a in ("none", "mref")})
        api = S.FakeApi()
        self.assertEqual(run_eval(root, api, "--no-z", "--min-batch", "5"), 0)
        self.assertEqual(plan_dirs(root), ["pa__mref__b01", "pa__none__b01"])
        first_ran = len(api.ran)
        # the study continues: the other six targets are generated
        S.make_study(root, projects=(("pa", 12),))
        self.assertEqual(run_eval(root, api, "--no-z", "--min-batch", "5"), 0)
        self.assertEqual(plan_dirs(root), ["pa__mref__b01", "pa__mref__b02", "pa__none__b01", "pa__none__b02"])
        self.assertEqual(len(api.ran), first_ran + 2)
        second = json.loads((root / "eval" / "pa__none__b02" / "plan.json").read_text())
        first = json.loads((root / "eval" / "pa__none__b01" / "plan.json").read_text())
        self.assertFalse(set(first["target_ids"]) & set(second["target_ids"]))
        self.assertEqual(len(first["target_ids"]) + len(second["target_ids"]), 12)

    def test_a_second_invocation_does_nothing(self):
        root = self.study(projects=(("pa", 8),))
        run_eval(root, S.FakeApi(), "--final")
        api = S.FakeApi()
        self.assertEqual(run_eval(root, api, "--final"), 0)
        self.assertEqual(api.ran, [])
        self.assertEqual(api.prepared, [])

    def test_filters_and_dry_run_write_nothing(self):
        root = self.study(projects=(("pa", 8), ("pb", 8)))
        api = S.FakeApi()
        import contextlib
        import io
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            self.assertEqual(run_eval(root, api, "--final", "--dry-run"), 0)
        self.assertEqual(len(json.loads(buffer.getvalue())["plans"]), 6)
        self.assertFalse((root / "eval").exists())
        self.assertEqual(run_eval(root, api, "--final", "--projects", "pb", "--arms", "none", "--no-z"), 0)
        self.assertEqual(plan_dirs(root), ["pb__none__b01"])

    def test_skip_kinds_leaves_filler_arms_out(self):
        root = self.study(projects=(("pa", 8),), arms=(("none", "none"), ("pad", "none")), kinds={"pad": "filler"})
        api = S.FakeApi()
        run_eval(root, api, "--final", "--no-z", "--skip-kinds", "filler")
        self.assertEqual(plan_dirs(root), ["pa__none__b01"])


class FaultsAndResume(Base):
    def test_faulted_unattempted_and_in_progress_attempts_are_left_out(self):
        tid = lambda i: "pa/features/f%02d.feature:%d" % (i // 3, 10 + i)  # noqa: E731
        root = self.study(projects=(("pa", 12),), faults={(tid(1), "none"), (tid(2), "mref")},
                          unattempted={(tid(3), "none")}, in_progress={(tid(4), "mref")})
        api = S.FakeApi()
        run_eval(root, api, "--final", "--no-z", "--max-batch", "50")
        plans = {n: json.loads((root / "eval" / n / "plan.json").read_text()) for n in plan_dirs(root)}
        self.assertEqual(set(plans["pa__none__b01"]["target_ids"]), {tid(i) for i in range(12)} - {tid(1), tid(3)})
        self.assertEqual(set(plans["pa__mref__b01"]["target_ids"]), {tid(i) for i in range(12)} - {tid(2), tid(4)})

    def test_ledger_statuses_gate_eligibility(self):
        root = self.study(projects=(("pa", 6),))
        runs = root / "lanes" / "0" / "frozen"
        tasks = json.loads((root / "bank" / "targets.json").read_text())["tasks"]
        jobs = json.loads((root / "bank" / "jobs.json").read_text())["jobs"]
        status = {}
        for index, job in enumerate(jobs):
            status[job["job"]] = {"status": "completed"}
        victim = [j for j in jobs if j["arm"] == "none"][0]
        status[victim["job"]] = {"status": "interrupted"}
        running = [j for j in jobs if j["arm"] == "none"][1]
        status[running["job"]] = {"status": "running"}
        S.write_json(runs / "campaign_budget.json", {"jobs": status})
        study = lr_eval.Study(root)
        attempts = lr_eval.find_attempts(study)
        self.assertEqual(attempts[victim["job"]]["status"], "infrastructure_fault")
        self.assertEqual(attempts[running["job"]]["status"], "in_progress")
        self.assertEqual(sum(1 for a in attempts.values() if lr_eval.eligible(a)), len(jobs) - 2)

    def test_makeup_lane_completed_attempt_wins_over_the_faulted_one(self):
        tid = "pa/features/f00.feature:10"
        root = self.study(projects=(("pa", 3),), faults={(tid, "none")})
        # a replacement lane re-ran the faulted pair as a new job in a fresh ledger
        again = S.make_study(self.root / "again", projects=(("pa", 3),), lane="0_g1")
        job = [j for j in json.loads((again / "bank" / "jobs.json").read_text())["jobs"]
               if j["target"] == tid and j["arm"] == "none"][0]
        import shutil
        shutil.copytree(again / "lanes" / "0_g1" / "frozen" / "runs" / job["job"],
                        root / "lanes" / "0_g1" / "frozen" / "runs" / job["job"])
        attempts = lr_eval.find_attempts(lr_eval.Study(root))
        self.assertEqual(attempts[job["job"]]["status"], "completed")
        self.assertEqual(attempts[job["job"]]["lane"], "0_g1")

    def test_a_job_completed_in_two_lanes_is_an_error(self):
        root = self.study(projects=(("pa", 3),))
        other = S.make_study(self.root / "again", projects=(("pa", 3),), lane="1")
        import shutil
        shutil.copytree(other / "lanes" / "1", root / "lanes" / "1")
        with self.assertRaises(lr_eval.LeanError):
            lr_eval.find_attempts(lr_eval.Study(root))

    def test_completed_attempt_without_prediction_is_an_error(self):
        root = self.study(projects=(("pa", 6),))
        victim = sorted((root / "lanes" / "0" / "frozen" / "runs").iterdir())[0]
        (victim / "prediction.json").unlink()
        self.assertEqual(run_eval(root, S.FakeApi(), "--final"), 1)

    def test_interrupted_plan_is_resumed_not_restarted(self):
        root = self.study(projects=(("pa", 8),))
        api = S.FakeApi()
        run_eval(root, api, "--final", "--no-z", "--arms", "none")
        # simulate a kill after the evaluator started: remove completion and finished receipt
        plan_dir = root / "eval" / "pa__none__b01"
        (plan_dir / "complete.json").unlink()
        for finished in plan_dir.glob("attempt-*.finished.json"):
            finished.unlink()
        api2 = S.FakeApi()
        self.assertEqual(run_eval(root, api2, "--final", "--no-z", "--arms", "none"), 0)
        self.assertEqual(api2.ran, [("pa", "none", True)])
        self.assertEqual(api2.prepared, [])
        self.assertTrue((plan_dir / "complete.json").is_file())

    def test_prepared_but_never_started_plan_is_run_without_resume(self):
        root = self.study(projects=(("pa", 8),))
        api = S.FakeApi()
        run_eval(root, api, "--final", "--no-z", "--arms", "none")
        plan_dir = root / "eval" / "pa__none__b01"
        (plan_dir / "complete.json").unlink()
        for receipt in list(plan_dir.glob("attempt-*")):
            receipt.unlink()
        api2 = S.FakeApi()
        run_eval(root, api2, "--final", "--no-z", "--arms", "none")
        self.assertEqual(api2.ran, [("pa", "none", False)])
        self.assertEqual(api2.prepared, [])

    def test_half_prepared_directory_is_parked_and_rebuilt(self):
        root = self.study(projects=(("pa", 8),))
        half = root / "eval" / "pa__none__b01"
        half.mkdir(parents=True)
        (half / "predictions.frozen.jsonl").write_text("{}\n")
        api = S.FakeApi()
        self.assertEqual(run_eval(root, api, "--final", "--no-z", "--arms", "none"), 0)
        self.assertTrue((root / "eval" / "pa__none__b01" / "complete.json").is_file())
        self.assertEqual(len(list((root / "eval" / "_partial").iterdir())), 1)

    def test_failed_plan_does_not_stop_the_others_and_is_resumed_next_time(self):
        root = self.study(projects=(("pa", 8), ("pb", 8)))
        api = S.FakeApi(fail_projects={"pb"})
        code = run_eval(root, api, "--final", "--no-z")
        self.assertEqual(code, 2)
        index = self.index(root)
        states = {n: p["state"] for n, p in index["plans"].items()}
        self.assertEqual(states["pa__none__b01"], "complete")
        self.assertEqual(states["pb__none__b01"], "failed")
        self.assertIn("Official evaluator stopped", index["plans"]["pb__none__b01"]["error"])
        api2 = S.FakeApi()
        self.assertEqual(run_eval(root, api2, "--final", "--no-z"), 0)
        self.assertEqual(sorted(api2.ran), [("pb", "mref", True), ("pb", "none", True)])
        self.assertEqual({p["state"] for p in self.index(root)["plans"].values()}, {"complete"})

    def test_max_attempts_stops_endless_retries(self):
        root = self.study(projects=(("pb", 8),))
        for _ in range(2):
            run_eval(root, S.FakeApi(fail_projects={"pb"}), "--final", "--no-z", "--max-attempts", "2")
        api = S.FakeApi()
        code = run_eval(root, api, "--final", "--no-z", "--max-attempts", "2")
        self.assertEqual(code, 2)
        self.assertEqual(api.ran, [])
        self.assertIn("--max-attempts", self.index(root)["plans"]["pb__none__b01"]["error"])

    def test_review_required_plan_is_final_and_not_rerun(self):
        root = self.study(projects=(("pa", 8),))
        tid = "pa/features/f00.feature:10"
        api = S.FakeApi(unmeasured={(tid, "none")})
        self.assertEqual(run_eval(root, api, "--final", "--no-z"), 2)
        self.assertEqual(self.index(root)["plans"]["pa__none__b01"]["state"], "review_required")
        api2 = S.FakeApi()
        run_eval(root, api2, "--final", "--no-z")
        self.assertEqual(api2.ran, [])

    def test_a_plan_whose_evaluator_is_still_alive_is_not_resumed(self):
        import subprocess
        root = self.study(projects=(("pa", 8),))
        api = S.FakeApi()
        run_eval(root, api, "--final", "--no-z", "--arms", "none")
        plan_dir = root / "eval" / "pa__none__b01"
        run_id = json.loads((plan_dir / "plan.json").read_text())["run_id"]
        (plan_dir / "complete.json").unlink()
        for finished in plan_dir.glob("attempt-*.finished.json"):
            finished.unlink()
        sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)", "--run-id", run_id])
        try:
            self.assertEqual(lr_eval.live_evaluator_pids(run_id), [sleeper.pid])
            self.assertEqual(lr_eval.live_evaluator_pids(run_id + "-other"), [])
            api2 = S.FakeApi()
            self.assertEqual(run_eval(root, api2, "--final", "--no-z", "--arms", "none"), 2)
            self.assertEqual(api2.ran, [])
            self.assertIn("still running", self.index(root)["plans"]["pa__none__b01"]["error"])
        finally:
            sleeper.kill()
            sleeper.wait()
        api3 = S.FakeApi()
        self.assertEqual(run_eval(root, api3, "--final", "--no-z", "--arms", "none"), 0)
        self.assertEqual(api3.ran, [("pa", "none", True)])


class Verification(Base):
    def verify(self, root, *extra):
        import contextlib
        import io
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            code = lr_eval.main(["--study", str(root), "--no-reference-check", "--verify", *extra], api=S.FakeApi())
        return code, json.loads(buffer.getvalue())

    def test_a_run_authenticates_its_finished_plans_at_the_end(self):
        root = self.study(projects=(("pa", 8),))
        self.assertEqual(run_eval(root, S.FakeApi(), "--final"), 0)
        record = self.index(root)["verification"]
        self.assertTrue(record["ok"])
        self.assertEqual(record["checked"], 3)
        self.assertEqual({(r["processes"], r["interrupted_processes"]) for r in record["plans"].values()}, {(1, 0)})

    def test_no_verify_skips_it(self):
        root = self.study(projects=(("pa", 8),))
        self.assertEqual(run_eval(root, S.FakeApi(), "--final", "--no-verify"), 0)
        self.assertIsNone(self.index(root).get("verification"))
        code, report = self.verify(root)
        self.assertEqual((code, report["verified_plans"], report["ok"]), (0, 3, True))
        self.assertTrue(self.index(root)["verification"]["ok"])

    def test_changed_frozen_predictions_fail_the_verification_and_the_run(self):
        root = self.study(projects=(("pa", 8),))
        run_eval(root, S.FakeApi(), "--final")
        frozen = root / "eval" / "pa__none__b01" / "predictions.frozen.jsonl"
        frozen.write_text(frozen.read_text() + " ")
        code, report = self.verify(root)
        self.assertEqual(code, 2)
        self.assertEqual(list(report["failed"]), ["pa__none__b01"])
        self.assertIn("Frozen artifact changed", report["failed"]["pa__none__b01"])
        self.assertEqual(run_eval(root, S.FakeApi(), "--final"), 2)  # a later run reports it again

    def test_a_tampered_complete_json_is_detected(self):
        root = self.study(projects=(("pa", 8),))
        run_eval(root, S.FakeApi(), "--final")
        path = root / "eval" / "pa__mref__b01" / "complete.json"
        complete = json.loads(path.read_text())
        complete["records"][0]["integrity_gated_execution_passed"] = not complete["records"][0]["integrity_gated_execution_passed"]
        path.write_text(json.dumps(complete))
        code, report = self.verify(root)
        self.assertEqual(code, 2)
        self.assertIn("complete.json differs from the current native evidence", report["failed"]["pa__mref__b01"])

    def test_earlier_processes_without_a_finished_receipt_are_counted_not_rejected(self):
        root = self.study(projects=(("pa", 8),))
        run_eval(root, S.FakeApi(), "--final", "--no-z", "--arms", "none")
        plan_dir = root / "eval" / "pa__none__b01"
        # an earlier process (same plan and command) that was killed before it wrote a finished receipt
        (plan_dir / "attempt-1.started.json").write_text(next(plan_dir.glob("attempt-*.started.json")).read_text())
        code, report = self.verify(root)
        self.assertEqual((code, report["ok"], report["interrupted_processes"]), (0, True, 1))

    def test_the_last_process_must_have_finished_with_return_code_zero(self):
        root = self.study(projects=(("pa", 8),))
        run_eval(root, S.FakeApi(), "--final", "--no-z", "--arms", "none")
        plan_dir = root / "eval" / "pa__none__b01"
        finished = next(plan_dir.glob("attempt-*.finished.json"))
        record = json.loads(finished.read_text())
        record["returncode"] = 1
        finished.write_text(json.dumps(record))
        code, report = self.verify(root)
        self.assertEqual(code, 2)
        self.assertIn("return code 0", report["failed"]["pa__none__b01"])
        finished.unlink()
        code, report = self.verify(root)
        self.assertEqual(code, 2)
        self.assertIn("return code 0", report["failed"]["pa__none__b01"])

    def test_a_receipt_of_another_plan_is_rejected(self):
        root = self.study(projects=(("pa", 8),))
        run_eval(root, S.FakeApi(), "--final", "--no-z", "--arms", "none")
        plan_dir = root / "eval" / "pa__none__b01"
        started = next(plan_dir.glob("attempt-*.started.json"))
        record = json.loads(started.read_text())
        record["plan_sha256"] = "0" * 64
        started.write_text(json.dumps(record))
        code, report = self.verify(root)
        self.assertEqual(code, 2)
        self.assertIn("differs from its frozen plan", report["failed"]["pa__none__b01"])


class Concurrency(Base):
    def test_pool_is_bounded_and_actually_parallel(self):
        for parallel in (1, 2, 4):
            case = S.make_study(self.root / ("p%d" % parallel), projects=(("pa", 10), ("pb", 10), ("pc", 10)))
            api = S.FakeApi(delay=0.25)
            self.assertEqual(run_eval(case, api, "--final", parallel=parallel), 0)
            self.assertEqual(len(api.ran), 9)
            self.assertLessEqual(api.max_active, parallel)
            if parallel > 1:
                self.assertGreater(api.max_active, 1)
            self.assertEqual(self.index(case)["runs"][-1]["max_concurrent_plans"], parallel)

    def test_second_process_is_refused_while_the_lock_is_held(self):
        root = self.study(projects=(("pa", 6),))
        (root / "eval").mkdir()
        import fcntl
        with open(root / "eval" / "lr_eval.lock", "a") as held:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertEqual(run_eval(root, S.FakeApi(), "--final"), 1)

    def test_slow_plans_start_first(self):
        root = self.study(projects=(("python-docx", 10), ("coddy-agent", 10)))
        api = S.FakeApi()
        items = lr_eval.Evaluator(lr_eval.Study(root), api, {}, {"run_prefix": "x"}, workers=2, parallel=2,
                                  min_batch=5, max_batch=10, final=True).plan_items()
        self.assertTrue(items[0].project == "coddy-agent" and items[-1].project == "python-docx")

    def test_disk_guard_stops_scheduling(self):
        root = self.study(projects=(("pa", 6),))
        api = S.FakeApi()
        code = lr_eval.main(["--study", str(root), "--no-reference-check", "--min-free-gb", "1e9",
                                     "--final", "--min-batch", "5"], api=api)
        self.assertEqual(code, 4)
        self.assertEqual(api.ran, [])


class PlanContract(Base):
    def test_manifest_verifier_detects_changed_generation_evidence(self):
        root = self.study(projects=(("pa", 6),))
        api = S.FakeApi()
        run_eval(root, api, "--final", "--no-z", "--arms", "none")
        manifest = root / "eval" / "_inputs" / "pa__none__b01" / "batch_manifest.json"
        evaluator = lr_eval.Evaluator(lr_eval.Study(root), api, {}, {"run_prefix": "x"}, workers=2, parallel=1,
                                      min_batch=1, max_batch=10, final=True)
        protocol, seal = evaluator.verifier()(manifest)
        self.assertEqual(protocol["cells"], [{"id": "none", "backend": "opencode", "reference_policy": "none"}])
        self.assertEqual(len(seal["attempts"]), 6)
        victim = root / seal["attempts"][0]["dir"] / "prediction.json"
        victim.write_text(victim.read_text() + " ")
        with self.assertRaises(ValueError):
            evaluator.verifier()(manifest)

    def test_check_plan_rejects_a_different_command_line(self):
        root = self.study(projects=(("pa", 6),))
        api = S.FakeApi()
        run_eval(root, api, "--final", "--no-z", "--arms", "none")
        plan = json.loads((root / "eval" / "pa__none__b01" / "plan.json").read_text())
        evaluator = lr_eval.Evaluator(lr_eval.Study(root), api, {}, {"run_prefix": "lean-test"}, workers=2,
                                      parallel=1, min_batch=1, max_batch=10, final=True)
        item = lr_eval.Item(name="pa__none__b01", project="pa", arm="none", batch="b01", kind="arm", n_targets=6)
        evaluator.check_plan(plan, item, plan["target_ids"], plan["run_id"])  # unchanged: fine
        bad = json.loads(json.dumps(plan))
        bad["command"][bad["command"].index("--workers") + 1] = "3"
        with self.assertRaises(lr_eval.LeanError):
            evaluator.check_plan(bad, item, plan["target_ids"], plan["run_id"])
        bad = json.loads(json.dumps(plan))
        bad["command"][bad["command"].index("--metrics") + 1] = "all"
        with self.assertRaises(lr_eval.LeanError):
            evaluator.check_plan(bad, item, plan["target_ids"], plan["run_id"])

    def test_predictions_file_has_the_bytes_the_campaign_layer_writes(self):
        root = self.study(projects=(("pa", 6),))
        run_eval(root, S.FakeApi(), "--final", "--no-z", "--arms", "none")
        written = (root / "eval" / "_inputs" / "pa__none__b01" / "predictions.jsonl").read_text()
        tasks = json.loads((root / "bank" / "targets.json").read_text())["tasks"]
        expected = ""
        for task in tasks:
            job = [j for j in json.loads((root / "bank" / "jobs.json").read_text())["jobs"]
                   if j["target"] == task["instance_id"] and j["arm"] == "none"][0]
            prediction = json.loads((root / "lanes" / "0" / "frozen" / "runs" / job["job"] / "prediction.json").read_text())
            expected += json.dumps(prediction) + "\n"
        self.assertEqual(written, expected)

    def test_index_json_records_plans_without_outcomes(self):
        root = self.study(projects=(("pa", 8),))
        run_eval(root, S.FakeApi(), "--final")
        text = (root / "eval" / "index.json").read_text()
        index = json.loads(text)
        self.assertEqual(index["workers"], 2)
        self.assertEqual(set(index["plans"]), {"pa__Z__b01", "pa__mref__b01", "pa__none__b01"})
        for name, entry in index["plans"].items():
            self.assertEqual(entry["state"], "complete")
            self.assertEqual(entry["targets"], 8)
            self.assertTrue(entry["run_id"].startswith("lean-test-pa-"))
        for forbidden in ("passed", "pass_rate", "integrity_gated"):
            self.assertNotIn(forbidden, text)
        self.assertTrue((root / "eval" / "events.jsonl").is_file())

    def test_status_prints_counts_only(self):
        root = self.study(projects=(("pa", 8),))
        run_eval(root, S.FakeApi(), "--final")
        import contextlib
        import io
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            lr_eval.main(["--study", str(root), "--no-reference-check", "--status"], api=S.FakeApi())
        self.assertEqual(json.loads(buffer.getvalue())["plans_by_state"], {"complete": 3})

    def test_unregistered_study_is_refused(self):
        root = self.study(projects=(("pa", 8),))
        (root / "registration" / "plan.json").rename(root / "registration" / "plan.json.moved")
        self.assertEqual(run_eval(root, S.FakeApi(), "--final"), 1)

    def test_registered_config_hash_is_enforced(self):
        root = self.study(projects=(("pa", 8),))
        path = root / "registration" / "evaluation_config.json"
        path.write_text(path.read_text().replace("lean-test", "lean-edited"))
        self.assertEqual(run_eval(root, S.FakeApi(), "--final"), 1)


try:
    import lr_bank
except Exception:  # noqa: BLE001
    lr_bank = None


class HybridApi(S.FakeApi):
    """FakeApi, but the unchanged-fixture predictions come from the real initial_prediction when the runtime package is importable."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.real = None
        if os.path.isdir(lr_eval.SNAPSHOT_PARENT):
            try:
                self.real = lr_eval.NativeApi()
            except Exception:  # noqa: BLE001
                self.real = None

    def initial_prediction(self, root, task):
        return (self.real or super()).initial_prediction(root, task)


@unittest.skipUnless(lr_bank, "lr_bank.py is not importable here")
class BankCompat(Base):
    """The readers against a bank written by lr_bank's own fixture writer (arms with fillers, spec, test plan)."""

    def setUp(self):
        super().setUp()
        self.study_dir = self.root / "t_b_compat"
        arms = [{"id": "none", "reference_policy": "none", "kind": "primary", "packets": {"type": "empty"}},
                {"id": "none_b", "reference_policy": "none", "kind": "control", "packets": {"type": "empty"}},
                {"id": "u3", "reference_policy": "multiref", "kind": "primary", "packets": {"type": "dir"}}]
        lr_bank.make_fixture_bank(self.study_dir, n_targets=6, arms=arms, lanes=2)
        self.jobs = json.loads((self.study_dir / "bank" / "jobs.json").read_text())["jobs"]
        self.tasks = json.loads((self.study_dir / "bank" / "targets.json").read_text())["tasks"]
        by_id = {t["instance_id"]: (i, t) for i, t in enumerate(self.tasks)}
        for job in self.jobs:
            index, task = by_id[job["target"]]
            S.write_run(self.study_dir / "lanes" / str(job["lane"]) / "frozen" / "runs", job, task, index)
        config = json.loads(json.dumps(S.CONFIG))
        config["run_prefix"] = "lean-compat"
        config["projects"] = {t["project"]: {} for t in self.tasks}
        self.config = self.root / "evaluation_config.json"
        self.config.write_text(json.dumps(config, indent=2) + "\n")

    def run_eval(self, api, *extra):
        return lr_eval.main(["--study", str(self.study_dir), "--config", str(self.config), *COMMON, "--final",
                             "--bank-verify", "fast", *extra], api=api)

    def test_study_reads_a1_arm_table_and_fillers(self):
        study = lr_eval.Study(self.study_dir, self.config)
        self.assertEqual(list(study.arms), ["none", "none_b", "u3", "fill1", "fill2"])
        self.assertEqual(study.arms["fill1"]["kind"], "filler")
        self.assertEqual(study.arms["u3"]["reference_policy"], "multiref")

    def test_end_to_end_with_the_bank_check_and_unchanged_fixture_from_the_bank_blobs(self):
        api = HybridApi()
        self.assertEqual(self.run_eval(api), 0)
        index = self.index(self.study_dir)
        self.assertEqual(index["bank"]["mode"], "fast")
        self.assertEqual(index["bank"]["jobs"], len(self.jobs))
        names = plan_dirs(self.study_dir)
        project = self.tasks[0]["project"]
        self.assertEqual(names, sorted("%s__%s__b01" % (project, a) for a in ("Z", "fill1", "fill2", "none", "none_b", "u3")))
        # the control covers every registered target and equals initial_prediction on the bank blobs
        z_lines = (self.study_dir / "eval" / "_inputs" / ("%s__Z__b01" % project) / "predictions.jsonl").read_text().splitlines()
        self.assertEqual(len(z_lines), 6)
        if api.real is not None:
            for line, task in zip(z_lines, self.tasks):
                expected = api.real.initial_prediction(self.study_dir / "bank", task)
                self.assertEqual(json.loads(line), expected)
                self.assertEqual(expected["model_name_or_path"], "unchanged-fixture")
        # collect: every job has a row; fillers keep their kind
        import lr_collect
        rows, z_rows, meta = lr_collect.collect(lr_eval.Study(self.study_dir, self.config), final=True)
        self.assertEqual(meta["problems"], [])
        self.assertEqual(len(rows), len(self.jobs))
        self.assertEqual({r["kind"] for r in rows}, {"primary", "control", "filler"})
        self.assertEqual(len(z_rows), 6)

    def test_tampered_bank_stops_the_evaluation(self):
        victim = self.study_dir / "bank" / "jobs.json"
        victim.chmod(0o644)
        victim.write_text(victim.read_text() + " ")
        api = HybridApi()
        self.assertEqual(self.run_eval(api), 1)
        self.assertEqual(api.ran, [])


if __name__ == "__main__":
    unittest.main()
