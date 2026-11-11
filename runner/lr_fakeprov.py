#!/usr/bin/env python3
"""LR fake provider and network guard.  TEST USE ONLY: nothing here is imported by a production run.

Two things live here:

1. install_network_guard(): a Python audit hook that REFUSES, before the action happens, any socket connect/sendto/bind to an
   address that is not loopback or AF_UNIX, any name lookup of a host that is not a loopback literal / localhost, and the spawn of
   a few network clients.  lr_run.py installs it at start-up in test mode (LR_TESTING=1), so a test run cannot reach the real
   provider even if a study spec pointed at it by mistake.  The hook is installed by lr_run.py itself because python3 -I ignores
   PYTHONPATH (a sitecustomize module cannot be used).

2. FakeProvider: a local fake DeepSeek chat-completions server (127.0.0.1 only).  It checks that the bearer key is the test
   placeholder (a real key can never be accepted), answers streaming and non-streaming requests with deterministic usage, and logs
   one JSON line per request.  Behaviour per request is steered by markers in the message text:

       [[PROV:HTTP500]]        answer 500 (upstream error -> the proxy records fault_no_retry, unknown liability)
       [[PROV:NOUSAGE]]        answer 200 without any usage (the proxy cannot settle the request -> unknown liability)
       [[PROV:DROP]]           send half of a streaming answer, then close (truncated body)
       [[PROV:SLOW=<s>]]       sleep <s> seconds before answering
       [[PROV:TOKENS=<in>,<out>]]  report exactly these prompt/completion tokens

The module is standard library only.  Run it stand-alone for a manual look:  python3 -I -B lr_fakeprov.py --port 0 --log LOGFILE
"""
import argparse
import hashlib
import json
import os
import re
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.dont_write_bytecode = True

TEST_KEY = "LR-TEST-PLACEHOLDER-KEY-NOT-A-SECRET"
LOOPBACK = {"127.0.0.1", "localhost", "::1"}
DENY_EXEC = {"curl", "wget", "nc", "ncat", "netcat", "ssh", "scp", "sftp", "telnet", "ftp", "socat"}
TARIFF = {"cache_miss": 300, "cache_hit": 6, "output": 1200}      # nanodollars per token, as runtime/campaign_budget.usage_cost

_guard_state = {"installed": False, "log": None}


# ------------------------------------------------------------------------------------------------------------ network guard
def _guard_log(message):
    path = _guard_state["log"] or os.environ.get("LR_GUARD_LOG")
    if not path:
        return
    try:
        with open(path, "a") as stream:
            stream.write("%.3f pid=%d %s\n" % (time.time(), os.getpid(), message))
    except OSError:
        pass


def _host_ok(host):
    if host is None:
        return True
    if isinstance(host, bytes):
        host = host.decode("latin-1")
    return str(host) in LOOPBACK


def _hook(event, args):
    try:
        if event in ("socket.connect", "socket.sendto"):
            address = args[1]
            if isinstance(address, tuple):
                host = address[0]
                if not (_host_ok(host) or host == "0.0.0.0"):
                    _guard_log("BLOCKED %s %r" % (event, address))
                    raise RuntimeError("NETGUARD: blocked %s to %r" % (event, address))
        elif event == "socket.bind":
            address = args[1]
            if isinstance(address, tuple) and not _host_ok(address[0]):
                _guard_log("BLOCKED bind %r" % (address,))
                raise RuntimeError("NETGUARD: blocked bind to %r" % (address,))
        elif event in ("socket.getaddrinfo", "socket.gethostbyname", "socket.gethostbyname_ex", "socket.gethostbyaddr"):
            if not _host_ok(args[0]):
                _guard_log("BLOCKED %s %r" % (event, args[0]))
                raise RuntimeError("NETGUARD: blocked name lookup %r" % (args[0],))
        elif event == "subprocess.Popen":
            name = os.path.basename(str(args[0]))
            if name in DENY_EXEC:
                _guard_log("BLOCKED spawn %s" % name)
                raise RuntimeError("NETGUARD: blocked spawn of %s" % name)
    except RuntimeError:
        raise
    except Exception as error:      # a guard bug must never relax the guard silently
        _guard_log("GUARD-ERROR %r on %s" % (error, event))
        raise RuntimeError("NETGUARD: internal error, refusing %s" % event)


def install_network_guard(log=None):
    """Install the audit hook once per process (hooks cannot be removed).  Idempotent."""
    if _guard_state["installed"]:
        return
    _guard_state["installed"] = True
    _guard_state["log"] = log
    sys.addaudithook(_hook)


def guard_installed():
    return _guard_state["installed"]


def guard_selftest():
    """Positive control: a connect to a non-loopback address must be refused BEFORE any packet is sent.  Returns True when it was."""
    import socket
    if not guard_installed():
        return False
    stream = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        stream.settimeout(0.2)
        stream.connect(("192.0.2.1", 9))        # TEST-NET-1, never routed; the hook raises first
    except RuntimeError as error:
        return "NETGUARD" in str(error)
    except OSError:
        return False
    finally:
        stream.close()
    return False


# ------------------------------------------------------------------------------------------------------------ cost helpers
def usage_cost_nano(usage):
    """Cache-aware cost in nanodollars exactly as runtime/campaign_budget.usage_cost (independent re-implementation for tests)."""
    inputs, outputs = usage["prompt_tokens"], usage["completion_tokens"]
    hits = usage.get("prompt_cache_hit_tokens", 0)
    return (inputs - hits) * TARIFF["cache_miss"] + hits * TARIFF["cache_hit"] + outputs * TARIFF["output"]


MARKER = re.compile(r"\[\[PROV:([A-Z0-9_]+)(?:=([^\]]*))?\]\]")


def _texts(messages):
    for message in messages:
        content = message.get("content")
        if isinstance(content, str):
            yield content
        elif isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and isinstance(part.get("text"), str):
                    yield part["text"]


class FakeProvider:
    """Local fake DeepSeek endpoint.  base_url is http://127.0.0.1:PORT (the proxy appends /chat/completions)."""

    def __init__(self, log_path=None, key=TEST_KEY, port=0):
        self.key = key
        self.log_path = log_path
        self.lock = threading.Lock()
        self.requests = 0
        self.inflight = 0
        self.max_inflight = 0
        self.bad_keys = 0
        self.paths = {}
        self.total_cost_nano = 0
        self.total_prompt = 0
        self.total_completion = 0
        self.cost_by_target = {}
        self.records = []
        provider = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_):
                pass

            def reply_json(self, code, value):
                body = json.dumps(value).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(body)
                self.close_connection = True

            def do_POST(self):
                self.connection.settimeout(60)
                with provider.lock:
                    provider.requests += 1
                    provider.inflight += 1
                    provider.max_inflight = max(provider.max_inflight, provider.inflight)
                    provider.paths[self.path] = provider.paths.get(self.path, 0) + 1
                    number = provider.requests
                record = {"n": number, "path": self.path, "status": None}
                try:
                    if self.path not in ("/chat/completions", "/v1/chat/completions"):
                        record["status"] = 404
                        return self.reply_json(404, {"error": {"message": "unknown path"}})
                    auth = self.headers.get("Authorization", "")
                    if auth != "Bearer " + provider.key:
                        with provider.lock:
                            provider.bad_keys += 1
                        record.update(status=401, badkey=True)
                        return self.reply_json(401, {"error": {"message": "bad key (test placeholder required)"}})
                    length = int(self.headers.get("Content-Length", 0))
                    raw = self.rfile.read(length)
                    body = json.loads(raw)
                    messages = body.get("messages") or []
                    text = "\n".join(_texts(messages))
                    marks = {m.group(1): m.group(2) for m in MARKER.finditer(text)}
                    target = re.search(r"\[\[TARGET:([^\]]+)\]\]", text)
                    record.update(stream=bool(body.get("stream")), messages=len(messages),
                                  body_sha256=hashlib.sha256(raw).hexdigest()[:16], marks=sorted(marks),
                                  target=target.group(1) if target else None)
                    if "SLOW" in marks:
                        time.sleep(float(marks["SLOW"] or 1))
                    if "HTTP500" in marks:
                        record["status"] = 500
                        return self.reply_json(500, {"error": {"message": "injected upstream failure"}})
                    prompt = max(10, len(raw) // 4)
                    completion = 50
                    if "TOKENS" in marks:
                        prompt, completion = (int(x) for x in marks["TOKENS"].split(","))
                    later_turn = any(m.get("role") in ("assistant", "tool") for m in messages)
                    hits = prompt // 2 if later_turn else 0
                    usage = {"prompt_tokens": prompt, "completion_tokens": completion, "total_tokens": prompt + completion,
                             "prompt_cache_hit_tokens": hits, "prompt_cache_miss_tokens": prompt - hits}
                    with_usage = "NOUSAGE" not in marks
                    record["status"] = 200
                    if body.get("stream"):
                        self.send_response(200)
                        self.send_header("Content-Type", "text/event-stream")
                        self.send_header("Connection", "close")
                        self.end_headers()
                        head = {"id": "chatcmpl-fake%d" % number, "object": "chat.completion.chunk", "created": 0,
                                "model": body.get("model"), "choices": [{"index": 0, "delta": {"role": "assistant", "content": "do"},
                                                                         "finish_reason": None}]}
                        self.wfile.write(("data: " + json.dumps(head) + "\n\n").encode())
                        self.wfile.flush()
                        if "DROP" in marks:
                            record["status"] = "dropped"
                            self.close_connection = True
                            return
                        tail = dict(head, choices=[{"index": 0, "delta": {"content": "ne"}, "finish_reason": "stop"}])
                        self.wfile.write(("data: " + json.dumps(tail) + "\n\n").encode())
                        if with_usage:
                            last = {"id": head["id"], "object": "chat.completion.chunk", "created": 0, "model": body.get("model"),
                                    "choices": [], "usage": usage}
                            self.wfile.write(("data: " + json.dumps(last) + "\n\n").encode())
                        self.wfile.write(b"data: [DONE]\n\n")
                        self.wfile.flush()
                        self.close_connection = True
                    else:
                        answer = {"id": "chatcmpl-fake%d" % number, "object": "chat.completion", "created": 0, "model": body.get("model"),
                                  "choices": [{"index": 0, "message": {"role": "assistant", "content": "done"}, "finish_reason": "stop"}]}
                        if with_usage:
                            answer["usage"] = usage
                        self.reply_json(200, answer)
                    if with_usage and record["status"] == 200:
                        cost = usage_cost_nano(usage)
                        record.update(usage=usage, cost_nano=cost)
                        with provider.lock:
                            provider.total_cost_nano += cost
                            provider.total_prompt += prompt
                            provider.total_completion += completion
                            key = record.get("target") or "?"
                            provider.cost_by_target[key] = provider.cost_by_target.get(key, 0) + cost
                except (BrokenPipeError, ConnectionResetError):
                    record["status"] = record["status"] or "client_gone"
                except Exception as error:
                    record["error"] = type(error).__name__
                    try:
                        self.reply_json(500, {"error": {"message": "fake provider error"}})
                    except OSError:
                        pass
                finally:
                    with provider.lock:
                        provider.inflight -= 1
                        provider.records.append(record)
                        if provider.log_path:
                            with open(provider.log_path, "a") as stream:
                                stream.write(json.dumps(record, sort_keys=True) + "\n")

        self.server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def url(self):
        return "http://127.0.0.1:%d" % self.server.server_port

    def start(self):
        self.thread.start()
        return self

    def stop(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    def stats(self):
        with self.lock:
            return {"requests": self.requests, "max_inflight": self.max_inflight, "bad_keys": self.bad_keys,
                    "total_cost_nano": self.total_cost_nano, "total_prompt": self.total_prompt,
                    "total_completion": self.total_completion, "paths": dict(self.paths)}

    def __enter__(self):
        return self.start()

    def __exit__(self, *_):
        self.stop()


def main(argv=None):
    ap = argparse.ArgumentParser(description="LR fake provider (loopback only)")
    ap.add_argument("--port", type=int, default=0)
    ap.add_argument("--log", default=None)
    ap.add_argument("--seconds", type=float, default=0, help="stop after this many seconds (0 = until killed)")
    args = ap.parse_args(argv)
    install_network_guard()
    provider = FakeProvider(log_path=args.log, port=args.port).start()
    print(provider.url, flush=True)
    try:
        time.sleep(args.seconds if args.seconds > 0 else 10 ** 9)
    except KeyboardInterrupt:
        pass
    provider.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
