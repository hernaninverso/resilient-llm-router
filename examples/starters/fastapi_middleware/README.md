# FastAPI starter

Drop-in `/chat` endpoint that routes between Groq, Cerebras, and
Gemini (extensible). State persists in `./resilience.db` so an
exhausted provider stays skipped after a process restart.

```bash
pip install 'resilient-llm-router[sqlite]' fastapi uvicorn httpx

# Set whichever providers you have keys for. The rest are auto-skipped
# at the routing_guard step (no wasted calls on missing creds).
export GROQ_API_KEY=...
export CEREBRAS_API_KEY=...
export GEMINI_API_KEY=...

uvicorn app:app --reload
```

## Try it

```bash
# Ask a question; first available provider wins.
curl -X POST http://localhost:8000/chat \
     -H "Content-Type: application/json" \
     -d '{"prompt": "say hi"}'

# Inspect routing state.
curl http://localhost:8000/state
```

## What's resilient about this

When you call `/chat`:
1. The router asks `guard()` for each provider in order. Skipped
   providers (open circuit, rate-limited, quota exhausted) are passed
   over without calls — that's the bug fix.
2. For the first allowed provider, the FastAPI handler makes the
   HTTP call, then forwards `status_code`, error body, and response
   headers to `record_outcome()`. The lib parses headers
   (`x-ratelimit-*`, `Retry-After`) and updates state.
3. If a provider returns `429` with body containing "monthly quota
   exhausted", `quota_state` is flagged for the matching period
   (daily/monthly inferred from keyword). Next request skips it for
   the rest of the period — no wasted retries.

## Restart safety

Stop the server, restart it. The SQLite state survives. A 401 on
Groq stays "open indefinitely" until you manually reset:

```bash
sqlite3 resilience.db "UPDATE circuits SET status='closed', error_streak=0 \
                       WHERE provider='groq' AND model='llama-3.3-70b-versatile'"
```

## Adding a provider

Append to `PROVIDERS` in `app.py`:

```python
{
    "name": "mistral",
    "model": "mistral-large-latest",
    "url": "https://api.mistral.ai/v1/chat/completions",
    "api_key_env": "MISTRAL_API_KEY",
},
```

If the provider is in `caps.toml` (Mistral is — see the lib's
`src/resilient_llm_router/caps.toml`), `seed_caps()` already loaded
its quotas. Otherwise the `quota_state` row is synthesized lazily on
the first 429 with a quota keyword.
