# Lean runner

Runs a paired generation study and joins the results into one table. For every target and every arm (bare, or with a reference packet appended to
the prompt) an OpenCode agent writes tests inside a bubblewrap sandbox; all provider traffic goes through a recording proxy, and every block of
four attempts is reserved in a funding registry before it is paid. The Req2Test-Bench evaluator scores the files; `per_attempt.csv` has one row
per attempt. Linux, Python 3.12 or newer, standard library only. Run every script as `python3 -I -B <script>`; `-h` lists all options.

## Files
- `lr_paths.py` the settings (below); the only code that reads locations from the environment.
- `lr_bank.py` pins, bank (targets, prompts, packets, jobs), lane files and protocol, `study_spec.json`; commands `build plan-test spec verify pins`.
- `lr_run.py` generation: lanes, blocks, funding registry, stop-loss, HOLD and STOP files, crash recovery; modes `--check --plan-only --status --live`.
- `lr_eval.py` evaluation per (project, arm, batch) with Req2Test-Bench plus an unchanged-fixture control (arm Z); run it without any API key.
- `lr_collect.py` joins lanes and evaluation records into `per_attempt.csv` (+ `per_attempt.meta.json`, `z_controls.csv`).
- `lr_check.py` read-only checks: pins, run prompts, ledger against registry, receipt re-parse.
- `lr_fakeprov.py`, `stub_agent/opencode_stub.py` fake provider, network guard and stand-in agent (tests only). `lr_pins.json` pinned hashes, versions, limits.
- `runtime_core/` the 24 runtime files the runner imports. Their inventory is pinned by sha256; a changed, added or removed file is refused at every start.
- `tests/` offline tests; `tests/run_all.py` runs the modules one by one.

## A study, step by step
1. Bank: `lr_bank.build_bank` (CLI `lr_bank.py build`) writes `bank/`. Note: this builder expects the folder layout of the original study
   (units `pda pdb c78 cd41 cd68`, `MULREF_PREPARED_ROOT/inputs/u3_<unit>/` with `summary_u3.json`, `SHA256SUMS_u3_<unit>`, a FINAL marker and
   `targets/<h16>/{base_prompt.txt,view/repo,u3/packet.txt,u3/metadata.json}`, packets under `MULREF_PACKET_ROOT` as `packets/` + `MANIFEST.csv`).
   That layout is not what `prepare_inputs.py` / `build_packets.py` write; the real-study bank builder is released for transparency, not as a
   general tool. For your own data use the offline harness: `make_fixture_bank` writes a small synthetic bank (see `tests/`) and shows the
   bank format; an arm of type `dir` takes a packet tree plus a manifest CSV.
2. Write `registration/plan.json` (sections as in `make_test_plan`: targets, arms, schedule seed, limits, funding lanes and caps, evaluation), then
   `python3 -I -B lr_bank.py spec --study-dir DIR --plan DIR/registration/plan.json`: `study_spec.json` pins plan, bank, runner files, binaries and limits.
3. Funding registry, once per study family (the runner never creates one; the command below uses the test helper `build_registry` of the
   offline suite, because no separate registry tool is shipped). From this folder, with `MULREF_TEST_ROOT` set to the folder that will hold it:
   `python3 -I -B -c "import sys,json; sys.path[:0]=['tests']; import test_A2_harness as H; print(json.dumps(H.build_registry('<folder>/funding', k=7, cap_blocks=40)))"`
   (`k` blocks at once, spend ceiling `cap_blocks` x USD 5.80; the per-attempt and per-block amounts are limits, not measured costs). Export the printed `registry`, `legacy`, `legacy_sha256` as `MULREF_REGISTRY`,
   `MULREF_LEGACY_LEDGER`, `MULREF_LEGACY_SHA256` (or use the `lr_run.py` flags of the same names) and unset `MULREF_TEST_ROOT` again.
4. `lr_run.py --study DIR --check`, then `--plan-only`, then `DEEPSEEK_API_KEY=... lr_run.py --study DIR --live`; rerun to resume. Exit codes: 0 all
   blocks settled, 10 stopped early (STOP file, signal, stop-loss, disk), 20 HOLD (a block is left open in the registry; no resolver is shipped), 2 refused.
5. `lr_eval.py --write-config OUT --run-prefix P` copies the reference evaluation config with a new `run_prefix`; register its path and sha256 in the
   plan's `evaluation.config`; then `lr_eval.py --study DIR --final`.
6. `lr_collect.py --study DIR --final` writes `per_attempt.csv` (21 columns, one row per attempt; `pass` is empty when not measured).
   `lr_check.py all --study-dir DIR --scratch SCRATCH --registry REG` re-checks the finished study.
Study folder: `registration/ bank/ study_spec.json lanes/<k>/frozen/{protocol.json,campaign_budget.json,runs/<job>/} status.json lane_events.jsonl
eval/ per_attempt.csv`. A study stays bound to the runner folder that wrote its spec (paths are recorded in it).

## Settings (environment variables, read when needed)
- `MULREF_TEST_ROOT` scratch tree (not below /tmp). Test mode and the tests accept studies, registries and ledgers only below it; `--live` refuses them below it.
- `MULREF_KEEP_OUT` optional list (`:`-separated) of trees that must never hold a study or a registry.
- `MULREF_RUNTIME_BIN` folder with `opencode` and `rg` (default `bin/` next to the scripts); `MULREF_OPENCODE`, `MULREF_RG`, `MULREF_BWRAP` name one
  binary each (`bwrap` default `/usr/bin/bwrap`).
- `MULREF_REGISTRY`, `MULREF_LEGACY_LEDGER`, `MULREF_LEGACY_SHA256` funding registry; defaults of the `lr_run.py` flags, recorded in `study_spec.json`.
- `MULREF_EVAL_CONFIG` reference evaluation config (default of `lr_eval.py --reference-config`); a study's config must equal it except `run_prefix`.
- `MULREF_SOURCE_PROTOCOL` optional protocol file the pins are cross-checked against; `MULREF_PREPARED_ROOT`, `MULREF_PACKET_ROOT` inputs of
  `build_bank`. Without them those commands refuse or skip.
- `LR_TESTING=1` test mode (fake provider on 127.0.0.1, placeholder key, network guard); `LR_GUARD_LOG` file for blocked connections;
  `DEEPSEEK_API_KEY` provider key, needed by `--live` only (`lr_eval.py` removes it from its environment).
- Fixed in `lr_pins.json`: 60 requests, 900 s and USD 1.45 per attempt, model deepseek-flash at https://api.deepseek.com, sha256 of OpenCode 1.19.0,
  rg and bwrap 0.9.0. A run needs 40 GiB free disk to start.

## The agent and the prompt
Each attempt runs `opencode` 1.19.0 (agent `build`, its own system prompt and tools, no custom system prompt, no subagents, temperature 0,
thinking off, 60 steps) inside bubblewrap; the workspace is the only writable tree, web tools, subagents and external directories are denied.
The model is `deepseek-flash` through an OpenAI-compatible API (context 1,000,000 tokens, output limit 16,384 per request). The prompt is
`<base prompt>\n<common guidance (empty)>\n\n<packet>`; the packet is empty for the bare arm. The base prompt comes from the benchmark and is
not shipped.

## Provenance of the runtime package
`runtime_core/` is the runtime used for the paper runs with these changes only: the package name and the schema-name prefix were renamed
(`runtime_core`, `mulref.`), the comparison-method module and the method table were removed (`arms/registry.py` lists the bare control arm N and the MulRef arm G),
and the default schedule seed was renamed. The pins (`lr_pins.json`) were re-derived for these files with `lr_bank.snapshot_inventory`; they are
therefore not equal to the hashes recorded by the original runs, and the optional cross-check against the original protocol file
(`MULREF_SOURCE_PROTOCOL`) does not apply to this package. Study banks always pass an explicit schedule seed.
The `kapua` flag: kapua is one of the eight benchmark projects; the evaluator's record-count check rejects its passes, so `lr_eval.py` refuses it unless `--allow-kapua` is given.
Arm ids such as `u3` (the MulRef packet tree) and `rbu3` (a second comparison family kept in `DEFAULT_ARMS` for compatibility with the bank layout) are historical.

## External pieces
OpenCode 1.19.0, ripgrep and bubblewrap (user namespaces, `unshare`): the exact binaries whose hashes are in `lr_pins.json`. For `lr_eval.py`: an installed
Req2Test-Bench release (its config names `source_root`, `home`, dependencies; PyYAML and whatever the release needs, Docker included). A DeepSeek key (`DEEPSEEK_API_KEY`) for `--live`.
Pinned sha256: OpenCode 1.19.0 `135ac3f8...4871fd`, ripgrep `e62198eb...974849`, bubblewrap 0.9.0 `e3189038...30f71` (full values in `lr_pins.json`);
they are distribution-specific builds. `python3 -I -B lr_bank.py pins` re-verifies them; with other builds the pins have to be re-derived for your binaries.

## Tests
`MULREF_TEST_ROOT=/path/to/empty/scratch python3 -I -B tests/run_all.py`. Tests that need the pinned binaries skip when `MULREF_RUNTIME_BIN`
does not provide them; everything else needs only bwrap.
