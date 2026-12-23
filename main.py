#!/usr/bin/env python3
"""Run the campaign-planning agent over a requests CSV and write output.csv.

  python main.py --dataset ../dataset --out ../output.csv            # full LLM run (needs GEMINI_API_KEY)
  python main.py --requests sample_marketing_requests.csv --no-llm   # offline smoke test (deterministic only)
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from agent.data import Store  # noqa: E402
from agent.llm_agent import default_model, detect_provider, has_api_key, make_client, plan_case  # noqa: E402
from agent.usage import Usage, write_report  # noqa: E402

HEADER = ["case_id", "allocations_json", "unallocated_budget_usd", "decision_metrics_json",
          "creative_recommendations_json", "comparisons_json", "evidence_refs_json", "rationale"]
JSON_COLS = HEADER[1:2] + HEADER[3:7]
HERE = Path(__file__).resolve().parent


def dumps(x):  # compact single-line JSON, UTF-8
    return json.dumps(x, ensure_ascii=False, separators=(",", ":"))


def fmt_num(x):
    return int(x) if isinstance(x, float) and x.is_integer() else x


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dataset", default=os.environ.get("ORCH_DATASET"))
    ap.add_argument("--requests", default="marketing_requests.csv")
    ap.add_argument("--out", default="output.csv")
    ap.add_argument("--model", default=default_model())
    ap.add_argument("--workers", type=int, default=int(os.environ.get("ORCH_WORKERS", "6")))
    ap.add_argument("--limit", type=int)
    ap.add_argument("--cases", help="comma-separated case_ids")
    ap.add_argument("--no-llm", action="store_true", help="deterministic baseline only (no API calls)")
    ap.add_argument("--fresh", action="store_true", help="ignore any completed trace files in --traces and rerun from scratch")
    ap.add_argument("--traces", default=str(HERE / "traces"))
    ap.add_argument("--usage-report", action="store_true", help="only regenerate evaluation/usage_report.md from traces/usage.json")
    a = ap.parse_args()

    if a.usage_report:
        write_report(Path(a.traces) / "usage.json", HERE / "evaluation" / "usage_report.md"); return
    store = Store(a.dataset)
    reqs = store.requests(a.requests)
    if a.cases:
        want = set(a.cases.split(",")); reqs = [r for r in reqs if r["case_id"] in want]
    if a.limit:
        reqs = reqs[: a.limit]
    trace_dir = Path(a.traces); trace_dir.mkdir(parents=True, exist_ok=True)
    usage = Usage()
    if not a.no_llm and not has_api_key():
        key_name = "GEMINI_API_KEY" if detect_provider() == "google" else "ANTHROPIC_API_KEY"
        sys.exit(f"{key_name} is not set (see README). Use --no-llm for the deterministic smoke mode.")
    client = None if a.no_llm else make_client()

    results = {}
    def work(r):
        try:
            return r["case_id"], plan_case(store, r, client, a.model, usage, trace_dir, resume=not a.fresh)
        except Exception as e:  # never lose a case: log and fall back
            from agent.baseline import baseline_plan
            from agent.metrics import build_evidence
            ev = build_evidence(store, r)
            return r["case_id"], (baseline_plan(ev, r), {"mode": "error-fallback", "error": repr(e)[:300], "repairs": []})
    with ThreadPoolExecutor(max_workers=1 if a.no_llm else a.workers) as ex:
        futs = [ex.submit(work, r) for r in reqs]
        for i, f in enumerate(as_completed(futs), 1):
            cid, res = f.result(); results[cid] = res
            if i % 10 == 0 or i == len(reqs):
                print(f"[{i}/{len(reqs)}] done", flush=True)

    with open(a.out, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh, lineterminator="\n")
        w.writerow(HEADER)
        for r in reqs:
            p, _ = results[r["case_id"]]
            w.writerow([r["case_id"], dumps(p["allocations_json"]), fmt_num(p["unallocated_budget_usd"]),
                        dumps(p["decision_metrics_json"]), dumps(p["creative_recommendations_json"]),
                        dumps(p["comparisons_json"]), dumps(p["evidence_refs_json"]), p["rationale"].replace("\n", " ")])
    (trace_dir / "run_meta.json").write_text(json.dumps({c: m for c, (_, m) in results.items()}, indent=1, default=str))
    usage.dump(trace_dir / "usage.json")
    if not a.no_llm:
        write_report(trace_dir / "usage.json", HERE / "evaluation" / "usage_report.md", len(reqs))
    print(f"wrote {a.out} ({len(reqs)} rows)")


if __name__ == "__main__":
    main()
