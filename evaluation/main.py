#!/usr/bin/env python3
"""Whole-agent evaluator: evidence -> reasoning -> decision, one verdict per scored case.

  python evaluation/main.py --dataset ../dataset --pred ../output.csv --requests marketing_requests.csv
  python evaluation/main.py --requests sample_marketing_requests.csv --pred sample_pred.csv --gold sample_output.csv
  add --judge to have an LLM grade whether the rationale/creative claims follow from the retrieved evidence.

Checks (FAIL = hard problem, WARN = soft problem):
 EVIDENCE   cited ids exist, belong to the case's scopes, were published by as_of; trace shows the brief,
            scopes and performance were actually retrieved; funded cells are backed by cited reports.
 REASONING  every reported metric equals an independent recomputation from the reports; analysed comparisons
            exist/are published by as_of and name real arms; proposed tests state arms/varied/held_fixed/decision_rule;
            creative references are real timestamps/ads; cost & deadline fields present when the request prices a test.
 DECISION   budget, eligibility, scope and ad limits, secondary limit, unallocated arithmetic, and the plan is not
            worse than the deterministic greedy optimum on the stated objective.
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import re
import sys
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from agent.baseline import greedy_allocations  # noqa: E402
from agent.data import Store  # noqa: E402
from agent.llm_agent import (  # noqa: E402
    _est_tokens,
    _mark_cooldown,
    _pace_google_model,
    _pick_google_model,
    _pool_for,
    _record_actual_tpm,
    _retry_sleep,
    default_model,
    detect_provider,
    make_client,
)
from agent.metrics import build_evidence, decision_metric, primary_value, verify_plan  # noqa: E402

csv.field_size_limit(10**9)
COLS = ["allocations_json", "decision_metrics_json", "creative_recommendations_json", "comparisons_json", "evidence_refs_json"]


def jl(x):
    try:
        v = json.loads(x)
        return v if isinstance(v, list) else None
    except Exception:
        return None


class Case:
    def __init__(self, store: Store, req: dict, row: dict, trace: list | None):
        self.s, self.req, self.row, self.trace = store, req, row, trace
        self.fails: list[str] = []; self.warns: list[str] = []; self.steps: list[str] = []
        self.ev = build_evidence(store, req)

    def fail(self, m): self.fails.append(m)
    def warn(self, m): self.warns.append(m)

    # ---------- evidence ----------
    def known_ids(self) -> dict[str, str]:
        """source_id -> reason it is legitimate for this case (None if it is out of scope / future)."""
        s, req, ev = self.s, self.req, self.ev
        ok: dict[str, str] = {req["case_id"]: "request"}
        for sid in ev["scopes"]: ok[sid] = "case scope"
        dids = [d["delivery_id"] for d in ev["deliveries"]]
        for d in dids: ok[d] = "delivery"
        for tbl, idc in (("outcome_reports", "report_id"), ("secondary_reports", "report_id")):
            for r in s.q(tbl, f"select {idc} id, reported_on from {tbl} where delivery_id in ({s._in(len(dids))})", *dids):
                if r["reported_on"] <= req["as_of"]: ok[r["id"]] = tbl
        for r in s.q("video_segment_metrics", f"select segment_report_id id, reported_on from video_segment_metrics where delivery_id in ({s._in(len(dids))})", *dids):
            if r["reported_on"] <= req["as_of"]: ok[r["id"]] = "video segment"
        for l in s.ad_limits(req["case_id"], req["as_of"]): ok[l["limit_id"]] = "ad limit"
        for t in s.ab_tests(dids, req["as_of"]): ok[t["comparison_id"]] = "comparison"
        for a in s.campaign_ads(req["campaign_id"]): ok[a["ad_id"]] = "ad"
        for pb in s.peer_benchmarks(req["campaign_id"], req["as_of"]):
            ok[pb["ad"]["ad_id"]] = "peer ad"
            for d in pb["deliveries"]:
                ok[d["delivery_id"]] = "peer delivery"
                if d.get("scope_id"): ok[d["scope_id"]] = "peer scope"
            for o in pb["outcomes"]: ok[o["report_id"]] = "peer outcome_reports"
            for sx in pb["secondary"]: ok[sx["report_id"]] = "peer secondary_reports"
        return ok

    def check_evidence(self, refs):
        ok = self.known_ids()
        if not refs:
            self.fail("no evidence_refs_json entries"); return
        bad = [r.get("source_id") for r in refs if r.get("source_id") not in ok]
        if bad:
            self.fail(f"cited ids outside this case/as_of: {bad[:5]}")
        else:
            self.steps.append(f"{len(refs)} cited ids all resolve to in-scope, pre-cutoff records")
        cited = {r.get("source_id") for r in refs}
        for a in jl(self.row["allocations_json"]) or []:
            c = self.ev["cells"].get((a["ad_variant_id"], a["scope"]["scope_id"]))
            if c and not (set(c["outcome_report_ids"]) & cited) and not (set(c["delivery_ids"]) & cited):
                self.warn(f"funded {a['ad_variant_id']}@{a['scope']['scope_id']} has no cited outcome report/delivery")
        if self.trace is not None:
            names = [e.get("name") for e in self.trace if e.get("event") == "tool"]
            for need in ("get_request_and_brief", "query_performance"):
                if need not in names:
                    self.fail(f"trace never called {need}")
            self.steps.append("tools used: " + ", ".join(f"{k}x{v}" for k, v in Counter(names).items()))

    # ---------- reasoning ----------
    def check_metrics(self, dm, allocs):
        req = self.req
        if not dm:
            self.fail("decision_metrics_json empty"); return
        funded = {(a["ad_variant_id"], a["scope"]["scope_id"]) for a in allocs}
        listed = set()
        for m in dm:
            k = (m.get("ad_variant_id"), (m.get("scope") or {}).get("scope_id")); listed.add(k)
            c = self.ev["cells"].get(k)
            if c is None:
                self.fail(f"metric for {k} has no delivery evidence by as_of"); continue
            exp = decision_metric(c, req)
            for part in ("primary", "secondary"):
                for f in ("value", "status") + (("meets_limit",) if part == "secondary" else ()):
                    a, b = m.get(part, {}).get(f), exp[part][f]
                    if (a is None) != (b is None) or (a is not None and abs(float(a) - float(b)) > 0.02 if isinstance(a, (int, float)) and isinstance(b, (int, float)) else a != b):
                        self.fail(f"{k} {part}.{f}={a} but reports give {b}")
        if funded - listed:
            self.fail(f"funded cells missing from decision_metrics: {sorted(funded - listed)}")
        self.steps.append(f"{len(dm)} metric rows recomputed from raw reports")

    def check_comparisons(self, cmps):
        s, req = self.s, self.req
        dids = [d["delivery_id"] for d in self.ev["deliveries"]]
        done = {t["comparison_id"]: t for t in s.ab_tests(dids, req["as_of"])}
        text = req["question"].lower()
        for c in cmps:
            if c.get("status") == "analyzed":
                t = done.get(c.get("comparison_id"))
                if not t: self.fail(f"analysed comparison {c.get('comparison_id')} not a completed in-scope test by as_of"); continue
                if set(c.get("arms") or []) != {a["arm_id"] for a in t["arms"]}:
                    self.warn(f"{c['comparison_id']}: arms listed {c.get('arms')} differ from recorded arms")
                if not c.get("finding"): self.fail(f"{c['comparison_id']}: no finding")
            elif c.get("status") == "proposed":
                if c.get("comparison_id") is not None: self.fail("proposed test must have comparison_id null")
                for f in ("arms", "varied", "held_fixed", "decision_rule"):
                    if not c.get(f): self.fail(f"proposed test missing {f}")
                if c.get("decision_rule") and not re.search(r"secondary|uninstall|return|rate|limit|reject|fail|no-show|cancel", c["decision_rule"], re.I):
                    self.warn("decision_rule does not mention the secondary metric/limit")
                priced = bool(re.search(r"\$\s?\d[\d,.]*\s*(?:per|each|/)|\bfee\b|\bprice[sd]?\b|\bcosts?\b.{0,30}\$", text))
                if priced and "estimated_cost_usd" not in c:
                    self.warn("request prices a test but estimated_cost_usd is missing")
                if re.search(r"\bdeadline\b|\bby (mon|tues|wednes|thurs|fri|satur|sun)day\b|\bbefore\b.*\b20\d\d-", text) and priced and "fits_deadline" not in c:
                    self.warn("request gives a deadline but fits_deadline is missing")
            else:
                self.fail(f"comparison status must be analyzed/proposed, got {c.get('status')!r}")
        if done and re.search(r"\bcompleted\b.*\b(comparison|test(?!\s*mode|-mode))\b|\bA/B\b", text) and not any(c.get("status") == "analyzed" for c in cmps):
            self.warn("request mentions a completed comparison/test but no analysed comparison is reported")
        if re.search(r"\b(propose|recommend|suggest|plan|design|what to|next)\b.{0,60}\b(test(?!\s*mode|-mode)|A/B|experiment)\b|\b(test(?!\s*mode|-mode)|A/B)\b.{0,40}\b(propose|next)\b", text) and not any(c.get("status") == "proposed" for c in cmps):
            self.warn("request asks for a test but no proposed comparison is given")
        self.steps.append(f"{len(cmps)} comparison entries checked")

    def check_creative(self, recs):
        known = {a["ad_id"] for a in self.s.campaign_ads(self.req["campaign_id"])}
        for r in recs:
            ad = r.get("ad_variant_id")
            if ad is not None and ad not in known: self.fail(f"creative rec references unknown ad {ad}")
            ref = str(r.get("reference") or "")
            if not ref and r.get("element") and re.search(r"opening|scene|timestamp|video|frame", str(r.get("element")), re.I):
                self.warn("video-related recommendation without a timestamp reference")
            m = re.match(r"(\d\d):(\d\d)", ref)
            if m and ad:
                f = self.s.media_file(ad)
                if f is None or f.suffix.lower() not in (".mp4", ".mov", ".webm"):
                    self.warn(f"timestamp {ref} cited for {ad}, which has no video")
        if re.search(r"(?<!lead )\bbrief\b|\b(new creative|new ad|new video|new image)\b|\bopening\b|\btimestamp\b", self.req["question"], re.I) and not recs:
            self.warn("request asks about creative but creative_recommendations_json is empty")
        self.steps.append(f"{len(recs)} creative recommendations checked")

    # ---------- decision ----------
    def check_decision(self, plan):
        errs = verify_plan(plan, self.ev, self.req)
        for e in errs: self.fail(e)
        obj = self.req["objective"]
        def score(allocs):
            tot = 0.0
            for a in allocs:
                c = self.ev["cells"].get((a["ad_variant_id"], a["scope"]["scope_id"]))
                if not c or not c["cost_per_outcome"]: continue
                n = a["allocation_usd"] / c["cost_per_outcome"]
                tot += n if obj != "net_value" else n * ((self.req.get("outcome_value_usd") or 0) - (self.req.get("incentive_cost_usd") or 0)) - a["allocation_usd"]
            return tot
        got, best = score(plan["allocations_json"]), score(greedy_allocations(self.ev, self.req))
        if obj == "cost_per_outcome":
            spent = sum(a["allocation_usd"] for a in plan["allocations_json"]); b_spent = sum(a["allocation_usd"] for a in greedy_allocations(self.ev, self.req))
            if spent and b_spent and got / spent < 0.97 * best / b_spent:
                self.warn(f"projected outcomes per $ {got / spent:.3f} below greedy reference {best / b_spent:.3f}")
        elif got < 0.97 * best:
            self.warn(f"projected {obj} {got:.1f} below greedy reference {best:.1f}")
        self.steps.append(f"hard-constraint verifier: {'ok' if not errs else str(len(errs)) + ' violations'}")


def judge(client, model, case: Case, plan_row):
    """Optional LLM judge: do the creative claims/rationale follow from the evidence the agent retrieved?"""
    ev = {k: {kk: v[kk] for kk in ("spend_usd", "outcomes", "cost_per_outcome", "secondary_value", "meets_limit", "primary_status", "secondary_status", "eligible")} for k, v in ((f"{a}@{b}", c) for (a, b), c in case.ev["cells"].items())}
    prompt = (f"Request:\n{case.req['question']}\n\nGround-truth cell metrics:\n{json.dumps(ev)}\n\nPlan rationale:\n{plan_row['rationale']}\n\n"
              f"Creative recs:\n{plan_row['creative_recommendations_json']}\n\nComparisons:\n{plan_row['comparisons_json']}\n\n"
              'Reply JSON only: {"supported": true/false, "problems": ["..."]}. Mark unsupported if any claim contradicts the metrics, ignores a pending/limit-failing result, or credits a creative element a comparison did not isolate.')
    if detect_provider() == "google":
        from google.genai import types
        dead: set[str] = set()
        pool = _pool_for(model)
        for _ in range(max(len(pool), 3)):
            try:
                m = _pick_google_model(model, dead if dead else None)
            except Exception as e:
                return {"supported": None, "problems": [f"judge quota: {repr(e)[:120]}"]}
            kw = dict(temperature=0.0, max_output_tokens=1500)
            if "gemini" in m:
                kw["thinking_config"] = types.ThinkingConfig(thinking_budget=256)
                kw["response_mime_type"] = "application/json"
            cfg = types.GenerateContentConfig(**kw)
            for attempt in range(5):
                try:
                    _pace_google_model(m, est_in_tokens=max(800, len(prompt) // 3))
                    r = client.models.generate_content(model=m, contents=prompt, config=cfg)
                    if getattr(r, "usage_metadata", None) is not None:
                        _record_actual_tpm(m, int(getattr(r.usage_metadata, "prompt_token_count", 0) or 0))
                    txt = r.text or ""
                    return json.loads(re.search(r"\{.*\}", txt, re.S).group(0))
                except Exception as e:
                    is_q, is_daily = _mark_cooldown(m, e)
                    if is_daily or "400" in str(e):
                        dead.add(m)
                        break
                    if not is_q:
                        _retry_sleep(e, attempt)
        return {"supported": None, "problems": ["judge unavailable after retries"]}
    try:
        r = client.messages.create(model=model, max_tokens=500, temperature=0, messages=[{"role": "user", "content": prompt}])
        txt = r.content[0].text
        return json.loads(re.search(r"\{.*\}", txt, re.S).group(0))
    except Exception as e:
        return {"supported": None, "problems": [f"judge unparsable: {repr(e)[:120]}"]}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dataset", default=os.environ.get("ORCH_DATASET"))
    ap.add_argument("--requests", default="marketing_requests.csv")
    ap.add_argument("--pred", default="output.csv")
    ap.add_argument("--gold", help="worked-plan CSV in dataset/ (e.g. sample_output.csv) for agreement stats")
    ap.add_argument("--traces", default=str(HERE.parent / "traces"))
    ap.add_argument("--out", default=str(HERE / "evaluation.md"))
    ap.add_argument("--judge", action="store_true")
    ap.add_argument("--judge-model", default=default_model())
    ap.add_argument("--judge-workers", type=int, default=int(os.environ.get("ORCH_WORKERS", "6")))
    a = ap.parse_args()
    store = Store(a.dataset)
    reqs = {r["case_id"]: r for r in store.requests(a.requests)}
    with open(a.pred, newline="", encoding="utf-8") as f:
        rows = {r["case_id"]: r for r in csv.DictReader(f)}
    gold = {}
    if a.gold:
        with open(store.root / a.gold, newline="", encoding="utf-8") as f:
            gold = {r["case_id"]: r for r in csv.DictReader(f)}
    client = make_client() if a.judge else None
    cases_map: dict[str, Case] = {}
    verdicts, agree = [], Counter()
    pending_judge: list[tuple[str, Case, dict]] = []
    for cid, req in reqs.items():
        row = rows.get(cid)
        if row is None:
            cases_map[cid] = None; continue
        tp = Path(a.traces) / f"{cid}.jsonl"
        trace = [json.loads(l) for l in tp.read_text(encoding="utf-8").splitlines() if l.strip()] if tp.exists() else None
        c = Case(store, req, row, trace)
        cases_map[cid] = c
        parsed = {k: jl(row[k]) for k in COLS}
        if any(v is None for v in parsed.values()):
            c.fail("a _json cell is not a JSON array: " + ",".join(k for k, v in parsed.items() if v is None))
            continue
        try:
            un = float(row["unallocated_budget_usd"])
        except ValueError:
            c.fail("unallocated_budget_usd not numeric"); continue
        plan = {"allocations_json": parsed["allocations_json"], "unallocated_budget_usd": un}
        c.check_evidence(parsed["evidence_refs_json"]); c.check_metrics(parsed["decision_metrics_json"], plan["allocations_json"])
        c.check_comparisons(parsed["comparisons_json"]); c.check_creative(parsed["creative_recommendations_json"]); c.check_decision(plan)
        if not row["rationale"].strip(): c.fail("empty rationale")
        if client:
            pending_judge.append((cid, c, row))
        if gold.get(cid):
            g = gold[cid]; ga = {(x["ad_variant_id"], x["scope"]["scope_id"]): x["allocation_usd"] for x in json.loads(g["allocations_json"])}
            pa = {(x["ad_variant_id"], x["scope"]["scope_id"]): x["allocation_usd"] for x in plan["allocations_json"]}
            agree["alloc_exact"] += ga == pa; agree["unalloc_exact"] += abs(float(g["unallocated_budget_usd"]) - un) < 0.01; agree["n"] += 1
            if ga != pa: c.warn(f"differs from worked sample allocation {ga}")
    if client and pending_judge:
        judge_res: dict[str, dict] = {}
        with ThreadPoolExecutor(max_workers=max(1, a.judge_workers)) as ex:
            futs = {ex.submit(judge, client, a.judge_model, c, row): cid for cid, c, row in pending_judge}
            for idx, f in enumerate(as_completed(futs), 1):
                judge_res[futs[f]] = f.result()
                if idx % 25 == 0 or idx == len(pending_judge):
                    print(f"[judge {idx}/{len(pending_judge)}] done", flush=True)
        for cid, c, _ in pending_judge:
            j = judge_res[cid]
            c.steps.append(f"LLM judge supported={j.get('supported')}")
            if j.get("supported") is False:
                c.warn("judge: " + "; ".join(j.get("problems", []))[:300])
    for cid in reqs:
        c = cases_map.get(cid)
        if c is None:
            verdicts.append((cid, "FAIL", ["missing from predictions"], [], []))
        else:
            verdicts.append((cid, "FAIL" if c.fails else ("WARN" if c.warns else "PASS"), c.fails, c.warns, c.steps))
    cnt = Counter(v[1] for v in verdicts)
    L = ["# Evaluation report", "", f"Requests evaluated: {len(verdicts)} | PASS {cnt['PASS']} | WARN {cnt['WARN']} | FAIL {cnt['FAIL']}", "",
         f"Predictions: `{a.pred}`; traces: {'found' if Path(a.traces).exists() else 'not found (trace checks skipped)'}; LLM judge: {'on' if a.judge else 'off'}."]
    if agree["n"]:
        L += ["", f"Agreement with worked samples: allocations exactly equal {agree['alloc_exact']}/{agree['n']}, unallocated equal {agree['unalloc_exact']}/{agree['n']}."]
    L += ["", "FAIL = hard-constraint, evidence or arithmetic problem. WARN = soft problem (missing optional detail, sub-greedy projection, differs from a worked sample). Method: see `evaluation/main.py` docstring.", "",
          "## Verdict per case", "", "| case_id | verdict | reasons | steps checked |", "|---|---|---|---|"]
    for cid, v, f, w, st in verdicts:
        why = "; ".join(f + w) or "all evidence, reasoning and decision checks passed"
        L.append(f"| {cid} | {v} | {why.replace('|', '/')[:400]} | {'; '.join(st).replace('|', '/')[:300]} |")
    Path(a.out).write_text("\n".join(L) + "\n", encoding="utf-8")
    print(f"{cnt['PASS']} PASS / {cnt['WARN']} WARN / {cnt['FAIL']} FAIL -> {a.out}")
    sys.exit(1 if cnt["FAIL"] else 0)


if __name__ == "__main__":
    main()
