"""
Anthropic SDK starter.

Run:
    pip install resilient-llm-router anthropic
    export ANTHROPIC_API_KEY=...
    python failover.py

Anthropic returns rate-limit info in `anthropic-ratelimit-*-{limit,
remaining,reset}` headers, which the lib's parser recognizes.
A 429 with body containing "monthly_quota" or similar marks the
quota_state for that period only.
"""

from __future__ import annotations

import asyncio
import os

from anthropic import APIStatusError, AsyncAnthropic

from resilient_llm_router import router

assert os.getenv("ANTHROPIC_API_KEY"), "Set ANTHROPIC_API_KEY"

CLIENT = AsyncAnthropic()
PROVIDER = "anthropic"
MODELS = ["claude-haiku-4-5-20251001", "claude-sonnet-4-6-20250514"]

R = router()


async def chat(prompt: str, max_tokens: int = 200) -> str:
    """Try Haiku first (cheap+fast); fall back to Sonnet on failure."""
    last_err = None
    for model in MODELS:
        decision = await R.guard(
            provider=PROVIDER, model=model,
            estimated_input_tokens=len(prompt) // 4,
            estimated_output_tokens=max_tokens,
        )
        if not decision.allow:
            print(f"  skip {PROVIDER}/{model}: {decision.reason}")
            continue

        try:
            resp = await CLIENT.messages.create(
                model=model,
                max_tokens=max_tokens,
                messages=[{"role": "user", "content": prompt}],
            )
        except APIStatusError as e:
            # Anthropic SDK preserves response headers on the exception.
            headers = dict(e.response.headers) if e.response else None
            await R.record_outcome(
                provider=PROVIDER, model=model,
                success=False,
                status_code=e.status_code,
                error_message=str(e.body or e.message)[:500],
                response_headers=headers,
            )
            last_err = e
            print(f"  {PROVIDER}/{model} failed: {e.status_code}")
            continue
        except Exception as e:
            await R.record_outcome(
                provider=PROVIDER, model=model,
                success=False, error_message=str(e)[:500],
            )
            last_err = e
            continue

        # Anthropic returns usage on the message; headers are on the
        # underlying httpx response if you used .with_raw_response(),
        # but the basic SDK strips them. We feed back what we have.
        await R.record_outcome(
            provider=PROVIDER, model=model,
            success=True,
            tokens_in=resp.usage.input_tokens,
            tokens_out=resp.usage.output_tokens,
        )
        # Concatenate text blocks (Anthropic returns content as a list).
        return "".join(
            block.text for block in resp.content if hasattr(block, "text")
        )

    raise RuntimeError(f"All Anthropic models failed; last error: {last_err}")


async def main():
    out = await chat("Reply with a single word: hello")
    print(f"Response: {out!r}")


if __name__ == "__main__":
    asyncio.run(main())
