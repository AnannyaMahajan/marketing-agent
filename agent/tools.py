"""Tool layer the agent calls. Every tool is bound to one request, so evidence is always scoped to
the request's case and cut off at `as_of`; the model cannot query another case or the future."""
from __future__ import annotations

import base64
import inspect
import json
import subprocess
from collections import defaultdict

from .baseline import baseline_plan
from .data import Store
from .metrics import build_evidence, cell_cap, decision_metric, primary_value, r2, verify_plan

PLAN_SCHEMA = {
    "type": "object",
    "properties": {
        "allocations_json": {"type": "array", "items": {"type": "object"}},
        "unallocated_budget_usd": {"type": "number"},
        "decision_metrics_json": {"type": "array", "items": {"type": "object"}},
        "creative_recommendations_json": {"type": "array", "items": {"type": "object"}},
        "comparisons_json": {"type": "array", "items": {"type": "object"}},
        "evidence_refs_json": {"type": "array", "items": {"type": "object"}},
        "rationale": {"type": "string"},
    },
    "required": ["allocations_json", "unallocated_budget_usd", "decision_metrics_json",
                 "creative_recommendations_json", "comparisons_json", "evidence_refs_json", "rationale"],
}

TOOL_SCHEMAS = [
    {"name": "get_request_and_brief", "description": "Return the request fields (budget, objective, success event, secondary metric and limit, as_of, deadline) and the full campaign brief (goal, audience, qualifying outcome, budget and testing allowance, deadline). Call this first.",
     "input_schema": {"type": "object", "properties": {}}},
    {"name": "list_scopes_and_limits", "description": "Scopes (market, audience, platform, placement, device, OS, language, age band) for this case with eligibility and scope spend cap, plus ad-level spend/capacity limits published by as_of.",
     "input_schema": {"type": "object", "properties": {}}},
    {"name": "list_ads", "description": "Ads in this campaign (ad_source=campaign) and peer ads (ad_source=peer) with copy, CTA and media path.",
     "input_schema": {"type": "object", "properties": {"source": {"type": "string", "enum": ["campaign", "peer"]}}}},
    {"name": "query_performance", "description": "Delivery, funnel, success-event and secondary-metric results pooled per (ad, scope), computed from reports published by as_of. Includes report ids, status (confirmed/pending/unavailable), cost per outcome, secondary value and whether it meets the limit. Filter by ad_id and/or scope_id.",
     "input_schema": {"type": "object", "properties": {"ad_id": {"type": "string"}, "scope_id": {"type": "string"}}}},
    {"name": "get_delivery_reports", "description": "Raw rows for one delivery: delivery record, every outcome/funnel report and secondary report published by as_of (including pending ones with settles_on) and its video segments.",
     "input_schema": {"type": "object", "properties": {"delivery_id": {"type": "string"}}, "required": ["delivery_id"]}},
    {"name": "get_ab_tests", "description": "Completed A/B comparisons (published by as_of) touching this case's deliveries: arms, assignment method, what changed, what was held fixed, and per-arm pooled spend/outcomes/secondary result with report ids.",
     "input_schema": {"type": "object", "properties": {}}},
    {"name": "get_video_segments", "description": "Timestamp-range engagement (playbacks at start/end, CTA clicks) for a video delivery; times are ms from the start of the linked original video.",
     "input_schema": {"type": "object", "properties": {"delivery_id": {"type": "string"}}, "required": ["delivery_id"]}},
    {"name": "inspect_creative", "description": "Look at the creative viewers saw. Returns ad copy and CTA, and the image itself, or video frame(s) at timestamp_ms (or evenly across start_ms..end_ms). Use it when a visual or copy detail could change what you fund or test, and cite the exact timestamp/detail.",
     "input_schema": {"type": "object", "properties": {"ad_id": {"type": "string"}, "timestamp_ms": {"type": "integer"}, "start_ms": {"type": "integer"}, "end_ms": {"type": "integer"}}, "required": ["ad_id"]}},
    {"name": "get_peer_benchmarks", "description": "Peer-company ads for this campaign with their delivery context and reported outcomes (use only as a benchmark when goal, audience and measurement window are comparable).",
     "input_schema": {"type": "object", "properties": {}}},
    {"name": "baseline_allocation", "description": "Deterministic calculator: greedy allocation using only confirmed, limit-passing, eligible cells within all caps. A starting point to sanity-check your own plan, not a substitute for reading the request.",
     "input_schema": {"type": "object", "properties": {}}},
    {"name": "check_plan", "description": "Validate a draft plan against hard constraints (budget, eligibility, scope and ad caps, secondary limit, unallocated arithmetic). Returns violations.",
     "input_schema": {"type": "object", "properties": {"plan": PLAN_SCHEMA}, "required": ["plan"]}},
    {"name": "submit_plan", "description": "Submit the final plan. Fields: allocations_json, unallocated_budget_usd, decision_metrics_json, creative_recommendations_json, comparisons_json, evidence_refs_json, rationale. Ends the task.",
     "input_schema": {"type": "object", "properties": {"plan": PLAN_SCHEMA}, "required": ["plan"]}},
]


class ToolBox:
    def __init__(self, store: Store, req: dict):
        self.s, self.req = store, req
        self.ev = build_evidence(store, req)
        self.as_of = req["as_of"]

    def _cell_view(self, c: dict) -> dict:
        keep = ["ad_variant_id", "scope_id", "region", "audience", "scope_language", "delivery_ids",
                "impressions", "clicks", "spend_usd", "outcomes", "primary_status", "cost_per_outcome",
                "secondary_value", "sec_num", "sec_den", "secondary_status", "meets_limit", "pending_settles_on",
                "eligible", "scope_max_usd", "ad_limit_usd", "ad_limit_capacity", "ad_limit_id", "ad_limit_reason",
                "outcome_report_ids", "sec_report_ids"]
        v = {k: c.get(k) for k in keep if c.get(k) is not None or k in (
            "cost_per_outcome", "secondary_value", "meets_limit", "scope_max_usd", "ad_limit_usd")}
        v["max_new_allocation_usd"] = cell_cap(c, self.req) if (c["eligible"] and c["meets_limit"] is True and c["cost_per_outcome"] is not None) else 0
        if self.req.get("objective") == "net_value" and c["primary_status"] == "confirmed":
            nv = primary_value(c, self.req)
            v["net_value_usd"] = nv
            if nv is not None and c["spend_usd"]:
                v["net_value_per_spend_dollar"] = r2(nv / c["spend_usd"])
        return v

    # -- tools --
    def get_request_and_brief(self):
        r = {k: v for k, v in self.req.items()}
        return {"request": r, "brief": self.s.brief(self.req["campaign_id"])}

    def list_scopes_and_limits(self):
        return {"scopes": list(self.ev["scopes"].values()), "ad_limits": list(self.ev["limits"].values())}

    def list_ads(self, source=None):
        return self.s.campaign_ads(self.req["campaign_id"], source)

    def query_performance(self, ad_id=None, scope_id=None):
        known_ads = {c["ad_variant_id"] for c in self.ev["cells"].values()}
        if ad_id and ad_id not in known_ads:
            ad_id = None
        if scope_id and scope_id not in self.ev["scopes"]:
            scope_id = None
        cells = [self._cell_view(c) for c in self.ev["cells"].values()
                 if (not ad_id or c["ad_variant_id"] == ad_id) and (not scope_id or c["scope_id"] == scope_id)]
        dl = {d["delivery_id"]: d for d in self.ev["deliveries"]}
        vs_by_d = defaultdict(list)
        for vs in self.ev.get("video_segments") or []:
            vs_by_d[vs["delivery_id"]].append(vs["segment_report_id"])
        for c in cells:
            if len(c["delivery_ids"]) == 1:
                did = c["delivery_ids"][0]
                c["delivery_date"] = dl[did]["delivery_date"]
                if vs_by_d.get(did):
                    c["video_segment_ids"] = vs_by_d[did]
            else:
                c["deliveries"] = [
                    {k: dl[i][k] for k in ("delivery_id", "delivery_date", "spend_usd", "impressions", "clicks", "video_starts") if dl[i].get(k) is not None}
                    | ({"video_segment_ids": vs_by_d[i]} if vs_by_d.get(i) else {})
                    for i in c["delivery_ids"]
                ]
        return {"as_of": self.as_of, "cells": cells}

    def _own(self, delivery_id):
        return any(d["delivery_id"] == delivery_id for d in self.ev["deliveries"])

    def get_delivery_reports(self, delivery_id):
        if not self._own(delivery_id):
            return {"error": "delivery is not part of this case's scopes or not delivered by as_of"}
        d = next(x for x in self.ev["deliveries"] if x["delivery_id"] == delivery_id)
        return {"delivery": d,
                "outcome_reports": self.s.outcomes([delivery_id], self.as_of, latest_only=False),
                "secondary_reports": self.s.secondary([delivery_id], self.as_of, latest_only=False),
                "video_segments": self.s.video_segments([delivery_id], self.as_of)}

    def get_ab_tests(self):
        ids = [d["delivery_id"] for d in self.ev["deliveries"]]
        tests = self.s.ab_tests(ids, self.as_of)
        dl = {d["delivery_id"]: d for d in self.ev["deliveries"]}
        for t in tests:
            t["recorded_arm_ids"] = [a["arm_id"] for a in t["arms"]]
            for a in t["arms"]:
                spend = out = num = den = 0; pend = False; rids = []; ad_ids = []; scope_ids = []
                for did in a["delivery_ids"]:
                    d = dl.get(did)
                    if d is None:
                        a.setdefault("note", "some arm deliveries fall outside this case's scopes or after as_of"); continue
                    if d["ad_id"] not in ad_ids: ad_ids.append(d["ad_id"])
                    if d["scope_id"] not in scope_ids: scope_ids.append(d["scope_id"])
                    spend += d["spend_usd"]
                    for o in self.s.outcomes([did], self.as_of):
                        if o["event"] == self.req["success_event"]:
                            rids.append(o["report_id"]); pend |= o["count"] is None; out += o["count"] or 0
                    for sx in self.s.secondary([did], self.as_of, self.req["secondary_metric"]):
                        rids.append(sx["report_id"]); pend |= sx["numerator"] is None
                        num += sx["numerator"] or 0; den += sx["denominator"] or 0
                a["ad_ids"] = ad_ids
                a["scope_ids"] = scope_ids
                a["pooled"] = {"spend_usd": spend, "outcomes": out, "cost_per_outcome": round(spend / out, 2) if out else None,
                               "secondary_numerator": num, "secondary_denominator": den,
                               "secondary_pct": round(100 * num / den, 2) if den else None, "has_pending_report": pend,
                               "report_ids": rids}
        return {"as_of": self.as_of, "comparisons": tests}

    def get_video_segments(self, delivery_id):
        if not self._own(delivery_id):
            return {"error": "delivery is not part of this case or not delivered by as_of"}
        return self.s.video_segments([delivery_id], self.as_of)

    def inspect_creative(self, ad_id, timestamp_ms=None, start_ms=None, end_ms=None):
        ad = self.s.ad(ad_id)
        if not ad:
            return {"error": f"unknown ad {ad_id}"}
        info = {"ad_id": ad_id, "ad_source": ad["ad_source"], "ad_copy": ad["ad_copy"], "cta": ad["cta"], "media_path": ad["media_path"]}
        files = self.s.media_files(ad_id)
        if not files:
            return {**info, "note": "no media file for this ad (text-only ad)"}
        f = files[0]
        blocks = [{"type": "text", "text": json.dumps(info, ensure_ascii=False)}]
        if f.suffix.lower() in (".jpg", ".jpeg", ".png", ".webp", ".gif"):
            for img_f in files[:3]:
                raw = img_f.read_bytes()
                mt = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".webp": "image/webp", ".gif": "image/gif"}.get(img_f.suffix.lower(), "image/jpeg")
                if len(raw) > 150_000:
                    try:
                        scaled = subprocess.run(["ffmpeg", "-v", "error", "-i", str(img_f), "-frames:v", "1",
                                                 "-vf", "scale='min(640,iw)':-2", "-f", "image2pipe", "-vcodec", "mjpeg", "-"],
                                                capture_output=True, timeout=30).stdout
                        if scaled:
                            raw, mt = scaled, "image/jpeg"
                    except Exception:
                        pass
                if len(files) > 1:
                    blocks.append({"type": "text", "text": f"carousel image: {img_f.name}"})
                blocks.append({"type": "image", "source": {"type": "base64", "media_type": mt, "data": base64.b64encode(raw).decode()}})
            return blocks
        try:
            dur = float(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(f)],
                                       capture_output=True, text=True, timeout=30).stdout.strip() or 0)
        except Exception:
            dur = 0.0
        ad_dids = {d["delivery_id"] for d in self.ev["deliveries"] if d["ad_id"] == ad_id}
        ad_segs = [vs for vs in (self.ev.get("video_segments") or []) if vs["delivery_id"] in ad_dids]
        meta_info = {**info, "video_duration_s": round(dur, 2)}
        if ad_segs:
            meta_info["video_segments"] = ad_segs
        blocks[0]["text"] = json.dumps(meta_info, ensure_ascii=False)
        if timestamp_ms is not None:
            ts = [timestamp_ms]
        elif start_ms is not None and end_ms is not None:
            span = max(0, end_ms - start_ms)
            if span <= 1500:
                ts = [(start_ms + end_ms) // 2]
            elif span <= 4000:
                ts = [start_ms + span // 4, start_ms + (3 * span) // 4]
            else:
                ts = [start_ms + span * i // 2 for i in range(3)]
        elif ad_segs:
            seen_w = []
            for vs in ad_segs:
                w = (vs["segment_start_ms"], vs["segment_end_ms"])
                if w not in seen_w:
                    seen_w.append(w)
            ts = [(a + b) // 2 for a, b in seen_w[:3]]
        else:
            ts = [int(dur * 1000 * p) for p in (0.05, 0.5)] if dur else [0]
        for t in ts:
            try:
                jpg = subprocess.run(["ffmpeg", "-v", "error", "-ss", f"{max(t, 0) / 1000:.3f}", "-i", str(f), "-frames:v", "1",
                                      "-vf", "scale='min(512,iw)':-2", "-f", "image2pipe", "-vcodec", "mjpeg", "-"],
                                     capture_output=True, timeout=60).stdout
            except Exception as e:  # ffmpeg missing etc.
                blocks.append({"type": "text", "text": f"frame at {t}ms unavailable: {e}"}); continue
            if jpg:
                blocks.append({"type": "text", "text": f"frame at {t} ms ({t // 60000:02d}:{(t // 1000) % 60:02d})"})
                blocks.append({"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": base64.b64encode(jpg).decode()}})
        return blocks

    def get_peer_benchmarks(self):
        out = []
        for b in self.s.peer_benchmarks(self.req["campaign_id"], self.as_of):
            clean_out = [{k: v for k, v in o.items() if v is not None and k != "measurement_definition"} for o in b["outcomes"]]
            clean_sec = [{k: v for k, v in sx.items() if v is not None} for sx in b["secondary"]]
            clean_del = [{k: v for k, v in d.items() if v is not None} for d in b["deliveries"]]
            out.append({"ad": b["ad"], "deliveries": clean_del, "outcomes": clean_out, "secondary": clean_sec})
        return out

    def baseline_allocation(self):
        p = baseline_plan(self.ev, self.req)
        return {"allocations_json": p["allocations_json"], "unallocated_budget_usd": p["unallocated_budget_usd"]}

    def check_plan(self, plan):
        errs = verify_plan(plan, self.ev, self.req)
        return {"ok": not errs, "violations": errs}

    def call(self, name: str, args: dict):
        fn = getattr(self, name, None)
        if fn is None or name == "submit_plan":
            return {"error": f"unknown tool {name}"}
        try:
            allowed = set(inspect.signature(fn).parameters.keys())
            clean = {k: v for k, v in (args or {}).items() if k in allowed}
            return fn(**clean)
        except TypeError as e:
            return {"error": f"bad arguments: {e}"}
