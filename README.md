# resilient-llm-router

> **Your LLM router is wasting 1440 calls per day.** When OpenAI returns 429, your router can't tell if you hit a rate limit (60s) or burned your monthly quota (29 days). LiteLLM, ClawRouter, OmniRoute all conflate these. You retry uselessly until period rolls over. Run `python examples/persistence_demo.py` — see your router waste 1440 calls in 24h, then auto-recover.

```
  ┌─ 24h of traffic, 1 call/min ───────────────────────────────┐
  single-state wasted    | ████████████████████████████████████████████████████████████ 1440/1440
  3-state skipped Groq   | ···························································· 1441/1440
  3-state Cerebras OK    | ▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓ 1441/1440
  └─────────────────────────────────────────────────────────────────┘
```

## Why 3 states

Single-state routers retry 1440 times in 24h when a provider hits monthly
quota. 3-state routers separate `rate_limit` (60s TTL) from `quota`
(period_end TTL) from `circuit` (transient health), so they skip the
exhausted provider for 24h instead of beating it. Code diff: ~50 lines.

```
single-state: t=0 fail, t=60 fail, ... t=86340 fail (1440 wasted), t=86401 OK
3-state:      t=0 fail (quota detected) → escalate, t=60 use Y, ... t=86401 X auto-restored
```

## Install

```bash
# Phase 0 (alpha) — install from source
pip install git+https://github.com/eleata/resilient-llm-router.git

# Phase 1 (post-validation) — pypi
# pip install resilient-llm-router
```

## Use

```python
from resilient_llm_router import router

r = router()             # in-memory backend
await r.seed_caps()      # explicit: load 5 providers from packaged caps.toml

# Pre-call
decision = await r.guard(
    provider="groq", model="llama-3.3-70b-versatile",
    estimated_input_tokens=500, estimated_output_tokens=200,
)
if not decision.allow:
    # decision.reason: "rate_limited:api_429" | "quota_exhausted:monthly:tokens" | "circuit_open"
    # decision.ttl_s: seconds until retry is sensible
    # decision.skip_kind: "rate_limit" | "quota" | "circuit"
    raise SkipProvider(decision.reason)

# ... call your provider client here ...

# Post-call
await r.record_outcome(
    provider="groq", model="llama-3.3-70b-versatile",
    success=success,
    status_code=resp.status_code,
    error_message=resp.text if not success else None,
    retry_after_seconds=int(resp.headers.get("retry-after") or 0) or None,
    response_headers=dict(resp.headers),  # auto-detect Groq/OpenAI/Anthropic/IETF
    tokens_in=usage.prompt_tokens, tokens_out=usage.completion_tokens,
)
```

If you forward `response_headers` to `record_outcome()`, the lib parses
provider rate-limit headers (`x-ratelimit-*`, `anthropic-ratelimit-*`,
`RateLimit-*`, `Retry-After`) and sets a soft rate-limit block when
your remaining capacity drops below 5%. This means even providers not
in `caps.toml` get accurate routing — and you stop getting 429s before
they happen.

> **Privacy note:** `error_message` is stored verbatim in `last_error` for
> diagnostics. Provider error bodies sometimes contain prompt fragments,
> request IDs, or partial keys. If your prompts include PII, redact
> `error_message` before passing it. A configurable `store_error_body=False`
> mode is on the Phase 1 roadmap.

The router never blocks on I/O — the default backend is in-memory dict.
For single-host production with persistence across restarts, use the
SQLite backend (requires `pip install resilient-llm-router[sqlite]`):

```python
from resilient_llm_router import router
from resilient_llm_router.sqlite_state import SqliteState

state = SqliteState("./resilience.db")
await state.init()
r = router(state=state)
# ... use r ...
await state.close()  # on shutdown
```

For multi-host deployments, a Postgres backend lands in Phase 1.

## How it differs from LiteLLM, ClawRouter, OmniRoute

| | LiteLLM | ClawRouter | OmniRoute | resilient-llm-router |
|---|---|---|---|---|
| Failover between providers | ✅ | ✅ | ✅ | ✅ |
| Rate-limit handling | retry+backoff | retry+backoff | retry+backoff | TTL from `Retry-After` |
| Quota tracking | ❌ | ❌ | ❌ | persistent, period-aware |
| Circuit breaker | basic | basic | basic | stateful FSM (closed/open/half_open) |
| Distinguishes 429-rate from 429-quota | ❌ | ❌ | ❌ | ✅ |

The first 3 conflate 429-rate-limit with 429-quota-exhausted. That's the bug.

## FAQ

**Q: How is this different from LiteLLM?**
LiteLLM has retry + simple fallback. We have stateful failover that
distinguishes rate-limit from quota-exhausted from circuit. Run
`persistence_demo.py` to see the difference visually.

**Q: Is this overkill for 1-2 providers?**
Yes. This shines when you route 3+ providers with mixed free/paid tiers.
For single-provider stacks, use plain retries with exponential backoff.

**Q: What if my provider isn't in `caps.toml`?**
Open a PR. The catalog is community-maintained. Auto-detect via response
headers (Retry-After, x-ratelimit-*) covers most cases.

**Q: Production-ready?**
Alpha. Used in production at one place (the author's). No SLAs. See
[MAINTENANCE.md](./MAINTENANCE.md) for support model.

**Q: Does this make calls or wrap a client?**
Neither. It's pure state — `guard()` returns a Decision, `record_outcome()`
mutates state. You wire it into your existing client. See
[examples/openai_failover.py](./examples/openai_failover.py).

**Q: Why "resilient" not "free" in the name?**
The lib doesn't care if your providers are free or paid. It cares about
distinguishing failure modes. Free-tier orchestration is one common use
case but not the only one.

## Status

- ✅ MVP: 3 orthogonal states (rate-limit / quota / circuit)
- ✅ Two backends: in-memory (default) + SQLite (persistent, multi-process safe)
- ✅ 5 providers seeded in `caps.toml` (Groq, Cerebras, Gemini, NVIDIA, Mistral)
- ✅ 40/40 tests pass on Python 3.11 / 3.12 / 3.13
- ✅ Codex GPT-5 security audit applied: 2 HIGH + 6 MED bugs fixed pre-launch
- 🔜 Phase 1 (post-validation): pypi publish, Postgres backend, probe daemon,
  header auto-detect, integrations with LiteLLM / LibreChat / OpenClaw

## Maintenance

See [MAINTENANCE.md](./MAINTENANCE.md). TL;DR: alpha, MIT, archived after
60 days inactivity. Security: hernan@inverso.cloud.

## License

MIT. See [LICENSE](./LICENSE).

## Acknowledgements

The 3-state pattern was first shipped in production inside a private
inference gateway, then extracted here as a standalone library after a
9-round consensus review by 5 independent LLM advisors. Caps catalog
cross-references
[cheahjs/free-llm-api-resources](https://github.com/cheahjs/free-llm-api-resources).
