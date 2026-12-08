"""
Per-developer gateway keys, budgets and rate limits.

Each developer gets a gateway key (gw-...) that maps to their identity, a
monthly spend budget, and a requests-per-minute limit. Keys are checked on
every Claude Code request before the prompt leaves the gateway.

Storage: JSON file on disk for simplicity; swap for Postgres/Redis in prod.
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import time
from dataclasses import dataclass, field
from pathlib import Path
from threading import Lock
from typing import Dict, List, Optional


_STORE_PATH = Path(os.getenv(
    "GATEWAY_KEYS_FILE",
    os.path.join(os.path.dirname(__file__), "..", "data", "developer_keys.json"),
))

KEY_PREFIX = "gw-"


@dataclass
class DeveloperKey:
    key_hash: str
    developer: str
    email: str
    created_at: float
    budget_usd: float = 50.0
    rpm_limit: int = 30
    enabled: bool = True
    spend_usd: float = 0.0
    request_count: int = 0
    last_reset: float = field(default_factory=time.time)

    def to_dict(self) -> dict:
        return {
            "key_hash": self.key_hash,
            "developer": self.developer,
            "email": self.email,
            "created_at": self.created_at,
            "budget_usd": self.budget_usd,
            "rpm_limit": self.rpm_limit,
            "enabled": self.enabled,
            "spend_usd": round(self.spend_usd, 6),
            "request_count": self.request_count,
            "last_reset": self.last_reset,
        }

    @classmethod
    def from_dict(cls, d: dict) -> "DeveloperKey":
        return cls(**{k: v for k, v in d.items() if k in cls.__dataclass_fields__})


def _hash_key(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


class DeveloperKeyStore:
    def __init__(self):
        self._lock = Lock()
        self._keys: Dict[str, DeveloperKey] = {}
        self._rpm_windows: Dict[str, List[float]] = {}
        self._load()

    def _load(self):
        if _STORE_PATH.exists():
            try:
                data = json.loads(_STORE_PATH.read_text())
                for entry in data.get("keys", []):
                    dk = DeveloperKey.from_dict(entry)
                    self._keys[dk.key_hash] = dk
            except Exception:
                pass

    def _save(self):
        _STORE_PATH.parent.mkdir(parents=True, exist_ok=True)
        data = {"keys": [dk.to_dict() for dk in self._keys.values()]}
        _STORE_PATH.write_text(json.dumps(data, indent=2))

    def create_key(self, developer: str, email: str,
                   budget_usd: float = 50.0, rpm_limit: int = 30) -> str:
        raw = KEY_PREFIX + secrets.token_urlsafe(32)
        h = _hash_key(raw)
        with self._lock:
            self._keys[h] = DeveloperKey(
                key_hash=h,
                developer=developer,
                email=email,
                created_at=time.time(),
                budget_usd=budget_usd,
                rpm_limit=rpm_limit,
            )
            self._save()
        return raw

    def validate(self, raw_key: str) -> tuple[Optional[DeveloperKey], str]:
        """Returns (key, error). Key is None if validation fails."""
        if not raw_key or not raw_key.startswith(KEY_PREFIX):
            return None, "invalid key format"
        h = _hash_key(raw_key)
        with self._lock:
            dk = self._keys.get(h)
            if dk is None:
                return None, "unknown key"
            if not dk.enabled:
                return None, "key disabled"
            self._maybe_reset_monthly(dk)
            if dk.spend_usd >= dk.budget_usd:
                return None, f"monthly budget exhausted (${dk.budget_usd:.2f})"
            if not self._check_rpm(h, dk.rpm_limit):
                return None, f"rate limit exceeded ({dk.rpm_limit} rpm)"
            return dk, ""

    def record_spend(self, raw_key: str, cost_usd: float):
        h = _hash_key(raw_key)
        with self._lock:
            dk = self._keys.get(h)
            if dk:
                dk.spend_usd += cost_usd
                dk.request_count += 1
                self._save()

    def revoke(self, developer: str) -> bool:
        with self._lock:
            to_remove = [h for h, dk in self._keys.items() if dk.developer == developer]
            for h in to_remove:
                del self._keys[h]
            if to_remove:
                self._save()
            return bool(to_remove)

    def list_developers(self) -> List[dict]:
        with self._lock:
            return [dk.to_dict() for dk in self._keys.values()]

    def get_developer(self, developer: str) -> Optional[dict]:
        with self._lock:
            for dk in self._keys.values():
                if dk.developer == developer:
                    return dk.to_dict()
        return None

    def update_budget(self, developer: str, budget_usd: float) -> bool:
        with self._lock:
            for dk in self._keys.values():
                if dk.developer == developer:
                    dk.budget_usd = budget_usd
                    self._save()
                    return True
        return False

    def _check_rpm(self, key_hash: str, limit: int) -> bool:
        now = time.time()
        window = self._rpm_windows.setdefault(key_hash, [])
        window[:] = [t for t in window if now - t < 60]
        if len(window) >= limit:
            return False
        window.append(now)
        return True

    def _maybe_reset_monthly(self, dk: DeveloperKey):
        now = time.time()
        if now - dk.last_reset > 30 * 86400:
            dk.spend_usd = 0.0
            dk.request_count = 0
            dk.last_reset = now
