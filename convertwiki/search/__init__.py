"""Search engine (BM25F) and search analytics."""

from __future__ import annotations

import time
from typing import Any

from .index import SearchHit, SearchIndex, parse_query
from .stats import SearchStats


class SearchService:
    """Search index + analytics: every query is timed and logged."""

    def __init__(self, index: SearchIndex, stats: SearchStats) -> None:
        self.index = index
        self.stats = stats

    def search(self, query: str, *, limit: int = 20, offset: int = 0, source: str = "api",
               user: str | None = None, log: bool = True) -> dict[str, Any]:
        t0 = time.perf_counter()
        hits, total = self.index.search(query, limit=limit, offset=offset)
        latency = (time.perf_counter() - t0) * 1000
        qid = None
        if log and query.strip():
            qid = self.stats.log_query(query, total, latency, source=source, user=user, top_ids=[h.id for h in hits[:10]])
            self.index.vault.events.emit("search.performed", {"query": query, "results": total, "query_id": qid})
        return {"query": query, "query_id": qid, "total": total, "latency_ms": round(latency, 2),
                "hits": [h.to_dict() for h in hits]}

    def summary(self, days: int = 30) -> dict[str, Any]:
        data = self.stats.summary(days, all_note_ids=[n.id for n in self.index.vault.notes()])
        data["index"] = self.index.stats()
        return data


__all__ = ["SearchIndex", "SearchHit", "SearchStats", "SearchService", "parse_query"]
