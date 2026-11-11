"""Count each upstream request once, including exploration and repeated history."""
from collections import Counter
from pathlib import Path
import json

from .artifacts import read
from .budget import valid_usage

TARIFF = {"uncached_input_per_million": 0.30, "cached_input_per_million": 0.006,
          "output_per_million": 1.20}


def receipt_cost(usage):
    if not valid_usage(usage):
        raise ValueError("Missing or invalid provider usage")
    prompt, output = usage["prompt_tokens"], usage["completion_tokens"]
    cached = usage.get("prompt_cache_hit_tokens", 0)
    if type(cached) is not int or not 0 <= cached <= prompt:
        raise ValueError("Invalid cache partition")
    if "prompt_cache_miss_tokens" in usage and usage["prompt_cache_miss_tokens"] != prompt - cached:
        raise ValueError("Cache partitions disagree with prompt tokens")
    return ((prompt - cached) * TARIFF["uncached_input_per_million"] / 1e6
            + cached * TARIFF["cached_input_per_million"] / 1e6
            + output * TARIFF["output_per_million"] / 1e6)


def receipt_totals(directory):
    receipts = [read(p) for p in sorted((Path(directory) / "provider").glob("*/receipt.json"))]
    complete, faults = [], []
    for row in receipts:
        try:
            if row.get("state") != "complete":
                raise ValueError("Incomplete receipt")
            receipt_cost(row.get("usage"))
            complete.append(row)
        except ValueError:
            faults.append(row.get("request_number"))
    return {
        "requests": len(receipts), "complete_requests": len(complete),
        "unknown_or_fault_receipts": len(faults),
        "prompt_tokens": sum(r["usage"]["prompt_tokens"] for r in complete),
        "completion_tokens": sum(r["usage"]["completion_tokens"] for r in complete),
        "cached_fee_usd_estimate": sum(receipt_cost(r["usage"]) for r in complete),
        "conservative_fee_usd_estimate": sum(
            (r["usage"]["prompt_tokens"] * .3 + r["usage"]["completion_tokens"] * 1.2) / 1e6
            for r in complete),
        "cost_scope": "Fixed study tariff; estimate, not invoice. Unknown usage is not zero; "
                      "see pending liability in budget.json. All exploration requests are included.",
    }


def parse_events(path):
    tokens, tools = Counter(), Counter()
    session, reported_cost, errors = None, 0, []
    for line in Path(path).read_text(errors="replace").splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        session = event.get("sessionID", session)
        part = event.get("part", {})
        if event.get("type") == "step_finish":
            usage = part.get("tokens", {})
            tokens.update({key: usage.get(key, 0) for key in ("input", "output", "reasoning")})
            tokens.update({"cache_read": usage.get("cache", {}).get("read", 0),
                           "cache_write": usage.get("cache", {}).get("write", 0)})
            reported_cost += part.get("cost", 0)
        if event.get("type") == "tool_use":
            tools[part.get("tool", "unknown")] += 1
        if event.get("type") == "error":
            errors.append(event.get("error"))
    return {"session": session, "tokens": dict(tokens), "reported_cost": reported_cost,
            "tool_calls": dict(tools), "errors": errors,
            "scope": "Agent diagnostics only. Provider receipts are authoritative for cost."}
