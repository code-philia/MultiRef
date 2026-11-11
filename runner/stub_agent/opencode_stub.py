#!/usr/bin/python3 -B
"""STUB OpenCode for the LR fake tree.  TEST USE ONLY.

It stands in for `/opencode run --pure --dir /work --format json --model experiment/deepseek-flash ...` inside the unchanged bwrap
sandbox of campaign._execute.  It reads the prompt from stdin, sends REQUESTS chat-completions requests through the receipt proxy
(the base URL comes from OPENCODE_CONFIG_CONTENT, exactly where the real OpenCode reads it) and writes one test file into /work/repo.

It never opens a connection to anything but the proxy on 127.0.0.1, never reads a credential other than the placeholder key the
campaign puts in its environment, and never imports anything outside the standard library.

Steering markers inside the prompt text (stdin):
    [[STUB:WRITE=<path>]]       file to create below /work/repo (content: a tiny valid test)
    [[STUB:REQUESTS=<n>]]       number of sequential requests (default 1); later requests carry the earlier turns
    [[STUB:SLEEP=<s>]]          sleep <s> seconds BEFORE the first request (keeps the attempt "running")
    [[STUB:SLEEP_AFTER=<s>]]    sleep <s> seconds after the last request
    [[STUB:EXIT=<n>]]           exit code (default 0)
    [[STUB:FAULT_NO_SYSTEM]]    send no system message  -> first_request_validation fails -> infrastructure_error
    [[STUB:NO_BASH_TOOL]]       register no bash tool   -> first_request_validation fails -> infrastructure_error
    [[STUB:NONSTREAM]]          use a non-streaming request
Markers of the form [[PROV:...]] are ignored here; they stay in the user message for the fake provider.
"""
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

VERSION = "1.19.0"


def marks(text):
    found = {}
    for match in re.finditer(r"\[\[STUB:([A-Z_]+)(?:=([^\]]*))?\]\]", text):
        found[match.group(1)] = match.group(2)
    return found


def emit(event):
    print(json.dumps(event), flush=True)


def post(url, key, body, stream):
    request = urllib.request.Request(url, data=json.dumps(body).encode(),
                                     headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=60) as response:
        raw = response.read()
    usage, content = None, ""
    if stream:
        for line in raw.splitlines():
            if line.startswith(b"data:"):
                value = line[5:].strip()
                if not value or value == b"[DONE]":
                    continue
                part = json.loads(value)
                if part.get("usage"):
                    usage = part["usage"]
                for choice in part.get("choices", []):
                    content += (choice.get("delta") or {}).get("content") or ""
    else:
        answer = json.loads(raw)
        usage = answer.get("usage")
        content = (answer["choices"][0]["message"] or {}).get("content") or ""
    return usage, content


def main(argv):
    if argv[:1] == ["--version"]:
        print(VERSION)
        return 0
    if argv[:1] != ["run"]:
        print("stub opencode: unsupported arguments", file=sys.stderr)
        return 64
    prompt = sys.stdin.read()
    steer = marks(prompt)
    config = json.loads(os.environ["OPENCODE_CONFIG_CONTENT"])
    base = config["provider"]["experiment"]["options"]["baseURL"]
    host = urllib.parse.urlparse(base).hostname
    if host != "127.0.0.1":
        print("stub opencode: refusing a non-loopback base URL", file=sys.stderr)
        return 97
    model = config["model"].split("/", 1)[1]
    key = os.environ.get("DEEPSEEK_API_KEY", "")
    session = "ses_stub0001"
    emit({"type": "step_start", "sessionID": session, "part": {"type": "step-start"}})
    if "SLEEP" in steer:
        time.sleep(float(steer["SLEEP"] or 1))
    system = {"role": "system", "content": "You are a stub coding agent for an offline test. Use the bash tool."}
    messages = [] if "FAULT_NO_SYSTEM" in steer else [system]
    messages.append({"role": "user", "content": prompt})
    tools = [] if "NO_BASH_TOOL" in steer else [{"type": "function", "function": {
        "name": "bash", "description": "run a shell command",
        "parameters": {"type": "object", "properties": {"command": {"type": "string"}}, "required": ["command"]}}}]
    stream = "NONSTREAM" not in steer
    tokens = {"input": 0, "output": 0, "reasoning": 0, "cache": {"read": 0, "write": 0}}
    failed = False
    for number in range(int(steer.get("REQUESTS") or 1)):
        body = {"model": model, "messages": messages, "temperature": 0, "max_tokens": 16384, "stream": stream}
        if tools:
            body.update(tools=tools, tool_choice="auto")
        if stream:
            body["stream_options"] = {"include_usage": True}
        try:
            usage, content = post(base.rstrip("/") + "/chat/completions", key, body, stream)
        except (urllib.error.URLError, OSError, ValueError) as error:
            emit({"type": "error", "sessionID": session, "error": {"name": type(error).__name__}})
            failed = True
            break
        if usage:
            tokens["input"] += usage.get("prompt_tokens", 0)
            tokens["output"] += usage.get("completion_tokens", 0)
            tokens["cache"]["read"] += usage.get("prompt_cache_hit_tokens", 0)
        messages = messages + [{"role": "assistant", "content": content or "ok"},
                               {"role": "user", "content": "continue"}]
    if not failed and steer.get("WRITE"):
        target = os.path.join("/work/repo", steer["WRITE"])
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(target, "w") as stream_out:
            stream_out.write("def test_stub_generated():\n    assert True\n")
        emit({"type": "tool_use", "sessionID": session, "part": {"tool": "write", "state": {"status": "completed"}}})
    emit({"type": "step_finish", "sessionID": session, "part": {"type": "step-finish", "tokens": tokens, "cost": 0}})
    if "SLEEP_AFTER" in steer:
        time.sleep(float(steer["SLEEP_AFTER"] or 1))
    if failed:
        return 1
    return int(steer.get("EXIT") or 0)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
