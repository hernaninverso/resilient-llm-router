"""SQLite backend regression tests — run the same behaviors as MemoryState
against the SqliteState backend to prove backend equivalence.
"""

import asyncio
from datetime import UTC, datetime, timedelta

import pytest

from resilient_llm_router import Router

aiosqlite = pytest.importorskip("aiosqlite")
from resilient_llm_router.sqlite_state import SqliteState  # noqa: E402

pytestmark = pytest.mark.asyncio


@pytest.fixture
async def r():
    """Fresh in-memory SQLite per test."""
    state = SqliteState(":memory:")
    await state.init()
    router = Router(state=state, error_streak_to_open=3, open_retry_after_s=60)
    yield router
    await state.close()


async def test_default_allow(r):
    d = await r.guard(provider="groq", model="llama-3.3-70b-versatile")
    assert d.allow


async def test_429_quota_marks_exhausted_only_for_inferred_period(r):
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
    assert all(q["exhausted"] for q in monthly)
    assert all(not q["exhausted"] for q in daily)


async def test_401_indefinite_open_persisted(r):
    await r.record_outcome(
        provider="groq", model="llama-3.3-70b-versatile",
        success=False, status_code=401, error_message="bad key",
    )
    d = await r.guard(provider="groq", model="llama-3.3-70b-versatile")
    assert not d.allow
    assert d.reason == "circuit_open_indefinite"


async def test_5xx_streak_opens_at_threshold_atomic(r):
    """audit HIGH #2 in SQLite: BEGIN IMMEDIATE serializes increment+decision."""
    for _ in range(3):
        await r.record_outcome(
            provider="groq", model="llama-3.3-70b-versatile",
            success=False, status_code=503, error_message="upstream",
        )
    circuit = await r.state.get_circuit(
        "groq", "llama-3.3-70b-versatile", "default",
    )
    assert circuit["status"] == "open"
    assert circuit["error_streak"] >= 3
    assert circuit["retry_at"] is not None


async def test_concurrent_failures_atomic_in_sqlite(r):
    """5 parallel record_outcome must converge to streak=5 with status=open."""
    await asyncio.gather(*[
        r.record_outcome(
            provider="groq", model="llama-3.3-70b-versatile",
            success=False, status_code=503, error_message=f"#{i}",
        ) for i in range(5)
    ])
    circuit = await r.state.get_circuit(
        "groq", "llama-3.3-70b-versatile", "default",
    )
    assert circuit["error_streak"] == 5
    assert circuit["status"] == "open"


async def test_quota_period_rollover_loop(r):
    """SQLite implementation also rolls multiple periods forward."""
    past_start = datetime.now(UTC) - timedelta(days=5)
    past_end = past_start + timedelta(days=1)
    await r.state.upsert_quota_cap(
        provider="groq", model="llama-3.3-70b-versatile",
        period="daily", limit_type="tokens",
        limit_value=1000, period_start=past_start, period_end=past_end,
    )
    await r.state.mark_quota_exhausted(
        "groq", "llama-3.3-70b-versatile", period="daily",
    )
    quotas = await r.state.get_quota_state(
        "groq", "llama-3.3-70b-versatile", "default",
    )
    now = datetime.now(UTC)
    assert all(q["period_end"] > now for q in quotas)
    assert all(not q["exhausted"] for q in quotas)


async def test_persistence_across_state_close_open(tmp_path):
    """File-backed SQLite: state survives a close()/open() cycle."""
    db_path = str(tmp_path / "rlr.db")
    s1 = SqliteState(db_path)
    await s1.init()
    r1 = Router(state=s1, error_streak_to_open=2)
    await r1.record_outcome(
        provider="groq", model="llama-3.3-70b-versatile",
        success=False, status_code=401, error_message="bad",
    )
    await s1.close()

    # Reopen with a different SqliteState instance — state must be there.
    s2 = SqliteState(db_path)
    await s2.init()
    r2 = Router(state=s2)
    d = await r2.guard(provider="groq", model="llama-3.3-70b-versatile")
    assert not d.allow
    assert d.reason == "circuit_open_indefinite"
    await s2.close()


async def test_success_increments_request_count_even_without_tokens(r):
    """MED #5 in SQLite backend."""
    await r.seed_caps({"groq": {"llama-3.3-70b-versatile":
                                {"daily/requests": 100}}})
    await r.record_outcome(
        provider="groq", model="llama-3.3-70b-versatile",
        success=True, tokens_in=0, tokens_out=0,
    )
    quotas = await r.state.get_quota_state(
        "groq", "llama-3.3-70b-versatile", "default",
    )
    request_quota = next(q for q in quotas if q["limit_type"] == "requests")
    assert request_quota["current_usage"] == 1
