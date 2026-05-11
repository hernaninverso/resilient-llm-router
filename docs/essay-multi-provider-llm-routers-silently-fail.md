# How multi-provider LLM routers silently fail

A failure mode common to several Python LLM routers: a 429 caused by an
exhausted long-period quota is treated identically to a 429 caused by a
transient per-minute rate limit. The cooldown TTL ends up applied to
both, and one of the two cases is wrong by orders of magnitude.

This essay describes the failure mode in concrete terms and outlines the
small fix.

---

## The shape of the failure

Most LLM routers track a single "this provider is unhealthy until X"
field per deployment. When a request fails, the router sets `X = now +
cooldown`, and `is_call_allowed()` returns `False` until then.

That works perfectly for a transient per-minute rate limit, where
"cooldown" is correctly measured in seconds. It works very badly for a
monthly quota cap, where the provider only resumes serving requests
when its billing period rolls over — possibly weeks away.

A trace, with `cooldown = 60s`, against a provider that exhausted its
monthly token budget at `t=0`:

```
t=0       Provider returns 429 (body: "monthly quota exhausted")
          Router sets unhealthy_until = t+60s
t=60      Router's is_call_allowed() → True → call → 429 again
          Router sets unhealthy_until = t+120s
t=120     ... same cycle ...
... (1440 more retries in 24h, all fail) ...
t=86400   Period rolls over, provider works
```

That's roughly 1440 wasted round trips per day per provider, until the
billing period ends. No exception is raised — the router believes it
is working as designed.

---

## How current routers handle this

I read the routing layers of three projects in the space at the time
of writing. Specific code references below; behavior may change.

**LiteLLM** (`BerriAI/litellm`). The `Router` class exposes
`cooldown_time` (single TTL) and `allowed_fails` (count). When a
deployment exceeds `allowed_fails`, it goes into the `CooldownCache`
for `cooldown_time`. Operators can configure both per deployment, but
the body of the failure isn't inspected. A 429 caused by a quota cap
gets the same TTL as a 429 caused by RPM throttling.

**ClawRouter** (`BlockRunAI/ClawRouter`). The `categorizeError` function
in `proxy.ts` classifies failures. For HTTP 403, the body is matched
against `/plan.*limit|quota.*exceeded|subscription|allowance/i` and, on
a hit, returns `quota_exceeded`. For HTTP 429, the function returns
`rate_limited` regardless of body. The cooldown for `rate_limited` is
`RATE_LIMIT_COOLDOWN_MS = 60_000` — a hardcoded 60 seconds. Several
providers I tested while developing this library return 429 (not 403)
for some long-period quota failures, so the quota-exceeded branch
never fires for those.

**OmniRoute** (`diegosouzapw/OmniRoute`). A textbook circuit breaker
FSM in `circuitBreaker.ts`: `failureThreshold` (count) and
`resetTimeout` (single TTL). Custom `isFailure(error)` callback is
allowed, but the default treats any exception equally. The OmniRoute
issue tracker has independent reports of the same failure mode —
`#1767`, `#1768`, `#1804` by `@matteoantoci`, all closed — describing
429-from-quota looping the way I observed and proposing fixes that
classify failures by HTTP code and body. As of the `accountFallback.ts`
on `main` at the time of writing, `PROVIDER_FAILURE_ERROR_CODES`
still excluded 429.

None of these is a defect of negligence. The failure mode requires
parsing the response *body* on a status code most projects map to a
single category. The fix is small but easy to miss.

---

## Three states, not one

The fix is to track three orthogonal pieces of state per
`(provider, model, credential_alias)`:

1. `rate_limit_state` — short-lived TTL from `Retry-After` headers,
   capped at 1 hour by default. Per-dimension (RPM/TPM/RPD).
2. `quota_state` — long-period (`daily` or `monthly`) consumption.
   `exhausted=True` is set only when the response body matches a known
   quota keyword. The TTL is the time until the period rolls over.
3. `circuit_state` — closed/open/half-open from generic 5xx and
   timeout streaks. Independent of the other two: a provider can be
   healthy on rate/quota but flaky on the network path, or vice
   versa.

Pre-call, the routing decision becomes:

```
if circuit_open(retry_at > now):    skip until retry_at
if circuit_open(retry_at is None):  skip indefinitely (auth failure)
if rate_limit_active:               skip 60s–1h
if quota_exhausted:                 skip until period_end
if quota_near_cap:                  skip until period_end
otherwise:                          allow
```

Post-call, the failure dispatch becomes:

```
status 429 + body matches quota keyword:    update quota_state
status 429 + Retry-After (no quota body):   update rate_limit_state
status 401 / 403 (auth):                     open circuit indefinitely
status 5xx / timeout (transient):            increment circuit error_streak
status 200:                                  bump quota counters; close circuit
```

The state contracts are simple enough that in-memory, SQLite, and
Postgres backends share the same Protocol. The implementation is small
relative to the failure mode it addresses; the difficulty is mostly in
the failure-classification regex and in keeping the increment + status
decision atomic under concurrent failures.

---

## Two bugs the adversarial review caught in my own first draft

Before publishing the implementation I ran it through an adversarial
review. Two HIGH-severity bugs were caught that I would have shipped
otherwise.

**Auth circuit not respected.** A 401 / 403 should keep the circuit
open indefinitely — there's no point retrying a rejected API key. My
first draft set `retry_at=None` to mean "never retry", but the guard
function checked `if retry_at and retry_at > now`, which is *falsy*
when `retry_at is None`. Net effect: traffic kept flowing on a key the
provider had already rejected. Every call would re-fail with the same
401.

**Race in circuit opening.** The original code did read-decide-write
across two awaits:

```python
streak = (await get_circuit()).error_streak
if streak + 1 >= threshold:
    await upsert(status='open', ...)
else:
    await upsert(status='closed', error_streak=streak+1)
```

Two concurrent failures could both read `streak=2`, both decide
`will_open=False`, and both write `status='closed'` with their
respective increments. The post-condition: `streak=4 >= threshold=3`
but `status='closed'`. The fix is to do increment + status decision in
one atomic SQL statement:

```sql
UPDATE circuits SET
  error_streak = error_streak + 1,
  status = CASE
      WHEN error_streak + 1 >= ? THEN 'open'
      ELSE status
  END
WHERE ...
```

Both bugs now have regression tests. Both are exactly the kind of bug
single-process tests on a quiet branch don't catch.

---

## What this is and isn't

It's a small Python library, MIT-licensed, with three backends
(in-memory, SQLite, Postgres) and zero required runtime dependencies.
It does state — it doesn't make HTTP calls or wrap a client. You use
your existing OpenAI/Anthropic/etc. SDK and call `guard()` before each
request and `record_outcome()` after.

It is alpha. It does what it says, and the failure mode it addresses
is real, but I would not bet a production system on a one-week-old
library written by one person. The point of writing this essay
alongside the code is so that even if this particular implementation
goes nowhere, the pattern is documented and someone else's router can
adopt it.

---

## Repo

- Code: <https://github.com/hernaninverso/resilient-llm-router>
- Persistence demo (no deps, no API keys): `python examples/persistence_demo.py`
- Caps catalog (5 providers seeded): `src/resilient_llm_router/caps.toml`

If you maintain or use a router that has the failure mode described
here, I'd be glad to compare notes.
