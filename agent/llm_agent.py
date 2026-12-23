"""LLM tool-use loop (Google Gemini / Anthropic Messages API) + deterministic finalisation."""
from __future__ import annotations

import base64
import json
import os
import re
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor as _CallExec, TimeoutError as _CallTimeout
from pathlib import Path
from types import SimpleNamespace

from .baseline import baseline_plan
from .data import Store
from .metrics import build_evidence, decision_metric, r2, verify_plan, cell_cap
from .tools import TOOL_SCHEMAS, ToolBox
from .usage import Usage

PROMPT = (Path(__file__).resolve().parent.parent / "prompts" / "system.md").read_text(encoding="utf-8")
MAX_TURNS = int(os.environ.get("ORCH_MAX_TURNS", "16"))
GOOGLE_FALLBACKS = ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite", "gemma-4-26b-a4b-it", "gemma-4-31b-it", "gemini-4-hydrogen"]
_COOLDOWN_LOCK = threading.Lock()
_MODEL_COOLDOWN_UNTIL: dict[str, float] = {}
_MODEL_NEXT_SLOT: dict[str, float] = {}
_MODEL_TPM_LOG: dict[str, deque] = {}
_GEMMA_TPM_BUDGET = int(os.environ.get("ORCH_GEMMA_TPM", "13500"))
_MIN_INTERVAL_S = float(os.environ.get("ORCH_MIN_INTERVAL_S", "4.2"))
_RR_COUNTER = 0


class _ModelExhausted(Exception):
    """Raised when a model enters long daily-quota cooldown while another thread was queued on it."""


def detect_provider() -> str:
    p = (os.environ.get("ORCH_PROVIDER") or "").strip().lower()
    if p in ("google", "gemini"):
        return "google"
    if p == "anthropic":
        return "anthropic"
    if os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY"):
        return "google"
    if os.environ.get("ANTHROPIC_API_KEY"):
        return "anthropic"
    return "google"


def default_model() -> str:
    if os.environ.get("ORCH_MODEL"):
        return os.environ["ORCH_MODEL"]
    return "gemini-3.5-flash-lite" if detect_provider() == "google" else "claude-sonnet-5-5"


def has_api_key() -> bool:
    if detect_provider() == "google":
        return bool(os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY"))
    return bool(os.environ.get("ANTHROPIC_API_KEY"))


def _system_text(store: Store, include_guide: bool = True) -> str:
    schema = ""
    if include_guide:
        p = store.root / "output_json.md"
        if p.exists():
            schema = "\n\n## JSON field guide (from the dataset)\n" + p.read_text(encoding="utf-8")
    return PROMPT + schema


def _system(store: Store) -> list[dict]:
    return [{"type": "text", "text": _system_text(store), "cache_control": {"type": "ephemeral"}}]


def make_client():
    if detect_provider() == "google":
        from google import genai
        from google.genai import types
        key = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
        opts = types.HttpOptions(timeout=140000, retry_options=types.HttpRetryOptions(attempts=1))
        return genai.Client(api_key=key, http_options=opts) if key else None
    import anthropic
    return anthropic.Anthropic(max_retries=6, timeout=180)


def _blocks_to_dict(content) -> list[dict]:
    out = []
    for b in content:
        if b.type == "text":
            out.append({"type": "text", "text": b.text})
        elif b.type == "tool_use":
            out.append({"type": "tool_use", "id": b.id, "name": b.name, "input": b.input})
    return out


def _trunc(x, n=6000):
    s = json.dumps(x, ensure_ascii=False, default=str) if not isinstance(x, str) else x
    return s if len(s) <= n else s[:n] + f"...[truncated {len(s) - n} chars]"


def _retry_sleep(err: Exception, attempt: int) -> None:
    s = str(err)
    m = re.search(r"retry(?:Delay| in)\s*['\":=]?\s*(\d+(?:\.\d+)?)s", s, re.I)
    if m:
        time.sleep(min(90.0, float(m.group(1)) + 1.0))
    elif "429" in s or "RESOURCE_EXHAUSTED" in s:
        time.sleep(min(60.0, 5.0 * (2 ** attempt)))
    else:
        time.sleep(min(30.0, 2 ** attempt))


def _pool_for(primary: str) -> list[str]:
    env_pool = os.environ.get("ORCH_MODEL_POOL")
    raw = [x.strip() for x in env_pool.split(",") if x.strip()] if env_pool else [primary, *GOOGLE_FALLBACKS]
    out: list[str] = []
    for m in raw:
        if m not in out:
            out.append(m)
    return out


def _pick_google_model(primary: str, exclude: set[str] | None = None) -> str:
    global _RR_COUNTER
    pool = [m for m in _pool_for(primary) if not exclude or m not in exclude] or [primary]
    now = time.time()
    with _COOLDOWN_LOCK:
        # Prefer fast models (lite / hydrogen) that have not hit daily quota (>180s cooldown)
        avail_fast = [m for m in pool if ("lite" in m or "gemma-4-" in m or "hydrogen" in m) and _MODEL_COOLDOWN_UNTIL.get(m, 0.0) - now <= 180.0]
        if avail_fast:
            ready_fast = [m for m in avail_fast if _MODEL_COOLDOWN_UNTIL.get(m, 0.0) <= now]
            pick_from = ready_fast or avail_fast
            idx = _RR_COUNTER % len(pick_from)
            _RR_COUNTER += 1
            return pick_from[idx]
        avail_any = [m for m in pool if _MODEL_COOLDOWN_UNTIL.get(m, 0.0) - now <= 180.0]
        if avail_any:
            ready = [m for m in avail_any if _MODEL_COOLDOWN_UNTIL.get(m, 0.0) <= now]
            pick_from = ready or avail_any
            idx = _RR_COUNTER % len(pick_from)
            _RR_COUNTER += 1
            return pick_from[idx]
        soonest = min(pool, key=lambda m: _MODEL_COOLDOWN_UNTIL.get(m, 0.0))
        wait = max(0.0, _MODEL_COOLDOWN_UNTIL.get(soonest, 0.0) - now)
    if wait > 180.0:
        raise _ModelExhausted(f"all models in pool exhausted daily quota (soonest={soonest})")
    if wait > 0:
        time.sleep(min(wait, 30.0))
    return soonest


def _pace_google_model(model: str, est_in_tokens: int = 0) -> None:
    """Thread-safe per-model RPM + (for Gemma) 62s rolling TPM pacer."""
    is_gemma = "gemma" in model.lower()
    while True:
        with _COOLDOWN_LOCK:
            now = time.time()
            cd_left = _MODEL_COOLDOWN_UNTIL.get(model, 0.0) - now
            if cd_left > 180.0:
                raise _ModelExhausted(f"{model} on daily cooldown ({cd_left:.0f}s)")
            if is_gemma and est_in_tokens > 0:
                dq = _MODEL_TPM_LOG.setdefault(model, deque())
                while dq and now - dq[0][0] > 62.0:
                    dq.popleft()
                used_tpm = sum(tok for _, tok in dq)
                if used_tpm + est_in_tokens > _GEMMA_TPM_BUDGET and dq:
                    tpm_wait = max(1.0, 62.2 - (now - dq[0][0]))
                else:
                    tpm_wait = 0.0
            else:
                tpm_wait = 0.0
            slot_at = max(now, _MODEL_NEXT_SLOT.get(model, 0.0), _MODEL_COOLDOWN_UNTIL.get(model, 0.0))
            rpm_wait = slot_at - now
            if rpm_wait > 180.0:
                raise _ModelExhausted(f"{model} queue slot exceeds 180s ({rpm_wait:.0f}s)")
            wait = max(tpm_wait, rpm_wait)
            if wait <= 0.05:
                _MODEL_NEXT_SLOT[model] = now + max(_MIN_INTERVAL_S, 0.0)
                if is_gemma and est_in_tokens > 0:
                    _MODEL_TPM_LOG.setdefault(model, deque()).append([now, est_in_tokens])
                return
        time.sleep(min(wait, 10.0))


def _record_actual_tpm(model: str, actual_tokens: int) -> None:
    if "gemma" not in model.lower() or actual_tokens <= 0:
        return
    with _COOLDOWN_LOCK:
        dq = _MODEL_TPM_LOG.get(model)
        if dq:
            dq[-1][1] = actual_tokens


def _mark_cooldown(model: str, err: Exception) -> tuple[bool, bool]:
    """Record cooldown on 429/503; returns (is_quota_or_unavailable, is_daily_exhausted)."""
    s = str(err)
    is_quota = "429" in s or "RESOURCE_EXHAUSTED" in s or "503" in s or "UNAVAILABLE" in s
    if not is_quota:
        return False, False
    is_daily = bool(re.search(r"PerDay|per_day|requests per day", s, re.I))
    m = re.search(r"retry(?:Delay| in)\s*['\":=]?\s*(\d+(?:\.\d+)?)s", s, re.I)
    if is_daily:
        cd = 300.0
    elif "input_token_count" in s:
        cd = 62.0
    elif m:
        cd = min(75.0, float(m.group(1)) + 1.5)
    elif "503" in s or "UNAVAILABLE" in s:
        cd = 12.0
    else:
        cd = 25.0
    with _COOLDOWN_LOCK:
        until = time.time() + cd
        _MODEL_COOLDOWN_UNTIL[model] = max(_MODEL_COOLDOWN_UNTIL.get(model, 0.0), until)
        _MODEL_NEXT_SLOT[model] = max(_MODEL_NEXT_SLOT.get(model, 0.0), until)
    return True, is_daily


def _est_tokens(contents: list, base: int = 2700) -> int:
    chars = 0
    for c in contents:
        for p in (getattr(c, "parts", None) or []):
            if getattr(p, "text", None):
                chars += len(p.text)
            elif getattr(p, "function_response", None):
                chars += len(json.dumps(p.function_response.response, default=str))
            elif getattr(p, "function_call", None):
                chars += len(json.dumps(dict(p.function_call.args or {}), default=str)) + 40
            elif getattr(p, "inline_data", None):
                chars += 900  # ~258 tokens per image
    return base + chars // 3


def _run_agent_google(client, model: str, store: Store, req: dict, usage: Usage, trace_path: Path) -> tuple[dict, dict]:
    from google.genai import types
    decls = [types.FunctionDeclaration(name=t["name"], description=t["description"],
                                       parameters_json_schema=t["input_schema"]) for t in TOOL_SCHEMAS]
    tool_list = [types.Tool(function_declarations=decls)]
    base_user = (f"case_id: {req['case_id']}\nas_of: {req['as_of']}\n\nRequest:\n{req['question']}\n\n"
                 "Plan this request. Retrieve evidence with the tools, then submit_plan.")
    dead_models: set[str] = set()
    pool = _pool_for(model)
    for model_try in range(max(len(pool) * 2, 6)):
        try:
            active_model = _pick_google_model(model, dead_models if dead_models else None)
        except _ModelExhausted as e:
            return {}, {"turns": 0, "tool_calls": [], "submitted": False, "check_failures": 0,
                        "provider": "google", "error": str(e)}
        is_gemma = "gemma" in active_model.lower()
        sys_text = _system_text(store, include_guide=not is_gemma)
        user = base_user + (" Emit tool calls directly without long text preambles." if is_gemma else "")
        cfg_kwargs = dict(system_instruction=sys_text, tools=tool_list, temperature=0.0, max_output_tokens=8192)
        if "gemini" in active_model:
            cfg_kwargs["thinking_config"] = types.ThinkingConfig(thinking_budget=512)
        cfg = types.GenerateContentConfig(**cfg_kwargs)
        tb = ToolBox(store, req)
        contents: list = [types.Content(role="user", parts=[types.Part.from_text(text=user)])]
        meta = {"turns": 0, "tool_calls": [], "submitted": False, "check_failures": 0,
                "provider": "google", "model": active_model}
        plan = None
        switch_model = False
        with open(trace_path, "w", encoding="utf-8", buffering=1) as trace:
            trace.write(json.dumps({"event": "start", "case_id": req["case_id"], "provider": "google",
                                    "model": active_model, "request": user}) + "\n")
            for turn in range(MAX_TURNS):
                resp = None
                max_att = 12 if is_gemma else 8
                for attempt in range(max_att):
                    try:
                        est_in = _est_tokens(contents, base=3600 if is_gemma else 4200)
                        _pace_google_model(active_model, est_in_tokens=est_in)
                        _ex = _CallExec(max_workers=1)
                        try:
                            resp = _ex.submit(client.models.generate_content, model=active_model, contents=contents, config=cfg).result(timeout=150)
                        finally:
                            _ex.shutdown(wait=False, cancel_futures=True)
                        if resp is not None and getattr(resp, "usage_metadata", None) is not None:
                            _record_actual_tpm(active_model, int(getattr(resp.usage_metadata, "prompt_token_count", 0) or 0))
                        break
                    except _CallTimeout:
                        trace.write(json.dumps({"event": "api_error", "model": active_model, "error": "wall-clock 150s call timeout"}) + "\n")
                        _retry_sleep( TimeoutError("150s timeout"), attempt)
                    except _ModelExhausted as e:
                        trace.write(json.dumps({"event": "api_error", "model": active_model, "error": repr(e)}) + "\n")
                        dead_models.add(active_model)
                        if len(dead_models) < len(pool):
                            switch_model = True
                        break
                    except Exception as e:
                        trace.write(json.dumps({"event": "api_error", "model": active_model, "error": repr(e)[:500]}) + "\n")
                        if "400" in str(e) or "INVALID_ARGUMENT" in str(e):
                            dead_models.add(active_model)
                            if len(dead_models) < len(pool):
                                switch_model = True
                            break
                        is_q, is_daily = _mark_cooldown(active_model, e)
                        if is_daily:
                            dead_models.add(active_model)
                            if len(dead_models) < len(pool):
                                switch_model = True
                            break
                        if is_q and turn == 0 and attempt >= 2 and len(pool) - len(dead_models) > 1:
                            switch_model = True
                            break
                        if not is_q:
                            _retry_sleep(e, attempt)
                if switch_model:
                    break
                if resp is None or not getattr(resp, "candidates", None):
                    meta["error"] = "api_failure"; break
                um = resp.usage_metadata
                if um is not None:
                    usage.add("google", active_model, req["case_id"], um)
                meta["turns"] += 1
                cand_content = resp.candidates[0].content
                parts = (cand_content.parts if cand_content else None) or []
                contents.append(cand_content)
                assistant_log = []
                fcalls = []
                for p in parts:
                    if getattr(p, "text", None):
                        assistant_log.append({"type": "text", "text": p.text})
                    if getattr(p, "function_call", None):
                        fc = p.function_call
                        fcalls.append(fc)
                        assistant_log.append({"type": "tool_use", "id": getattr(fc, "id", None), "name": fc.name, "input": dict(fc.args or {})})
                in_tok = int(getattr(um, "prompt_token_count", 0) or 0) if um else 0
                out_tok = (int(getattr(um, "candidates_token_count", 0) or 0) + int(getattr(um, "thoughts_token_count", 0) or 0)) if um else 0
                cached_tok = int(getattr(um, "cached_content_token_count", 0) or 0) if um else 0
                trace.write(json.dumps({"event": "assistant", "turn": turn, "content": assistant_log,
                                        "usage": {"in": in_tok, "out": out_tok, "cached": cached_tok}}, default=str) + "\n")
                if not fcalls:
                    contents.append(types.Content(role="user", parts=[types.Part.from_text(text="Use the tools and finish by calling submit_plan.")]))
                    continue
                resp_parts = []
                media_parts = []
                seen_b64: set[str] = set()
                for fc in fcalls:
                    args = dict(fc.args) if fc.args else {}
                    meta["tool_calls"].append(fc.name)
                    if fc.name == "submit_plan":
                        cand_plan = args.get("plan") or {}
                        if isinstance(cand_plan, str):
                            try:
                                cand_plan = json.loads(cand_plan)
                            except Exception:
                                cand_plan = {}
                        errs = verify_plan(cand_plan, tb.ev, req)
                        if errs and meta["check_failures"] < 2:
                            meta["check_failures"] += 1
                            out = {"accepted": False, "violations": errs, "instruction": "Fix these and call submit_plan again."}
                        else:
                            plan, meta["submitted"] = cand_plan, True
                            out = {"accepted": True, "violations": errs}
                    else:
                        out = tb.call(fc.name, args)
                    trace.write(json.dumps({"event": "tool", "name": fc.name, "input": args,
                                            "output": _trunc(out if not isinstance(out, list) else out[:1])}, default=str) + "\n")
                    if isinstance(out, list) and out and isinstance(out[0], dict) and "type" in out[0]:
                        texts = []
                        for blk in out:
                            if blk.get("type") == "text":
                                texts.append(blk.get("text", ""))
                            elif blk.get("type") == "image":
                                src = blk.get("source") or {}
                                b64 = src.get("data", "")
                                if b64 and b64[:128] + str(len(b64)) not in seen_b64:
                                    seen_b64.add(b64[:128] + str(len(b64)))
                                    raw_bytes = base64.b64decode(b64)
                                    media_parts.append(types.Part.from_bytes(data=raw_bytes, mime_type=src.get("media_type", "image/jpeg")))
                        resp_obj = {"result": texts}
                    elif isinstance(out, dict):
                        resp_obj = out
                    else:
                        resp_obj = {"result": out}
                    fr_kwargs = {"id": fc.id} if getattr(fc, "id", None) else {}
                    resp_parts.append(types.Part.from_function_response(name=fc.name, response=resp_obj, **fr_kwargs))
                if media_parts:
                    media_parts.append(types.Part.from_text(text="Review the attached creative media above alongside the tool results, then call submit_plan."))
                contents.append(types.Content(role="user", parts=resp_parts + media_parts))
                if plan is not None:
                    break
            trace.write(json.dumps({"event": "end", "meta": meta}) + "\n")
        if not switch_model:
            return plan or {}, meta
    return {}, meta


def run_agent(client, model: str, store: Store, req: dict, usage: Usage, trace_path: Path) -> tuple[dict, dict]:
    """Return (raw_plan_from_model, meta)."""
    if detect_provider() == "google":
        return _run_agent_google(client, model, store, req, usage, trace_path)
    tb = ToolBox(store, req)
    tools = [dict(t) for t in TOOL_SCHEMAS]
    tools[-1]["cache_control"] = {"type": "ephemeral"}
    system = _system(store)
    user = (f"case_id: {req['case_id']}\nas_of: {req['as_of']}\n\nRequest:\n{req['question']}\n\n"
            "Plan this request. Retrieve evidence with the tools, then submit_plan.")
    messages = [{"role": "user", "content": user}]
    meta = {"turns": 0, "tool_calls": [], "submitted": False, "check_failures": 0}
    plan = None
    trace = open(trace_path, "w", encoding="utf-8")
    trace.write(json.dumps({"event": "start", "case_id": req["case_id"], "model": model, "request": user}) + "\n")
    for turn in range(MAX_TURNS):
        resp = None
        for attempt in range(4):
            try:
                resp = client.messages.create(model=model, max_tokens=8000, temperature=0, system=system,
                                              tools=tools, messages=messages)
                break
            except Exception as e:  # transient API error: back off, retry
                trace.write(json.dumps({"event": "api_error", "error": repr(e)[:500]}) + "\n")
                time.sleep(2 ** attempt)
        if resp is None:
            meta["error"] = "api_failure"; break
        usage.add("anthropic", model, req["case_id"], resp.usage)
        meta["turns"] += 1
        assistant = _blocks_to_dict(resp.content)
        messages.append({"role": "assistant", "content": assistant})
        trace.write(json.dumps({"event": "assistant", "turn": turn, "content": assistant,
                                "usage": {"in": resp.usage.input_tokens, "out": resp.usage.output_tokens}}, default=str) + "\n")
        uses = [b for b in resp.content if b.type == "tool_use"]
        if not uses:
            messages.append({"role": "user", "content": "Use the tools and finish by calling submit_plan."}); continue
        results = []
        for b in uses:
            meta["tool_calls"].append(b.name)
            if b.name == "submit_plan":
                cand = (b.input or {}).get("plan") or {}
                errs = verify_plan(cand, tb.ev, req)
                if errs and meta["check_failures"] < 2:
                    meta["check_failures"] += 1
                    out = {"accepted": False, "violations": errs, "instruction": "Fix these and call submit_plan again."}
                else:
                    plan, meta["submitted"] = cand, True
                    out = {"accepted": True, "violations": errs}
            else:
                out = tb.call(b.name, b.input)
            trace.write(json.dumps({"event": "tool", "name": b.name, "input": b.input, "output": _trunc(out if not isinstance(out, list) else out[:1])}, default=str) + "\n")
            content = out if (isinstance(out, list) and out and isinstance(out[0], dict) and "type" in out[0]) else json.dumps(out, ensure_ascii=False, default=str)
            results.append({"type": "tool_result", "tool_use_id": b.id, "content": content})
        messages.append({"role": "user", "content": results})
        if plan is not None:
            break
    trace.write(json.dumps({"event": "end", "meta": meta}) + "\n"); trace.close()
    return plan or {}, meta


def finalize(plan: dict, ev: dict, req: dict) -> tuple[dict, list[str]]:
    """Deterministic last mile: recompute every reported number from the reports, repair hard-constraint
    violations by clamping/dropping offending allocations, and recompute unallocated budget."""
    notes: list[str] = []
    allocs = []
    for a in plan.get("allocations_json") or []:
        try:
            ad, sid, amt = a["ad_variant_id"], a["scope"]["scope_id"], float(a["allocation_usd"])
        except (KeyError, TypeError, ValueError):
            notes.append("dropped malformed allocation"); continue
        cell = ev["cells"].get((ad, sid))
        if cell is None or not cell["eligible"] or cell["meets_limit"] is not True or amt <= 0:
            notes.append(f"dropped {ad}@{sid}: not supported by eligible, limit-passing evidence"); continue
        cap = min(cell_cap(cell, req), amt)
        if cap < amt:
            notes.append(f"clamped {ad}@{sid} {amt}->{cap}")
        allocs.append({"ad_variant_id": ad, "scope": {"scope_id": sid}, "allocation_usd": cap})
    scope_used: dict[str, float] = {}
    left = req["budget_usd"] or 0.0
    final = []
    for a in allocs:
        sid = a["scope"]["scope_id"]
        room = ev["scopes"][sid]["max_spend_usd"]
        room = (room - scope_used.get(sid, 0)) if room is not None else left
        amt = min(a["allocation_usd"], room, left)
        if amt < a["allocation_usd"]:
            notes.append(f"clamped {a['ad_variant_id']}@{sid} to {amt} (scope/budget)")
        if amt > 0:
            a = dict(a, allocation_usd=int(amt) if float(amt).is_integer() else r2(amt))
            final.append(a); left -= amt; scope_used[sid] = scope_used.get(sid, 0) + amt
    out = dict(plan)
    out["allocations_json"] = final
    out["unallocated_budget_usd"] = r2((req["budget_usd"] or 0) - sum(a["allocation_usd"] for a in final))
    # recompute metrics for every cell the model reasoned about (+ every funded cell)
    keys = []
    for m in plan.get("decision_metrics_json") or []:
        try:
            keys.append((m["ad_variant_id"], m["scope"]["scope_id"]))
        except (KeyError, TypeError):
            pass
    keys += [(a["ad_variant_id"], a["scope"]["scope_id"]) for a in final]
    if not keys:
        keys = sorted(ev["cells"].keys())
    seen, dm = set(), []
    for k in keys:
        if k in seen or k not in ev["cells"]:
            continue
        seen.add(k); dm.append(decision_metric(ev["cells"][k], req))
    if not dm and ev["cells"]:
        dm = [decision_metric(ev["cells"][k], req) for k in sorted(ev["cells"].keys())]
    out["decision_metrics_json"] = dm

    def _as_str_list(val) -> list[str]:
        if isinstance(val, list):
            return [str(x) for x in val if x not in (None, "")]
        if isinstance(val, str) and val.strip():
            return [val.strip()]
        return []

    ab_done = ev.get("ab_tests") or {}
    camp_ads = ev.get("campaign_ads") or set()
    valid_ids = ev.get("valid_ids") or set()

    clean_cmps = []
    for c in (plan.get("comparisons_json") if isinstance(plan.get("comparisons_json"), list) else []):
        if not isinstance(c, dict):
            continue
        cc = dict(c)
        if cc.get("comparison_id") in ("null", "None", ""):
            cc["comparison_id"] = None
        if not cc.get("varied") and cc.get("changed_element"):
            cc["varied"] = _as_str_list(cc.pop("changed_element"))
        else:
            cc.pop("changed_element", None)
            cc["varied"] = _as_str_list(cc.get("varied"))
        cc["arms"] = _as_str_list(cc.get("arms"))
        cc["held_fixed"] = _as_str_list(cc.get("held_fixed"))
        if cc.get("status") == "analyzed":
            cid = cc.get("comparison_id")
            if cid not in ab_done and len(ab_done) == 1:
                cid = next(iter(ab_done))
                cc["comparison_id"] = cid
                notes.append(f"normalized analyzed comparison_id to {cid}")
            if cid in ab_done:
                rec_arms = [a["arm_id"] for a in ab_done[cid]["arms"]]
                if set(cc["arms"]) != set(rec_arms):
                    cc["arms"] = rec_arms
                    notes.append(f"normalized {cid} arms to recorded arm_ids")
                if not cc.get("finding"):
                    cc["finding"] = "Completed comparison evaluated on primary and secondary metrics."
                clean_cmps.append(cc)
        elif cc.get("status") == "proposed":
            cc["comparison_id"] = None
            if not cc["arms"]:
                cc["arms"] = ["control", "variant"]
            if not cc["varied"]:
                cc["varied"] = ["proposed creative change"]
            if not cc["held_fixed"]:
                cc["held_fixed"] = ["audience", "placement", "offer", "spend"]
            if not cc.get("decision_rule"):
                cc["decision_rule"] = (f"Switch if {req['objective']} improves and {req['secondary_metric']} "
                                       f"meets {req['secondary_operator']} {req['secondary_limit_pct']}% after settlement.")
            if "estimated_cost_usd" in cc and "available_for_test_usd" not in cc:
                cc["available_for_test_usd"] = out["unallocated_budget_usd"]
            if "estimated_cost_usd" in cc and "fits_budget" not in cc and isinstance(cc["estimated_cost_usd"], (int, float)):
                cc["fits_budget"] = bool(cc["estimated_cost_usd"] <= out["unallocated_budget_usd"] + 1e-6)
            clean_cmps.append(cc)
    out["comparisons_json"] = clean_cmps

    clean_recs = []
    for r in (plan.get("creative_recommendations_json") if isinstance(plan.get("creative_recommendations_json"), list) else []):
        if not isinstance(r, dict):
            continue
        rr = dict(r)
        ad = rr.get("ad_variant_id")
        if ad in ("null", "None", ""):
            rr["ad_variant_id"] = None
        elif ad is not None and camp_ads and ad not in camp_ads:
            rr["ad_variant_id"] = None
            notes.append(f"cleared unknown creative ad_variant_id {ad}")
        if rr.get("source_id") and valid_ids and rr["source_id"] not in valid_ids:
            if rr.get("ad_variant_id") in valid_ids:
                rr["source_id"] = rr["ad_variant_id"]
            else:
                rr.pop("source_id", None)
        clean_recs.append(rr)
    out["creative_recommendations_json"] = clean_recs

    clean_refs = []
    seen_ref: set[str] = set()
    for r in (plan.get("evidence_refs_json") if isinstance(plan.get("evidence_refs_json"), list) else []):
        if not isinstance(r, dict):
            continue
        sid = r.get("source_id")
        if not sid or (valid_ids and sid not in valid_ids) or sid in seen_ref:
            continue
        seen_ref.add(sid)
        clean_refs.append({"source_id": sid, "detail": str(r.get("detail") or sid)})
    if req["case_id"] not in seen_ref:
        seen_ref.add(req["case_id"])
        clean_refs.insert(0, {"source_id": req["case_id"], "detail": f"request budget ${req['budget_usd']} and {req['secondary_metric']} limit"})
    for a in final:
        cell = ev["cells"].get((a["ad_variant_id"], a["scope"]["scope_id"]))
        if not cell:
            continue
        if not (set(cell["outcome_report_ids"]) & seen_ref) and not (set(cell["delivery_ids"]) & seen_ref):
            for rid in cell["outcome_report_ids"]:
                if rid not in seen_ref and (not valid_ids or rid in valid_ids):
                    seen_ref.add(rid)
                    clean_refs.append({"source_id": rid, "detail": f"qualifying outcome report for {cell['ad_variant_id']}@{cell['scope_id']}"})
    out["evidence_refs_json"] = clean_refs

    out["rationale"] = str(plan.get("rationale") or "").strip() or (
        "Allocated budget to eligible, secondary-limit-passing placements within scope and ad caps; unsupported or pending cells left unfunded."
    )
    return out, notes


def _load_completed_trace(trace_path: Path, case_id: str, usage: Usage) -> tuple[dict, dict] | None:
    """Resume-safe replay: if trace_path already holds a completed, submitted LLM trace, replay its exact
    token usage into `usage` and return (raw_submitted_plan, meta)."""
    if not trace_path.exists():
        return None
    try:
        lines = [json.loads(line) for line in trace_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    except Exception:
        return None
    if not lines:
        return None
    end_ev = next((e for e in reversed(lines) if e.get("event") == "end"), None)
    if not end_ev or not (end_ev.get("meta") or {}).get("submitted"):
        return None
    sub_evs = [e for e in lines if e.get("event") == "tool" and e.get("name") == "submit_plan"]
    if not sub_evs:
        return None
    raw_plan = (sub_evs[-1].get("input") or {}).get("plan")
    if not isinstance(raw_plan, dict) or not raw_plan:
        return None
    start_ev = next((e for e in lines if e.get("event") == "start"), {})
    meta = dict(end_ev["meta"])
    provider = meta.get("provider") or start_ev.get("provider") or "google"
    used_model = meta.get("model") or start_ev.get("model") or default_model()
    for e in lines:
        if e.get("event") == "assistant" and isinstance(e.get("usage"), dict):
            u = e["usage"]
            in_tok = int(u.get("in") or 0)
            out_tok = int(u.get("out") or 0)
            cached_tok = int(u.get("cached") or 0)
            if provider == "google":
                um = SimpleNamespace(prompt_token_count=in_tok, tool_use_prompt_token_count=0,
                                     cached_content_token_count=cached_tok, candidates_token_count=out_tok,
                                     thoughts_token_count=0)
            else:
                um = SimpleNamespace(input_tokens=in_tok, output_tokens=out_tok,
                                     cache_read_input_tokens=cached_tok, cache_creation_input_tokens=0)
            usage.add(provider, used_model, case_id, um)
    meta["resumed"] = True
    return raw_plan, meta


def plan_case(store: Store, req: dict, client, model: str, usage: Usage, trace_dir: Path, resume: bool = True) -> tuple[dict, dict]:
    ev = build_evidence(store, req)
    if client is None:
        plan, meta = baseline_plan(ev, req), {"mode": "baseline-no-llm"}
        notes: list[str] = []
    else:
        tp = trace_dir / f"{req['case_id']}.jsonl"
        cached = _load_completed_trace(tp, req["case_id"], usage) if resume else None
        if cached is not None:
            raw, meta = cached
        else:
            raw, meta = run_agent(client, model, store, req, usage, tp)
        if not raw:  # model never submitted: fall back, and say so
            plan, notes = baseline_plan(ev, req), ["model produced no plan; deterministic fallback used"]
            meta["mode"] = "fallback"
        else:
            plan, notes = finalize(raw, ev, req); meta["mode"] = "llm"
    meta["repairs"] = notes
    meta["violations_after"] = verify_plan(plan, ev, req)
    return plan, meta
