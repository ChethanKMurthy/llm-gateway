"""
Audit log for Claude Code gateway requests.

Every request through the /v1/messages endpoint is logged with developer
identity, model, tokens, cost, and timestamp. Stored as append-only JSONL
for easy ingestion into any observability pipeline.
"""

from __future__ import annotations

import json
import os
import time
from collections import deque
from dataclasses import dataclass, asdict
from pathlib import Path
from threading import Lock
from typing import Deque, Dict, List, Optional


_LOG_PATH = Path(os.getenv(
    "GATEWAY_AUDIT_LOG",
    os.path.join(os.path.dirname(__file__), "..", "data", "audit.jsonl"),
))


@dataclass
class AuditEntry:
    timestamp: float
    developer: str
    model: str
    tokens_in: int
    tokens_out: int
    cost_usd: float
    latency_ms: float
    status: str
    stream: bool = False
    error: Optional[str] = None


class AuditLog:
    def __init__(self, max_recent: int = 500):
        self._lock = Lock()
        self._recent: Deque[dict] = deque(maxlen=max_recent)
        self._by_developer: Dict[str, dict] = {}
        self._by_model: Dict[str, dict] = {}
        self._by_day: Dict[str, dict] = {}
        _LOG_PATH.parent.mkdir(parents=True, exist_ok=True)

    def record(self, entry: AuditEntry):
        d = asdict(entry)
        with self._lock:
            self._recent.appendleft(d)
            dev = self._by_developer.setdefault(entry.developer, {
                "requests": 0, "tokens_in": 0, "tokens_out": 0,
                "cost_usd": 0.0, "errors": 0,
            })
            dev["requests"] += 1
            dev["tokens_in"] += entry.tokens_in
            dev["tokens_out"] += entry.tokens_out
            dev["cost_usd"] += entry.cost_usd
            if entry.status == "error":
                dev["errors"] += 1

            model = self._by_model.setdefault(entry.model, {
                "requests": 0, "cost_usd": 0.0,
            })
            model["requests"] += 1
            model["cost_usd"] += entry.cost_usd

            day = time.strftime("%Y-%m-%d", time.gmtime(entry.timestamp))
            day_stats = self._by_day.setdefault(day, {
                "requests": 0, "cost_usd": 0.0, "tokens_in": 0, "tokens_out": 0,
            })
            day_stats["requests"] += 1
            day_stats["cost_usd"] += entry.cost_usd
            day_stats["tokens_in"] += entry.tokens_in
            day_stats["tokens_out"] += entry.tokens_out

        try:
            with open(_LOG_PATH, "a") as f:
                f.write(json.dumps(d) + "\n")
        except Exception:
            pass

    def recent(self, n: int = 50) -> List[dict]:
        with self._lock:
            return list(self._recent)[:n]

    def by_developer(self) -> Dict[str, dict]:
        with self._lock:
            return {
                k: {kk: round(vv, 6) if isinstance(vv, float) else vv
                    for kk, vv in v.items()}
                for k, v in self._by_developer.items()
            }

    def by_model(self) -> Dict[str, dict]:
        with self._lock:
            return {
                k: {kk: round(vv, 6) if isinstance(vv, float) else vv
                    for kk, vv in v.items()}
                for k, v in self._by_model.items()
            }

    def by_day(self) -> Dict[str, dict]:
        with self._lock:
            return {
                k: {kk: round(vv, 6) if isinstance(vv, float) else vv
                    for kk, vv in v.items()}
                for k, v in sorted(self._by_day.items())
            }

    def summary(self) -> dict:
        with self._lock:
            total_cost = sum(d["cost_usd"] for d in self._by_developer.values())
            total_reqs = sum(d["requests"] for d in self._by_developer.values())
            return {
                "total_requests": total_reqs,
                "total_cost_usd": round(total_cost, 6),
                "developers": len(self._by_developer),
                "models_used": len(self._by_model),
            }
