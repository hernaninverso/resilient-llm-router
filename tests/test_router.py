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
def test_quota_pattern_detection(body, expected):
    assert looks_like_quota_exhausted(body) is expected
