# resilient-llm-router

A small Python library that tracks three orthogonal states per
`(provider, model, credential)` for multi-provider LLM routing:
**rate-limit**, **quota**, and **circuit health**. The router decides
which providers to skip *before* the call, and updates state from the
response after.

It's a state machine, not a proxy. You keep using your existing
OpenAI/Anthropic/etc. client; the router answers "should I call this
provider right now?" and "what should I learn from the response?".

## Install

```bash
# Source install (alpha; no PyPI release yet)
pip install git+https://github.com/hernaninverso/resilient-llm-router.git

# Optional backends
pip install 'resilient-llm-router[sqlite]   @ git+...'  # single-host persistent
pip install 'resilient-llm-router[postgres] @ git+...'  # multi-host
```

Zero required dependencies (stdlib only). The SQLite and Postgres
backends are opt-in.

## Use

```python
from resilient_llm_router import router

r = router()             # in-memory backend
await r.seed_caps()      # load 5-provider catalog from packaged caps.toml

# Pre-call: should we try this candidate?
decision = await r.guard(
    provider="groq", model="llama-3.3-70b-versatile",
    estimated_input_tokens=500, estimated_output_tokens=200,
)
if not decision.allow:
    # decision.reason / decision.ttl_s / decision.skip_kind tell you why
    raise SkipProvider(decision.reason)

# ... call your provider client here ...

# Post-call: feed the result back
await r.record_outcome(
    provider="groq", model="llama-3.3-70b-versatile",
    success=success,
    status_code=resp.status_code,
    error_message=resp.text if not success else None,
    retry_after_seconds=int(resp.headers.get("retry-after") or 0) or None,
    response_headers=dict(resp.headers),  # optional, enables header auto-detect
    tokens_in=usage.prompt_tokens, tokens_out=usage.completion_tokens,
)
```

The default in-memory backend does not perform I/O. For persistence
across restarts use `SqliteState`; for multi-host deployments use
`PostgresState`.

> **Privacy note.** When `store_error_body=True` (the default), the
> truncated provider error body is stored in `last_error` for diagnostics.
> Provider errors sometimes echo prompt fragments, request IDs, or partial
> keys back. If your prompts may contain PII, set `Router(store_error_body=False)`
> to keep only the HTTP status class.

## Why three states

When an LLM provider returns HTTP 429, the call site can't always tell
whether it's:

- a transient **per-minute rate limit** (retry in seconds), or
- a **monthly/daily quota** that has been exhausted (retry only after
  the period rolls over, possibly weeks away).

The two cases need very different cooldown TTLs. A single
`unhealthy_until` field — common in routers that do generic circuit
breaking — picks one TTL and applies it to both. Under the wrong
choice, a quota-exhausted provider may be retried repeatedly until
the quota window resets, or a transient rate limit triggers an
unnecessary multi-hour fallback.

One approach is to classify 429 responses using provider headers and
explicit quota-related body text (`"monthly quota"`, `"daily limit"`,
`"out of credits"`, …), then store quota cooldowns separately from
short rate-limit cooldowns.

A reproduction lives in `examples/persistence_demo.py`. It runs
without network calls or API keys and prints a side-by-side ASCII
chart of single-state vs. three-state behavior over a simulated 24h
window with a 60s retry cadence.

## How this compares to other LLM routers

At the versions reviewed for this README, these three projects
handled 429 cooldowns with a single TTL-style mechanism, which is
the failure mode this library is designed to address:

- [LiteLLM](https://github.com/BerriAI/litellm) — `cooldown_time` is a
  configurable single TTL applied to any deployment failure that exceeds
  `allowed_fails`. Operators can set it per deployment, but the default
  is generic and the body of the 429 isn't inspected.
- [ClawRouter](https://github.com/BlockRunAI/ClawRouter) — categorizes
  HTTP 403 with quota-keyword body as `quota_exceeded`, but every HTTP
  429 is `rate_limited` with a hardcoded 60s cooldown
  (`RATE_LIMIT_COOLDOWN_MS`). Several providers I tested while developing
  this library return 429 — not 403 — for some long-period quota
  failures, so checking only 403 bodies misses those cases.
- [OmniRoute](https://github.com/diegosouzapw/OmniRoute) — classic
  `failureThreshold` + `resetTimeout` circuit breaker; doesn't distinguish
  failure modes by body. The OmniRoute issue tracker has independent
  reports of the same failure mode
  ([#1767](https://github.com/diegosouzapw/OmniRoute/issues/1767),
  [#1768](https://github.com/diegosouzapw/OmniRoute/issues/1768),
  [#1804](https://github.com/diegosouzapw/OmniRoute/issues/1804) by
  @matteoantoci, all closed) describing 429-from-quota looping the
  same way; useful external evidence that this isn't a one-off.

This library focuses on one narrower design choice: persisting quota
windows separately from short rate-limit windows. It does not compete
on routing strategy, model registry, caching, billing, or transport
layer — those are non-goals here.

## Backends

- `MemoryState` (default) — in-process dict. Resets on restart. Fine
  for development and single-process applications.
- `SqliteState` — single-host persistent. WAL mode, atomic state
  transitions via single-statement UPSERT. `pip install ...[sqlite]`.
- `PostgresState` — multi-host. Same atomicity contract via single-DML
  UPSERT serialized on the row's primary key.
  `pip install ...[postgres]`.

For a complete persistent example see
[examples/starters/fastapi_middleware/](./examples/starters/fastapi_middleware/).

## Optional probe daemon

Most apps don't need this. Regular traffic acts as the probe: when
`retry_at` passes, the next real call closes or reopens the circuit.
For low-traffic apps where a single failure can park a provider open
longer than necessary, `ProbeDaemon` runs on a jittered interval and
calls a user-provided probe function:

```python
from resilient_llm_router.probes import ProbeDaemon

async def my_probe(provider, model):
    try:
        # cheapest possible call to that provider
        ...
        return True, None
    except Exception as e:
        return False, str(e)

daemon = ProbeDaemon(r, probe_fn=my_probe, interval_s=30)
await daemon.start()
# ... your application runs ...
await daemon.stop()
```

The daemon caps parallel probes (default 4) and applies exponential
backoff on consecutive failures.

## Auto-detect rate-limit headers

If you forward `response_headers` to `record_outcome()`, the library
parses `x-ratelimit-*` (Groq/OpenAI), `anthropic-ratelimit-*`, the
[IETF draft](https://datatracker.ietf.org/doc/draft-ietf-httpapi-ratelimit-headers/)
`RateLimit-*`, and `Retry-After`. When remaining capacity drops below
5%, a soft block is set so the next `guard()` call skips that
candidate before a 429 happens.

## External validation

The bug class this library addresses — circuit breakers conflating
short-period rate-limit 429s with long-period quota-exhausted 429s —
has been reported and confirmed in independent multi-provider routers:

- **SmarterRouter** —
  [issue #7](https://github.com/peva3/SmarterRouter/issues/7) (closed
  2026-05-10). The owner shipped an inline fix that mirrors the
  disambiguation pattern used here: response-body keyword detection
  for `quota exceeded|out of credits|monthly limit`, plus a two-tier
  circuit-breaker timeout (60s for rate-limit, 1h for quota,
  configurable via `ROUTER_BACKEND_CIRCUIT_BREAKER_QUOTA_RESET_TIMEOUT`).
- **OmniRoute** — issues
  [#1767](https://github.com/cline/cline/issues/1767),
  [#1768](https://github.com/cline/cline/issues/1768),
  [#1804](https://github.com/cline/cline/issues/1804) (all closed).
  Independent reproduction of the same loop: "429 'subscription quota
  exceeded' retried every 3-5s indefinitely".

Both projects fixed the issue inline rather than depending on this
library, which is the predictable choice (one less dependency). The
value of `resilient-llm-router` is for projects that prefer
delegating the routing-guard to a small standalone component, or that
need composite key state across `(provider, model, credential_alias)`
with persistence across restarts. If you only need the body-keyword
disambiguation, an inline fix in your own router is fine — the pattern
matters more than the package.

## Status

- 3 states (rate-limit / quota / circuit) with composite key
  `(provider, model, credential_alias)`
- Three backends: in-memory, SQLite, Postgres
- 5 providers in the seeded catalog: Groq, Cerebras, Gemini AI Studio,
  NVIDIA NIM, Mistral La Plateforme
- 59 tests on Python 3.11 / 3.12 / 3.13 (CI)
- Optional probe daemon
- Auto-detect of rate-limit response headers (4 dialects)

This is alpha software. The API may change before 1.0. See
[MAINTENANCE.md](./MAINTENANCE.md) for the support model and
[CHANGELOG.md](./CHANGELOG.md) for what has changed.

## Caveats

- The quota-keyword regex is best-effort. New providers may use
  wording that isn't matched yet — open a PR with the new pattern.
- `MemoryState` is single-process. Multi-process deployments must use
  the SQLite or Postgres backend.
- `caps.toml` reflects observed limits at the time of last update;
  trust `Retry-After` headers and `record_outcome()` over the catalog
  when both signals are available.

## More

- [examples/persistence_demo.py](./examples/persistence_demo.py) —
  the side-by-side reproduction, no API keys needed
- [examples/starters/](./examples/starters/) — FastAPI service +
  OpenAI SDK + Anthropic SDK integration starters
- [docs/essay-multi-provider-llm-routers-silently-fail.md](./docs/essay-multi-provider-llm-routers-silently-fail.md)
  — long-form discussion of the failure mode
- [CONTRIBUTING.md](./CONTRIBUTING.md), [SECURITY.md](./SECURITY.md),
  [MAINTENANCE.md](./MAINTENANCE.md), [CHANGELOG.md](./CHANGELOG.md)

## License

MIT. See [LICENSE](./LICENSE).
