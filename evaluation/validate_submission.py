#!/usr/bin/env python3
"""Strict output.csv contract validator against SUBMISSION.md and dataset/output_json.md."""
from __future__ import annotations

import argparse
import csv
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from agent.data import Store  # noqa: E402

csv.field_size_limit(10**9)

EXPECTED_HEADER = [
    "case_id",
    "allocations_json",
    "unallocated_budget_usd",
    "decision_metrics_json",
    "creative_recommendations_json",
    "comparisons_json",
    "evidence_refs_json",
    "rationale",
]
JSON_COLS = [
    "allocations_json",
    "decision_metrics_json",
    "creative_recommendations_json",
    "comparisons_json",
    "evidence_refs_json",
]


def validate(csv_path: Path, store: Store, requests_file: str) -> list[str]:
    errors: list[str] = []
    if not csv_path.exists():
        return [f"missing file: {csv_path}"]

    raw = csv_path.read_bytes()
    if raw.startswith(b"\xef\xbb\xbf"):
        errors.append("file has UTF-8 BOM; must be plain UTF-8")
    if b"\r" in raw:
        errors.append("file contains CR (\\r) bytes; must use LF (\\n) line endings only")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as e:
        return [f"file is not valid UTF-8: {e}"]

    expected_reqs = store.requests(requests_file)
    expected_ids = [r["case_id"] for r in expected_reqs]

    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    else:
        errors.append("file does not end with trailing LF newline")

    with open(csv_path, newline="", encoding="utf-8") as fh:
        reader = csv.reader(fh)
        rows = list(reader)

    if not rows:
        return ["CSV is empty"]
    header = rows[0]
    if header != EXPECTED_HEADER:
        errors.append(f"header mismatch: got {header}, expected {EXPECTED_HEADER}")

    data_rows = rows[1:]
    if len(data_rows) != len(expected_ids):
        errors.append(f"row count mismatch: got {len(data_rows)}, expected {len(expected_ids)}")
    if len(lines) != len(rows):
        errors.append(f"physical line count ({len(lines)}) != parsed CSV row count ({len(rows)}); multiline cells present")

    seen_ids: list[str] = []
    pending_null_checks = 0
    measured_zero_checks = 0

    for idx, row in enumerate(data_rows, start=2):
        if len(row) != len(EXPECTED_HEADER):
            errors.append(f"line {idx}: expected {len(EXPECTED_HEADER)} columns, got {len(row)}")
            continue
        rec = dict(zip(EXPECTED_HEADER, row))
        cid = rec["case_id"]
        seen_ids.append(cid)

        try:
            unalloc = float(rec["unallocated_budget_usd"])
            if unalloc < -1e-6:
                errors.append(f"{cid}: negative unallocated_budget_usd {unalloc}")
        except ValueError:
            errors.append(f"{cid}: non-numeric unallocated_budget_usd {rec['unallocated_budget_usd']!r}")

        if not rec["rationale"].strip():
            errors.append(f"{cid}: empty rationale")
        if "\n" in rec["rationale"] or "\r" in rec["rationale"]:
            errors.append(f"{cid}: multiline rationale")

        for col in JSON_COLS:
            cell = rec[col]
            if "\n" in cell or "\r" in cell:
                errors.append(f"{cid}.{col}: contains newline")
            try:
                val = json.loads(cell)
            except Exception as e:
                errors.append(f"{cid}.{col}: invalid JSON ({e})")
                continue
            if not isinstance(val, list):
                errors.append(f"{cid}.{col}: expected JSON array, got {type(val).__name__}")
                continue
            if any(not isinstance(item, dict) for item in val):
                errors.append(f"{cid}.{col}: every array item must be a JSON object")
                continue
            compact = json.dumps(val, ensure_ascii=False, separators=(",", ":"))
            if cell != compact:
                errors.append(f"{cid}.{col}: JSON is not compact single-line format")

            if col == "decision_metrics_json":
                for m in val:
                    for part in ("primary", "secondary"):
                        p = m.get(part) or {}
                        st = p.get("status")
                        v = p.get("value")
                        if st == "pending":
                            pending_null_checks += 1
                            if v is not None:
                                errors.append(f"{cid}: {part} status is pending but value is {v!r} (must be null)")
                            if part == "secondary" and p.get("meets_limit") is not None:
                                errors.append(f"{cid}: secondary status is pending but meets_limit is not null")
                        if part == "secondary" and st == "confirmed" and p.get("numerator") == 0 and (p.get("denominator") or 0) > 0:
                            measured_zero_checks += 1
                            if v != 0:
                                errors.append(f"{cid}: confirmed zero numerator has value {v!r} (must be 0)")
                        if part == "primary" and st == "confirmed" and p.get("name") == "max_confirmed_outcomes" and v == 0:
                            measured_zero_checks += 1

    if set(seen_ids) != set(expected_ids):
        missing = sorted(set(expected_ids) - set(seen_ids))[:10]
        extra = sorted(set(seen_ids) - set(expected_ids))[:10]
        errors.append(f"case_id coverage mismatch: missing={missing}, extra={extra}")
    if len(seen_ids) != len(set(seen_ids)):
        errors.append("duplicate case_ids detected")

    print(
        f"Checked {len(data_rows)} data rows | UTF-8 no-BOM | LF-only={b'\\r' not in raw} | "
        f"pending-null checks={pending_null_checks} | measured-zero checks={measured_zero_checks} | "
        f"errors={len(errors)}"
    )
    return errors


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dataset", default=None)
    ap.add_argument("--requests", default="marketing_requests.csv")
    ap.add_argument("--pred", default="../output.csv")
    args = ap.parse_args()
    store = Store(args.dataset)
    errs = validate(Path(args.pred), store, args.requests)
    if errs:
        for e in errs[:30]:
            print("ERROR:", e)
        sys.exit(1)
    print("VALIDATION PASSED")


if __name__ == "__main__":
    main()
