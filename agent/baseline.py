"""Deterministic greedy planner. Used (a) as a calculator the LLM can consult, (b) as the repair
fallback when the model's allocation violates a hard constraint, and (c) as the --no-llm smoke mode.
It contains no case- or label-specific logic."""
from __future__ import annotations

from .metrics import cell_cap, decision_metric, r2


def greedy_allocations(ev: dict, req: dict) -> list[dict]:
    budget = req["budget_usd"] or 0.0
    obj = req["objective"]
    cand = [c for c in ev["cells"].values()
            if c["eligible"] and c["meets_limit"] is True and c["cost_per_outcome"] is not None]
    if obj == "net_value":
        unit = (req.get("outcome_value_usd") or 0) - (req.get("incentive_cost_usd") or 0)
        cand = [c for c in cand if unit > c["cost_per_outcome"]]
        cand.sort(key=lambda c: -(unit * c["outcomes"] - c["spend_usd"]) / max(c["spend_usd"], 1e-9))  # net per ad dollar
    else:
        cand.sort(key=lambda c: (c["cost_per_outcome"], -c["outcomes"]))
    left, scope_used, out = budget, {}, []
    for c in cand:
        cap = cell_cap(c, req)
        room = ev["scopes"][c["scope_id"]]["max_spend_usd"]
        room = (room - scope_used.get(c["scope_id"], 0)) if room is not None else left
        amt = min(left, cap, room)
        amt = float(int(amt)) if amt >= 1 else 0.0   # whole dollars, as the worked samples use
        if amt <= 0:
            continue
        out.append({"ad_variant_id": c["ad_variant_id"], "scope": {"scope_id": c["scope_id"]}, "allocation_usd": int(amt)})
        left -= amt; scope_used[c["scope_id"]] = scope_used.get(c["scope_id"], 0) + amt
    return out


def baseline_plan(ev: dict, req: dict) -> dict:
    allocs = greedy_allocations(ev, req)
    funded = {(a["ad_variant_id"], a["scope"]["scope_id"]) for a in allocs}
    cells = sorted(ev["cells"].values(), key=lambda c: (c["ad_variant_id"], c["scope_id"]))
    return {"allocations_json": allocs,
            "unallocated_budget_usd": r2((req["budget_usd"] or 0) - sum(a["allocation_usd"] for a in allocs)),
            "decision_metrics_json": [decision_metric(c, req) for c in cells],
            "creative_recommendations_json": [], "comparisons_json": [],
            "evidence_refs_json": [{"source_id": req["case_id"], "detail": "request budget and secondary limit"}] +
                                  [{"source_id": rid, "detail": f"outcome report for {c['ad_variant_id']}@{c['scope_id']}"}
                                   for c in cells if (c["ad_variant_id"], c["scope_id"]) in funded for rid in c["outcome_report_ids"]],
            "rationale": "Deterministic fallback: funded eligible ad/scope cells whose secondary metric passes, "
                         "cheapest primary metric first, within scope and ad limits; pending or failing cells were left unfunded."}
