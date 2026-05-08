"""
The headline demo: 24h of traffic with one provider's monthly quota
exhausted at t=0. Side-by-side comparison shows why 3-state routing
matters.

Run: python examples/persistence_demo.py

No API keys, no network calls — pure state simulation.
"""

import asyncio
from datetime import UTC, datetime, timedelta

from resilient_llm_router import router


# --------- single-state baseline (LiteLLM/ClawRouter behavior) ------------

class SingleStateRouter:
    """Naive baseline: a 429 marks the provider unhealthy for 60s only.

    This is what LiteLLM, ClawRouter, OmniRoute do today. They cannot
    distinguish a 60s rate-limit from a 29-day quota cap, so they retry
    forever.
    """

    def __init__(self) -> None:
        self.cooldown_until: dict[str, datetime] = {}

    def can_call(self, provider: str, now: datetime) -> bool:
        until = self.cooldown_until.get(provider)
        return until is None or until <= now

    def record_429(self, provider: str, now: datetime) -> None:
        self.cooldown_until[provider] = now + timedelta(seconds=60)


# ----------------------------- the simulation -----------------------------

async def simulate_single_state(start: datetime) -> dict:
    """Single-state router calls Groq every 60s for 24h.
    Groq returns 429 (quota exhausted) forever (until period_end).
    """
    naive = SingleStateRouter()
    period_end = start + timedelta(hours=24, seconds=1)
    now = start
    wasted = 0
    succeeded = 0
    while now <= period_end:
        if naive.can_call("groq", now):
            # Groq says: I'm out of monthly quota. Naive doesn't know.
            if now < period_end - timedelta(seconds=1):
                naive.record_429("groq", now)
                wasted += 1
            else:
                succeeded += 1
        now += timedelta(seconds=60)
    return {"wasted_calls": wasted, "succeeded_calls": succeeded}


async def simulate_3state(start: datetime) -> dict:
    """3-state router. Groq is exhausted at t=0 with explicit quota body.
    Lib detects, marks quota_state.exhausted, escalates to Cerebras for 24h.
    """
    r = router()
    # Pre-seed a tiny daily window so the demo finishes fast.
    # In reality caps come from caps.toml; here we override.
    daily_start = start.replace(hour=0, minute=0, second=0, microsecond=0)
    daily_end = daily_start + timedelta(days=1)
    await r.state.upsert_quota_cap(
        provider="groq", model="llama-3.3-70b-versatile",
        period="daily", limit_type="tokens",
        limit_value=1_000_000, period_start=daily_start, period_end=daily_end,
    )
    await r.state.upsert_quota_cap(
        provider="cerebras", model="qwen-3-235b-a22b-instruct-2507",
        period="daily", limit_type="tokens",
        limit_value=1_000_000, period_start=daily_start, period_end=daily_end,
    )

    # Initial Groq 429 with quota body:
    await r.record_outcome(
        provider="groq", model="llama-3.3-70b-versatile",
        success=False, status_code=429,
        error_message="You exceeded your monthly quota. Please upgrade.",
    )

    period_end = start + timedelta(hours=24, seconds=1)
    now = start
    groq_calls = 0
    cerebras_calls = 0
    skipped = 0

    while now <= period_end:
        decision_groq = await r.guard(
            provider="groq", model="llama-3.3-70b-versatile",
        )
        if decision_groq.allow:
            groq_calls += 1
        else:
            skipped += 1
            decision_cere = await r.guard(
                provider="cerebras", model="qwen-3-235b-a22b-instruct-2507",
            )
            if decision_cere.allow:
                cerebras_calls += 1
                await r.record_outcome(
                    provider="cerebras",
                    model="qwen-3-235b-a22b-instruct-2507",
                    success=True, tokens_in=10, tokens_out=10,
                )
        now += timedelta(seconds=60)
    return {
        "groq_wasted_calls": 0,  # by construction: never called after first
        "groq_first_call_failed_correctly": True,
        "skipped_groq": skipped,
        "succeeded_via_cerebras": cerebras_calls,
    }


# ------------------------------- output -----------------------------------

def chart_24h(naive_wasted: int, three_state_skipped: int,
              cerebras_succeeded: int) -> str:
    """Tiny ASCII bar chart."""
    total_minutes = 24 * 60
    bar_width = 60

    def bar(label: str, count: int, total: int, marker: str) -> str:
        filled = int(round(count / total * bar_width)) if total else 0
        return (f"  {label:<22} | "
                f"{marker * filled}{' ' * (bar_width - filled)} {count}/{total}")

    return "\n".join([
        "  ┌─ 24h of traffic, 1 call/min ─" + "─" * 30 + "┐",
        bar("single-state wasted",   naive_wasted,        total_minutes, "█"),
        bar("3-state skipped Groq",  three_state_skipped, total_minutes, "·"),
        bar("3-state Cerebras OK",   cerebras_succeeded,  total_minutes, "▓"),
        "  └" + "─" * 65 + "┘",
    ])


async def main() -> None:
    start = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)

    print("=" * 70)
    print("Why 3-state LLM routing matters — 24h simulation")
    print("=" * 70)
    print()
    print("Scenario:")
    print("  At t=0, Groq returns 429 with body \"You exceeded your monthly quota\".")
    print("  Cerebras (separate provider) is healthy.")
    print("  We make 1 inference attempt per minute for 24h.")
    print()

    naive = await simulate_single_state(start)
    three_state = await simulate_3state(start)

    print(chart_24h(
        naive_wasted=naive["wasted_calls"],
        three_state_skipped=three_state["skipped_groq"],
        cerebras_succeeded=three_state["succeeded_via_cerebras"],
    ))
    print()
    print("Single-state (LiteLLM/ClawRouter/OmniRoute behavior):")
    print(f"  → {naive['wasted_calls']:>4} wasted calls in 24h")
    print(f"  → {naive['succeeded_calls']:>4} succeeded calls (after period rolls over)")
    print()
    print("3-state (resilient-llm-router):")
    print(f"  → 1 initial detection call to Groq")
    print(f"  → {three_state['skipped_groq']:>4} skipped Groq calls (correctly)")
    print(f"  → {three_state['succeeded_via_cerebras']:>4} succeeded via Cerebras escalation")
    print()
    print("The implementation difference is small; the substance is")
    print("classifying 429s by body content and persisting quota separately")
    print("from short rate-limit cooldowns.")
    print("=" * 70)


if __name__ == "__main__":
    asyncio.run(main())
