"""Receipt-preserving native DeepSeek Chat Completions / Responses proxy."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import threading
import time
import urllib.error
import urllib.request

from .artifacts import save
from .budget import valid_usage
from .transport import (drain_stream, preserve_exception_partial, preserve_http_error_body, redacted_transport_error,
                        request_body, retained_usage_diagnostics, upstream_metadata, usage_from_receipt)


def canonical_request(raw, model, wire, output_limit=16384):
    original = json.loads(raw)
    if wire == "chat":
        body = request_body(raw, model)
        if body.get("n", 1) != 1 or isinstance(body.get("n"), bool):
            raise ValueError("One completion required")
        body.pop("n", None)
        body.pop("reasoning_effort", None)
        body.pop("max_completion_tokens", None)
        body["thinking"] = {"type": "disabled"}
        body["max_tokens"] = min(body["max_tokens"], output_limit)
        content_keys = ("messages", "tools", "tool_choice")
    elif wire == "responses":
        body = json.loads(raw)
        if body.get("model") != model or not isinstance(body.get("input"), (list, str)):
            raise ValueError("Unapproved model or missing Responses input")
        if body.get("previous_response_id") or body.get("conversation"):
            raise ValueError("Campaign requires stateless complete conversation history")
        maximum = body.get("max_output_tokens", output_limit)
        if type(maximum) is not int or maximum < 1:
            raise ValueError("Invalid output limit")
        body["max_output_tokens"] = min(maximum, output_limit)
        body["reasoning"] = {"effort": "none"}
        body["store"] = False
        body["background"] = False
        content_keys = ("instructions", "input", "tools", "tool_choice", "parallel_tool_calls")
    else:
        raise ValueError("Unsupported wire protocol")
    body["temperature"] = 0
    preserved = {key: original.get(key) == body.get(key) for key in content_keys}
    if not all(preserved.values()):
        raise ValueError("Conversational content changed")
    return original, body, {
        "wire": wire, "content_fields_unchanged": preserved, "workflow_injection": False,
        "changed_top_level_keys": sorted(k for k in set(original) | set(body)
                                         if original.get(k) != body.get(k)),
    }


def responses_usage(raw, streaming):
    answer, finished = None, False
    if streaming:
        for line in raw.splitlines():
            if not line.startswith(b"data:"):
                continue
            value = line[5:].strip()
            if not value or value == b"[DONE]":
                continue
            event = json.loads(value)
            if event.get("type") in ("response.completed", "response.incomplete"):
                answer = event.get("response")
                finished = True
            elif event.get("type") in ("response.failed", "error"):
                raise ValueError("Provider Responses failure")
    else:
        answer = json.loads(raw)
        finished = answer.get("status") in ("completed", "incomplete")
    usage = answer.get("usage") if isinstance(answer, dict) else None
    if not isinstance(usage, dict):
        return None, False
    inputs, outputs = usage.get("input_tokens"), usage.get("output_tokens")
    cached = (usage.get("input_tokens_details") or {}).get("cached_tokens", 0)
    if any(type(n) is not int or n < 0 for n in (inputs, outputs, cached)) or cached > inputs:
        return None, False
    normalized = {"prompt_tokens": inputs, "completion_tokens": outputs,
                  "total_tokens": inputs + outputs, "prompt_cache_hit_tokens": cached,
                  "prompt_cache_miss_tokens": inputs - cached}
    if "total_tokens" in usage and usage["total_tokens"] != inputs + outputs:
        return None, False
    return normalized, finished


class NativeForwarder:
    """Every accepted POST corresponds to one reservation and at most one upstream call."""

    def __init__(self, environment, output, budget, *, wire, max_output_tokens=16384):
        self.output = Path(output)
        self.output.mkdir(parents=True, exist_ok=False)
        self.wire, self.budget = wire, budget
        self.model = environment.get("DEEPSEEK_MODEL", "deepseek-flash")
        self.key = environment["DEEPSEEK_API_KEY"]
        endpoint = "/responses" if wire == "responses" else "/chat/completions"
        self.url = environment.get("DEEPSEEK_BASE_URL", "https://api.deepseek.com").rstrip("/") + endpoint
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def reply(self, code, message):
                body = json.dumps({"error": {"message": message, "type": "bounded_transport"}}).encode()
                try:
                    self.send_response(code)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                except OSError:
                    pass

            def do_POST(self):
                self.connection.settimeout(30)
                if self.path != "/v1" + endpoint:
                    self.reply(403, "Only the frozen native endpoint is permitted")
                    return
                try:
                    length = int(self.headers.get("Content-Length", 0))
                    if not 0 < length <= 4_000_000:
                        raise ValueError("Request size")
                    raw = self.rfile.read(length)
                    client, body, delta = canonical_request(raw, parent.model, wire, max_output_tokens)
                except Exception:
                    self.reply(400, "Invalid native request")
                    return
                admission = budget.admit()
                if admission is None:
                    self.reply(503, "Local budget gate closed; no upstream request sent")
                    return
                number, phase = admission
                directory = parent.output / f"{number:04d}"
                record = {"started_at": time.time(), "state": "pending_no_receipt",
                          "model": parent.model, "wire": wire, "phase": phase,
                          "request_number": number}
                started, fault = time.monotonic(), None
                transport = {"response_started": False, "stage": "preparing_request", "upstream_http": None}
                try:
                    directory.mkdir()
                    (directory / "client_request.raw").write_bytes(raw)
                    save(directory / "client_request.json", client)
                    save(directory / "request.json", body)
                    save(directory / "request_delta.json", delta)
                    save(directory / "receipt.json", record)
                    request = urllib.request.Request(
                        parent.url, data=json.dumps(body).encode(),
                        headers={"Authorization": "Bearer " + parent.key, "Content-Type": "application/json"})
                    transport["stage"] = "upstream_open"
                    with urllib.request.urlopen(request, timeout=25) as response:
                        transport["upstream_http"] = upstream_metadata(response)
                        disconnected = False
                        self.close_connection = True
                        try:
                            self.send_response(200)
                            self.send_header("Content-Type", response.headers.get("Content-Type", "application/json"))
                            self.send_header("Connection", "close")
                            transport["response_started"] = True
                            self.end_headers()
                        except OSError:
                            disconnected = True
                        transport["stage"] = "streaming_body"
                        with (directory / "response.raw").open("wb") as receipt:
                            answer, disconnected_during = drain_stream(response, receipt, self.wfile)
                        transport["stage"] = "usage_validation"
                        usage, finished = (responses_usage(answer, bool(body.get("stream"))) if wire == "responses"
                                           else usage_from_receipt(answer, bool(body.get("stream"))))
                        if not finished or not valid_usage(usage):
                            raise ValueError("Missing complete provider usage receipt")
                        record.update(state="complete", usage=usage,
                                      client_disconnected=disconnected or disconnected_during)
                        transport.update(stage="complete", body_bytes=len(answer),
                                         terminal_usage={"state": "complete", "finished": True, "valid_usage": True})
                except Exception as error:
                    fault = {"type": type(error).__name__, "http_status": getattr(error, "code", None)}
                    record.update(state="fault_no_retry", fault=fault,
                                  billing="Unknown unless a complete raw usage receipt is retained")
                    parser = responses_usage if wire == "responses" else usage_from_receipt
                    transport["error"] = redacted_transport_error(error)
                    transport.update(retained_usage_diagnostics(directory / "response.raw", parser,
                                                                bool(body.get("stream"))))
                    partial = preserve_exception_partial(error, directory)
                    if partial is not None:
                        transport["exception_partial"] = partial
                    if isinstance(error, urllib.error.HTTPError):
                        transport["upstream_http"] = upstream_metadata(error)
                        transport["http_error_body"] = preserve_http_error_body(error, directory)
                    if not transport["response_started"]:
                        self.reply(503, "Provider fault; no upstream retry")
                    self.close_connection = True
                finally:
                    record["seconds"] = time.monotonic() - started
                    record["transport"] = transport
                    try:
                        save(directory / "receipt.json", record)
                    except OSError:
                        fault = {"type": "ReceiptPersistenceError"}
                    finally:
                        budget.finish(fault, record.get("usage"))

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = False
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def base_url(self):
        return f"http://127.0.0.1:{self.server.server_port}/v1"

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *_):
        self.server.shutdown()
        self.server.server_close()  # Wait for paid response draining, even on CLI timeout.
        self.thread.join(timeout=2)
