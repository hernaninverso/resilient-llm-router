"""
Minimal openai-style failover example using resilient-llm-router.

Wraps any HTTP-based LLM client. Uses the in-memory backend so you can
run this with zero setup.

For a live demo against real APIs, set RLR_USE_LIVE_API=1 and provide
GROQ_API_KEY, CEREBRAS_API_KEY env vars.
"""

import asyncio
import os

from resilient_llm_router import router


# Stand-in for any LLM client. Replace with httpx + your provider URLs.
async def call_llm(provider: str, model: str, prompt: str) -> dict:
    """Returns {text, status_code, retry_after, body, tokens_in, tokens_out}."""
    if not os.getenv("RLR_USE_LIVE_API"):
        # Mock: Groq always returns 429 quota; Cerebras always succeeds.
        if provider == "groq":
            return {
                "text": None, "status_code": 429,
                "body": "You exceeded your monthly quota.",
                "retry_after": None, "tokens_in": 0, "tokens_out": 0,
            }
        return {
            "text": "Mocked response from " + provider,
            "status_code": 200, "body": None, "retry_after": None,
            "tokens_in": 10, "tokens_out": 5,
        }

    # Real call (httpx). Left as exercise for users with API keys.
    raise NotImplementedError(
        "Set RLR_USE_LIVE_API=1 and implement real HTTP calls. "
        "See https://api.groq.com/openai/v1/chat/completions"
    )


async def call_with_resilience(prompt: str) -> str:
    r = router()
    # Seed caps so the lib knows the quota windows
    await r.seed_caps()

    for provider, model in [
        ("groq", "llama-3.3-70b-versatile"),
        ("cerebras", "qwen-3-235b-a22b-instruct-2507"),
    ]:
        decision = await r.guard(
            provider=provider, model=model,
            estimated_input_tokens=len(prompt) // 4,
            estimated_output_tokens=200,
        )
        if not decision.allow:
            print(f"  skip {provider}/{model}: {decision.reason} (ttl={decision.ttl_s}s)")
            continue

        result = await call_llm(provider, model, prompt)
        success = result["status_code"] == 200 and result["text"]
        await r.record_outcome(
            provider=provider, model=model,
            success=success,
            status_code=result["status_code"],
            error_message=result["body"],
            retry_after_seconds=result["retry_after"],
            tokens_in=result["tokens_in"],
            tokens_out=result["tokens_out"],
        )
        if success:
            return result["text"]
        print(f"  {provider}/{model} failed: {result['status_code']} {result['body']}")
    raise RuntimeError("All providers failed")


async def main() -> None:
    print("First call — Groq exhausted, escalates to Cerebras:")
    out = await call_with_resilience("Say hi.")
    print(f"  RESULT: {out!r}")
    print()
    print("Second call — same router instance remembers Groq is exhausted:")
    out = await call_with_resilience("Say hi again.")
    print(f"  RESULT: {out!r}")


if __name__ == "__main__":
    asyncio.run(main())
