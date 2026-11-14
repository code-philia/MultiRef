# 🤖 Runner

The runner gives every target to an [OpenCode](https://opencode.ai) agent once per *arm* (for example, the plain
prompt and the prompt plus the MulRef packet). Each attempt runs in a bubblewrap sandbox. All provider traffic goes
through a recording proxy, so token use and cost are measured per attempt. The tests the agent writes are then run
with [Req2Test-Bench](https://github.com/code-philia/Req2Test-Bench), and the results go into one table,
`per_attempt.csv`.

Run every script as `python3 -I -B <script>`; `-h` lists all options.

## 📋 Requirements

| Piece | Version | Setting |
|---|---|---|
| Python | 3.12 or newer (standard library only) | |
| OpenCode | 1.19.0 | `MULREF_OPENCODE`, or `opencode` in `MULREF_RUNTIME_BIN` |
| ripgrep | pinned build | `MULREF_RG`, or `rg` in `MULREF_RUNTIME_BIN` |
| bubblewrap | 0.9.0 | `MULREF_BWRAP` (default `/usr/bin/bwrap`) |
| Req2Test-Bench + Docker | installed release | `MULREF_EVAL_CONFIG` (evaluation config) |
| DeepSeek API key | | `DEEPSEEK_API_KEY` (live runs only) |

The binaries are checked against the sha256 values in `lr_pins.json`. `python3 -I -B lr_bank.py pins`
re-checks them; with other builds, update the hashes in `lr_pins.json` for your binaries. A live run needs 40 GiB
of free disk.

## 🧪 Offline test

```sh
MULREF_TEST_ROOT=/path/to/empty/scratch LR_TESTING=1 python3 -I -B tests/run_all.py
```

This uses a stub agent and a fake provider on 127.0.0.1 and needs no key. Tests that need the pinned binaries are
skipped when they are not found.

## 🚀 Running a study

A study is a folder that holds its targets, its plan and, later, every attempt and its result.

1. **Bank.** `lr_bank.build_bank(STUDY, schedule_seed=..., arms=[...])` (CLI: `lr_bank.py build`) writes
   `STUDY/bank/` (targets, prompts, packets, jobs) from the target storage under `MULREF_PREPARED_ROOT`; the expected
   layout is in the docstring of `build_bank`. Each arm names its packets: `{"type": "empty"}` for the plain prompt, or
   `{"type": "dir", "root": PACKETS, "manifest": MANIFEST}` for a packet folder such as the output of
   `mulref/scripts/build_packets.py` (manifest column names can be set with `key_column`, `h_column`, `sha_column`,
   `bytes_column`). `make_fixture_bank` in `lr_bank.py` writes a small example bank that shows the format.
2. **Plan.** Write `STUDY/registration/plan.json` (targets, arms, schedule seed, limits, lanes and evaluation config;
   `lr_bank.py plan-test` writes an example), then pin it:
   ```sh
   python3 -I -B lr_bank.py spec --study-dir STUDY --plan STUDY/registration/plan.json
   ```
3. **Spending limit.** The runner reserves money for each block of four attempts in a funding registry before it
   runs them, and stops when the limit is reached. Create the registry once, from this folder, with the helper of the
   test suite (`k` blocks at once, limit `cap_blocks` × USD 5.80):
   ```sh
   MULREF_TEST_ROOT=FOLDER python3 -I -B -c "import sys,json; sys.path[:0]=['tests']; import test_A2_harness as H; \
     print(json.dumps(H.build_registry('FOLDER/funding', k=7, cap_blocks=40)))"
   ```
   Export the printed `registry`, `legacy` and `legacy_sha256` as `MULREF_REGISTRY`, `MULREF_LEGACY_LEDGER` and
   `MULREF_LEGACY_SHA256`, then unset `MULREF_TEST_ROOT`.
4. **Generate.**
   ```sh
   python3 -I -B lr_run.py --study STUDY --check        # pins, plan and bank; spends nothing
   python3 -I -B lr_run.py --study STUDY --plan-only    # prints the schedule
   DEEPSEEK_API_KEY=<your key> python3 -I -B lr_run.py --study STUDY --live
   ```
   Run `--live` again to resume after a stop. `--status` prints progress. Exit codes: 0 done, 10 stopped early
   (STOP file, signal, spending limit, disk), 20 a block is on hold, 2 refused.
5. **Evaluate.** Write the study's evaluation config, register its path and sha256 in `plan.json` under
   `evaluation.config`, then score:
   ```sh
   python3 -I -B lr_eval.py --write-config STUDY/eval_config.json --run-prefix my-study
   python3 -I -B lr_eval.py --study STUDY --final
   ```
6. **Collect.**
   ```sh
   python3 -I -B lr_collect.py --study STUDY --final     # STUDY/per_attempt.csv, one row per attempt
   python3 -I -B lr_check.py all --study-dir STUDY --scratch SCRATCH --registry REG   # optional re-check
   ```

## ⚙️ Agent configuration

These values are pinned in `lr_pins.json`:

| Setting | Value |
|---|---|
| Agent | OpenCode 1.19.0, agent `build`, its own system prompt and tools, no subagents |
| Model | `deepseek-flash` at `https://api.deepseek.com` (OpenAI-compatible), temperature 0, thinking off |
| Context / output limit | 1,000,000 / 16,384 tokens per request |
| Limits per attempt | 60 model requests, 900 s, USD 1.45 |
| Sandbox | the workspace is the only writable folder; web tools and outside folders are denied |
| Prompt | the benchmark's prompt, then the packet (no packet for the plain arm) |

To use another provider or model, change `lr_pins.json` and the provider entry in `runtime_core/runtime/`; the
pinned runtime files are hashed, so re-pin them afterwards with `lr_bank.py pins`.

## 🔧 Environment variables

| Variable | Meaning |
|---|---|
| `MULREF_TEST_ROOT` | scratch folder for tests and test mode (not below `/tmp`); live runs refuse studies inside it |
| `MULREF_KEEP_OUT` | `:`-separated folders that must never hold a study or a registry |
| `MULREF_RUNTIME_BIN`, `MULREF_OPENCODE`, `MULREF_RG`, `MULREF_BWRAP` | where the binaries are |
| `MULREF_REGISTRY`, `MULREF_LEGACY_LEDGER`, `MULREF_LEGACY_SHA256` | the funding registry |
| `MULREF_EVAL_CONFIG` | the reference evaluation config; a study's config may differ from it only in `run_prefix` |
| `MULREF_PREPARED_ROOT`, `MULREF_PACKET_ROOT` | input folders of `lr_bank.py build` |
| `LR_TESTING=1` | test mode: fake provider, placeholder key, network guard (`LR_GUARD_LOG` logs blocked connections) |
| `DEEPSEEK_API_KEY` | provider key, needed by `--live` only |

## 📁 Files

| File | Role |
|---|---|
| `lr_bank.py` | pins, bank, plan and `study_spec.json` |
| `lr_run.py` | generation: lanes, blocks, spending limit, crash recovery |
| `lr_eval.py` | runs the written tests with Req2Test-Bench (no API key needed) |
| `lr_collect.py` | joins attempts and test results into `per_attempt.csv` |
| `lr_check.py` | read-only checks of pins, prompts and the money ledger |
| `lr_paths.py` | reads the environment variables above |
| `runtime_core/` | the sandbox, proxy and OpenCode runtime the runner drives |
| `lr_fakeprov.py`, `stub_agent/`, `tests/` | offline test harness |
