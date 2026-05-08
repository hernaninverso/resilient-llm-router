"""Tests for the response-header rate-limit auto-detect parser."""

import pytest

from resilient_llm_router import router
from resilient_llm_router.headers import HeaderInsight, parse_headers

pytestmark = pytest.mark.asyncio


# --- parser unit tests ---------------------------------------------------

async def test_parse_empty_headers():
    assert parse_headers(None).is_empty()
    assert parse_headers({}).is_empty()


async def test_parse_groq_dialect():
    h = {
        "x-ratelimit-limit-requests": "1000",
        "x-ratelimit-remaining-requests": "950",
        "x-ratelimit-reset-requests": "120s",
        "x-ratelimit-limit-tokens": "60000",
        "x-ratelimit-remaining-tokens": "30000",
        "x-ratelimit-reset-tokens": "60s",
    }
    i = parse_headers(h)
    assert i.requests_limit == 1000
    assert i.requests_remaining == 950
    assert i.requests_reset_s == 120
    assert i.tokens_limit == 60000
    assert i.tokens_remaining == 30000
    assert i.tokens_reset_s == 60
    assert not i.near_exhaustion  # 950/1000 = 95%


async def test_parse_anthropic_dialect():
    h = {
        "anthropic-ratelimit-requests-limit": "50",
        "anthropic-ratelimit-requests-remaining": "1",
        "anthropic-ratelimit-requests-reset": "2026-12-31T23:59:59Z",
    }
    i = parse_headers(h)
    assert i.requests_limit == 50
    assert i.requests_remaining == 1
    assert i.requests_reset_s is not None
    assert i.near_exhaustion  # 1/50 = 2%


async def test_parse_ietf_draft():
    h = {
        "RateLimit-Limit": "100",
        "RateLimit-Remaining": "5",
        "RateLimit-Reset": "30",
    }
    i = parse_headers(h)
    assert i.requests_limit == 100
    assert i.requests_remaining == 5
    assert i.requests_reset_s == 30
    assert not i.near_exhaustion  # 5/100 = 5%, threshold is <5%


async def test_parse_retry_after_only():
    """Cerebras-style: just Retry-After on 429."""
    i = parse_headers({"retry-after": "120"})
    assert i.retry_after_s == 120
    assert i.requests_limit is None


async def test_parse_retry_after_http_date():
    """Retry-After can also be an HTTP-date."""
    i = parse_headers({
        "retry-after": "Wed, 01 Jan 2099 00:00:00 GMT",
    })
    assert i.retry_after_s is not None
    assert i.retry_after_s > 0


async def test_near_exhaustion_flag_at_lt_5pct():
    h = {
        "x-ratelimit-limit-tokens": "10000",
        "x-ratelimit-remaining-tokens": "400",  # 4%
    }
    assert parse_headers(h).near_exhaustion


async def test_case_insensitive_lookup():
    h = {"X-RateLimit-Limit-Requests": "100", "X-RATELIMIT-REMAINING-REQUESTS": "10"}
    i = parse_headers(h)
    assert i.requests_limit == 100
    assert i.requests_remaining == 10


# --- integration: record_outcome consumes headers ------------------------

async def test_near_exhaustion_sets_soft_block_on_success():
    """A successful call whose response headers say <5% remaining should
    still set a rate-limit block so the next guard() call skips."""
    r = router()
    headers = {
        "x-ratelimit-limit-requests": "1000",
        "x-ratelimit-remaining-requests": "10",  # 1% — near exhaustion
        "x-ratelimit-reset-requests": "60s",
    }
    await r.record_outcome(
        provider="groq", model="llama-3.3-70b-versatile",
        success=True, tokens_in=10, tokens_out=10,
        response_headers=headers,
    )
    d = await r.guard(provider="groq", model="llama-3.3-70b-versatile")
    assert not d.allow
    assert "rate_limited" in d.reason
    assert "header_near_exhaustion" in d.reason


async def test_healthy_headers_do_not_block():
    """Plenty of capacity remaining → no soft block, allow continues."""
    r = router()
    headers = {
        "x-ratelimit-limit-requests": "1000",
        "x-ratelimit-remaining-requests": "950",
        "x-ratelimit-reset-requests": "60s",
    }
    await r.record_outcome(
        provider="groq", model="llama-3.3-70b-versatile",
        success=True, tokens_in=10, tokens_out=10,
        response_headers=headers,
    )
    d = await r.guard(provider="groq", model="llama-3.3-70b-versatile")
    assert d.allow


async def test_retry_after_in_headers_overrides_arg():
    """When response_headers carry Retry-After, it wins."""
    r = router()
    await r.record_outcome(
        provider="groq", model="llama-3.3-70b-versatile",
        success=False, status_code=429,
        error_message="too many",
        retry_after_seconds=None,
        response_headers={"retry-after": "300"},
    )
    blocks = await r.state.get_rate_limit_blocks(
        "groq", "llama-3.3-70b-versatile", "default",
    )
    assert blocks
    # 300s rate-limit block (capped at 3600 by default)
    from datetime import UTC, datetime
    actual = (blocks[0]["blocked_until"] - datetime.now(UTC)).total_seconds()
    assert 250 < actual <= 310
