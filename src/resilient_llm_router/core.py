"""
Core API: routing_guard() pre-call decision and record_outcome() post-call
state mutation.

Three orthogonal states per (provider, model, credential_alias):
- rate_limit: TTL from Retry-After headers, dimensions (RPM/TPM/RPD)
- quota:      long-period (daily/monthly), exhausted=True ONLY with explicit
              keyword match in error body
- circuit:    transient health (closed/open/half_open) from 5xx/timeouts

The router never blocks on DB I/O — the default backend is in-memory dict.
For production, use SQLite or Postgres backends (Phase 1).
"""

from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from .state import MemoryState, State

# Default thresholds — overridable per Router instance.
DEFAULT_ERROR_STREAK_TO_OPEN = 3
DEFAULT_OPEN_RETRY_AFTER_S = 60
DEFAULT_QUOTA_NEAR_CAP_PCT = 0.97

# Heuristic regexes for "explicit quota exhausted" vs "rate-limited" detection
# in error bodies. A 429 alone never marks quota exhausted — only an explicit
# keyword does. This is the bug LiteLLM/ClawRouter/OmniRoute have.
_QUOTA_PATTERNS = (
    re.compile(r"quota.*exceed", re.I),
    re.compile(r"exceed.*quota", re.I),
    re.compile(r"insufficient.*quota", re.I),
    re.compile(r"daily.*limit", re.I),
    re.compile(r"monthly.*limit", re.I),
    re.compile(r"billing.*cap", re.I),
    re.compile(r"credit.*exhaust", re.I),
    re.compile(r"out of credits", re.I),
    re.compile(r"hard.?limit", re.I),
    re.compile(r"plan.*limit", re.I),
)


def looks_like_quota_exhausted(error_message: str | None) -> bool:
    """True if the error body explicitly indicates a long-period cap was hit."""
    if not error_message:
        return False
    return any(pat.search(error_message) for pat in _QUOTA_PATTERNS)


@dataclass
class Decision:
    """A routing_guard verdict.

    `allow=True` and `reason="ok"` is the happy path.
    `allow=False` carries a `reason` and `ttl_s` so callers can log or
    schedule retries intelligently.
    """
    allow: bool
    reason: str = "ok"
    ttl_s: int | None = None
    skip_kind: str | None = None  # "rate_limit" | "quota" | "circuit" | None

    def __bool__(self) -> bool:
        return self.allow


@dataclass
class Router:
    """A resilient multi-provider router.

    Construct via `router(...)` factory or directly. Persistent state lives
    in the `state` backend; the default is in-process memory.
    """
    state: State = field(default_factory=MemoryState)
    error_streak_to_open: int = DEFAULT_ERROR_STREAK_TO_OPEN
    open_retry_after_s: int = DEFAULT_OPEN_RETRY_AFTER_S
    quota_near_cap_pct: float = DEFAULT_QUOTA_NEAR_CAP_PCT
    quota_caps: dict[str, dict[str, dict[str, int]]] = field(default_factory=dict)

    async def guard(
        self, *, provider: str, model: str,
        credential_alias: str = "default",
        estimated_input_tokens: int = 0,
        estimated_output_tokens: int = 0,
    ) -> Decision:
        """Pre-call decision: should this candidate be skipped?

        Order of precedence:
          1. Circuit open with retry_at > now
          2. Active rate-limit block (blocked_until > now)
          3. Quota explicitly exhausted (period not yet rolled over)
          4. Quota >= near_cap_pct of limit (default 97%)
          Otherwise allow.
        """
        now = datetime.now(UTC)

        # 1. Circuit
        circuit = await self.state.get_circuit(provider, model, credential_alias)
        if circuit and circuit.get("status") == "open":
            retry_at = circuit.get("retry_at")
            if retry_at is None:
                # Indefinite open (e.g. 401/403) — must stay closed for traffic
                # until manual reset. Codex audit HIGH #1.
                return Decision(allow=False, reason="circuit_open_indefinite",
                                ttl_s=None, skip_kind="circuit")
            if retry_at > now:
                ttl = int((retry_at - now).total_seconds())
                return Decision(allow=False, reason="circuit_open",
                                ttl_s=ttl, skip_kind="circuit")

        # 2. Rate-limit blocks
        blocks = await self.state.get_rate_limit_blocks(
            provider, model, credential_alias,
        )
        if blocks:
            ttl = max(int((b["blocked_until"] - now).total_seconds())
                      for b in blocks if b.get("blocked_until"))
            dim = blocks[0]["dimension"]
            return Decision(allow=False, reason=f"rate_limited:{dim}",
                            ttl_s=ttl, skip_kind="rate_limit")

        # 3 & 4. Quota
        quotas = await self.state.get_quota_state(provider, model, credential_alias)
        for q in quotas:
            if q.get("exhausted"):
                period_end = q.get("period_end")
                ttl = int((period_end - now).total_seconds()) if period_end else None
                return Decision(
                    allow=False,
                    reason=f"quota_exhausted:{q['period']}:{q['limit_type']}",
                    ttl_s=ttl, skip_kind="quota",
                )
            limit_value = q.get("limit_value", 0)
            usage = q.get("current_usage", 0)
            if limit_value > 0 and usage / limit_value >= self.quota_near_cap_pct:
                period_end = q.get("period_end")
                ttl = int((period_end - now).total_seconds()) if period_end else None
                return Decision(
                    allow=False,
                    reason=f"quota_near_cap:{q['period']}:{q['limit_type']}",
                    ttl_s=ttl, skip_kind="quota",
                )

        return Decision(allow=True)

    async def record_outcome(
        self, *, provider: str, model: str,
        credential_alias: str = "default",
        success: bool,
        status_code: int | None = None,
        error_message: str | None = None,
        retry_after_seconds: int | None = None,
        tokens_in: int = 0,
        tokens_out: int = 0,
    ) -> None:
        """Post-call state mutation.

        Failure dispatch:
          - 429 + Retry-After (no quota body) -> rate_limit_state with TTL
          - 429 + quota keyword body          -> quota_state.exhausted = True
          - 401 / 403                         -> circuit open INDEFINITE
          - 5xx / timeout / generic           -> circuit error_streak++ (atomic);
                                                 open at threshold
        Success: closes any open/half_open circuit and bumps quota counters.
        """
        if success:
            await self._on_success(provider, model, credential_alias,
                                   tokens_in, tokens_out)
        else:
            await self._on_failure(
                provider, model, credential_alias,
                status_code=status_code,
                error_message=error_message,
                retry_after_seconds=retry_after_seconds,
            )

    async def _on_success(
        self, provider: str, model: str, credential_alias: str,
        tokens_in: int, tokens_out: int,
    ) -> None:
        circuit = await self.state.get_circuit(provider, model, credential_alias)
        if circuit and circuit.get("status") in ("open", "half_open"):
            await self.state.upsert_circuit(
                provider=provider, model=model, credential_alias=credential_alias,
                status="closed", error_streak=0, success_streak=1,
                last_error=None, retry_at=None,
            )
        # Bump quota counters for any seeded rows.
        if tokens_in or tokens_out:
            total = (tokens_in or 0) + (tokens_out or 0)
            for period in ("daily", "monthly"):
                await self.state.bump_quota_usage(
                    provider, model, period, "tokens", total, credential_alias,
                )
            for period in ("daily", "monthly"):
                await self.state.bump_quota_usage(
                    provider, model, period, "requests", 1, credential_alias,
                )

    async def _on_failure(
        self, provider: str, model: str, credential_alias: str,
        *, status_code: int | None, error_message: str | None,
        retry_after_seconds: int | None,
    ) -> None:
        # 401 / 403 — credentials problem; open indefinitely.
        if status_code in (401, 403):
            await self.state.upsert_circuit(
                provider=provider, model=model, credential_alias=credential_alias,
                status="open", error_streak=99, success_streak=0,
                last_error=f"auth_{status_code}: {error_message or ''}"[:200],
                retry_at=None,
            )
            return

        # 429 — disambiguate.
        if status_code == 429:
            if looks_like_quota_exhausted(error_message):
                await self.state.mark_quota_exhausted(
                    provider, model, credential_alias,
                )
                return
            ttl = retry_after_seconds or 60
            await self.state.bump_rate_limit_block(
                provider, model, "api_429", ttl, credential_alias,
            )
            return

        # 5xx / timeout / generic — atomic record_circuit_failure (Codex HIGH #2).
        # The backend decides status under its critical section; we cannot
        # split the read-decide-write across two awaits because concurrent
        # failures would race and leave streak>=threshold with status=closed.
        await self.state.record_circuit_failure(
            provider=provider, model=model, credential_alias=credential_alias,
            threshold=self.error_streak_to_open,
            open_retry_after_s=self.open_retry_after_s,
            last_error=(error_message or f"http_{status_code}")[:200],
        )

    async def seed_caps(self, caps: dict[str, dict[str, dict[str, int]]] | None = None) -> None:
        """Seed quota caps from a dict (or `caps.toml`).

        Schema:
            {provider: {model: {"daily/tokens": int, "monthly/tokens": int, ...}}}
        """
        caps = caps or self.quota_caps or _load_default_caps()
        now = datetime.now(UTC)
        daily_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        daily_end = daily_start + timedelta(days=1)
        monthly_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        if monthly_start.month == 12:
            monthly_end = monthly_start.replace(year=monthly_start.year + 1, month=1)
        else:
            monthly_end = monthly_start.replace(month=monthly_start.month + 1)

        for provider, models in caps.items():
            for model, limits in models.items():
                for key, value in limits.items():
                    period, limit_type = key.split("/", 1)
                    if period == "daily":
                        p_start, p_end = daily_start, daily_end
                    elif period == "monthly":
                        p_start, p_end = monthly_start, monthly_end
                    else:
                        continue
                    await self.state.upsert_quota_cap(
                        provider=provider, model=model,
                        period=period, limit_type=limit_type,
                        limit_value=value,
                        period_start=p_start, period_end=p_end,
                    )


def _load_default_caps() -> dict[str, dict[str, dict[str, int]]]:
    """Load default quota caps from packaged caps.toml."""
    path = Path(__file__).parent / "caps.toml"
    if not path.exists():
        return {}
    with path.open("rb") as f:
        data = tomllib.load(f)
    # caps.toml structure: [providers.<name>.<model>] daily_tokens, etc.
    return data.get("providers", {})


def router(
    state: State | str = "memory",
    quota_caps: dict | None = None,
    **kwargs: Any,
) -> Router:
    """Factory: build a Router with the chosen backend.

    Args:
        state: "memory" (default), or a State subclass instance.
        quota_caps: dict of caps; if None, default catalog is loaded from
            `caps.toml` (5 providers seeded).
        **kwargs: forwarded to Router (e.g. error_streak_to_open).
    """
    if isinstance(state, str):
        if state == "memory":
            state = MemoryState()
        else:
            raise ValueError(
                f"Unknown state backend: {state!r}. "
                "Use 'memory' or pass a State instance."
            )
    return Router(state=state, quota_caps=quota_caps or {}, **kwargs)
