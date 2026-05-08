# Anthropic SDK starter

Use the official `anthropic` AsyncAnthropic client with resilience.
Routes between Haiku and Sonnet (cheap-first, escalate on failure).

```bash
pip install resilient-llm-router anthropic
export ANTHROPIC_API_KEY=...
python failover.py
```

## Anthropic-specific notes

The lib's header parser recognizes Anthropic's
`anthropic-ratelimit-*-{limit,remaining,reset}` dialect. If you forward
`response_headers` to `record_outcome()`, near-exhaustion (<5%
remaining) sets a soft block before you'd hit a 429.

## Caveat: getting headers from the SDK

The `anthropic` SDK strips response headers by default on success. To
get them, use `.with_raw_response()`:

```python
raw = CLIENT.messages.with_raw_response.create(...)
message = raw.parse()
headers = dict(raw.http_response.headers)
```

The starter uses the simple path (no headers on success); on errors,
`APIStatusError.response.headers` is available. For high-traffic
production, switch to the raw-response API to forward headers
consistently.

## Why route between models on the same provider

Anthropic charges very different rates for Opus / Sonnet / Haiku.
Routing Haiku-first → Sonnet-fallback gives you:

- Cheaper bulk traffic on Haiku
- Automatic escalation when Haiku is rate-limited
- Per-model circuit state (a Haiku 5xx streak doesn't poison Sonnet)

This is the kind of routing single-state routers get subtly wrong:
a Haiku-specific outage shouldn't open the entire `anthropic`
provider, only `anthropic/claude-haiku-4-5-20251001`. The lib keys
state on `(provider, model, credential_alias)` for exactly this reason.
