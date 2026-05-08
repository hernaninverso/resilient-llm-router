"""Postgres backend regression tests — same behaviors as MemoryState/SqliteState
against the PostgresState backend.

Skipped automatically if no PG available. Set `RLR_TEST_POSTGRES_DSN` to
point at a test database, e.g.:

    export RLR_TEST_POSTGRES_DSN='postgres://user:pw@localhost:5432/rlr_test'
    pytest tests/test_postgres_state.py
"""

import asyncio
import os
import uuid
from datetime import UTC, datetime, timedelta

import pytest

from resilient_llm_router import Router

asyncpg = pytest.importorskip("asyncpg")
from resilient_llm_router.postgres_state import PostgresState  # noqa: E402

DSN = os.environ.get("RLR_TEST_POSTGRES_DSN")
if not DSN:
    pytest.skip("RLR_TEST_POSTGRES_DSN not set", allow_module_level=True)

pytestmark = pytest.mark.asyncio


@pytest.fixture
async def state():
    """Fresh Postgres state per test, with isolated row prefix."""
    s = PostgresState(dsn=DSN)
    await s.init()
    yield s
    # Clean up rows we created (identified by the test-specific provider).
    async with s._conn_pool().acquire() as conn:
        await conn.execute("DELETE FROM rlr_rate_limits WHERE provider LIKE '_test_%'")
        await conn.execute("DELETE FROM rlr_quotas       WHERE provider LIKE '_test_%'")
        await conn.execute("DELETE FROM rlr_circuits     WHERE provider LIKE '_test_%'")
    await s.close()


@pytest.fixture
def provider():
    """Unique provider per test so tests don't leak into each other."""
    return f"_test_{uuid.uuid4().hex[:8]}"


@pytest.fixture
def model():
    return "test-model"


async def test_default_allow(state, provider, model):
    r = Router(state=state)
    d = await r.guard(provider=provider, model=model)
    assert d.allow


async def test_429_quota_inferred_period(state, provider, model):
    r = Router(state=state)
    await state.upsert_quota_cap(
        provider=provider, model=model, period="daily", limit_type="tokens",
        limit_value=1_000_000,
        period_start=datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0),
        period_end=datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
                  + timedelta(days=1),
    )
    await state.upsert_quota_cap(
        provider=provider, model=model, period="monthly", limit_type="tokens",
        limit_value=30_000_000,
        period_start=datetime.now(UTC).replace(day=1, hour=0, minute=0, second=0, microsecond=0),
        period_end=datetime.now(UTC).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
                  + timedelta(days=31),
    )
    await r.record_outcome(
        provider=provider, model=model,
        success=False, status_code=429,
        error_message="You hit your monthly limit",
    )
    quotas = await state.get_quota_state(provider, model, "default")
    monthly = [q for q in quotas if q["period"] == "monthly"]
    daily = [q for q in quotas if q["period"] == "daily"]
    assert all(q["exhausted"] for q in monthly)
    assert all(not q["exhausted"] for q in daily)


async def test_401_indefinite_open(state, provider, model):
    r = Router(state=state)
    await r.record_outcome(
        provider=provider, model=model,
        success=False, status_code=401, error_message="bad",
    )
    d = await r.guard(provider=provider, model=model)
    assert not d.allow
    assert d.reason == "circuit_open_indefinite"


async def test_5xx_streak_opens_atomic(state, provider, model):
    r = Router(state=state, error_streak_to_open=3)
    for _ in range(3):
        await r.record_outcome(
            provider=provider, model=model,
            success=False, status_code=503, error_message="upstream",
        )
    circuit = await state.get_circuit(provider, model, "default")
    assert circuit["status"] == "open"
    assert circuit["error_streak"] >= 3


async def test_concurrent_failures_atomic_in_postgres(state, provider, model):
    """5 parallel record_outcome must converge to streak=5 with status=open."""
    r = Router(state=state, error_streak_to_open=3)
    await asyncio.gather(*[
        r.record_outcome(
            provider=provider, model=model,
            success=False, status_code=503, error_message=f"#{i}",
        ) for i in range(5)
    ])
    circuit = await state.get_circuit(provider, model, "default")
    assert circuit["error_streak"] == 5
    assert circuit["status"] == "open"


async def test_persistence_across_pool_restart(provider, model):
    """Open circuit in one pool, reconnect, observe persistent state."""
    s1 = PostgresState(dsn=DSN)
    await s1.init()
    r1 = Router(state=s1, error_streak_to_open=2)
    await r1.record_outcome(
        provider=provider, model=model,
        success=False, status_code=401, error_message="bad",
    )
    await s1.close()

    s2 = PostgresState(dsn=DSN)
    await s2.init()
    r2 = Router(state=s2)
    d = await r2.guard(provider=provider, model=model)
    assert not d.allow
    assert d.reason == "circuit_open_indefinite"
    # cleanup
    async with s2._conn_pool().acquire() as conn:
        await conn.execute(
            "DELETE FROM rlr_circuits WHERE provider = $1", provider,
        )
    await s2.close()
