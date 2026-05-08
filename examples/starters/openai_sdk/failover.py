"""
OpenAI SDK starter — drop the resilience layer between your existing
client and the network. Same SDK calls, plus stateful failover.

Run:
    pip install resilient-llm-router openai
    export OPENAI_API_KEY=...
    export GROQ_API_KEY=...                # optional fallback
    python failover.py

The pattern: keep using `openai.AsyncOpenAI`, but ask the router
whether each (provider, model) is healthy first, and feed the response
metadata back so the lib learns.
"""

from __future__ import annotations

import asyncio
import os

from openai import APIStatusError, AsyncOpenAI

from resilient_llm_router import router

# Each entry is (provider_id, model, AsyncOpenAI client).
CLIENTS: list[tuple[str, str, AsyncOpenAI]] = []
if os.getenv("OPENAI_API_KEY"):
    CLIENTS.append(("openai", "gpt-4o-mini", AsyncOpenAI()))
if os.getenv("GROQ_API_KEY"):
    CLIENTS.append((
        "groq", "llama-3.3-70b-versatile",
        AsyncOpenAI(api_key=os.environ["GROQ_API_KEY"],
                    base_url="https://api.groq.com/openai/v1"),
    ))
if os.getenv("CEREBRAS_API_KEY"):
    CLIENTS.append((
        "cerebras", "qwen-3-235b-a22b-instruct-2507",
        AsyncOpenAI(api_key=os.environ["CEREBRAS_API_KEY"],
                    base_url="https://api.cerebras.ai/v1"),
    ))

assert CLIENTS, "Set at least one of OPENAI_API_KEY / GROQ_API_KEY / CEREBRAS_API_KEY"

R = router()


async def chat(prompt: str, max_tokens: int = 200) -> str:
    """Try each (provider, model) pair until one succeeds.

    The router decides which to skip; we just iterate and feed back
    success/failure metadata.
    """
    last_err = None
    for provider, model, client in CLIENTS:
        decision = await R.guard(
            provider=provider, model=model,
            estimated_input_tokens=len(prompt) // 4,
            estimated_output_tokens=max_tokens,
        )
        if not decision.allow:
            print(f"  skip {provider}/{model}: {decision.reason}")
            continue

        try:
            resp = await client.chat.completions.create(
                model=model,
                messages=[{"role": "user", "content": prompt}],
                max_tokens=max_tokens,
            )
        except APIStatusError as e:
            await R.record_outcome(
                provider=provider, model=model,
                success=False,
                status_code=e.status_code,
                error_message=str(e.body or e.message)[:500],
                response_headers=dict(e.response.headers) if e.response else None,
            )
            last_err = e
            print(f"  {provider}/{model} failed: {e.status_code} {e.message}")
            continue
        except Exception as e:
            await R.record_outcome(
                provider=provider, model=model,
                success=False, error_message=str(e)[:500],
            )
            last_err = e
            continue

        # Success.
        usage = resp.usage
        await R.record_outcome(
            provider=provider, model=model,
            success=True,
            tokens_in=usage.prompt_tokens, tokens_out=usage.completion_tokens,
            response_headers=dict(resp.response.headers)
                if hasattr(resp, "response") else None,
        )
        return resp.choices[0].message.content or ""

    raise RuntimeError(f"All providers failed; last error: {last_err}")


async def main():
    print("Available providers:", [c[0] for c in CLIENTS])
    print()
    out = await chat("Reply with a single word: hello")
    print(f"Response: {out!r}")
    print()
    print("Try again — same router instance remembers prior outcomes:")
    out = await chat("Reply with a single word: world")
    print(f"Response: {out!r}")


if __name__ == "__main__":
    asyncio.run(main())
