"""Probe daemon tests — verify it auto-recovers open circuits."""

import asyncio
from datetime import UTC, datetime, timedelta

import pytest

from resilient_llm_router import router
from resilient_llm_router.probes import ProbeDaemon

pytestmark = pytest.mark.asyncio


async def test_scan_once_closes_circuit_on_success():
    """An open + due circuit + successful probe → circuit closed."""
    r = router()
    # Inject open circuit ready to retry now.
    await r.state.upsert_circuit(
        provider="groq", model="llama-3.3-70b-versatile",
        status="open", error_streak=5,
        retry_at=datetime.now(UTC) - timedelta(seconds=1),
    )

    async def good_probe(provider, model):
        return True, None

    daemon = ProbeDaemon(r, probe_fn=good_probe, interval_s=60)
    n = await daemon.scan_once()
    assert n == 1
    circuit = await r.state.get_circuit(
        "groq", "llama-3.3-70b-versatile", "default",
    )
    assert circuit["status"] == "closed"


async def test_scan_once_backs_off_on_failed_probe():
    """Failed probe → status stays 'open' but retry_at advances."""
    r = router()
    await r.state.upsert_circuit(
        provider="groq", model="llama-3.3-70b-versatile",
        status="open", error_streak=5,
        retry_at=datetime.now(UTC) - timedelta(seconds=1),
    )

    async def bad_probe(provider, model):
        return False, "still failing"

    daemon = ProbeDaemon(r, probe_fn=bad_probe, interval_s=60,
                         backoff_base_s=120)
    await daemon.scan_once()

    circuit = await r.state.get_circuit(
        "groq", "llama-3.3-70b-versatile", "default",
    )
    assert circuit["status"] == "open"
    assert circuit["retry_at"] > datetime.now(UTC) + timedelta(seconds=60)
    assert "probe_fail" in (circuit["last_error"] or "")


async def test_scan_skips_circuits_not_due():
    """Open circuits whose retry_at is still in the future are skipped."""
    r = router()
    await r.state.upsert_circuit(
        provider="groq", model="llama-3.3-70b-versatile",
        status="open", error_streak=5,
        retry_at=datetime.now(UTC) + timedelta(hours=1),  # not due yet
    )
    probes_called = 0

    async def probe(provider, model):
        nonlocal probes_called
        probes_called += 1
        return True, None

    daemon = ProbeDaemon(r, probe_fn=probe, interval_s=60)
    n = await daemon.scan_once()
    assert n == 0
    assert probes_called == 0


async def test_scan_ignores_closed_circuits():
    """Closed circuits should not be probed."""
    r = router()
    # successful interaction implicitly leaves status closed
    probes_called = 0

    async def probe(provider, model):
        nonlocal probes_called
        probes_called += 1
        return True, None

    daemon = ProbeDaemon(r, probe_fn=probe, interval_s=60)
    n = await daemon.scan_once()
    assert n == 0
    assert probes_called == 0


async def test_exponential_backoff_increases():
    """3 consecutive failed probes → backoff base * 2 * 2."""
    r = router()
    await r.state.upsert_circuit(
        provider="groq", model="llama-3.3-70b-versatile",
        status="open", error_streak=5,
        retry_at=datetime.now(UTC) - timedelta(seconds=1),
    )

    async def bad_probe(provider, model):
        return False, "still failing"

    daemon = ProbeDaemon(r, probe_fn=bad_probe, interval_s=60,
                         backoff_base_s=10, backoff_factor=2.0)

    # First failed probe: backoff = 10s
    await daemon.scan_once()
    c = await r.state.get_circuit("groq", "llama-3.3-70b-versatile", "default")
    first_retry = c["retry_at"]
    assert (first_retry - datetime.now(UTC)).total_seconds() < 15

    # Reset retry_at to past, probe again — should get 20s backoff
    await r.state.upsert_circuit(
        provider="groq", model="llama-3.3-70b-versatile",
        status="open",
        retry_at=datetime.now(UTC) - timedelta(seconds=1),
    )
    await daemon.scan_once()
    c = await r.state.get_circuit("groq", "llama-3.3-70b-versatile", "default")
    second_retry = c["retry_at"]
    second_diff = (second_retry - datetime.now(UTC)).total_seconds()
    assert 15 < second_diff < 25, f"expected ~20s backoff, got {second_diff}"


async def test_probe_handles_exception():
    """If probe_fn raises, daemon catches it and treats as fail."""
    r = router()
    await r.state.upsert_circuit(
        provider="groq", model="llama-3.3-70b-versatile",
        status="open", error_streak=5,
        retry_at=datetime.now(UTC) - timedelta(seconds=1),
    )

    async def crashing_probe(provider, model):
        raise ValueError("boom")

    daemon = ProbeDaemon(r, probe_fn=crashing_probe, interval_s=60)
    # Should NOT raise.
    await daemon.scan_once()
    c = await r.state.get_circuit("groq", "llama-3.3-70b-versatile", "default")
    assert c["status"] == "open"  # still open after crash
    assert "ValueError" in (c["last_error"] or "")


async def test_start_stop_lifecycle():
    """start() spawns the loop; stop() exits cleanly."""
    r = router()

    async def probe(provider, model):
        return True, None

    daemon = ProbeDaemon(r, probe_fn=probe, interval_s=1)
    await daemon.start()
    assert daemon._task is not None and not daemon._task.done()
    # let it tick at least once
    await asyncio.sleep(0.2)
    await daemon.stop()
    assert daemon._task is None


async def test_concurrent_probe_limit_respected():
    """max_concurrent_probes caps parallelism."""
    r = router()
    # Inject 10 open + due circuits
    for i in range(10):
        await r.state.upsert_circuit(
            provider=f"p{i}", model="m",
            status="open", error_streak=5,
            retry_at=datetime.now(UTC) - timedelta(seconds=1),
        )

    in_flight = 0
    max_observed = 0
    lock = asyncio.Lock()

    async def slow_probe(provider, model):
        nonlocal in_flight, max_observed
        async with lock:
            in_flight += 1
            max_observed = max(max_observed, in_flight)
        await asyncio.sleep(0.05)
        async with lock:
            in_flight -= 1
        return True, None

    daemon = ProbeDaemon(r, probe_fn=slow_probe, interval_s=60,
                         max_concurrent_probes=3)
    await daemon.scan_once()
    assert max_observed <= 3, f"expected ≤3 parallel probes, saw {max_observed}"
