"""Read-only access to the dataset, with every query bounded by the request's `as_of` cutoff.

Nothing in here is specific to a case, a brand or a label: it is a generic, date-aware
view over the SQLite files so the agent (and the evaluator) can only see evidence that
was published by the cutoff.
"""
from __future__ import annotations

import csv
import re
import sqlite3
import threading
from functools import lru_cache
from pathlib import Path
from typing import Any

csv.field_size_limit(10**9)

DB_NAMES = ["ads", "delivery_report", "outcome_reports", "secondary_reports",
            "ab_tests", "case_scopes", "ad_limits", "video_segment_metrics"]


def find_dataset(explicit: str | None = None) -> Path:
    here = Path(__file__).resolve().parent.parent
    for c in [explicit, "dataset", "../dataset", here / "dataset", here.parent / "dataset"]:
        if c and (Path(c) / "ads.sqlite").exists():
            return Path(c).resolve()
    raise FileNotFoundError("dataset/ not found; pass --dataset or set ORCH_DATASET")


def _num(x):
    try:
        return float(x) if x not in (None, "") else None
    except ValueError:
        return None


class Store:
    def __init__(self, dataset: str | Path | None = None):
        self.root = find_dataset(str(dataset) if dataset else None)
        self._local = threading.local()

    def _conn(self, db: str) -> sqlite3.Connection:
        conns = getattr(self._local, "conns", None)
        if conns is None:
            conns = {}
            self._local.conns = conns
        c = conns.get(db)
        if c is None:
            c = sqlite3.connect(f"file:{self.root / (db + '.sqlite')}?mode=ro", uri=True)
            c.row_factory = sqlite3.Row
            conns[db] = c
        return c

    # ---------- generic ----------
    def q(self, db: str, sql: str, *args) -> list[dict]:
        return [dict(r) for r in self._conn(db).execute(sql, args)]

    @staticmethod
    def _in(n: int) -> str:
        return ",".join("?" * n) if n else "NULL"

    # ---------- requests / briefs ----------
    def requests(self, name: str = "marketing_requests.csv") -> list[dict]:
        with open(self.root / name, newline="", encoding="utf-8") as f:
            rows = list(csv.DictReader(f))
        for r in rows:
            r["budget_usd"] = _num(r.get("budget_usd"))
            r["secondary_limit_pct"] = _num(r.get("secondary_limit_pct"))
            r["outcome_value_usd"] = _num(r.get("outcome_value_usd"))
            r["incentive_cost_usd"] = _num(r.get("incentive_cost_usd"))
        return rows

    @lru_cache(maxsize=None)
    def _briefs(self) -> dict[str, tuple[str, str]]:
        out = {}
        for p in (self.root / "campaign_briefs").glob("*.md"):
            t = p.read_text(encoding="utf-8")
            m = re.search(r"Campaign ID\*\*\s*`([^`]+)`", t)
            if m:
                out[m.group(1)] = (p.name, t)
        return out

    def brief(self, campaign_id: str) -> dict:
        name, text = self._briefs().get(campaign_id, (None, None))
        return {"campaign_id": campaign_id, "file": name, "text": text}

    # ---------- scopes / limits ----------
    def case_scopes(self, case_id: str) -> list[dict]:
        return self.q("case_scopes", "select * from case_scopes where case_id=? order by scope_id", case_id)

    def ad_limits(self, case_id: str, as_of: str) -> list[dict]:
        sc = [s["scope_id"] for s in self.case_scopes(case_id)]
        rows = self.q("ad_limits", f"select * from ad_limits where scope_id in ({self._in(len(sc))}) "
                      "and reported_on<=? order by reported_on, effective_on, limit_id", *sc, as_of)
        latest: dict[tuple, dict] = {}
        for r in rows:  # later report supersedes earlier for the same scope+ad
            latest[(r["scope_id"], r["ad_id"])] = r
        return list(latest.values())

    # ---------- ads ----------
    def ads(self, ids: list[str]) -> list[dict]:
        return self.q("ads", f"select * from ads where ad_id in ({self._in(len(ids))})", *ids)

    def campaign_ads(self, campaign_id: str, source: str | None = None) -> list[dict]:
        sql, a = "select * from ads where campaign_id=?", [campaign_id]
        if source:
            sql += " and ad_source=?"; a.append(source)
        return self.q("ads", sql + " order by ad_id", *a)

    def ad(self, ad_id: str) -> dict | None:
        r = self.ads([ad_id])
        return r[0] if r else None

    # ---------- deliveries & reports (date-bounded) ----------
    def deliveries(self, scope_ids: list[str], as_of: str) -> list[dict]:
        return self.q("delivery_report", f"select * from delivery_report where scope_id in "
                      f"({self._in(len(scope_ids))}) and delivery_date<=? order by delivery_id", *scope_ids, as_of)

    def _latest(self, rows: list[dict], key: tuple) -> list[dict]:
        best: dict[tuple, dict] = {}
        for r in sorted(rows, key=lambda r: (r["reported_on"], r.get("report_id", ""))):
            best[tuple(r[k] for k in key)] = r
        return list(best.values())

    def outcomes(self, delivery_ids: list[str], as_of: str, latest_only=True) -> list[dict]:
        rows = self.q("outcome_reports", f"select * from outcome_reports where delivery_id in "
                      f"({self._in(len(delivery_ids))}) and reported_on<=?", *delivery_ids, as_of)
        return self._latest(rows, ("delivery_id", "event")) if latest_only else rows

    def secondary(self, delivery_ids: list[str], as_of: str, metric: str | None = None, latest_only=True) -> list[dict]:
        sql = f"select * from secondary_reports where delivery_id in ({self._in(len(delivery_ids))}) and reported_on<=?"
        a = [*delivery_ids, as_of]
        if metric:
            sql += " and metric=?"; a.append(metric)
        rows = self.q("secondary_reports", sql, *a)
        return self._latest(rows, ("delivery_id", "metric")) if latest_only else rows

    def video_segments(self, delivery_ids: list[str], as_of: str) -> list[dict]:
        return self.q("video_segment_metrics", f"select * from video_segment_metrics where delivery_id in "
                      f"({self._in(len(delivery_ids))}) and reported_on<=? order by delivery_id, segment_start_ms",
                      *delivery_ids, as_of)

    def ab_tests(self, delivery_ids: list[str], as_of: str) -> list[dict]:
        """Completed comparisons that touch these deliveries, with every arm, published by `as_of`."""
        cids = {r["comparison_id"] for r in self.q(
            "ab_tests", f"select comparison_id from ab_tests where delivery_id in ({self._in(len(delivery_ids))})",
            *delivery_ids)}
        out = []
        for cid in sorted(cids):
            rows = self.q("ab_tests", "select * from ab_tests where comparison_id=? order by arm_id, delivery_id", cid)
            if all(r["reported_on"] <= as_of for r in rows):
                arms: dict[str, Any] = {}
                for r in rows:
                    a = arms.setdefault(r["arm_id"], {"arm_id": r["arm_id"], "delivery_ids": [],
                                                      "assignment_method": r["assignment_method"]})
                    a["delivery_ids"].append(r["delivery_id"])
                out.append({"comparison_id": cid, "reported_on": rows[0]["reported_on"],
                            "changed_element": rows[0]["changed_element"], "held_fixed": rows[0]["held_fixed"],
                            "arms": list(arms.values())})
        return out

    def peer_benchmarks(self, campaign_id: str, as_of: str) -> list[dict]:
        """Peer ads for this campaign with their delivery/outcome reports (case-less peer scopes)."""
        peers = self.campaign_ads(campaign_id, "peer")
        if not peers:
            return []
        peer_scopes = {
            s["scope_id"]: s
            for s in self.q("case_scopes", "select scope_id, country, region, audience, platform, channel, "
                            "os, language, age_band from case_scopes where case_id is null")
        }
        res = []
        for p in peers:
            raw_d = self.q("delivery_report", "select * from delivery_report where ad_id=? and delivery_date<=? order by delivery_id",
                           p["ad_id"], as_of)
            d = [{**row, **{k: peer_scopes[row["scope_id"]][k] for k in ("country", "region", "audience", "platform", "channel", "os", "language", "age_band")}}
                 for row in raw_d if row["scope_id"] in peer_scopes]
            if not d:
                continue
            ids = [x["delivery_id"] for x in d]
            res.append({"ad": p, "deliveries": d, "outcomes": self.outcomes(ids, as_of),
                        "secondary": self.secondary(ids, as_of)})
        return res

    def media_files(self, ad_id: str) -> list[Path]:
        a = self.ad(ad_id)
        if not a or not a["media_path"]:
            return []
        out = []
        for rel in str(a["media_path"]).splitlines():
            rel = rel.strip()
            if rel:
                p = self.root / rel
                if p.exists():
                    out.append(p)
        return out

    def media_file(self, ad_id: str) -> Path | None:
        files = self.media_files(ad_id)
        return files[0] if files else None
