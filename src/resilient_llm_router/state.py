"""
State backend protocol + in-memory implementation.

The State protocol is the single seam for swapping backends. SQLite and
Postgres backends will subclass it in Phase 1; for the MVP, MemoryState
is enough — it's reproducible, deterministic, and runs everywhere with
zero deps.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any, Protocol


class State(Protocol):
    """Abstract storage for rate_limit / quota / circuit per (provider, model, cred)."""

    async def get_rate_limit_blocks(
        self, provider: str, model: str, credential_alias: str,
    ) -> list[dict[str, Any]]: ...

    async def bump_rate_limit_block(
        self, provider: str, model: str, dimension: str,
        ttl_seconds: int, credential_alias: str,
    ) -> None: ...

    async def get_quota_state(
        self, provider: str, model: str, credential_alias: str,
    ) -> list[dict[str, Any]]: ...

    async def bump_quota_usage(
        self, provider: str, model: str, period: str, limit_type: str,
        increment: int, credential_alias: str,
    ) -> None: ...

    async def mark_quota_exhausted(
        self, provider: str, model: str, credential_alias: str,
        period: str | None = None,
    ) -> None: ...

    async def upsert_quota_cap(
        self, *, provider: str, model: str, period: str, limit_type: str,
        limit_value: int, period_start: datetime, period_end: datetime,
        credential_alias: str = "default",
    ) -> None: ...

    async def get_circuit(
        self, provider: str, model: str, credential_alias: str,
    ) -> dict[str, Any] | None: ...

    async def upsert_circuit(
        self, *, provider: str, model: str, status: str,
        credential_alias: str = "default",
        last_error: str | None = None,
        retry_at: datetime | None = None,
        error_streak: int | None = None,
        success_streak: int | None = None,
        increment_error_streak: bool = False,
    ) -> None: ...

    async def record_circuit_failure(
        self, *, provider: str, model: str, credential_alias: str,
        threshold: int, open_retry_after_s: int,
        last_error: str | None,
    ) -> dict: ...


class MemoryState:
    """In-process state. Resets on restart. Default backend for dev/tests.

    Concurrency: the router itself is async-single-thread; this dict is fine
    for asyncio. Multi-process deployments need SQLite or Postgres backends
    (Phase 1). NOT thread-safe.
    """

    def __init__(self) -> None:
        # key = (provider, model, credential_alias)
        self._rate_limits: dict[tuple, list[dict[str, Any]]] = {}
        self._quotas: dict[tuple, list[dict[str, Any]]] = {}
        self._circuits: dict[tuple, dict[str, Any]] = {}

    def _key(self, p: str, m: str, c: str) -> tuple[str, str, str]:
        return (p, m, c)

    # ---- rate_limit ----
    async def get_rate_limit_blocks(
        self, provider: str, model: str, credential_alias: str,
    ) -> list[dict[str, Any]]:
        rows = self._rate_limits.get(self._key(provider, model, credential_alias), [])
        now = datetime.now(UTC)
        return [r for r in rows
                if r.get("blocked_until") and r["blocked_until"] > now]

    async def bump_rate_limit_block(
        self, provider: str, model: str, dimension: str,
        ttl_seconds: int, credential_alias: str = "default",
    ) -> None:
        key = self._key(provider, model, credential_alias)
        blocked_until = datetime.now(UTC) + timedelta(seconds=max(ttl_seconds, 1))
        rows = self._rate_limits.setdefault(key, [])
        for r in rows:
            if r["dimension"] == dimension:
                r["blocked_until"] = blocked_until
                r["updated_at"] = datetime.now(UTC)
                return
        rows.append({
            "dimension": dimension, "blocked_until": blocked_until,
            "bucket_used": 0, "bucket_limit": 0, "bucket_window_s": 60,
            "updated_at": datetime.now(UTC),
        })

    # ---- quota ----
    async def get_quota_state(
        self, provider: str, model: str, credential_alias: str,
    ) -> list[dict[str, Any]]:
        rows = self._quotas.get(self._key(provider, model, credential_alias), [])
        now = datetime.now(UTC)
        active = []
        for r in rows:
            if r.get("period_end") and r["period_end"] > now:
                active.append(r)
            elif r.get("period_end") and r["period_end"] <= now:
                # Period rolled over: reset usage and exhausted.
                r["current_usage"] = 0
                r["exhausted"] = False
                # Roll period forward (1 day or 1 month)
                if r["period"] == "daily":
                    r["period_start"] = r["period_end"]
                    r["period_end"] = r["period_end"] + timedelta(days=1)
                elif r["period"] == "monthly":
                    start = r["period_end"]
                    if start.month == 12:
                        end = start.replace(year=start.year + 1, month=1)
                    else:
                        end = start.replace(month=start.month + 1)
                    r["period_start"] = start
                    r["period_end"] = end
                active.append(r)
        return active

    async def bump_quota_usage(
        self, provider: str, model: str, period: str, limit_type: str,
        increment: int, credential_alias: str = "default",
    ) -> None:
        key = self._key(provider, model, credential_alias)
        rows = self._quotas.setdefault(key, [])
        now = datetime.now(UTC)
        for r in rows:
            if (r["period"] == period and r["limit_type"] == limit_type
                    and r.get("period_end", now) > now):
                r["current_usage"] = r.get("current_usage", 0) + increment
                r["updated_at"] = now
                return
        # No row exists -> noop (caller seeds via upsert_quota_cap)

    async def mark_quota_exhausted(
        self, provider: str, model: str, credential_alias: str = "default",
        period: str | None = None,
    ) -> None:
        key = self._key(provider, model, credential_alias)
        rows = self._quotas.setdefault(key, [])
        now = datetime.now(UTC)
        if not rows:
            # Synthesize a daily entry that ends in 24h (best effort)
            rows.append({
                "period": "daily", "limit_type": "tokens",
                "limit_value": 0, "current_usage": 0,
                "period_start": now,
                "period_end": now + timedelta(days=1),
                "exhausted": True,
                "last_429_at": now,
                "updated_at": now,
            })
            return
        for r in rows:
            if period is None or r["period"] == period:
                r["exhausted"] = True
                r["last_429_at"] = now
                r["updated_at"] = now

    async def upsert_quota_cap(
        self, *, provider: str, model: str, period: str, limit_type: str,
        limit_value: int, period_start: datetime, period_end: datetime,
        credential_alias: str = "default",
    ) -> None:
        key = self._key(provider, model, credential_alias)
        rows = self._quotas.setdefault(key, [])
        now = datetime.now(UTC)
        for r in rows:
            if r["period"] == period and r["limit_type"] == limit_type:
                r["limit_value"] = limit_value
                r["period_start"] = period_start
                r["period_end"] = period_end
                r["updated_at"] = now
                if r.get("period_end", now) <= now:
                    r["current_usage"] = 0
                    r["exhausted"] = False
                return
        rows.append({
            "period": period, "limit_type": limit_type,
            "limit_value": limit_value, "current_usage": 0,
            "period_start": period_start, "period_end": period_end,
            "exhausted": False, "last_429_at": None, "updated_at": now,
        })

    # ---- circuit ----
    async def get_circuit(
        self, provider: str, model: str, credential_alias: str,
    ) -> dict[str, Any] | None:
        return self._circuits.get(self._key(provider, model, credential_alias))

    async def upsert_circuit(
        self, *, provider: str, model: str, status: str,
        credential_alias: str = "default",
        last_error: str | None = None,
        retry_at: datetime | None = None,
        error_streak: int | None = None,
        success_streak: int | None = None,
        increment_error_streak: bool = False,
    ) -> None:
        key = self._key(provider, model, credential_alias)
        existing = self._circuits.get(key)
        now = datetime.now(UTC)

        if increment_error_streak:
            new_streak = (existing.get("error_streak", 0) if existing else 0) + 1
        elif error_streak is not None:
            new_streak = error_streak
        elif existing:
            new_streak = existing.get("error_streak", 0)
        else:
            new_streak = 0

        opened_at = None
        if status == "open":
            if existing and existing.get("status") == "open":
                opened_at = existing.get("opened_at", now)
            else:
                opened_at = now

        self._circuits[key] = {
            "status": status,
            "error_streak": new_streak,
            "success_streak": (success_streak if success_streak is not None
                               else (existing.get("success_streak", 0) if existing else 0)),
            "last_error": last_error if last_error is not None
                           else (existing.get("last_error") if existing else None),
            "last_error_at": now if last_error else
                              (existing.get("last_error_at") if existing else None),
            "opened_at": opened_at,
            "retry_at": retry_at,
            "updated_at": now,
        }

    async def record_circuit_failure(
        self, *, provider: str, model: str, credential_alias: str,
        threshold: int, open_retry_after_s: int,
        last_error: str | None,
    ) -> dict[str, Any]:
        """Atomically: increment error_streak, decide status, set retry_at.

        This is the race-safe version that fixes Codex audit HIGH #2.
        The status decision is made INSIDE the same critical section as
        the increment, so concurrent failures cannot leave streak=N>=threshold
        with status='closed' (the previous bug).

        For MemoryState the critical section is trivial (single-task asyncio),
        but real backends (SQLite/Postgres) implement this as one transaction.
        """
        key = self._key(provider, model, credential_alias)
        existing = self._circuits.get(key)
        now = datetime.now(UTC)
        new_streak = (existing.get("error_streak", 0) if existing else 0) + 1
        if new_streak >= threshold:
            status = "open"
            retry_at = now + timedelta(seconds=max(open_retry_after_s, 1))
            opened_at = (existing.get("opened_at", now)
                         if existing and existing.get("status") == "open"
                         else now)
        else:
            status = (existing.get("status", "closed") if existing else "closed")
            retry_at = (existing.get("retry_at") if existing else None)
            opened_at = (existing.get("opened_at") if existing else None)

        self._circuits[key] = {
            "status": status,
            "error_streak": new_streak,
            "success_streak": 0,
            "last_error": last_error if last_error is not None
                           else (existing.get("last_error") if existing else None),
            "last_error_at": now,
            "opened_at": opened_at,
            "retry_at": retry_at,
            "updated_at": now,
        }
        return self._circuits[key]
