"""Shared helpers of the lane tests (no tests in here).

A scratch universe below MULREF_TEST_ROOT: fixture banks, a scratch parent registry built with the REAL ParentFundingRegistry
(test_A2_harness.build_registry), a fake provider on 127.0.0.1, a stub "opencode" that sends two chat requests through the receipt
proxy, and a mini lane loop that is the sequence of campaign.run_campaign (reserve -> admit -> claim -> _execute x4 -> settle).
"""
import hashlib
import json
import os
import shutil
import socket
import stat
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

LR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(LR))
sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.dont_write_bytecode = True
import lr_bank  # noqa: E402
import lr_check  # noqa: E402
import lr_paths  # noqa: E402

if not lr_paths.test_root():
    raise RuntimeError("MULREF_TEST_ROOT is not set: point it at an empty scratch folder (see README.md)")
SCRATCH = Path(lr_paths.test_root()) / "a1"

_PINS = lr_bank.load_pins()
sys.path.insert(0, _PINS["snapshot"]["import_root"])


def pinned_tools_available():
    """True when the OpenCode, rg and bwrap binaries named by the settings are exactly the pinned ones (present, executable, same sha256)."""
    for entry in _PINS["runtime"].values():
        path = Path(entry["path"])
        if not (path.is_file() and os.access(path, os.X_OK) and lr_bank.sha_file(path) == entry["sha256"]):
            return False
    return True


REAL_TOOLS = pinned_tools_available()
SKIP_NO_TOOLS = "needs the pinned OpenCode, rg and bwrap binaries (set MULREF_RUNTIME_BIN, see README.md)"


def assert_scratch(path):
    """Registry / ledger objects may only be built below the scratch directory."""
    p = str(Path(path).resolve())
    assert p.startswith(str(SCRATCH.resolve())), "not scratch: " + p
    return Path(path)


_FRESH = __import__("itertools").count()


def fresh_dir(name):
    base = SCRATCH / "tests"
    base.mkdir(parents=True, exist_ok=True)
    path = base / ("%s_%d_%d_%d" % (name, int(time.time()), os.getpid(), next(_FRESH)))
    path.mkdir(parents=True, exist_ok=False)
    return path


def make_registry(root: Path, max_active=7):
    """A scratch parent registry over an empty (drained) legacy ledger.  The one helper that creates registries is
    test_A2_harness.build_registry; this only renames its answer."""
    assert_scratch(root)
    import test_A2_harness as harness
    info = harness.build_registry(root, k=max_active)
    return {"registry_path": info["registry"], "legacy_ledger": info["legacy"], "legacy_sha256": info["legacy_sha256"]}


def stub_toolbox(dirpath: Path) -> dict:
    """Runtime entries for the three binaries that need no real OpenCode or rg: the stub agent (it answers --version), a stub rg and the
    system bubblewrap, each with its own sha256.  Portable stand-ins for the pinned binaries."""
    dirpath = Path(dirpath)
    dirpath.mkdir(parents=True, exist_ok=True)
    agent = dirpath / "opencode"
    agent.write_bytes((LR / "stub_agent" / "opencode_stub.py").read_bytes())
    agent.chmod(0o755)
    rg = dirpath / "rg"
    rg.write_text("#!/bin/sh\nexit 0\n")
    rg.chmod(0o755)
    bwrap = lr_paths.runtime_path("bwrap")
    return {"opencode": {"path": str(agent), "sha256": lr_bank.sha_file(agent), "version": "1.19.0"},
            "rg": {"path": str(rg), "sha256": lr_bank.sha_file(rg)},
            "bwrap": {"path": bwrap, "sha256": lr_bank.sha_file(bwrap)}}


def fixture_pins(dirpath: Path) -> dict:
    """The shipped pins with the three binaries replaced by stub_toolbox(dirpath): hashes, version and inventory checks stay real."""
    import copy
    pins = copy.deepcopy(lr_bank.load_pins())
    pins["runtime"] = stub_toolbox(dirpath)
    return pins


def open_registry(cfg):
    from runtime_core.runtime import campaign
    assert_scratch(cfg["registry_path"])
    return campaign._funding_registry({**cfg, "namespace": "unused"})


STUB_SOURCE = '''#!/usr/bin/python3
import json, os, pathlib, sys, urllib.request
cfg = json.loads(os.environ["OPENCODE_CONFIG_CONTENT"])
base = cfg["provider"]["experiment"]["options"]["baseURL"]
prompt = sys.stdin.read()
def ask(messages):
    body = {"model": "deepseek-flash", "messages": messages, "max_tokens": 4096, "stream": False,
            "tools": [{"type": "function", "function": {"name": "bash", "description": "run a command",
                                                          "parameters": {"type": "object", "properties": {}}}}]}
    req = urllib.request.Request(base + "/chat/completions", data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json", "Authorization": "Bearer " + os.environ["DEEPSEEK_API_KEY"]})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read())
messages = [{"role": "system", "content": "stub system prompt"}, {"role": "user", "content": prompt}]
answer = ask(messages)
messages += [answer["choices"][0]["message"], {"role": "user", "content": "continue"}]
ask(messages)
print(json.dumps({"type": "step_finish", "sessionID": "stub-session", "part": {"tokens": {"input": 1, "output": 1}, "cost": 0}}))
'''


def make_stub(dirpath: Path) -> dict:
    stub = dirpath / "stub_opencode"
    stub.write_text(STUB_SOURCE)
    stub.chmod(0o755)
    return {"path": str(stub), "sha256": lr_bank.sha_file(stub), "version": "1.19.0"}


class FakeProvider:
    """DeepSeek chat-completions look-alike on 127.0.0.1: always a complete answer with usage."""

    def __init__(self, usage=None, fail_after=None):
        self.requests = []
        self.usage = usage or {"prompt_tokens": 1200, "completion_tokens": 20, "total_tokens": 1220,
                               "prompt_cache_hit_tokens": 1000, "prompt_cache_miss_tokens": 200}
        self.fail_after = fail_after
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length", 0))
                raw = self.rfile.read(length)
                outer.requests.append(raw)
                if outer.fail_after is not None and len(outer.requests) > outer.fail_after:
                    self.send_response(500)
                    self.end_headers()
                    return
                body = json.dumps({"id": "fake", "object": "chat.completion", "model": "deepseek-flash",
                                   "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
                                   "usage": outer.usage}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def base_url(self):
        return "http://127.0.0.1:%d" % self.server.server_port

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *_):
        self.server.shutdown()
        self.server.server_close()


_REAL_CONNECT = socket.socket.connect


def install_network_guard():
    """Refuse every connection that is not loopback (the tests never leave the machine)."""
    def guarded(self, address):
        host = address[0] if isinstance(address, tuple) else address
        if self.family in (socket.AF_INET, socket.AF_INET6) and host not in ("127.0.0.1", "::1", "localhost"):
            raise OSError("network guard: refused connection to %r" % (host,))
        return _REAL_CONNECT(self, address)
    socket.socket.connect = guarded


def environment_for_execute():
    """The only credential-looking value: an obvious placeholder, never a real key."""
    os.environ["DEEPSEEK_API_KEY"] = "placeholder-not-a-key"
    for name in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY"):
        os.environ.pop(name, None)
    os.environ["NO_PROXY"] = "127.0.0.1,localhost"


def setup_lane(study_dir, k, namespace, cap, registry_cfg, jobs):
    """Create lane root, protocol.json, ledger, registry registration and materialised inputs (what the lane loop of lr_run.py does)."""
    from runtime_core.runtime.campaign_budget import CampaignLedger
    study = Path(study_dir)
    root = study / "lanes" / str(k) / "frozen"
    root.mkdir(parents=True)
    assert_scratch(root)
    lr_bank.materialise_lane(study, root, jobs)
    protocol = lr_bank.lane_protocol(study, root, namespace, cap)
    raw = lr_bank.protocol_bytes(protocol)
    (root / "protocol.json").write_bytes(raw)
    (root / "protocol.sha256").write_text(hashlib.sha256(raw).hexdigest() + "\n")
    ledger = CampaignLedger(root / "campaign_budget.json", campaign_usd=cap, qualification_usd=min(20, cap), attempt_usd=1.45)
    (root / "dispatch.lock").touch()
    parent = open_registry(registry_cfg)
    parent.register_study(namespace, hashlib.sha256(raw).hexdigest(), ledger.path)
    return {"root": root, "protocol": protocol, "protocol_path": root / "protocol.json", "ledger": ledger,
            "parent": parent, "namespace": namespace}


def run_block(study_dir, lane, block_id, jobs, *, settle=True, execute=None):
    """reserve_block -> admit_block -> claim_block -> 4 x _execute -> settle_block (campaign.run_campaign's sequence)."""
    from runtime_core.runtime import campaign
    names = [j["job"] for j in jobs]
    parent, ledger, ns = lane["parent"], lane["ledger"], lane["namespace"]
    ok, why = parent.reserve_block(ns, block_id, names, "main", wires={n: "chat" for n in names})
    assert ok, why
    ok, why = ledger.admit_block(block_id, names, "main")
    assert ok, why
    parent.claim_block(ns, block_id)
    run = execute or campaign._execute
    results = []
    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = []
        for job in jobs:
            task, cell = lr_bank.task_for_job(study_dir, job)
            futures.append(pool.submit(run, lane["protocol_path"], lane["protocol"], task, cell, "main", ledger))
        for future in futures:
            try:
                results.append(future.result())
            except Exception as error:  # noqa: BLE001 - reported to the test
                results.append(error)
    if settle:
        parent.settle_block(ns, block_id)
    return results


def fixture_with_runtime(name, *, n_targets=8, lanes=2, arms=None, max_active=7, requests_limit=None):
    """Fixture bank whose spec uses the stub agent, the fake-provider URL (set later per run) and a scratch registry."""
    base = fresh_dir(name)
    registry = make_registry(base / "reg", max_active=max_active)
    stub = make_stub(base)
    toolbox = stub_toolbox(base / "tools")
    runtime = {"opencode": stub, "rg": toolbox["rg"], "bwrap": toolbox["bwrap"]}
    return base, registry, runtime
