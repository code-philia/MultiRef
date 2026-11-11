"""Pinned native CLI adapters for the four-cell campaign.

The Responses provider is native: this module never translates tools or messages
between the Responses and Chat Completions protocols.
"""
from collections import Counter
import json
import os
from pathlib import Path
import pwd
import subprocess
import tempfile

from .opencode import config as opencode_config

VERSIONS = {"opencode": "1.19.0", "codex": "codex-cli 0.163.0"}
CELLS = [
    {"id": backend + "_" + policy, "backend": backend, "reference_policy": policy}
    for backend in ("opencode", "codex") for policy in ("none", "multiref")
]


def check_backends(runtime):
    """Probe executable versions without inheriting provider credentials."""
    for key in ("opencode", "codex", "bwrap", "rg"):
        path = Path(runtime[key])
        if not path.is_file() or not os.access(path, os.X_OK):
            raise ValueError("Missing executable: " + key)
    with tempfile.TemporaryDirectory(prefix="multiref-versions-") as directory:
        environment = {"PATH": os.defpath, "LANG": "C.UTF-8"}
        for kind in ("data", "config", "cache", "state"):
            environment["XDG_" + kind.upper() + "_HOME"] = str(Path(directory) / kind)
        for backend, expected in VERSIONS.items():
            result = subprocess.run([runtime[backend], "--version"], env=environment,
                                    capture_output=True, text=True, timeout=30, check=True)
            if result.stdout.strip() != expected:
                raise ValueError(f"{backend} requires {expected}; got {result.stdout.strip()}")


def sandbox(workspace, state, runtime, backend):
    """Outer filesystem isolation; each backend separately isolates shell networking."""
    command = [runtime["bwrap"], "--die-with-parent", "--new-session",
               "--unshare-user", "--unshare-pid"]
    for path in ("/usr", "/bin", "/sbin", "/lib", "/lib64", "/etc"):
        if Path(path).exists():
            command += ["--ro-bind", path, path]
    # An empty private home at the passwd location lets the CLI retain its normal
    # home discovery without exposing or overriding the operator's HOME/CODEX_HOME.
    user_home = pwd.getpwuid(os.getuid()).pw_dir
    command += ["--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp", "--tmpfs", "/run",
                "--dir", "/home", "--bind", str(state / "home"), user_home,
                "--bind", str(workspace), "/work", "--bind", str(state), "/state",
                "--ro-bind", runtime[backend], "/" + backend,
                "--dir", "/tools", "--ro-bind", runtime["rg"], "/tools/rg",
                "--ro-bind", str(workspace / "initial_packet.txt"), "/work/initial_packet.txt",
                "--dir", "/sandbox", "--dir", "/sandbox/bin",
                "--ro-bind", str(Path(__file__).with_name("sandbox_bash")), "/sandbox/bin/bash",
                "--chdir", "/work"]
    return command


def invocation(backend, model, base_url, requests):
    """Return native argv and a credential-free, explicit child environment."""
    environment = {"PATH": "/tools:/usr/bin:/bin", "LANG": "C.UTF-8",
                   "SHELL": "/sandbox/bin/bash", "DEEPSEEK_API_KEY": "local-study-placeholder"}
    for kind in ("data", "config", "cache", "state"):
        environment["XDG_" + kind.upper() + "_HOME"] = "/state/" + kind
    if backend == "opencode":
        cfg = opencode_config(model, base_url, requests)
        environment["OPENCODE_CONFIG_CONTENT"] = json.dumps(cfg)
        return ["/opencode", "run", "--pure", "--dir", "/work", "--format", "json",
                "--model", cfg["model"], "--title", "Req2Test frozen campaign"], environment
    if backend != "codex":
        raise ValueError("Unknown native backend")
    # Codex's own workspace sandbox protects command networking; the outer
    # namespace independently hides benchmark/evaluator/operator files.
    settings = {
        "model": model, "model_provider": "experiment",
        "approval_policy": "never", "sandbox_workspace_write.network_access": False,
        "model_reasoning_effort": "none", "web_search": "disabled",
        "model_context_window": 1_000_000, "model_auto_compact_token_limit": 950_000,
        "features.unbounded_connection_retries": False,
        "features.multi_agent": False,
        "model_providers.experiment.name": "DeepSeek native Responses",
        "model_providers.experiment.base_url": base_url,
        "model_providers.experiment.env_key": "DEEPSEEK_API_KEY",
        "model_providers.experiment.wire_api": "responses",
        "model_providers.experiment.requires_openai_auth": False,
        "model_providers.experiment.request_max_retries": 0,
        "model_providers.experiment.stream_max_retries": 0,
        "model_providers.experiment.supports_websockets": False,
    }
    argv = ["/codex", "exec", "--ignore-user-config", "--ignore-rules",
            "--ephemeral", "--skip-git-repo-check", "--json", "--color", "never",
            "--sandbox", "workspace-write", "--cd", "/work"]
    for key, value in settings.items():
        argv += ["-c", key + "=" + json.dumps(value)]
    return argv + ["-"], environment


def parse_backend_events(path, backend):
    if backend == "opencode":
        from .accounting import parse_events
        return parse_events(path)
    session, errors, warnings, tools, usage = None, [], [], Counter(), {}
    for line in Path(path).read_text(errors="replace").splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if event.get("type") == "thread.started":
            session = event.get("thread_id")
        if event.get("type") in ("error", "turn.failed"):
            errors.append(event.get("error", event.get("message", event)))
        if event.get("type") == "turn.completed":
            usage = event.get("usage", {})
        item = event.get("item", {})
        if event.get("type") == "item.completed" and item.get("type") == "error":
            warnings.append(item.get("message", item))
        if event.get("type") == "item.completed" and item.get("type") in (
                "command_execution", "mcp_tool_call", "file_change", "web_search"):
            tools[item["type"]] += 1
    return {"session": session, "tokens": usage, "errors": errors, "warnings": warnings,
            "tool_calls": dict(tools),
            "scope": "CLI diagnostics only; provider receipts own accounting."}


def inspect_first_request(request, backend, packet):
    """Check a native agent request, without imposing OpenCode's tool names on Codex."""
    if backend == "opencode":
        messages = request.get("messages", [])
        instructions = [m.get("content") for m in messages if m.get("role") == "system"]
        tools = [t.get("function", {}).get("name") for t in request.get("tools", [])]
        text = json.dumps(messages, ensure_ascii=False)
        packet_present = not packet.strip() or any(
            isinstance(m.get("content"), str) and packet.strip() in m["content"]
            for m in messages)
        # Some clients use text content parts rather than strings.
        packet_present |= bool(packet.strip()) and json.dumps(packet.strip(), ensure_ascii=False)[1:-1] in text
        return {"system_present": bool(instructions), "tool_registered": "bash" in tools,
                "packet_present": packet_present, "system": instructions}
    inputs = request.get("input", [])
    instructions = request.get("instructions")
    system = [instructions] if instructions else []
    if isinstance(inputs, list):
        system += [m.get("content") for m in inputs if isinstance(m, dict)
                   and m.get("role") in ("system", "developer")]
    serialized = json.dumps(inputs, ensure_ascii=False)
    return {
        "system_present": bool(system), "tool_registered": bool(request.get("tools")),
        "packet_present": not packet.strip() or
                          json.dumps(packet.strip(), ensure_ascii=False)[1:-1] in serialized,
        "system": system,
    }
