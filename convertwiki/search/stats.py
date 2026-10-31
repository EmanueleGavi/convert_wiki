"""Search analytics stored in SQLite.

Tracks every query (latency, result count, source), result clicks and note views, and derives:
volume over time, zero-result queries (content gaps), click-through rate, mean reciprocal rank,
top queries / terms / notes, abandoned searches and notes that never appear in results.
"""

from __future__ import annotations

import csv
import io
import sqlite3
import threading
import time
from collections import Counter
from pathlib import Path
from typing import Any

from ..text import tokenize

SCHEMA = """
CREATE TABLE IF NOT EXISTS queries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    query TEXT NOT NULL,
    normalized TEXT NOT NULL,
    results INTEGER NOT NULL,
    latency_ms REAL NOT NULL,
    source TEXT NOT NULL DEFAULT 'api',
    user TEXT,
    top_ids TEXT
);
CREATE INDEX IF NOT EXISTS idx_queries_ts ON queries(ts);
CREATE INDEX IF NOT EXISTS idx_queries_norm ON queries(normalized);
CREATE TABLE IF NOT EXISTS clicks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    query_id INTEGER REFERENCES queries(id),
    note_id TEXT NOT NULL,
    position INTEGER,
    ts REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_clicks_q ON clicks(query_id);
CREATE TABLE IF NOT EXISTS views (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    note_id TEXT NOT NULL,
    source TEXT,
    ts REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_views_note ON views(note_id);
"""


def normalize_query(q: str) -> str:
    return " ".join(sorted(set(q.lower().split())))


class SearchStats:
    def __init__(self, db_path: str | Path) -> None:
        self.db_path = str(db_path)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.executescript(SCHEMA)
        self._conn.commit()

    def close(self) -> None:
        self._conn.close()

    def _exec(self, sql: str, params: tuple = ()) -> sqlite3.Cursor:
        with self._lock:
            cur = self._conn.execute(sql, params)
            self._conn.commit()
            return cur

    def _all(self, sql: str, params: tuple = ()) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(r) for r in self._conn.execute(sql, params).fetchall()]

    # ------------------------------------------------------------------ logging
    def log_query(self, query: str, results: int, latency_ms: float, *, source: str = "api",
                  user: str | None = None, top_ids: list[str] | None = None) -> int:
        cur = self._exec(
            "INSERT INTO queries(ts, query, normalized, results, latency_ms, source, user, top_ids) VALUES (?,?,?,?,?,?,?,?)",
            (time.time(), query, normalize_query(query), results, latency_ms, source, user,
             "\n".join(top_ids or [])))
        return int(cur.lastrowid)

    def log_click(self, query_id: int | None, note_id: str, position: int | None = None) -> None:
        self._exec("INSERT INTO clicks(query_id, note_id, position, ts) VALUES (?,?,?,?)",
                   (query_id, note_id, position, time.time()))

    def log_view(self, note_id: str, source: str = "ui") -> None:
        self._exec("INSERT INTO views(note_id, source, ts) VALUES (?,?,?)", (note_id, source, time.time()))

    # ------------------------------------------------------------------ reports
    def summary(self, days: int = 30, *, all_note_ids: list[str] | None = None, top: int = 10) -> dict[str, Any]:
        since = time.time() - days * 86400
        q = self._all("SELECT * FROM queries WHERE ts >= ?", (since,))
        clicks = self._all("SELECT c.*, q.normalized FROM clicks c LEFT JOIN queries q ON q.id = c.query_id WHERE c.ts >= ?", (since,))
        views = self._all("SELECT note_id, COUNT(*) AS n FROM views WHERE ts >= ? GROUP BY note_id ORDER BY n DESC LIMIT ?",
                          (since, top))
        total = len(q)
        latencies = sorted(r["latency_ms"] for r in q)
        zero = [r for r in q if r["results"] == 0]
        clicked_q = {c["query_id"] for c in clicks if c["query_id"] is not None}
        positions = [c["position"] for c in clicks if c["position"] is not None]
        first_click_pos: dict[int, int] = {}
        for c in clicks:
            if c["query_id"] is not None and c["position"] is not None:
                first_click_pos[c["query_id"]] = min(first_click_pos.get(c["query_id"], 10**6), c["position"])
        mrr = sum(1.0 / (p + 1) for p in first_click_pos.values()) / total if total else 0.0

        per_day: Counter[str] = Counter(time.strftime("%Y-%m-%d", time.localtime(r["ts"])) for r in q)
        per_hour: Counter[int] = Counter(time.localtime(r["ts"]).tm_hour for r in q)
        by_source: Counter[str] = Counter(r["source"] for r in q)
        query_counter: Counter[str] = Counter(r["normalized"] for r in q)
        zero_counter: Counter[str] = Counter(r["normalized"] for r in zero)
        term_counter: Counter[str] = Counter(t for r in q for t in tokenize(r["query"], stemming=False))
        impressions: Counter[str] = Counter(i for r in q for i in (r["top_ids"] or "").split("\n") if i)
        click_counter: Counter[str] = Counter(c["note_id"] for c in clicks)
        abandoned = [r for r in q if r["results"] > 0 and r["id"] not in clicked_q]
        abandoned_counter: Counter[str] = Counter(r["normalized"] for r in abandoned)

        def pct(p: float) -> float:
            if not latencies:
                return 0.0
            return round(latencies[min(len(latencies) - 1, int(p * len(latencies)))], 2)

        never_found = sorted(set(all_note_ids or []) - set(impressions))
        note_ctr = [{"id": nid, "impressions": imp, "clicks": click_counter.get(nid, 0),
                     "ctr": round(click_counter.get(nid, 0) / imp, 3)} for nid, imp in impressions.most_common(top)]
        return {
            "period_days": days,
            "total_queries": total,
            "unique_queries": len(query_counter),
            "avg_results": round(sum(r["results"] for r in q) / total, 2) if total else 0,
            "latency_ms": {"avg": round(sum(latencies) / total, 2) if total else 0, "p50": pct(0.5), "p95": pct(0.95),
                           "max": round(latencies[-1], 2) if latencies else 0},
            "zero_result_rate": round(len(zero) / total, 3) if total else 0,
            "click_through_rate": round(len(clicked_q) / total, 3) if total else 0,
            "abandonment_rate": round(len(abandoned) / total, 3) if total else 0,
            "mean_reciprocal_rank": round(mrr, 3),
            "avg_click_position": round(sum(positions) / len(positions) + 1, 2) if positions else None,
            "top_queries": [{"query": k, "count": v} for k, v in query_counter.most_common(top)],
            "zero_result_queries": [{"query": k, "count": v} for k, v in zero_counter.most_common(top)],
            "abandoned_queries": [{"query": k, "count": v} for k, v in abandoned_counter.most_common(top)],
            "top_terms": [{"term": k, "count": v} for k, v in term_counter.most_common(top)],
            "top_clicked_notes": [{"id": k, "clicks": v} for k, v in click_counter.most_common(top)],
            "top_viewed_notes": views,
            "notes_ctr": note_ctr,
            "never_found_notes": never_found[:100],
            "never_found_count": len(never_found),
            "per_day": [{"date": k, "count": per_day[k]} for k in sorted(per_day)],
            "per_hour": [{"hour": h, "count": per_hour.get(h, 0)} for h in range(24)],
            "by_source": dict(by_source),
        }

    def recent(self, limit: int = 50) -> list[dict[str, Any]]:
        return self._all("SELECT id, ts, query, results, latency_ms, source, user FROM queries ORDER BY id DESC LIMIT ?", (limit,))

    def export_csv(self) -> str:
        rows = self._all("SELECT q.id, q.ts, q.query, q.results, q.latency_ms, q.source, q.user, "
                         "(SELECT COUNT(*) FROM clicks c WHERE c.query_id = q.id) AS clicks FROM queries q ORDER BY q.id")
        buf = io.StringIO()
        w = csv.DictWriter(buf, fieldnames=["id", "ts", "query", "results", "latency_ms", "source", "user", "clicks"])
        w.writeheader()
        for r in rows:
            r["ts"] = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(r["ts"]))
            w.writerow(r)
        return buf.getvalue()

    def reset(self) -> None:
        with self._lock:
            self._conn.executescript("DELETE FROM clicks; DELETE FROM views; DELETE FROM queries;")
            self._conn.commit()
