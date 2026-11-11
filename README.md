# MulRef

MulRef builds a *reference packet* for an LLM test-generation agent. For a requirement written as Gherkin steps, it finds step
definitions in the agent's own workspace (the historical test code of the project) and appends verbatim excerpts of them to the
agent's prompt. The excerpts are chosen by gap-guided retrieval: after each choice, the words of the requirement's steps that are still
uncovered drive the next choice, within a per-language byte budget. Nothing is generated; every excerpt line is a line of a workspace
file. Python (behave), Go (godog) and Java (Cucumber) workspaces are supported. The method is described in `mulref/docs/method.md`.

This repository holds two things:

* `mulref/` the packet builder (standard library; tree-sitter only for Go and Java targets);
* `runner/` the experiment runner: it runs an OpenCode agent in a bubblewrap sandbox against a model API for every target and arm
  (bare prompt, or prompt plus packet), records the attempts, and can score them with the Req2Test-Bench evaluator.

Not included: the benchmark, any data, results, logs, figures, comparison methods, analysis and statistics scripts, and API keys.

## Layout
```
mulref/
  src/multiref/        the method (import name: multiref); config.json holds its parameters
  scripts/             prepare_inputs.py  build_packets.py  verify_packets.py
  tests/               unit tests (synthetic targets)
  docs/method.md       the algorithm, step by step
runner/
  lr_*.py              bank, generation, evaluation, collection, checks (see runner/README.md)
  runtime_core/        the runtime the runner drives (pinned by sha256)
  stub_agent/ lr_fakeprov.py  tests/    offline test harness
```

## Requirements
Linux, Python 3.12 or newer. Python targets need no parser (`ast`). For Go and Java targets: `pip install tree-sitter==0.25.2 tree-sitter-go==0.25.0 tree-sitter-java==0.23.5`
(or `pip install ./mulref`, or point `--parser-path` at a folder made with `pip install --target DIR` of these three packages; CPython 3.12 wheels).
Keep the exact versions: packet bytes depend on the parse trees. The runner needs bubblewrap, ripgrep and
OpenCode 1.19.0 (exact builds, see `runner/lr_pins.json`) and, for scoring, a Req2Test-Bench installation with Docker (`lr_eval.py --write-config`, `MULREF_EVAL_CONFIG`). Binary locations: `MULREF_RUNTIME_BIN`,
`MULREF_OPENCODE`, `MULREF_RG`, `MULREF_BWRAP`; a real study needs 40 GiB of free disk and `DEEPSEEK_API_KEY` for `--live`. Run every script
as `python3 -I -B <script>`.

## 1. Prepare inputs from Req2Test-Bench
`mulref/scripts/prepare_inputs.py` assembles the per-target inputs directory the builder reads (`task.json`, `prompt.txt`, `repo`) from
a task storage laid out as described in its docstring and in `mulref/src/multiref/task.py`:
```
python3 -I -B mulref/scripts/prepare_inputs.py --source STORAGE --unit-glob 'units_*' --trace-file TRACE.json --out inputs
```
`TRACE.json` stands for the name of the per-target JSON file with the keys `language`, `instance_id`, `project` and `features` (see the docstring of
`prepare_inputs.py`); each target folder also holds `prompt.txt` and `view/repo`.
The storage itself is produced from the benchmark; it is not part of this repository.

## 2. Build the MulRef packets
```
python3 -I -B mulref/scripts/build_packets.py --inputs inputs --out packets --jobs 4 [--parser-path DIR]
```
This writes `packets/<h16>/packet.txt` (empty when a target gets no packet) and `packets/manifest.csv` (sha256 and size of each packet).
`mulref/scripts/verify_packets.py` rebuilds packets and compares their hashes with a manifest you supply (recorded packet hashes are not shipped). Unit tests:
`cd mulref && python3 -I -B -m unittest discover -s tests`.

## How the prompt is formed
The agent receives `<base prompt>\n<common guidance (empty)>\n\n<packet>` (packet empty in the bare arm). The base prompt is part of the
benchmark and is not shipped. The packet ends with the work order's steps A to C copied from the base prompt. Agent settings are listed in
`runner/README.md`.

To try the builder without the benchmark, read `mulref/tests/test_packets.py`: it writes a small synthetic inputs folder and builds a packet.

## 3. Run the agent study
Read `runner/README.md` first. Test everything offline before any paid call: the offline suite uses a stub agent, a fake provider on
127.0.0.1 and scratch registries, and needs no key:
```
cd runner
MULREF_TEST_ROOT=/path/to/empty/scratch LR_TESTING=1 python3 -I -B tests/run_all.py
```
A real study then follows the steps of `runner/README.md`: build a bank from the inputs and the packet tree, register the plan, pin
the spec, run `lr_run.py --check`, `--plan-only` and `--live` (`DEEPSEEK_API_KEY` in the environment), then evaluate and collect with
`lr_eval.py` and `lr_collect.py`. `lr_eval.py` and `lr_collect.py` are kept because they are the only way the runner produces the
per-attempt pass/fail table; they contain no statistics.

### Notes on the runner
* Defaults: attempt limits of 60 model requests, 900 s and USD 1.45 (limits, see `lr_pins.json`); provider and model are pinned in `lr_pins.json` (an OpenAI-compatible
  chat-completions API at https://api.deepseek.com, model deepseek-flash). Because the pins and the runtime files are hashed, changing
  the provider or model means changing the pins and the runtime package; this is deliberate, to make runs comparable.
* A second model was run through a patched copy of the runtime (endpoint and key variable, request settings of the model's maker,
  retry on rate limits, price table, an output-token ceiling of 32,000 per request, an OpenCode model entry, and a 3600 s attempt
  limit). That patch touches about a dozen runtime files and is not part of this repository.
* Identifiers such as `u3` / `rbu3` (names of packet-tree types and families) are historical names kept so that the bank layout and the
  hashed behaviour stay identical: `u3` is the MulRef packet tree, `rbu3` a second comparison family.
* `runner/runtime_core/` is the study runtime with the package and schema names renamed and the comparison-method module removed; see
  `runner/README.md` (Provenance).
* The benchmark and all data are not included.

License: to be added.
