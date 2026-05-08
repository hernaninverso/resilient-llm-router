# How multi-provider LLM routers silently fail

*A diagnosis of a bug that lives in LiteLLM, ClawRouter, OmniRoute, and
probably the homegrown router you wrote last quarter.*

---

## The 3 a.m. page that started this

Last week a free-tier LLM provider hit its monthly token cap at 03:14
UTC. My homegrown router — modeled on the patterns I'd seen in LiteLLM
and ClawRouter — treated the resulting `429` as a transient rate limit
and retried every 60 seconds for the next 5 hours before I noticed. By
the time I rolled out a workaround, the router had wasted **312 round
trips** on a provider that wasn't going to respond until the calendar
flipped to next month.

No exception was raised. No alert fired. The router was doing exactly
what its code said: receive a `429`, wait 60 seconds, try again. Forever.

This is the bug. It's invisible because it never errors out — it just
silently torches your free quota and your CPU/network for hours.

---

## The shape of the bug

Every multi-provider router I've read makes the same modeling mistake:
they have **one** state for upstream health. Call it `unhealthy_until`.
When a provider returns a `429`, the router sets
`unhealthy_until = now + 60s` and moves on. After 60 seconds, the
provider is "healthy" again — meaning the router will try it.

That works perfectly for the case the design assumed: a transient
per-minute rate limit. It is *catastrophically* wrong for a monthly
quota cap, because:

```
t=0       Provider X returns 429 (body: "monthly_quota_exhausted")
t=0       Router: unhealthy_until = t+60s
t=60      Router: X is healthy → call X → 429 again
t=60      Router: unhealthy_until = t+120s
t=120     Router: X is healthy → call X → 429 again
... (1440 more times in 24h, all fail) ...
t=86401   Period rolls over, X actually works
```

That's **1440 wasted round trips per day** until the provider's billing
period rolls over. If you have multiple providers with different cap
windows, you can have several of them stuck in this state at once.

I wrote a tiny reproduction so the picture is concrete:

```
  ┌─ 24h of traffic, 1 call/min ───────────────────────────────┐
  single-state wasted    | ████████████████████████████████████ 1440/1440
  3-state skipped Groq   | ········································ 1441/1440
  3-state Cerebras OK    | ▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓ 1441/1440
  └──────────────────────────────────────────────────────────────┘
```

---

## Why does every router get this wrong?

Because the HTTP signal is the same: status code `429`. Distinguishing
*rate-limit* from *quota* requires reading the response **body** (and
sometimes the headers) and pattern-matching against keywords like
"monthly quota exhausted", "daily limit reached", "billing cap", "out
of credits". I went and re-read the source of the three biggest
open-source routers in this space:

- **LiteLLM** (`BerriAI/litellm`, ~25k ⭐) — single retry-after window,
  no quota distinction.
- **ClawRouter** (`BlockRunAI/ClawRouter`) — same.
- **OmniRoute** (`diegosouzapw/OmniRoute`) — same.

All three handle `429` with a single TTL. They all have the bug.

I have no theory of malice; I think the bug exists because the rate
limit case is common and the quota case is rare-but-painful, and "one
state suffices" is the reasonable first design.

---

## Three states, not one

The fix is to track three orthogonal states per `(provider, model,
credential_alias)`:

1. **`rate_limit_state`** — short-lived TTL from `Retry-After` headers.
   Default 60s, capped at 1h.
2. **`quota_state`** — long-period (`daily` or `monthly`) consumption
   counter. `exhausted=True` is only set when the response **body**
   explicitly mentions a long-period cap. The TTL is the time until
   the period rolls over (up to ~30 days for `monthly`).
3. **`circuit_state`** — closed/open/half_open from 5xx and timeout
   streaks. Independent of the other two — a provider can be healthy
   on rate/quota but flaky on the network path.

The decision logic in routing-guard becomes:

```
if circuit_open(retry_at > now):    skip (transient, will retry)
if circuit_open(retry_at is None):  skip (auth / hard-disable, manual reset)
if rate_limit_active:               skip (60s-1h)
if quota_exhausted:                 skip (until period_end)
if quota_near_cap:                  skip (until period_end)
otherwise:                          allow
```

The total amount of code is ~50 lines once you stop conflating things.

---

## Two HIGH bugs the audit caught in my own first draft

Before publishing the library I ran the implementation through Codex
GPT-5 as an adversarial reviewer. It caught two HIGH-severity bugs in
my own code that I would have shipped otherwise:

**HIGH #1.** Auth failures (`401` / `403`) need to open the circuit
*indefinitely* — there's no point retrying a bad API key. My first
draft set `retry_at=None` to mean "never retry", but the guard
function checked `if retry_at and retry_at > now`, which is *falsy*
when `retry_at is None`. Net effect: traffic kept flowing on a key
that had already been rejected. Every call would 401 again.

**HIGH #2.** A race condition in opening the circuit at threshold.
The original code did read-decide-write across two awaits:

```python
streak = (await get_circuit()).error_streak
if streak + 1 >= threshold:
    await upsert(status='open', ...)
else:
    await upsert(status='closed', error_streak=streak+1)
```

Two concurrent failures could both read `streak=2`, both decide
`will_open=False`, both write `status='closed'` with their respective
streak increments. The post-condition: `streak=4 >= threshold=3` but
`status='closed'`. The fix is to do increment + status decision in
one atomic SQL statement (`UPSERT ... DO UPDATE SET status = CASE
WHEN error_streak + 1 >= threshold THEN 'open' ELSE status END`).

Both bugs are now regression-tested. Both are exactly the kind of bug
that single-process tests on a quiet branch never catch.

---

## What this is and isn't

It's a 600-LoC Python library, MIT-licensed, with three backends (in-
memory, SQLite, Postgres), no required dependencies, and 59 tests on
Python 3.11/3.12/3.13. It's *state* — it doesn't make HTTP calls or
wrap an LLM client. You wire `guard()` and `record_outcome()` into your
existing OpenAI/Anthropic/whatever client.

It's not a proxy, not a SaaS, not a SDK rewrite. The stable comparison
is "LiteLLM with one less bug class".

It's alpha. It's been in production at one place (mine) for about a
week. Validation gate over the next 7 days: if at least one developer
tries to integrate it, I'll keep going (pypi publish, more parsers,
PRs to LibreChat / OpenClaw / OmniRoute upstream). If nothing happens,
the code goes back to being internal infra in the project that
originally needed it.

Either way, you now know the bug.

---

## Repo

- Code: `https://github.com/eleata/resilient-llm-router`
- Persistence demo (no deps, no API keys): `python examples/persistence_demo.py`
- Headlines + caps catalog: `caps.toml` (5 providers seeded;
  community PRs welcome)

If you want to see the bug fail in your own router: run that demo
side-by-side with whatever you're using and compare the wasted-call
counts.
