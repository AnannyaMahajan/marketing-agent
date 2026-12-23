"""Deterministic metric reconstruction and plan verification.

The LLM chooses *what* to fund and explains it; this module recomputes the numbers it relies on
straight from the reports (as of the cutoff) and checks the plan against the hard constraints:
budget, scope eligibility, scope and ad-level spend limits, and the secondary-metric limit.
"""
from __future__ import annotations

import operator as _op
import re
from collections import defaultdict

from .data import Store

OPS = {"<=": _op.le, ">=": _op.ge, "<": _op.lt, ">": _op.gt}


def r2(x):
    return None if x is None else round(float(x), 2)


def build_evidence(store: Store, req: dict) -> dict:
    """Per (ad, scope) pooled performance for a request, bounded by req['as_of']."""
    case_id, as_of = req["case_id"], req["as_of"]
    scopes = {s["scope_id"]: s for s in store.case_scopes(case_id)}
    deliveries = store.deliveries(list(scopes), as_of)
    ids = [d["delivery_id"] for d in deliveries]
    outs = store.outcomes(ids, as_of)
    secs = store.secondary(ids, as_of, req.get("secondary_metric"))
    limits = {(l["scope_id"], l["ad_id"]): l for l in store.ad_limits(case_id, as_of)}
    by_d_out = defaultdict(dict)
    for o in outs:
        by_d_out[o["delivery_id"]][o["event"]] = o
    by_d_sec = {s["delivery_id"]: s for s in secs}

    cells: dict[tuple, dict] = {}
    for d in deliveries:
        k = (d["ad_id"], d["scope_id"])
        c = cells.setdefault(k, {"ad_variant_id": d["ad_id"], "scope_id": d["scope_id"], "delivery_ids": [],
                                 "impressions": 0, "clicks": 0, "spend_usd": 0.0, "outcomes": 0,
                                 "outcome_pending": False, "outcome_missing": False, "outcome_report_ids": [],
                                 "sec_num": 0, "sec_den": 0, "sec_pending": False, "sec_missing": False,
                                 "sec_report_ids": []})
        c["delivery_ids"].append(d["delivery_id"])
        c["impressions"] += d["impressions"]; c["clicks"] += d["clicks"]; c["spend_usd"] += d["spend_usd"]
        o = by_d_out[d["delivery_id"]].get(req["success_event"])
        if o is None:
            c["outcome_missing"] = True
        else:
            c["outcome_report_ids"].append(o["report_id"])
            if o["count"] is None:
                c["outcome_pending"] = True
                if o.get("settles_on"):
                    c.setdefault("pending_settles_on", o["settles_on"])
            else:
                c["outcomes"] += o["count"]
        s = by_d_sec.get(d["delivery_id"])
        if s is None:
            c["sec_missing"] = True
        else:
            c["sec_report_ids"].append(s["report_id"])
            if s["numerator"] is None:
                c["sec_pending"] = True
                if s.get("settles_on"):
                    c["pending_settles_on"] = s["settles_on"]
            else:
                c["sec_num"] += s["numerator"]; c["sec_den"] += s["denominator"]

    op, lim = req["secondary_operator"], req["secondary_limit_pct"]
    for c in cells.values():
        sc = scopes[c["scope_id"]]
        c["eligible"] = bool(sc["eligible"]); c["scope_max_usd"] = sc["max_spend_usd"]
        c["region"] = sc.get("region"); c["audience"] = sc.get("audience"); c["scope_language"] = sc.get("language")
        lm = limits.get((c["scope_id"], c["ad_variant_id"]))
        c["ad_limit_usd"] = lm["max_spend_usd"] if lm else None
        c["ad_limit_capacity"] = lm["remaining_capacity"] if lm else None
        c["ad_limit_id"] = lm["limit_id"] if lm else None
        c["ad_limit_reason"] = lm["reason"] if lm else None
        if c["outcome_missing"] and not c["delivery_ids"]:
            pass
        out_ok = not (c["outcome_pending"] or c["outcome_missing"])
        c["primary_status"] = "confirmed" if out_ok else ("pending" if c["outcome_pending"] else "unavailable")
        c["cost_per_outcome"] = r2(c["spend_usd"] / c["outcomes"]) if (out_ok and c["outcomes"] > 0) else None
        if c["outcome_pending"]:
            c["primary_status"] = "pending"
        elif c["outcomes"] == 0 and out_ok:
            c["primary_status"] = "unavailable"
        sec_ok = not (c["sec_pending"] or c["sec_missing"]) and c["sec_den"] > 0
        c["secondary_value"] = r2(100.0 * c["sec_num"] / c["sec_den"]) if sec_ok else None
        c["secondary_status"] = ("confirmed" if sec_ok else "pending" if c["sec_pending"]
                                 else "unavailable")
        c["meets_limit"] = (OPS[op](c["secondary_value"], lim) if (sec_ok and op in OPS and lim is not None) else None)
        c["spend_usd"] = r2(c["spend_usd"])

    valid_ids = {case_id, *scopes.keys(), *ids}
    for o in store.outcomes(ids, as_of, latest_only=False):
        valid_ids.add(o["report_id"])
    for sx in store.secondary(ids, as_of, latest_only=False):
        valid_ids.add(sx["report_id"])
    vsegs = store.video_segments(ids, as_of)
    for vs in vsegs:
        valid_ids.add(vs["segment_report_id"])
    for lm in limits.values():
        valid_ids.add(lm["limit_id"])
    ab_done = {t["comparison_id"]: t for t in store.ab_tests(ids, as_of)}
    valid_ids.update(ab_done.keys())
    camp_ads = {a["ad_id"] for a in store.campaign_ads(req["campaign_id"])}
    valid_ids.update(camp_ads)
    for pb in store.peer_benchmarks(req["campaign_id"], as_of):
        valid_ids.add(pb["ad"]["ad_id"])
        for pd in pb["deliveries"]:
            valid_ids.add(pd["delivery_id"])
            if pd.get("scope_id"):
                valid_ids.add(pd["scope_id"])
        for po in pb["outcomes"]:
            valid_ids.add(po["report_id"])
        for ps in pb["secondary"]:
            valid_ids.add(ps["report_id"])

    return {"scopes": scopes, "cells": cells, "deliveries": deliveries, "limits": limits,
            "valid_ids": valid_ids, "ab_tests": ab_done, "campaign_ads": camp_ads, "video_segments": vsegs}


def cell_cap(cell: dict, req: dict) -> float:
    """Largest additional spend this ad/scope may receive under the published limits."""
    caps = []
    if cell["scope_max_usd"] is not None:
        caps.append(cell["scope_max_usd"])
    if cell["ad_limit_usd"] is not None:
        caps.append(cell["ad_limit_usd"])
    if cell["ad_limit_capacity"] is not None and cell["cost_per_outcome"]:
        caps.append(cell["ad_limit_capacity"] * cell["cost_per_outcome"])
    return min(caps) if caps else float(req["budget_usd"] or 0)


def primary_value(cell: dict, req: dict):
    """Value of the request's primary metric for one ad/scope cell (None when not established)."""
    if cell["primary_status"] != "confirmed":
        return None
    obj = req["objective"]
    if obj == "max_confirmed_outcomes":
        return cell["outcomes"]
    if obj == "net_value":
        unit = (req.get("outcome_value_usd") or 0) - (req.get("incentive_cost_usd") or 0)
        return r2(cell["outcomes"] * unit - cell["spend_usd"])
    return cell["cost_per_outcome"]


def decision_metric(cell: dict, req: dict) -> dict:
    obj = req["objective"]
    status = cell["primary_status"]
    if obj in ("max_confirmed_outcomes", "net_value") and status == "unavailable" and cell["outcomes"] == 0 \
            and not cell["outcome_missing"] and not cell["outcome_pending"]:
        status = "confirmed"   # a measured zero is a value, not a gap
    val = primary_value(dict(cell, primary_status=status), req)
    return {"ad_variant_id": cell["ad_variant_id"], "scope": {"scope_id": cell["scope_id"]},
            "primary": {"name": obj, "value": val, "unit": {"max_confirmed_outcomes": "count"}.get(obj, "USD"),
                        "status": status},
            "secondary": {"name": req["secondary_metric"], "value": cell["secondary_value"], "unit": "percent",
                          **({"numerator": cell["sec_num"], "denominator": cell["sec_den"]} if cell["secondary_status"] == "confirmed" else {}),
                          "status": cell["secondary_status"], "operator": req["secondary_operator"],
                          "limit": req["secondary_limit_pct"], "meets_limit": cell["meets_limit"]}}


def verify_plan(plan: dict, ev: dict, req: dict) -> list[str]:
    """Return a list of hard-constraint violations (empty list == plan is admissible)."""
    errs: list[str] = []
    allocs = plan.get("allocations_json") or []
    total = 0.0
    per_scope = defaultdict(float)
    for a in allocs:
        ad, sid, amt = a.get("ad_variant_id"), (a.get("scope") or {}).get("scope_id"), a.get("allocation_usd")
        if not isinstance(amt, (int, float)) or amt < 0:
            errs.append(f"bad amount for {ad}@{sid}"); continue
        total += amt; per_scope[sid] += amt
        sc = ev["scopes"].get(sid)
        if sc is None:
            errs.append(f"{ad}@{sid}: scope does not belong to this case"); continue
        if not sc["eligible"]:
            errs.append(f"{ad}@{sid}: scope is not eligible")
        lm = ev["limits"].get((sid, ad))
        if lm and lm["max_spend_usd"] is not None and amt > lm["max_spend_usd"] + 1e-6:
            errs.append(f"{ad}@{sid}: {amt} exceeds ad limit {lm['max_spend_usd']} ({lm['limit_id']})")
        cell = ev["cells"].get((ad, sid))
        if cell is None:
            errs.append(f"{ad}@{sid}: no delivery evidence by as_of")
        elif cell["meets_limit"] is not True and amt > 0:
            errs.append(f"{ad}@{sid}: secondary limit not shown to pass (meets_limit={cell['meets_limit']})")
    for sid, amt in per_scope.items():
        sc = ev["scopes"].get(sid)
        if sc and sc["max_spend_usd"] is not None and amt > sc["max_spend_usd"] + 1e-6:
            errs.append(f"{sid}: total {amt} exceeds scope max {sc['max_spend_usd']}")
    if total > (req["budget_usd"] or 0) + 1e-6:
        errs.append(f"allocations {total} exceed budget {req['budget_usd']}")
    un = plan.get("unallocated_budget_usd")
    if un is None or abs(un - ((req["budget_usd"] or 0) - total)) > 0.01:
        errs.append(f"unallocated_budget_usd {un} != budget - allocations ({(req['budget_usd'] or 0) - total})")
    if "evidence_refs_json" in plan:
        refs = plan.get("evidence_refs_json")
        if not isinstance(refs, list) or not refs:
            errs.append("evidence_refs_json must be a non-empty list of {source_id, detail}")
        elif "valid_ids" in ev:
            bad = [r.get("source_id") for r in refs if isinstance(r, dict) and r.get("source_id") not in ev["valid_ids"]]
            if bad:
                errs.append(f"invalid or out-of-scope source_id in evidence_refs_json (must be real DB record IDs, not tool names): {bad[:5]}")
    if "comparisons_json" in plan and isinstance(plan.get("comparisons_json"), list):
        ab_done = ev.get("ab_tests") or {}
        for c in plan["comparisons_json"]:
            if not isinstance(c, dict):
                errs.append("comparisons_json entry must be an object"); continue
            st = c.get("status")
            if st == "analyzed":
                cid = c.get("comparison_id")
                if cid not in ab_done:
                    errs.append(f"analyzed comparison_id {cid!r} is not a completed in-scope test by as_of")
                else:
                    rec_arms = {a["arm_id"] for a in ab_done[cid]["arms"]}
                    if set(c.get("arms") or []) != rec_arms:
                        errs.append(f"{cid}: arms must be exact recorded arm_ids {sorted(rec_arms)}")
                if not c.get("finding"):
                    errs.append(f"{cid}: analyzed comparison missing finding")
            elif st == "proposed":
                if c.get("comparison_id") not in (None, "null"):
                    errs.append("proposed comparison must have comparison_id: null")
                for f in ("arms", "varied", "held_fixed", "decision_rule"):
                    if not c.get(f) and not (f == "varied" and c.get("changed_element")):
                        errs.append(f"proposed comparison missing {f}")
                qtxt = (req.get("question") or "").lower()
                if re.search(r"\$\s?\d[\d,.]*\s*(?:per|each|/|of media for each)|\bfee\b|\bprice[sd]?\b|\bcosts?\b.{0,30}\$", qtxt):
                    if "estimated_cost_usd" not in c:
                        errs.append("request prices a test: include estimated_cost_usd, available_for_test_usd, and fits_budget in proposed comparison")
                    if re.search(r"\bdeadline\b|\bby (mon|tues|wednes|thurs|fri|satur|sun)day\b|\bbefore\b.*\b20\d\d-", qtxt) and "fits_deadline" not in c:
                        errs.append("request gives a test deadline: include fits_deadline in proposed comparison")
            else:
                errs.append(f"comparison status must be 'analyzed' or 'proposed', got {st!r}")
        qtxt_all = (req.get("question") or "").lower()
        if ab_done and re.search(r"\bcompleted\b.*\b(comparison|test(?!\s*mode|-mode))\b|\bA/B\b|\bfinished test\b", qtxt_all):
            if not any(isinstance(x, dict) and x.get("status") == "analyzed" for x in plan["comparisons_json"]):
                errs.append(f"request references a completed test ({sorted(ab_done)}): include an 'analyzed' entry in comparisons_json")
        if re.search(r"\b(propose|recommend|suggest|design|sketch|draft)\b.{0,60}\b(test(?!\s*mode|-mode)|A/B|experiment)\b|\b(follow-up|opening-shot|delivery-message|verification-message)\s+test\b", qtxt_all):
            if not any(isinstance(x, dict) and x.get("status") == "proposed" for x in plan["comparisons_json"]):
                errs.append("request asks to propose/design a test: include a 'proposed' entry in comparisons_json")
    if "creative_recommendations_json" in plan and isinstance(plan.get("creative_recommendations_json"), list):
        camp_ads = ev.get("campaign_ads") or set()
        for r in plan["creative_recommendations_json"]:
            if isinstance(r, dict):
                ad = r.get("ad_variant_id")
                if ad not in (None, "null", "") and camp_ads and ad not in camp_ads:
                    errs.append(f"creative recommendation references unknown ad_variant_id {ad!r}")
    return errs
