<h1 align="center">MulRef</h1>

<p align="center"><strong>Information gap-guided retrieval for project-specific test generation agents</strong></p>

<p align="center">
    <a href="https://www.python.org/">
        <img alt="Python 3.12+" src="https://img.shields.io/badge/Python-3.12+-1f425f.svg?color=purple">
    </a>
    <img alt="Languages" src="https://img.shields.io/badge/targets-Python%20%7C%20Go%20%7C%20Java-blue">
    <img alt="Agent" src="https://img.shields.io/badge/agent-OpenCode%201.19.0-green">
</p>

---

Code for *Enhancing Project-Specific Test Generation Agent via Information Gap-Guided Retrieval*.

## 👋 Overview

Given a requirement written as Gherkin steps, MulRef picks code from the project's own test history (step
definitions and the helpers they use) and appends verbatim excerpts of it to the prompt of a test-generation agent.
Each choice is driven by the *information gap*: the words of the requirement's steps that the references chosen so
far do not yet cover. Retrieval stops when the gap is covered, when no remaining code adds a missing word, or when
the byte budget is full.

The repository has two parts:

| Folder | What it does |
|---|---|
| [`mulref/`](mulref) | 📦 builds a reference packet for every target (Python/behave, Go/godog, Java/Cucumber) |
| [`runner/`](runner) | 🤖 runs an OpenCode agent on every target, with or without the packet, and scores the tests with [Req2Test-Bench](https://github.com/code-philia/Req2Test-Bench) |

## 🕹️ Set Up

Linux and Python 3.12 or newer. The packet builder uses only the standard library for Python targets; Go and Java
targets need tree-sitter at these exact versions, since packet bytes depend on the parse trees:

```sh
git clone https://github.com/code-philia/MultiRef.git && cd MultiRef
python3 -m pip install ./mulref     # installs tree-sitter 0.25.2, tree-sitter-go 0.25.0, tree-sitter-java 0.23.5
```

Test the installation:

```sh
cd mulref && python3 -I -B -m unittest discover -s tests && cd ..
```

The runner additionally needs [OpenCode](https://opencode.ai) 1.19.0, ripgrep, bubblewrap and, for scoring, an
installed [Req2Test-Bench](https://github.com/code-philia/Req2Test-Bench) with Docker
(see [runner/README.md](runner/README.md#-requirements)).

## 🚀 Usage

### 1. Prepare the inputs

Export the benchmark targets into a task storage (one folder per target with the prompt, the requirement and the
project workspace; the layout is in the help of the script), then link them into an inputs folder:

```sh
python3 -I -B mulref/scripts/prepare_inputs.py --source STORAGE --unit-glob 'units_*' \
  --trace-file trace.json --out ~/mulref-work/inputs
```

### 2. Build the reference packets

```sh
python3 -I -B mulref/scripts/build_packets.py --inputs ~/mulref-work/inputs --out ~/mulref-work/packets --jobs 4
```

This writes `packets/<target>/packet.txt` (empty when a target gets no packet) and `packets/manifest.csv` with the
sha256 and size of each packet. To check that a later build gives the same packets:

```sh
python3 -I -B mulref/scripts/verify_packets.py --inputs ~/mulref-work/inputs --check mulref=~/mulref-work/packets/manifest.csv
```

The agent's prompt is the benchmark's prompt followed by the packet; with an empty packet the agent gets the plain
prompt.

### 3. Run the agent and score the tests

First run the offline suite. It uses a stub agent and a fake provider, so it needs no API key:

```sh
cd runner
MULREF_TEST_ROOT=~/mulref-work/scratch LR_TESTING=1 python3 -I -B tests/run_all.py
```

A real study runs every target with and without the packet, then scores the tests:

```sh
python3 -I -B lr_run.py --study STUDY --check          # checks pins, plan and bank; spends nothing
DEEPSEEK_API_KEY=<your key> python3 -I -B lr_run.py --study STUDY --live
python3 -I -B lr_eval.py --study STUDY --final          # runs the tests with Req2Test-Bench
python3 -I -B lr_collect.py --study STUDY --final       # writes STUDY/per_attempt.csv
```

How to create a study folder, the settings and the agent configuration are in [runner/README.md](runner/README.md).

> [!NOTE]
> The benchmark, data, results and API keys are not part of this repository.

## 📖 Documentation

| Topic | Document |
|---|---|
| The retrieval algorithm, step by step | [mulref/docs/method.md](mulref/docs/method.md) |
| Parameters of the method (budgets, thresholds) | [mulref/src/multiref/config.json](mulref/src/multiref/config.json) |
| Inputs format | [mulref/src/multiref/task.py](mulref/src/multiref/task.py) |
| Runner: study folders, settings, agent configuration | [runner/README.md](runner/README.md) |
