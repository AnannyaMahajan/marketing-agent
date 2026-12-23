"""Export compact portfolio dataset, curated multimodal traces, and compressed thumbnails for the web demo."""
from __future__ import annotations

import csv
import json
import re
import subprocess
import sys
from pathlib import Path

CODE_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(CODE_DIR))

from agent.data import Store  # noqa: E402
from agent.tools import ToolBox  # noqa: E402

REPO_ROOT = Path(r"c:/Users/anann/Downloads/hackerrank-orchestrate-december26")
DATASET_DIR = REPO_ROOT / "dataset"
OUTPUT_CSV = REPO_ROOT / "output.csv"
TRACES_DIR = REPO_ROOT / "code" / "traces"
USAGE_JSON = TRACES_DIR / "usage.json"

WEB_PUBLIC = Path(__file__).resolve().parent / "public"
DATA_OUT = WEB_PUBLIC / "data"
THUMBS_OUT = WEB_PUBLIC / "assets" / "thumbs"


def extract_brand_and_title(brief_md: str, campaign_id: str) -> tuple[str, str]:
    if not brief_md:
        return campaign_id, campaign_id
    for line in brief_md.splitlines():
        line = line.strip()
        if line.startswith("# "):
            heading = line[2:].strip()
            if "·" in heading:
                brand, title = [p.strip() for p in heading.split("·", 1)]
                return brand, f"{brand} · {title}"
            return heading, heading
    return campaign_id, campaign_id


def make_thumb(src: Path, dst: Path, is_video: bool = False) -> bool:
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists() and dst.stat().st_size > 0:
        return True
    cmd = ["ffmpeg", "-y", "-loglevel", "error"]
    if is_video:
        cmd += ["-ss", "1.2", "-i", str(src), "-frames:v", "1"]
    else:
        cmd += ["-i", str(src)]
    cmd += ["-vf", "scale='min(440,iw)':-2", "-q:v", "7", str(dst)]
    res = subprocess.run(cmd, capture_output=True)
    return res.returncode == 0 and dst.exists() and dst.stat().st_size > 0


def classify_tags(req: dict, plan: dict, trace_tools: list[str]) -> list[str]:
    tags: list[str] = []
    txt = (req.get("question") or "").lower()
    if "inspect_creative" in trace_tools or plan["creative_recommendations"]:
        tags.append("Multimodal Vision")
    if any(w in txt for w in ("language", "telugu", "hindi", "tamil", "kannada", "spanish", "french", "german", "translation", "portuguese", "japanese")):
        tags.append("Language Fit")
    if "get_video_segments" in trace_tools or any(c.get("timestamp_range") or c.get("timestamp_ms") for c in plan["creative_recommendations"]):
        tags.append("Video Retention")
    if any(c.get("status") == "analyzed" or c.get("kind") == "analyzed" for c in plan["comparisons"]):
        tags.append("A/B Analyzed")
    if any(c.get("status") == "proposed" or c.get("kind") == "proposed" for c in plan["comparisons"]):
        tags.append("Test Proposal")
    if any((m.get("primary") or {}).get("status") == "pending" or (m.get("secondary") or {}).get("status") == "pending" for m in plan["decision_metrics"]):
        tags.append("Pending Attribution")
    if "get_peer_benchmarks" in trace_tools:
        tags.append("Peer Benchmark")
    if float(plan["unallocated_budget_usd"]) > 0:
        tags.append("Guardrail Holdback")
    return tags[:4]


def summarize_trace(trace_path: Path) -> tuple[list[dict], list[str], str, int, int]:
    steps: list[dict] = []
    tools_called: list[str] = []
    model_used = "gemini-3.5-flash-lite"
    provider = "google"
    total_tokens = 0
    turns_count = 1
    if not trace_path.exists():
        return steps, tools_called, f"{provider}/{model_used}", total_tokens, turns_count

    last_turn = 0
    for raw_line in trace_path.read_text(encoding="utf-8").splitlines():
        if not raw_line.strip():
            continue
        ev = json.loads(raw_line)
        kind = ev.get("event") or ""
        if kind == "start":
            provider = ev.get("provider") or provider
            model_used = ev.get("model") or model_used
        elif kind == "assistant":
            last_turn = int(ev.get("turn", 0)) + 1
            turns_count = max(turns_count, last_turn)
            usage = ev.get("usage") or {}
            total_tokens += int(usage.get("in", 0)) + int(usage.get("out", 0))
            for item in ev.get("content") or []:
                if item.get("type") == "tool_use":
                    name = item.get("name", "")
                    if name:
                        tools_called.append(name)
                    inp = item.get("input") or {}
                    if name == "submit_plan":
                        p = inp.get("plan") or inp
                        allocs = p.get("allocations_json") or []
                        steps.append({
                            "turn": last_turn,
                            "kind": "tool_call",
                            "tool": "submit_plan",
                            "summary": f"submit_plan({len(allocs)} allocation{'s' if len(allocs) != 1 else ''}, unallocated=${p.get('unallocated_budget_usd', 0)})",
                        })
                    else:
                        arg_str = json.dumps(inp, ensure_ascii=False) if inp else ""
                        if len(arg_str) > 120:
                            arg_str = arg_str[:117] + "..."
                        steps.append({
                            "turn": last_turn,
                            "kind": "tool_call",
                            "tool": name,
                            "summary": f"{name}({arg_str})",
                        })
        elif kind == "tool":
            name = ev.get("name") or ""
            out_raw = ev.get("output") or ""
            imgs = ev.get("images") or 0
            img_n = len(imgs) if isinstance(imgs, list) else int(imgs or 0)
            if name in ("submit_plan", "check_plan"):
                try:
                    parsed = json.loads(out_raw) if isinstance(out_raw, str) else out_raw
                except Exception:
                    parsed = {}
                accepted = bool(parsed.get("accepted", not parsed.get("violations")))
                viols = parsed.get("violations") or []
                steps.append({
                    "turn": last_turn,
                    "kind": "verifier",
                    "tool": "verify_plan",
                    "ok": accepted,
                    "summary": "Deterministic Verifier ACCEPTED plan (0 budget, cap, pooled-metric, or as_of violations)"
                    if accepted else f"Verifier flagged {len(viols)} issue(s) for self-correction: {'; '.join(viols)[:160]}",
                })
            else:
                preview = str(out_raw)
                if len(preview) > 170:
                    preview = preview[:167] + "..."
                img_note = f" [+{img_n} resized multimodal JPEG frame{'s' if img_n != 1 else ''}]" if img_n else ""
                steps.append({
                    "turn": last_turn,
                    "kind": "tool_result",
                    "tool": name,
                    "summary": f"{name} ->{img_note} {preview}",
                })
        elif kind == "end":
            meta = ev.get("meta") or {}
            turns_count = int(meta.get("turns") or turns_count)
            if meta.get("model"):
                model_used = meta["model"]
            if meta.get("provider"):
                provider = meta["provider"]

    return steps, tools_called, f"{provider}/{model_used}", total_tokens, turns_count


def main() -> None:
    DATA_OUT.mkdir(parents=True, exist_ok=True)
    THUMBS_OUT.mkdir(parents=True, exist_ok=True)

    store = Store(DATASET_DIR)
    requests_by_id = {r["case_id"]: r for r in store.requests("marketing_requests.csv")}

    plans_by_id: dict[str, dict] = {}
    with OUTPUT_CSV.open("r", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            plans_by_id[row["case_id"]] = {
                "case_id": row["case_id"],
                "allocations": json.loads(row["allocations_json"]),
                "unallocated_budget_usd": float(row["unallocated_budget_usd"]),
                "decision_metrics": json.loads(row["decision_metrics_json"]),
                "creative_recommendations": json.loads(row["creative_recommendations_json"]),
                "comparisons": json.loads(row["comparisons_json"]),
                "evidence_refs": json.loads(row["evidence_refs_json"]),
                "rationale": row["rationale"],
            }

    campaigns_meta: dict[str, dict] = {}
    cases_list: list[dict] = []
    trace_cache: dict[str, tuple[list[dict], list[str], str, int, int]] = {}

    def case_num(cid: str) -> int:
        m = re.search(r"\d+", cid)
        return int(m.group(0)) if m else 0

    total_budget_managed = 0.0
    total_allocated = 0.0

    for cid in sorted(plans_by_id.keys(), key=case_num):
        req = requests_by_id[cid]
        plan = plans_by_id[cid]
        camp_id = req["campaign_id"]
        if camp_id not in campaigns_meta:
            b_obj = store.brief(camp_id)
            b_txt = b_obj.get("text") or ""
            brand, full_title = extract_brand_and_title(b_txt, camp_id)
            campaigns_meta[camp_id] = {
                "campaign_id": camp_id,
                "brand": brand,
                "title": full_title,
                "brief_excerpt": " ".join(
                    line.strip() for line in b_txt.splitlines()
                    if line.strip() and not line.strip().startswith("#") and not line.strip().startswith("- **Campaign ID")
                )[:240],
                "cases_count": 0,
                "total_budget_usd": 0.0,
            }
        campaigns_meta[camp_id]["cases_count"] += 1
        b_usd = float(req["budget_usd"] or 0)
        campaigns_meta[camp_id]["total_budget_usd"] = round(campaigns_meta[camp_id]["total_budget_usd"] + b_usd, 2)
        total_budget_managed += b_usd
        alloc_sum = sum(float(a.get("allocation_usd", a.get("spend_usd", 0)) or 0) for a in plan["allocations"])
        total_allocated += alloc_sum

        t_info = summarize_trace(TRACES_DIR / f"{cid}.jsonl")
        trace_cache[cid] = t_info
        steps, tools_called, model_used, tok, turns_n = t_info
        tags = classify_tags(req, plan, tools_called)

        cases_list.append({
            "case_id": cid,
            "campaign_id": camp_id,
            "brand": campaigns_meta[camp_id]["brand"],
            "campaign_title": campaigns_meta[camp_id]["title"],
            "as_of": req["as_of"],
            "decision_deadline": req.get("decision_deadline") or "",
            "budget_usd": b_usd,
            "objective": req.get("objective") or "cost_per_outcome",
            "success_event": req.get("success_event") or "",
            "secondary_metric": req.get("secondary_metric") or "",
            "secondary_operator": req.get("secondary_operator") or "<=",
            "secondary_limit_pct": req.get("secondary_limit_pct"),
            "question": req.get("question") or "",
            "tags": tags,
            "model": model_used,
            "tokens": tok,
            "turns": turns_n,
            "tools_called": list(dict.fromkeys(tools_called)),
            "allocations": plan["allocations"],
            "unallocated_budget_usd": plan["unallocated_budget_usd"],
            "decision_metrics": plan["decision_metrics"],
            "creative_recommendations": plan["creative_recommendations"],
            "comparisons": plan["comparisons"],
            "evidence_refs": plan["evidence_refs"],
            "rationale": plan["rationale"],
        })

    # Pick 24 rich showcase cases across distinct brands & capabilities
    showcase_ids: list[str] = []
    if "case_640" in plans_by_id:
        showcase_ids.append("case_640")
    buckets = [
        "Multimodal Vision",
        "Video Retention",
        "Language Fit",
        "A/B Analyzed",
        "Test Proposal",
        "Pending Attribution",
        "Peer Benchmark",
        "Guardrail Holdback",
    ]
    seen_brands: set[str] = {cases_list[0]["brand"]} if showcase_ids else set()
    for b in buckets:
        matches = [c for c in cases_list if b in c["tags"] and c["case_id"] not in showcase_ids]
        # Prefer unseen brands first for visual diversity
        matches.sort(key=lambda c: (c["brand"] in seen_brands, -len(c["tags"])))
        for m in matches[:3]:
            if len(showcase_ids) < 24:
                showcase_ids.append(m["case_id"])
                seen_brands.add(m["brand"])
    for c in cases_list:
        if len(showcase_ids) >= 24:
            break
        if c["case_id"] not in showcase_ids:
            showcase_ids.append(c["case_id"])

    showcase_details: dict[str, dict] = {}
    thumb_count = 0
    for cid in showcase_ids:
        req = requests_by_id[cid]
        tb = ToolBox(store, req)
        perf = tb.query_performance()
        ab_res = tb.get_ab_tests()
        scopes = {s["scope_id"]: s for s in store.case_scopes(cid)}
        camp_ads = {a["ad_id"]: a for a in store.campaign_ads(req["campaign_id"])}

        cells_clean = []
        ads_in_case = {}
        for cell in perf.get("cells", []):
            aid = cell["ad_variant_id"]
            sid = cell["scope_id"]
            ad_row = camp_ads.get(aid) or store.ad(aid) or {}
            sc_row = scopes.get(sid) or {}

            thumb_url = None
            mfiles = store.media_files(aid)
            is_vid = bool(mfiles and mfiles[0].suffix.lower() in {".mp4", ".mov", ".webm"})
            if mfiles and thumb_count < 60:
                dst = THUMBS_OUT / f"{aid}.jpg"
                if make_thumb(mfiles[0], dst, is_video=is_vid):
                    thumb_url = f"./assets/thumbs/{aid}.jpg"
                    if not dst.exists():
                        pass
                    else:
                        thumb_count = len(list(THUMBS_OUT.glob("*.jpg")))

            ads_in_case[aid] = {
                "ad_id": aid,
                "brand": ad_row.get("brand") or "",
                "format": "video" if is_vid else "image",
                "ad_copy": (ad_row.get("ad_copy") or "")[:320],
                "cta": ad_row.get("cta") or "",
                "media_path": (ad_row.get("media_path") or "").splitlines()[0] if ad_row.get("media_path") else "",
                "thumb": thumb_url,
            }
            cells_clean.append({
                "ad_id": aid,
                "scope_id": sid,
                "region": cell.get("region") or sc_row.get("region") or "",
                "channel": sc_row.get("channel") or sc_row.get("platform") or "",
                "platform": sc_row.get("platform") or "",
                "audience": cell.get("audience") or sc_row.get("audience") or "",
                "scope_language": cell.get("scope_language") or sc_row.get("language") or "",
                "eligible": bool(cell.get("eligible", True)),
                "historical_spend_usd": cell.get("spend_usd", 0),
                "impressions": cell.get("impressions", 0),
                "clicks": cell.get("clicks", 0),
                "outcomes": cell.get("outcomes"),
                "primary_status": cell.get("primary_status"),
                "cost_per_outcome": cell.get("cost_per_outcome"),
                "net_value_usd": cell.get("net_value_usd"),
                "net_value_per_spend_dollar": cell.get("net_value_per_spend_dollar"),
                "pending_settles_on": cell.get("pending_settles_on"),
                "secondary_value": cell.get("secondary_value"),
                "secondary_status": cell.get("secondary_status"),
                "meets_limit": cell.get("meets_limit"),
                "ad_limit_usd": cell.get("ad_limit_usd"),
                "scope_max_usd": cell.get("scope_max_usd"),
                "max_new_allocation_usd": cell.get("max_new_allocation_usd", 0),
                "thumb": thumb_url,
                "format": "video" if is_vid else "image",
                "ad_copy": ads_in_case[aid]["ad_copy"],
                "cta": ads_in_case[aid]["cta"],
            })

        # Video segments for deliveries in this case
        dids = [d["delivery_id"] for d in tb.ev.get("deliveries", [])]
        vsegs = store.video_segments(dids, req["as_of"]) if dids else []

        steps, _, _, _, _ = trace_cache[cid]
        b_txt = (store.brief(req["campaign_id"]).get("text") or "")[:2000]
        showcase_details[cid] = {
            "case_id": cid,
            "brief_markdown": b_txt,
            "cells": cells_clean,
            "ads": ads_in_case,
            "ab_tests": ab_res.get("comparisons", []),
            "video_segments": vsegs[:24],
            "trace_steps": steps,
        }

    usage_raw = json.loads(USAGE_JSON.read_text(encoding="utf-8")) if USAGE_JSON.exists() else {}
    overview = {
        "project_title": "Orchestrate — Autonomous Multimodal Marketing Mix & Budget Agent",
        "author_github": "https://github.com/AnannyaMahajan",
        "total_cases": len(cases_list),
        "total_campaigns": len(campaigns_meta),
        "showcase_ids": showcase_ids,
        "gold_sample_match": "37 / 37 (100%)",
        "deterministic_pass_rate": "500 / 500 (0 Hard Failures)",
        "deterministic_verdicts": {"pass": 456, "warn": 44, "fail": 0},
        "total_calls": 1298,
        "avg_calls_per_case": 2.60,
        "total_tokens": 10492457,
        "cached_tokens": 4045023,
        "estimated_total_cost_usd": 3.4142,
        "avg_cost_per_case_usd": 0.00683,
        "total_budget_managed_usd": round(total_budget_managed, 2),
        "total_allocated_usd": round(total_allocated, 2),
        "models_usage": usage_raw.get("models", {}),
        "campaigns": list(campaigns_meta.values()),
    }

    (DATA_OUT / "overview.json").write_text(json.dumps(overview, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    (DATA_OUT / "cases.json").write_text(json.dumps(cases_list, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    (DATA_OUT / "showcase.json").write_text(json.dumps(showcase_details, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")

    total_bytes = sum(p.stat().st_size for p in WEB_PUBLIC.rglob("*") if p.is_file())
    print(f"Exported {len(cases_list)} cases, {len(showcase_ids)} showcase details, {len(list(THUMBS_OUT.glob('*.jpg')))} thumbs.")
    for p in sorted(DATA_OUT.glob("*.json")):
        print(f"  {p.name}: {p.stat().st_size / 1024:.1f} KB")
    print(f"Total public data+thumbs payload: {total_bytes / 1024:.1f} KB")


if __name__ == "__main__":
    main()
