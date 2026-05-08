"""Unit tests for the resilient-llm-router core."""

from datetime import UTC, datetime, timedelta

import pytest

from resilient_llm_router import router
from resilient_llm_router.core import looks_like_quota_exhausted

pytestmark = pytest.mark.asyncio


async def test_default_allow_when_no_state():
    r = router()
    d = await r.guard(provider="groq", model="llama-3.3-70b-versatile")
    assert d.allow
    assert d.reason == "ok"


async def test_429_with_retry_after_sets_rate_limit():
    """A 429 with rate-limit body must set rate_limit, NOT mark quota."""
    r = router()
    await r.record_outcome(
        provider="groq", model="llama-3.3-70b-versatile",
        success=False, status_code=429,
        error_message="too many requests, slow down",
        retry_after_seconds=120,
    )
    d = await r.guard(provider="groq", model="llama-3.3-70b-versatile")
    assert not d.allow
    assert d.skip_kind == "rate_limit"
    assert d.ttl_s and d.ttl_s > 0


async def test_429_with_quota_keyword_marks_exhausted():
    """A 429 whose body says 'quota exceeded' DOES mark quota exhausted.
    This is the bug LiteLLM/ClawRouter/OmniRoute have."""
    r = router()
    await r.seed_caps({"groq": {"llama-3.3-70b-versatile":
                                {"daily/tokens": 1_000_000}}})
    await r.record_outcome(
        provider="groq", model="llama-3.3-70b-versatile",
        success=False, status_code=429,
        error_message="You exceeded your monthly quota",
    )
    d = await r.guard(provider="groq", model="llama-3.3-70b-versatile")
    assert not d.allow
    assert d.skip_kind == "quota"
    assert "exhausted" in d.reason


async def test_401_opens_circuit_indefinitely():
    r = router()
    await r.record_outcome(
        provider="groq", model="llama-3.3-70b-versatile",
        success=False, status_code=401, error_message="bad key",
    )
    circuit = await r.state.get_circuit(
        "groq", "llama-3.3-70b-versatile", "default",
    )
    assert circuit["status"] == "open"
    assert circuit["retry_at"] is None  # indefinite


async def test_5xx_streak_opens_at_threshold():
    r = router(error_streak_to_open=3)
    for _ in range(3):
        await r.record_outcome(
            provider="groq", model="llama-3.3-70b-versatile",
            success=False, status_code=503,
            error_message="upstream timeout",
        )
    circuit = await r.state.get_circuit(
        "groq", "llama-3.3-70b-versatile", "default",
    )
    assert circuit["status"] == "open"
    assert circuit["error_streak"] >= 3
    assert circuit["retry_at"] is not None  # auto-retry


async def test_concurrent_failures_increment_streak_atomically():
    """5 concurrent record_outcome must converge to streak=5."""
    import asyncio
    r = router(error_streak_to_open=99)
    await asyncio.gather(*[
        r.record_outcome(
            provider="groq", model="llama-3.3-70b-versatile",
            success=False, status_code=503,
            error_message=f"timeout #{i}",
        ) for i in range(5)
    ])
    circuit = await r.state.get_circuit(
        "groq", "llama-3.3-70b-versatile", "default",
    )
    assert circuit["error_streak"] == 5


async def test_concurrent_failures_open_circuit_at_threshold():
    """Codex audit HIGH #2 regression test:
    5 concurrent failures with threshold=3 must leave status='open' AND
    streak=5. Pre-fix this race could leave streak=5 with status='closed'.
    """
    import asyncio
    r = router(error_streak_to_open=3)
    await asyncio.gather(*[
        r.record_outcome(
            provider="groq", model="llama-3.3-70b-versatile",
            success=False, status_code=503,
            error_message=f"timeout #{i}",
        ) for i in range(5)
    ])
    circuit = await r.state.get_circuit(
        "groq", "llama-3.3-70b-versatile", "default",
    )
    assert circuit["error_streak"] == 5
    assert circuit["status"] == "open", (
        f"expected open with streak=5 >= threshold=3, got {circuit['status']}"
    )
    assert circuit["retry_at"] is not None


async def test_indefinite_open_circuit_skips_in_guard():
    """Codex audit HIGH #1 regression test:
    A 401 sets retry_at=None. Pre-fix, guard() let traffic through because
    the check was `retry_at and retry_at > now`. Now we must skip.
    """
    r = router()
    await r.record_outcome(
        provider="groq", model="llama-3.3-70b-versatile",
        success=False, status_code=401, error_message="bad key",
    )
    d = await r.guard(provider="groq", model="llama-3.3-70b-versatile")
    assert not d.allow
    assert d.reason == "circuit_open_indefinite"
    assert d.skip_kind == "circuit"
    assert d.ttl_s is None  # caller must reset manually


async def test_success_closes_open_circuit():
    r = router()
    retry_at = datetime.now(UTC) + timedelta(seconds=60)
    await r.state.upsert_circuit(
        provider="groq", model="llama-3.3-70b-versatile",
        status="open", error_streak=5, retry_at=retry_at,
    )
    await r.record_outcome(
        provider="groq", model="llama-3.3-70b-versatile",
        success=True, tokens_in=10, tokens_out=10,
    )
    circuit = await r.state.get_circuit(
        "groq", "llama-3.3-70b-versatile", "default",
    )
    assert circuit["status"] == "closed"


async def test_quota_near_cap_skips():
    r = router(quota_near_cap_pct=0.97)
    await r.seed_caps({"groq": {"llama-3.3-70b-versatile":
                                {"daily/tokens": 1000}}})
    # Bump usage to 985/1000 = 98.5%
    await r.record_outcome(
        provider="groq", model="llama-3.3-70b-versatile",
        success=True, tokens_in=985, tokens_out=0,
    )
    d = await r.guard(provider="groq", model="llama-3.3-70b-versatile")
    assert not d.allow
    assert "quota_near_cap" in d.reason


async def test_period_rollover_resets_quota():
    """When the period_end is in the past, get_quota_state must reset."""
    r = router()
    await r.state.upsert_quota_cap(
        provider="groq", model="llama-3.3-70b-versatile",
        period="daily", limit_type="tokens",
        limit_value=1000,
        period_start=datetime.now(UTC) - timedelta(days=2),
        period_end=datetime.now(UTC) - timedelta(days=1),
    )
    # Mark exhausted in the old period
    await r.state.mark_quota_exhausted(
        "groq", "llama-3.3-70b-versatile",
    )
    # Reading via get_quota_state should auto-roll the period
    quotas = await r.state.get_quota_state(
        "groq", "llama-3.3-70b-versatile", "default",
    )
    # After rollover, exhausted should be reset
    assert all(not q.get("exhausted") for q in quotas)


async def test_seed_caps_from_default_toml():
    """Default seed should populate at least Groq."""
    r = router()
    await r.seed_caps()
    quotas = await r.state.get_quota_state(
        "groq", "llama-3.3-70b-versatile", "default",
    )
    assert len(quotas) >= 1


# --- parser unit tests ---------------------------------------------------

# --- MED fix tests (Codex audit deferred → applied in Phase 1 prep) ----

async def test_med4_retry_after_capped_at_1h():
    """Codex MED #4: a malicious 24h Retry-After should be capped to 1h."""
    r = router(rate_limit_ttl_cap_s=3600)
    await r.record_outcome(
        provider="groq", model="llama-3.3-70b-versatile",
        success=False, status_code=429,
        error_message="too many",
        retry_after_seconds=86400,  # 24h — bogus
    )
    blocks = await r.state.get_rate_limit_blocks(
        "groq", "llama-3.3-70b-versatile", "default",
    )
    assert blocks
    from datetime import UTC, datetime
    actual_ttl = (blocks[0]["blocked_until"] - datetime.now(UTC)).total_seconds()
    assert actual_ttl <= 3600 + 1  # within cap (with rounding tolerance)


async def test_med5_requests_increment_without_tokens():
    """Codex MED #5: success with unknown tokens still increments request count."""
    r = router()
    await r.seed_caps({"groq": {"llama-3.3-70b-versatile":
                                {"daily/requests": 100, "daily/tokens": 1_000_000}}})
    await r.record_outcome(
        provider="groq", model="llama-3.3-70b-versatile",
        success=True,
        tokens_in=0, tokens_out=0,  # provider returned no usage info
    )
    quotas = await r.state.get_quota_state(
        "groq", "llama-3.3-70b-versatile", "default",
    )
    request_quota = next(q for q in quotas if q["limit_type"] == "requests")
    assert request_quota["current_usage"] == 1


async def test_med6_quota_period_inferred_monthly_only():
    """Codex MED #6: 'monthly limit' marks ONLY monthly, not daily."""
    r = router()
    await r.seed_caps({"groq": {"llama-3.3-70b-versatile":
                                {"daily/tokens": 1_000_000,
                                 "monthly/tokens": 30_000_000}}})
    await r.record_outcome(
        provider="groq", model="llama-3.3-70b-versatile",
        success=False, status_code=429,
        error_message="You hit your monthly limit",
    )
    quotas = await r.state.get_quota_state(
        "groq", "llama-3.3-70b-versatile", "default",
    )
    monthly = [q for q in quotas if q["period"] == "monthly"]
    daily = [q for q in quotas if q["period"] == "daily"]
    assert all(q["exhausted"] for q in monthly), "monthly should be exhausted"
    assert all(not q["exhausted"] for q in daily), "daily must remain healthy"


async def test_med7_rollover_advances_multiple_periods():
    """Codex MED #7: a quota row that's days behind rolls forward in a loop."""
    from datetime import UTC, datetime, timedelta

    r = router()
    # Seed a row that's 5 days in the past
    past_start = datetime.now(UTC) - timedelta(days=5)
    past_end = past_start + timedelta(days=1)
    await r.state.upsert_quota_cap(
        provider="groq", model="llama-3.3-70b-versatile",
        period="daily", limit_type="tokens",
        limit_value=1000, period_start=past_start, period_end=past_end,
    )
    # Mark exhausted in the old period
    await r.state.mark_quota_exhausted(
        "groq", "llama-3.3-70b-versatile", period="daily",
    )
    # Reading should roll forward 5 times in a loop
    quotas = await r.state.get_quota_state(
        "groq", "llama-3.3-70b-versatile", "default",
    )
    now = datetime.now(UTC)
    assert all(q["period_end"] > now for q in quotas), \
        "period_end must be in the future after rollover"
    assert all(not q["exhausted"] for q in quotas), \
        "rollover must reset exhausted flag"


async def test_med8_store_error_body_false_redacts():
    """Codex MED #8: store_error_body=False stores only the http class."""
    r = router(store_error_body=False, error_streak_to_open=2)
    sensitive = "API key sk-abc123 was rejected. prompt: My SSN is 123-45-6789."
    await r.record_outcome(
        provider="groq", model="llama-3.3-70b-versatile",
        success=False, status_code=503, error_message=sensitive,
    )
    await r.record_outcome(
        provider="groq", model="llama-3.3-70b-versatile",
        success=False, status_code=503, error_message=sensitive,
    )
    circuit = await r.state.get_circuit(
        "groq", "llama-3.3-70b-versatile", "default",
    )
    assert circuit["last_error"] == "http_503", (
        f"expected redacted 'http_503', got {circuit['last_error']!r}"
    )
    assert "sk-abc123" not in (circuit["last_error"] or "")
    assert "SSN" not in (circuit["last_error"] or "")


async def test_med10_estimated_tokens_block_at_near_cap():
    """Codex MED #10: a request whose estimated cost would exceed near_cap is skipped."""
    r = router(quota_near_cap_pct=0.9)
    await r.seed_caps({"groq": {"llama-3.3-70b-versatile":
                                {"daily/tokens": 1000}}})
    # Bring usage to 850/1000 = 85%.
    await r.record_outcome(
        provider="groq", model="llama-3.3-70b-versatile",
        success=True, tokens_in=850, tokens_out=0,
    )
    # Request asking for 100 more tokens: projected = 850+100 = 950/1000 = 95% >= 90%.
    d = await r.guard(
        provider="groq", model="llama-3.3-70b-versatile",
        estimated_input_tokens=50, estimated_output_tokens=50,
    )
    assert not d.allow
    assert "near_cap" in d.reason


async def test_med3_prune_expired_drops_old_blocks():
    """Codex MED #3: prune_expired() removes blocks whose TTL is past."""
    from datetime import UTC, datetime, timedelta

    r = router()
    # Inject an already-expired rate-limit block directly (simulating long sit).
    r.state._rate_limits[("groq", "llama-3.3-70b-versatile", "default")] = [{
        "dimension": "stale", "blocked_until": datetime.now(UTC) - timedelta(hours=1),
        "bucket_used": 0, "bucket_limit": 0, "bucket_window_s": 60,
        "updated_at": datetime.now(UTC) - timedelta(hours=1),
    }]
    pruned = r.state.prune_expired()
    assert pruned == 1
    assert ("groq", "llama-3.3-70b-versatile", "default") not in r.state._rate_limits


@pytest.mark.parametrize("body,expected", [
    ("You exceeded your monthly quota", True),
    ("quota exceeded for this period", True),
    ("daily limit reached", True),
    ("monthly limit hit", True),
    ("out of credits", True),
    ("hard limit", True),
    ("plan limit reached", True),
    ("rate limit exceeded, retry in 60s", False),
    ("too many requests", False),
    ("slow down", False),
    ("upstream timeout", False),
    ("", False),
    (None, False),
])
async def test_quota_pattern_detection(body, expected):
    """Async wrapper avoids pytest-asyncio warning under strict mode."""
    assert looks_like_quota_exhausted(body) is expected
