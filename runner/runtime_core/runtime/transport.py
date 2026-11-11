"""Bounded generation transport with campaign reservations and explicit sampling.

No retry. Local budget denial is not a provider failure. Client disconnects do
not stop collection of an already-paid upstream response. This module does not
start a server or load credentials at import time.
"""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from email.utils import parsedate_to_datetime
import hashlib
import http.client
import json
from pathlib import Path
import threading
import time
import urllib.error
import urllib.request

from .artifacts import save
from .budget import PhaseBudget, valid_usage


def upstream_metadata(response):
    """Bounded protocol facts only; never persist arbitrary header values."""
    status = getattr(response, "status", getattr(response, "code", None))
    result = {"status": status if type(status) is int and 100 <= status <= 599 else None,
              "version": {9: "HTTP/0.9", 10: "HTTP/1.0", 11: "HTTP/1.1", 20: "HTTP/2"}.get(
                  getattr(response, "version", getattr(getattr(response, "fp", None), "version", None))),
              "headers": {}}
    headers = getattr(response, "headers", None)
    if headers is None:
        return result
    allowed = {"content-type", "content-length", "transfer-encoding", "connection",
               "content-encoding", "date", "retry-after"}
    try:
        for name, value in headers.items():
            name = name.lower()
            if name not in allowed or name in result["headers"]:
                continue
            # Convert only recognized syntax into facts. An unexpected value is
            # not logged, even in an allowlisted header that could echo a key.
            value = str(value)[:512].strip()
            if name == "content-type":
                mime = value.partition(";")[0].strip().lower()
                parsed = mime if mime in ("text/event-stream", "application/json", "text/plain") else "other"
            elif name == "content-length" or name == "retry-after" and value.isascii() and value.isdigit():
                parsed = int(value) if value.isascii() and value.isdigit() and len(value) <= 12 else "invalid"
            elif name in ("date", "retry-after"):
                try:
                    parsed = parsedate_to_datetime(value).isoformat()
                except (ValueError, TypeError, OverflowError):
                    parsed = "invalid"
            else:
                tokens = [token.strip().lower() for token in value.split(",")]
                permitted = {"chunked", "gzip", "deflate", "br", "identity", "close", "keep-alive"}
                parsed = ", ".join(tokens) if tokens and all(t in permitted for t in tokens) else "other"
            result["headers"][name] = parsed
    except (AttributeError, TypeError, ValueError, OverflowError):
        result["headers_state"] = "unavailable"
    return result


def redacted_transport_error(error):
    """Category-specific messages omit arbitrary exception strings and URLs."""
    categories = (
        (http.client.IncompleteRead, "IncompleteRead", "Upstream HTTP body or chunk framing ended early."),
        (http.client.RemoteDisconnected, "RemoteDisconnected", "Upstream closed before sending a complete HTTP response."),
        (urllib.error.HTTPError, "HTTPError", "Upstream returned an HTTP error status."),
        (urllib.error.URLError, "URLError", "Upstream connection could not be established."),
        (json.JSONDecodeError, "JSONDecodeError", "Provider response was not valid JSON or SSE."),
        (TimeoutError, "TimeoutError", "A socket or receipt-drain deadline expired."),
        (ValueError, "ValueError", "Provider response or usage validation failed."),
        (OSError, "OSError", "An I/O operation failed while collecting the provider receipt."),
    )
    category, message = next(((name, message) for kind, name, message in categories
                              if isinstance(error, kind)),
                             ("OtherTransportError", "Transport operation failed; arbitrary exception text omitted."))
    result = {"category": category, "message": message}
    partial = getattr(error, "partial", None)
    if isinstance(partial, (bytes, bytearray)):
        # read1 can raise while consuming chunk framing. Do not concatenate
        # ambiguous bytes into the canonical provider body or forward them.
        result.update(partial_bytes=len(partial), partial_sha256=hashlib.sha256(partial).hexdigest(),
                      partial_appended_to_body=False)
    expected = getattr(error, "expected", None)
    if type(expected) is int and expected >= 0:
        result["expected_additional_bytes"] = expected
    errno = getattr(error, "errno", None)
    if type(errno) is int:
        result["errno"] = errno
    return result


def preserve_exception_partial(error, directory):
    """Retain ambiguous HTTP partial bytes separately; never treat as body."""
    partial = getattr(error, "partial", None)
    if not isinstance(error, http.client.IncompleteRead) or not isinstance(partial, (bytes, bytearray)) or not partial:
        return None
    retained = bytes(partial[:65536])
    result = {"path": "response_exception_partial.raw", "bytes": len(partial),
              "retained_bytes": len(retained), "truncated": len(partial) > len(retained),
              "sha256": hashlib.sha256(partial).hexdigest(),
              "retained_sha256": hashlib.sha256(retained).hexdigest(),
              "appended_to_body": False, "used_for_usage": False}
    try:
        (Path(directory) / result["path"]).write_bytes(retained)
        result["state"] = "retained_separately"
    except OSError:
        result["state"] = "persistence_error"
    return result


def preserve_http_error_body(error, directory):
    """A second failure reading an HTTP error must not hide the first fault."""
    result = {}
    try:
        raw = error.read(65536)
        (Path(directory) / "http_error.raw").write_bytes(raw)
        result.update(state="retained", bytes=len(raw))
    except Exception as secondary:
        result.update(state="collection_error", error=redacted_transport_error(secondary))
        partial = preserve_exception_partial(secondary, directory)
        if partial is not None:
            result["exception_partial"] = partial
    return result


def retained_usage_diagnostics(path, parser, streaming):
    """Observe canonical retained bytes without settling a failed transport."""
    path = Path(path)
    if not path.is_file():
        return {"body_bytes": 0, "terminal_usage": {"state": "body_not_received", "finished": False,
                                                     "valid_usage": False}}
    try:
        # The drainer admits at most 8 MB plus its final 64 KiB read before
        # raising. Bound diagnostic parsing independently of file size.
        size = path.stat().st_size
        if size > 8_000_000 + 65536:
            return {"body_bytes": size, "terminal_usage": {"state": "diagnostic_size_limit",
                                                             "finished": None, "valid_usage": None}}
        usage, finished = parser(path.read_bytes(), streaming)
        valid = valid_usage(usage)
        state = "complete" if finished and valid else "missing_terminal" if not finished else "invalid_usage"
        return {"body_bytes": size, "terminal_usage": {"state": state, "finished": bool(finished),
                                                         "valid_usage": bool(valid)}}
    except Exception as error:
        try:
            size = path.stat().st_size
        except OSError:
            size = None
        return {"body_bytes": size,
                "terminal_usage": {"state": "parser_error", "finished": None, "valid_usage": None,
                                   "error": redacted_transport_error(error)}}


def request_body(raw, model):
    data = json.loads(raw)
    if data.get('model') != model or not isinstance(data.get('messages'), list):
        raise ValueError('Unapproved model or missing messages')
    maximum = data.get('max_tokens', 16384)
    if type(maximum) is not int or maximum < 1:
        raise ValueError('Invalid output limit')
    data['max_tokens'] = min(maximum, 16384)
    if data.get('stream'):
        data['stream_options'] = {**data.get('stream_options', {}), 'include_usage': True}
    return data


def usage_from_receipt(raw, streaming):
    if not streaming:
        answer = json.loads(raw)
        return answer.get('usage'), bool(answer.get('choices'))
    usage, finished = None, False
    for line in raw.splitlines():
        if line.startswith(b'data:'):
            value = line[5:].strip()
            if value == b'[DONE]':
                finished = True
            elif value:
                part = json.loads(value)
                if part.get('error'):
                    raise ValueError('Provider stream error')
                if part.get('usage'):
                    usage = part['usage']
    return usage, finished


def drain_stream(response, receipt, client, clock=time.monotonic, seconds=240):
    """Always retain the upstream body even if the CLI is stopped at a boundary."""
    started, raw, disconnected = clock(), bytearray(), False
    while True:
        if clock() - started > seconds:
            raise TimeoutError('Upstream deadline')
        chunk = response.read1(65536)
        if not chunk:
            return bytes(raw), disconnected
        raw.extend(chunk)
        receipt.write(chunk)
        receipt.flush()
        if len(raw) > 8_000_000:
            raise ValueError('Response size')
        if not disconnected:
            try:
                client.write(chunk)
                client.flush()
            except OSError:
                disconnected = True


class Forwarder:
    def __init__(self, environment, output, budget=None, max_output_tokens=16384):
        self.output = Path(output)
        self.output.mkdir(parents=True, exist_ok=True)
        if any(self.output.iterdir()):
            raise RuntimeError('Provider receipt directory must be fresh')
        if budget is None:
            raise ValueError('A shared campaign budget is mandatory')
        self.budget = budget
        if type(max_output_tokens) is not int or not 1 <= max_output_tokens <= 16384:
            raise ValueError('Invalid per-request output cap')
        self.max_output_tokens = max_output_tokens
        self.model = environment.get('DEEPSEEK_MODEL', 'deepseek-flash')
        self.key = environment['DEEPSEEK_API_KEY']
        self.url = environment.get('DEEPSEEK_BASE_URL', 'https://api.deepseek.com').rstrip('/') + '/chat/completions'
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def reply(self, code, message):
                body = json.dumps({'error': {'message': message, 'type': 'bounded_transport'}}).encode()
                try:
                    self.send_response(code)
                    self.send_header('Content-Type', 'application/json')
                    self.send_header('Content-Length', str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                except OSError:
                    pass

            def do_POST(self):
                self.connection.settimeout(30)
                if self.path != '/v1/chat/completions':
                    self.reply(403, 'Only configured chat completions are permitted')
                    return
                try:
                    length = int(self.headers.get('Content-Length', 0))
                    if not 0 < length <= 4_000_000:
                        raise ValueError('Request size')
                    client_raw = self.rfile.read(length)
                    client_body = json.loads(client_raw)
                    body = request_body(client_raw, parent.model)
                    if body.get('n', 1) != 1 or isinstance(body.get('n'), bool):
                        raise ValueError('Only one completion is permitted')
                    body.pop('n', None)  # Provider's ordinary single-completion request shape.
                    # Canonicalize competing controls so disabled thinking and
                    # the reserved output ceiling cannot be contradicted.
                    body.pop('reasoning_effort', None)
                    body.pop('max_completion_tokens', None)
                    body['temperature'] = 0
                    body['thinking'] = {'type': 'disabled'}
                    body['max_tokens'] = min(body['max_tokens'], parent.max_output_tokens)
                except Exception:
                    self.reply(400, 'Invalid request')
                    return
                admission = parent.budget.admit()
                if admission is None:
                    self.reply(503, 'Local phase/provider gate closed; no upstream request sent')
                    return
                number, phase = admission
                dest = parent.output / f'{number:04d}'
                record = {'started_at': time.time(), 'state': 'pending_no_receipt',
                          'model': parent.model, 'phase': phase, 'request_number': number}
                started, fault = time.monotonic(), None
                transport = {"response_started": False, "stage": "preparing_request", "upstream_http": None}
                try:
                    dest.mkdir()
                    (dest / 'client_request.raw').write_bytes(client_raw)
                    save(dest / 'client_request.json', client_body)
                    save(dest / 'request.json', body)
                    preserved = {k: client_body.get(k) == body.get(k) for k in ('messages', 'tools', 'tool_choice')}
                    if not all(preserved.values()):
                        raise ValueError('Transport changed conversational content or tool selection')
                    save(dest / 'request_delta.json', {'content_fields_unchanged': preserved, 'changed_top_level_keys': sorted(k for k in set(client_body)|set(body) if client_body.get(k)!=body.get(k)), 'workflow_injection': False})
                    save(dest / 'receipt.json', record)
                    request = urllib.request.Request(parent.url, data=json.dumps(body).encode(),
                        headers={'Authorization': 'Bearer ' + parent.key, 'Content-Type': 'application/json'})
                    transport["stage"] = "upstream_open"
                    with urllib.request.urlopen(request, timeout=25) as response:
                        transport["upstream_http"] = upstream_metadata(response)
                        disconnected = False
                        self.close_connection = True
                        try:
                            self.send_response(200)
                            self.send_header('Content-Type', response.headers.get('Content-Type', 'application/json'))
                            self.send_header('Connection', 'close')
                            transport["response_started"] = True
                            self.end_headers()
                        except OSError:
                            disconnected = True
                        transport["stage"] = "streaming_body"
                        with (dest / 'response.raw').open('wb') as receipt:
                            raw, stream_disconnected = drain_stream(response, receipt, self.wfile)
                        transport["stage"] = "usage_validation"
                        usage, finished = usage_from_receipt(raw, bool(body.get('stream')))
                        if not finished or not valid_usage(usage):
                            raise ValueError('Missing complete provider usage receipt')
                        record.update(state='complete', usage=usage,
                                      client_disconnected=disconnected or stream_disconnected)
                        transport.update(stage="complete", body_bytes=len(raw),
                                         terminal_usage={"state": "complete", "finished": True, "valid_usage": True})
                except Exception as error:
                    fault = {'type': type(error).__name__, 'http_status': getattr(error, 'code', None)}
                    record.update(state='fault_no_retry', fault=fault,
                                  billing='Unknown unless complete usage exists in preserved raw receipt')
                    transport["error"] = redacted_transport_error(error)
                    transport.update(retained_usage_diagnostics(dest / 'response.raw', usage_from_receipt,
                                                                bool(body.get('stream'))))
                    partial = preserve_exception_partial(error, dest)
                    if partial is not None:
                        transport["exception_partial"] = partial
                    if isinstance(error, urllib.error.HTTPError):
                        transport["upstream_http"] = upstream_metadata(error)
                        transport["http_error_body"] = preserve_http_error_body(error, dest)
                    # Headers/body may already be on the wire. A second HTTP
                    # response would corrupt the native stream and hide its
                    # actual termination. Closing is the only valid response.
                    if not transport["response_started"]:
                        self.reply(503, 'Provider fault; no automatic upstream retry')
                    self.close_connection = True
                finally:
                    record['seconds'] = time.monotonic() - started
                    record['transport'] = transport
                    try:
                        save(dest / 'receipt.json', record)
                    except OSError:
                        fault = {'type': 'ReceiptPersistenceError', 'http_status': None}
                    finally:
                        parent.budget.finish(fault, record.get('usage'))

        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.server.daemon_threads = False
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def base_url(self):
        return f'http://127.0.0.1:{self.server.server_port}/v1'

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *_args):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
