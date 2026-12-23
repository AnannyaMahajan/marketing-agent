"""Thread-safe token/cost accounting for the run that produces output.csv."""
from __future__ import annotations

import json
import os
import threading
from collections import defaultdict
from pathlib import Path


class Usage:
    def __init__(self):
        self.lock = threading.Lock()
        self.m = defaultdict(lambda: {"calls": 0, "input": 0, "output": 0, "cache_read": 0, "cache_write": 0})
        self.requests: set[str] = set()

    def add(self, provider: str, model: str, case_id: str, u) -> None:
        g = lambda k: int(getattr(u, k, 0) or 0)
        with self.lock:
            e = self.m[(provider, model)]
            e["calls"] += 1
            if provider == "google":
                prompt_toks = g("prompt_token_count") + g("tool_use_prompt_token_count")
                cached = g("cached_content_token_count")
                e["input"] += max(0, prompt_toks - cached)
                e["output"] += g("candidates_token_count") + g("thoughts_token_count")
                e["cache_read"] += cached
            else:
                e["input"] += g("input_tokens")
                e["output"] += g("output_tokens")
                e["cache_read"] += g("cache_read_input_tokens")
                e["cache_write"] += g("cache_creation_input_tokens")
            self.requests.add(case_id)

    def dump(self, path: Path) -> None:
        with self.lock:
            data = {"requests": len(self.requests), "models": {f"{p}/{m}": v for (p, m), v in self.m.items()}}
        path.write_text(json.dumps(data, indent=2))


def write_report(usage_json: Path, out_md: Path, n_requests: int | None = None) -> None:
    d = json.loads(usage_json.read_text())
    n = n_requests or d["requests"] or 1
    # Prices are USD per million tokens and MUST be supplied by the operator (ORCH_PRICES='{"model":[in,out]}').
    prices = json.loads(os.environ.get("ORCH_PRICES", "{}"))
    lines = ["# Token usage and cost report", "", f"Run: final full-dataset run that produced `output.csv` ({n} requests).", "",
             "| Provider / model | Calls | Input tokens | Output tokens | Cache-read | Cache-write | Est. cost (USD) |", "|---|---|---|---|---|---|---|"]
    ti = to = calls = 0; cost = 0.0; priced = True
    for k, v in d["models"].items():
        model = k.split("/", 1)[1]
        p = prices.get(model)
        c = (v["input"] * p[0] + v["output"] * p[1] + v["cache_read"] * p[0] * 0.1 + v["cache_write"] * p[0] * 1.25) / 1e6 if p else None
        priced &= c is not None; cost += c or 0
        ti += v["input"] + v["cache_read"] + v["cache_write"]; to += v["output"]; calls += v["calls"]
        lines.append(f"| {k} | {v['calls']} | {v['input']} | {v['output']} | {v['cache_read']} | {v['cache_write']} | {'%.4f' % c if c is not None else 'price not set'} |")
    lines += ["", f"- Total model calls: {calls}", f"- Total tokens: {ti + to} (input incl. cache {ti}, output {to})",
              f"- Average tokens per request: {(ti + to) / n:.0f}"]
    if priced and d["models"]:
        lines += [f"- Estimated total cost: ${cost:.4f}", f"- Estimated cost per request: ${cost / n:.5f}"]
    else:
        lines += ["- Estimated cost: set per-million-token prices via `ORCH_PRICES` (see README) and rerun `python main.py --usage-report`."]
    lines += ["", "Cache-read tokens are billed at 0.1x and cache-write at 1.25x of the input price in this estimate."]
    out_md.write_text("\n".join(lines) + "\n")
