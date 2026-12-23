# Orchestrate — Autonomous Multimodal Marketing Mix & Budget Allocation Agent

[![Live Interactive Demo](https://img.shields.io/badge/Live_Demo-orchestrate--marketing--agent.vercel.app-6366f1?style=for-the-badge&logo=vercel)](https://orchestrate-marketing-agent.vercel.app)
[![GitHub Repository](https://img.shields.io/badge/GitHub-AnannyaMahajan%2Fmarketing--agent-181717?style=for-the-badge&logo=github)](https://github.com/AnannyaMahajan/marketing-agent)
[![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-10b981?style=for-the-badge&logo=python&logoColor=white)](#quickstart--cli-usage)
[![Google Gemini Multimodal](https://img.shields.io/badge/LLM-Google_Gemini_Tool--Use-f59e0b?style=for-the-badge&logo=google)](#hybrid-neuro-symbolic-architecture)

> **Live Interactive Explorer:** **https://orchestrate-marketing-agent.vercel.app**  
> Browse scored multi-channel campaign decisions across 30 enterprise brands, animate real multi-turn LLM tool-call traces, run the interactive **What-If Budget & Guardrail Simulator**, or test live Gemini tool verification in the browser.

---

## Overview

Marketing agencies managing multi-channel client budgets must continuously decide **which ad variants and audience scopes to fund, how much remaining budget to allocate, which creatives to revise, and what A/B experiments to run next**—strictly using attribution data settled by a point-in-time reporting cutoff (`as_of`).

Pure rule-based allocators cannot inspect ad images, catch copy-vs-audience language mismatches (e.g., English ad copy served to a Telugu-preferred Hyderabad audience), diagnose video playback drop-off timestamps, or separate isolated single-variable A/B winners from confounded multi-variable changes. Conversely, pure LLMs drift on pooled ratio arithmetic (`SUM(numerator) / SUM(denominator)`) and hierarchical spend caps.

**Orchestrate** solves this with a **hybrid multimodal tool-calling LLM agent + deterministic constraint verifier**:

| Benchmark Metric | Result |
| :--- | :--- |
| **Scored Campaign Decisions** | **500 / 500** real multi-turn LLM tool-use plans across **30 client campaigns** (`0` fallbacks) |
| **Gold Reference Benchmark (`sample_output.csv`)** | **37 / 37 (100%)** exact agreement on `allocations_json` & `unallocated_budget_usd` |
| **Hard-Constraint & Temporal-Cutoff Failures** | **0 / 500** (`456 PASS / 44 WARN / 0 FAIL` deterministic trace audit) |
| **Inference Efficiency** | **2.60 avg LLM calls/case** (`1,298` calls total) · **20,985 tokens/case** · **\$0.00683/case** (\$3.41 total) |

---

## Hybrid Neuro-Symbolic Architecture

```mermaid
flowchart LR
    Req["Client Request\n(budget, as_of, objective,\nsecondary guardrail)"] --> TB["Date & Scope-Bound ToolBox\n(7 SQLite DBs + 30 Briefs + Media)"]
    TB <-->|"Turn 1: Parallel SQLite & A/B Queries\nTurn 2: FFmpeg VLM Creative Inspection"| LLM["Multimodal Tool-Use Agent\n(Google Gemini / Anthropic)"]
    LLM -->|"submit_plan"| Ver["Deterministic Verifier\n(agent/metrics.py)"]
    Ver -->|"Violation feedback\n(self-correction)"| LLM
    Ver -->|"Recomputed pooled ratios,\ncap & as_of guarantees"| Out["Verified Plan\n(output.csv + traces/*.jsonl)"]
    Out --> Eval["Automated Trace &\nLLM-Judge Evaluator"]
```

### Division of Responsibilities
1. **Temporal Data & Multimodal Media Store (`agent/data.py`)**
   - Thread-safe read-only store over **7 relational SQLite databases** (`ads`, `case_scopes`, `delivery_report`, `outcome_reports`, `secondary_reports`, `ad_limits`, `ab_tests`, `video_segment_metrics`) + campaign briefs + creative assets.
   - Enforces strict `delivery_date <= as_of` and `reported_on <= as_of` cutoffs and resolves cumulative snapshots (`MAX(reported_on) <= as_of`) so unsettled future conversions never leak into today's allocation.
   - Extracts and downscales multi-image carousels (`640px` JPEG) and `ffmpeg` video segment keyframes (`512px` JPEG).
2. **Multimodal Tool-Calling Loop (`agent/llm_agent.py`, `agent/tools.py`, `prompts/system.md`)**
   - Equips the model with 12 domain tools (`get_request_and_brief`, `list_scopes_and_limits`, `list_ads`, `query_performance`, `get_delivery_reports`, `get_ab_tests`, `get_video_segments`, `inspect_creative`, `get_peer_benchmarks`, `baseline_allocation`, `check_plan`, `submit_plan`).
   - Features thread-safe per-model RPM + rolling 62s TPM token-bucket pacing, automatic model-pool failover, and resume-safe completed-trace replay.
3. **Deterministic Verifier & Self-Correction (`agent/metrics.py`)**
   - Recomputes every pooled metric directly from raw SQLite numerators/denominators.
   - Distinguishes **`pending` unsettled attribution (`null`)** from **measured zero (`0.0`)** and blocks funding unproven/pending placements even when `settles_on <= decision_deadline`.
   - Enforces `ad_limit_usd`, `scope_max_usd`, secondary metric guardrails, pre-`as_of` citation validity, and exact budget reconciliation (`allocations + unallocated_budget_usd == budget_usd`).
4. **Trace & LLM-as-a-Judge Evaluation Suite (`evaluation/main.py`, `evaluation/validate_submission.py`)**
   - Audits all 500 JSONL traces across **Evidence**, **Reasoning**, and **Decision** stages, plus optional `--judge` prose verification and full per-model token/cost telemetry (`evaluation/usage_report.md`).

---

## Repository Structure

```text
├── main.py                         # CLI entrypoint for batch campaign planning & usage reports
├── agent/
│   ├── data.py                     # Thread-safe point-in-time SQLite & FFmpeg media store
│   ├── tools.py                    # 12 date- and scope-bound agent tools + multimodal frame loader
│   ├── llm_agent.py                # Gemini / Anthropic tool-use loop, RPM/TPM pacer & trace writer
│   ├── metrics.py                  # Deterministic pooled-ratio calculator & hard-constraint verifier
│   ├── baseline.py                 # Greedy cap-constrained reference calculator & offline smoke mode
│   └── usage.py                    # Per-model call, token, cache-read, and cost aggregator
├── prompts/
│   └── system.md                   # System instructions for parallel evidence batching & causal A/B rules
├── evaluation/
│   ├── main.py                     # Automated trace, metric, greedy-optimality & LLM-Judge evaluator
│   ├── validate_submission.py      # Output schema, UTF-8/LF, null-vs-zero contract validator
│   ├── evaluation.md               # Per-case PASS/WARN/FAIL verdicts across all 500 scored requests
│   └── usage_report.md             # Full 500-case token & cost report across models
└── web/
    ├── export_data.py              # Builds compressed web dataset & thumbnails from scored run
    └── public/                     # Deployed interactive Campaign Agent Explorer web dashboard
```

---

## Quickstart & CLI Usage

### 1. Install Dependencies
```bash
python -m venv .venv
# Windows PowerShell: .venv\Scripts\Activate.ps1   |   macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt
# Ensure ffmpeg / ffprobe are on PATH for video keyframe inspection
```

### 2. Run the Agent
Set `GEMINI_API_KEY` in your environment (or `ANTHROPIC_API_KEY` with `ORCH_PROVIDER=anthropic`):

```bash
# Run on sample requests with live LLM tool-use
python main.py --dataset ../dataset --requests sample_marketing_requests.csv --limit 5 --fresh --out ./sample_out.csv

# Offline deterministic smoke test (no API key required)
python main.py --dataset ../dataset --requests sample_marketing_requests.csv --limit 5 --no-llm --out ./smoke_out.csv

# Full 500-case scored run + deterministic & LLM-Judge evaluation
python main.py --dataset ../dataset --requests marketing_requests.csv --out ../output.csv
python evaluation/validate_submission.py --dataset ../dataset --requests marketing_requests.csv --pred ../output.csv
python evaluation/main.py --dataset ../dataset --requests marketing_requests.csv --pred ../output.csv
```

### 3. Run the Interactive Web Dashboard Locally
```bash
python -m http.server 8080 --directory web/public
# Open http://localhost:8080
```
