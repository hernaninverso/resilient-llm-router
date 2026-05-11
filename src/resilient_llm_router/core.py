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
from .provider_hints import resolve_use_upstream_429_hints

# Default thresholds — overridable per Router instance.
DEFAULT_ERROR_STREAK_TO_OPEN = 3
DEFAULT_OPEN_RETRY_AFTER_S = 60
DEFAULT_QUOTA_NEAR_CAP_PCT = 0.97
# audit MED #4: cap rate-limit TTL so a malicious / buggy upstream can't park
# us out for years via Retry-After. Long values almost certainly mean quota,
# not transient rate limit; the quota path takes care of period-end TTLs.
DEFAULT_RATE_LIMIT_TTL_CAP_S = 3600  # 1 hour

# Heuristic regexes for "explicit quota exhausted" vs "rate-limited" detection
# in error bodies. A 429 alone never marks quota exhausted — only an explicit
# keyword does. This is the bug LiteLLM/ClawRouter/OmniRoute have.
#
# audit MED #6: each pattern carries a hint about which period it implies, so
# we can mark *only* that period exhausted instead of all of them. Falling
# back to "daily" (the more conservative period) is safe — a daily exhausted
# row simply expires sooner than monthly.
_QUOTA_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"daily.*limit", re.I), "daily"),
    (re.compile(r"daily.*quota", re.I), "daily"),
    (re.compile(r"per.?day.*limit", re.I), "daily"),
    (re.compile(r"monthly.*limit", re.I), "monthly"),
    (re.compile(r"monthly.*quota", re.I), "monthly"),
    (re.compile(r"per.?month.*limit", re.I), "monthly"),
    (re.compile(r"quota.*exceed", re.I), "daily"),
    (re.compile(r"exceed.*quota", re.I), "daily"),
    (re.compile(r"insufficient.*quota", re.I), "daily"),
    (re.compile(r"billing.*cap", re.I), "monthly"),
    (re.compile(r"credit.*exhaust", re.I), "monthly"),
    (re.compile(r"out of credits", re.I), "monthly"),
    (re.compile(r"hard.?limit", re.I), "daily"),
    (re.compile(r"plan.*limit", re.I), "monthly"),
)


def looks_like_quota_exhausted(error_message: str | None) -> bool:
    """True if the error body explicitly indicates a long-period cap was hit."""
    if not error_message:
        return False
    return any(pat.search(error_message) for pat, _period in _QUOTA_PATTERNS)


def infer_quota_period(error_message: str | None) -> str:
    """Return 'daily' or 'monthly' inferred from the error message.

    Defaults to 'daily' when ambiguous: a daily-flag is automatically
    superseded if the user tries again next day, while a wrongly-set monthly
    flag would block traffic for ~30 days.
    """
    if not error_message:
        return "daily"
    for pat, period in _QUOTA_PATTERNS:
        if pat.search(error_message):
            return period
    return "daily"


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
    rate_limit_ttl_cap_s: int = DEFAULT_RATE_LIMIT_TTL_CAP_S
    # audit MED #8: privacy. When False, only status_code class is stored in
    # last_error (e.g. "http_429" instead of full response body) so prompt
    # fragments / partial keys never enter persistent state.
    store_error_body: bool = True
    # OmniRoute PR #2133 port: Router-level default for upstream 429 hint
    # trust. Per-call `use_upstream_429_hints` on record_outcome() overrides.
    # None = fall back to per-provider policy in provider_hints.py.
    use_upstream_429_hints: bool | None = None  # Router-level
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
                # until manual reset. audit HIGH #1.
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

        # 3 & 4. Quota. audit MED #10: factor in the estimated cost of THIS
        # request. A request whose estimated tokens push usage over the cap
        # is skipped before it's made — never overshoot.
        estimated_total_tokens = (estimated_input_tokens or 0) + (estimated_output_tokens or 0)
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
            # Add this request's estimated cost to projected usage.
            projected = usage
            if q["limit_type"] == "tokens":
                projected += estimated_total_tokens
            elif q["limit_type"] == "requests":
                projected += 1
            if limit_value > 0 and projected / limit_value >= self.quota_near_cap_pct:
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
        response_headers: dict[str, str] | None = None,
        tokens_in: int = 0,
        tokens_out: int = 0,
        use_upstream_429_hints: bool | None = None,
    ) -> None:
        """Post-call state mutation.

        Failure dispatch:
          - 429 + Retry-After (no quota body) -> rate_limit_state with TTL
          - 429 + quota keyword body          -> quota_state.exhausted = True
          - 401 / 403                         -> circuit open INDEFINITE
          - 5xx / timeout / generic           -> circuit error_streak++ (atomic);
                                                 open at threshold
        Success: closes any open/half_open circuit and bumps quota counters.

        ``response_headers`` (optional) is parsed for rate-limit info — see
        ``headers.parse_headers``. If the headers indicate near-exhaustion
        (<5% remaining on any dimension), a soft rate-limit block is set
        even on success, so the router stops sending traffic before 429.
        """
        # Parse headers regardless of success — they carry forward-looking
        # info about remaining capacity and reset windows.
        if response_headers:
            await self._consume_headers(
                provider, model, credential_alias, response_headers,
            )
            # If headers carry retry_after, prefer it over the explicit arg
            # (provider's authoritative).
            from .headers import parse_headers
            insight = parse_headers(response_headers)
            if insight.retry_after_s and not retry_after_seconds:
                retry_after_seconds = insight.retry_after_s

        if success:
            await self._on_success(provider, model, credential_alias,
                                   tokens_in, tokens_out)
        else:
            # Cascade: per-call > Router-level > per-provider default.
            effective_hints = (
                use_upstream_429_hints
                if use_upstream_429_hints is not None
                else self.use_upstream_429_hints
            )
            await self._on_failure(
                provider, model, credential_alias,
                status_code=status_code,
                error_message=error_message,
                retry_after_seconds=retry_after_seconds,
                use_upstream_429_hints=effective_hints,
            )

    async def _consume_headers(
        self, provider: str, model: str, credential_alias: str,
        headers: dict[str, str],
    ) -> None:
        """Apply rate-limit insight from response headers.

        On near-exhaustion, set a soft block so the next ``guard()`` call
        skips this candidate before we'd actually hit 429.
        """
        from .headers import parse_headers
        insight = parse_headers(headers)
        if insight.is_empty():
            return
        if insight.near_exhaustion:
            # Use the smaller of the two reset windows, capped to 1h.
            ttl_candidates = [t for t in
                              (insight.requests_reset_s, insight.tokens_reset_s)
                              if t and t > 0]
            ttl = min(ttl_candidates) if ttl_candidates else 60
            ttl = min(max(ttl, 1), self.rate_limit_ttl_cap_s)
            await self.state.bump_rate_limit_block(
                provider, model, "header_near_exhaustion", ttl,
                credential_alias=credential_alias,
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
        # audit MED #5: always bump request counters on success — they're
        # accurate even when token usage is unknown (some providers return
        # usage=null). Token counters only bump when tokens are reported.
        for period in ("daily", "monthly"):
            await self.state.bump_quota_usage(
                provider, model, period, "requests", 1, credential_alias,
            )
        if tokens_in or tokens_out:
            total = (tokens_in or 0) + (tokens_out or 0)
            for period in ("daily", "monthly"):
                await self.state.bump_quota_usage(
                    provider, model, period, "tokens", total, credential_alias,
                )

    async def _on_failure(
        self, provider: str, model: str, credential_alias: str,
        *, status_code: int | None, error_message: str | None,
        retry_after_seconds: int | None,
        use_upstream_429_hints: bool | None = None,
    ) -> None:
        # audit MED #8: optionally redact error body before persistence.
        # Default ON for backwards compat; users with PII-bearing prompts
        # should set Router(store_error_body=False).
        safe_error: str | None
        if self.store_error_body and error_message:
            safe_error = error_message[:200]
        elif status_code is not None:
            safe_error = f"http_{status_code}"
        else:
            safe_error = None

        # 401 / 403 — credentials problem; open indefinitely.
        if status_code in (401, 403):
            await self.state.upsert_circuit(
                provider=provider, model=model, credential_alias=credential_alias,
                status="open", error_streak=99, success_streak=0,
                last_error=(f"auth_{status_code}" if not self.store_error_body
                            else f"auth_{status_code}: {error_message or ''}")[:200],
                retry_at=None,
            )
            return

        # 429 — disambiguate. Per-provider toggle decides whether upstream
        # 429 metadata (Retry-After, quota-keyword body) is trustworthy.
        # Direct cloud providers default True; proxy/CLI/self-hosted default
        # False. User override (per call) wins. See provider_hints.py.
        if status_code == 429:
            use_hints = resolve_use_upstream_429_hints(
                provider, use_upstream_429_hints,
            )
            if use_hints and looks_like_quota_exhausted(error_message):
                # audit MED #6: only mark the inferred period exhausted, not all.
                period = infer_quota_period(error_message)
                await self.state.mark_quota_exhausted(
                    provider, model, credential_alias, period=period,
                )
                return
            # audit MED #4 + #2133 port: cap rate-limit TTL. When hints
            # disabled, discard upstream Retry-After entirely (it may be
            # fabricated by the proxy) and fall back to 60s.
            if use_hints:
                ttl = min(retry_after_seconds or 60, self.rate_limit_ttl_cap_s)
            else:
                ttl = 60
            ttl = max(1, ttl)
            await self.state.bump_rate_limit_block(
                provider, model, "api_429", ttl, credential_alias,
            )
            return

        # 5xx / timeout / generic — atomic record_circuit_failure (audit HIGH #2).
        await self.state.record_circuit_failure(
            provider=provider, model=model, credential_alias=credential_alias,
            threshold=self.error_streak_to_open,
            open_retry_after_s=self.open_retry_after_s,
            last_error=safe_error,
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
        state: "memory" (default), "sqlite::memory:" (in-memory SQLite),
            "sqlite:/path/to/db" (file-backed), or a State instance.
        quota_caps: dict of caps; if None, the catalog stays empty until
            you call ``await r.seed_caps()`` to load ``caps.toml``.
        **kwargs: forwarded to Router (error_streak_to_open, store_error_body,
            rate_limit_ttl_cap_s, quota_near_cap_pct, open_retry_after_s).

    Examples:
        >>> r = router()                            # in-memory
        >>> r = router(state="sqlite::memory:")     # in-memory sqlite (tests)
        >>> r = router(state="sqlite:/var/lib/rlr.db")  # file-backed
        >>> r = router(state=my_custom_state)       # bring your own
    """
    if isinstance(state, str):
        if state == "memory":
            resolved: State = MemoryState()
        elif state.startswith("sqlite:"):
            from .sqlite_state import SqliteState
            db_path = state[len("sqlite:"):] or ":memory:"
            resolved = SqliteState(db_path)
            # Caller must `await state.init()` separately.
        elif state.startswith("postgres://") or state.startswith("postgresql://"):
            from .postgres_state import PostgresState
            resolved = PostgresState(dsn=state)
            # Caller must `await state.init()` separately.
        else:
            raise ValueError(
                f"Unknown state backend: {state!r}. "
                "Use 'memory', 'sqlite::memory:', 'sqlite:/path/to.db', "
                "'postgres://user:pw@host/db', or pass a State instance."
            )
    else:
        resolved = state
    return Router(state=resolved, quota_caps=quota_caps or {}, **kwargs)
