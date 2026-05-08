# OpenAI SDK starter

Use the official `openai` AsyncOpenAI client (or any OpenAI-compatible
endpoint) with the resilience layer in front. ~30 lines of integration
code.

```bash
pip install resilient-llm-router openai
export OPENAI_API_KEY=...
# Optional fallbacks:
export GROQ_API_KEY=...
export CEREBRAS_API_KEY=...
python failover.py
```

## Pattern

```python
R = router()

decision = await R.guard(provider="groq", model="llama-3.3-70b-versatile", ...)
if not decision.allow:
    # try next provider
    continue

try:
    resp = await client.chat.completions.create(...)
except APIStatusError as e:
    await R.record_outcome(
        provider=..., model=...,
        success=False,
        status_code=e.status_code,
        error_message=str(e.body),
        response_headers=dict(e.response.headers),
    )
else:
    await R.record_outcome(
        provider=..., model=...,
        success=True,
        tokens_in=resp.usage.prompt_tokens,
        tokens_out=resp.usage.completion_tokens,
    )
```

That's it. The router does NOT wrap the SDK; you call the SDK normally
and feed metadata back. This means:

- Your existing telemetry, retries, and structured-output handling
  continue to work.
- You can keep using the SDK's streaming, function-calling, and other
  features without modification.
- The lib only cares about the post-call status_code + headers + body.

## State persistence

This starter uses the in-memory backend, which resets on process
restart. For persistent state across restarts, swap to SQLite:

```python
from resilient_llm_router.sqlite_state import SqliteState

state = SqliteState("./resilience.db")
await state.init()
R = router(state=state)
```

For multi-host deployments, use `PostgresState`. See the FastAPI
starter for a complete persistent setup.
