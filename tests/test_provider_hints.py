"""
Tests for OmniRoute PR #2133 port into the public resilient-llm-router lib.

Covers:
- pure helper: per-provider defaults + override resolution
- Router.record_outcome integration: use_upstream_429_hints=False discards
  Retry-After and short-circuits quota-keyword classification

Uses the in-memory state backend so no DB is required.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from resilient_llm_router import Router
from resilient_llm_router.provider_hints import (
    default_use_upstream_429_breaker_hints,
    resolve_use_upstream_429_hints,
)


# ---------------------------------------------------------------------------
# Pure helper tests
# ---------------------------------------------------------------------------

def test_direct_cloud_defaults_true():
    for pid in ("openai", "anthropic", "groq", "cerebras", "mistral",
                "gemini", "xai", "deepseek", "sambanova", "fireworks",
                "together", "perplexity", "nvidia"):
        assert default_use_upstream_429_breaker_hints(pid) is True, pid


def test_proxy_defaults_false():
    for pid in ("cliproxyapi", "openrouter", "requesty", "litellm"):
        assert default_use_upstream_429_breaker_hints(pid) is False, pid


def test_self_hosted_defaults_false():
    for pid in ("ollama", "lm-studio", "vllm", "llama-cpp",
                "text-generation-webui", "tgi", "localai"):
        assert default_use_upstream_429_breaker_hints(pid) is False, pid


def test_claude_code_prefix_defaults_false():
    assert default_use_upstream_429_breaker_hints("claude-code-router") is False
    assert default_use_upstream_429_breaker_hints("claude-code-cli") is False


def test_case_insensitive():
    assert default_use_upstream_429_breaker_hints("OpenRouter") is False
    assert default_use_upstream_429_breaker_hints("OLLAMA") is False


def test_unknown_provider_defaults_true():
    assert default_use_upstream_429_breaker_hints("brand_new_provider") is True
    assert default_use_upstream_429_breaker_hints("") is True


def test_resolve_user_override_wins_true():
    # v1 regression: proxy + explicit True override -> True
    assert resolve_use_upstream_429_hints("openrouter", True) is True


def test_resolve_user_override_wins_false():
    assert resolve_use_upstream_429_hints("openai", False) is False


def test_resolve_none_falls_back_to_default():
    assert resolve_use_upstream_429_hints("openai", None) is True
    assert resolve_use_upstream_429_hints("cliproxyapi", None) is False


# ---------------------------------------------------------------------------
# Router integration tests (in-memory state)
# ---------------------------------------------------------------------------

PROVIDER_CLOUD = "openai"
PROVIDER_PROXY = "openrouter"
MODEL = "test-model"


@pytest.mark.asyncio
async def test_cloud_429_with_retry_after_honored():
    """Cloud + default (True) -> Retry-After=300 honored, ttl ~300."""
    r = Router()
    await r.record_outcome(
        provider=PROVIDER_CLOUD, model=MODEL,
        success=False, status_code=429, retry_after_seconds=300,
        error_message="rate limit",
    )
    blocks = await r.state.get_rate_limit_blocks(PROVIDER_CLOUD, MODEL, "default")
    assert len(blocks) >= 1
    ttl = max(int((b["blocked_until"] - datetime.now(UTC)).total_seconds())
              for b in blocks)
    assert 250 < ttl <= 300


@pytest.mark.asyncio
async def test_proxy_429_with_retry_after_ignored():
    """Proxy + default (False) -> Retry-After=3600 discarded, hard fallback 60s."""
    r = Router()
    await r.record_outcome(
        provider=PROVIDER_PROXY, model=MODEL,
        success=False, status_code=429, retry_after_seconds=3600,
        error_message="rate limit",
    )
    blocks = await r.state.get_rate_limit_blocks(PROVIDER_PROXY, MODEL, "default")
    ttl = max(int((b["blocked_until"] - datetime.now(UTC)).total_seconds())
              for b in blocks)
    assert 30 < ttl <= 60


@pytest.mark.asyncio
async def test_proxy_429_with_explicit_override_true_honored():
    """Proxy + explicit override True -> Retry-After=300 honored."""
    r = Router()
    await r.record_outcome(
        provider=PROVIDER_PROXY, model=MODEL,
        success=False, status_code=429, retry_after_seconds=300,
        error_message="rate limit",
        use_upstream_429_hints=True,
    )
    blocks = await r.state.get_rate_limit_blocks(PROVIDER_PROXY, MODEL, "default")
    ttl = max(int((b["blocked_until"] - datetime.now(UTC)).total_seconds())
              for b in blocks)
    assert 250 < ttl <= 300


@pytest.mark.asyncio
async def test_proxy_429_with_quota_keyword_ignored():
    """Proxy + default False -> quota keyword ignored, no quota exhaustion."""
    r = Router()
    await r.record_outcome(
        provider=PROVIDER_PROXY, model=MODEL,
        success=False, status_code=429,
        error_message="Daily quota exceeded for free tier",
    )
    quotas = await r.state.get_quota_state(PROVIDER_PROXY, MODEL, "default")
    assert all(not q.get("exhausted") for q in quotas)


@pytest.mark.asyncio
async def test_cloud_429_with_quota_keyword_marks_exhausted():
    """Cloud + default True -> quota keyword honored, marks exhausted."""
    r = Router()
    await r.record_outcome(
        provider=PROVIDER_CLOUD, model=MODEL,
        success=False, status_code=429,
        error_message="Daily quota exceeded",
    )
    quotas = await r.state.get_quota_state(PROVIDER_CLOUD, MODEL, "default")
    assert any(q.get("exhausted") for q in quotas)


@pytest.mark.asyncio
async def test_explicit_override_false_on_cloud_discards_retry_after():
    """Cloud + explicit override False -> Retry-After=3600 discarded, fallback 60s."""
    r = Router()
    await r.record_outcome(
        provider=PROVIDER_CLOUD, model=MODEL,
        success=False, status_code=429, retry_after_seconds=3600,
        error_message="rate limit",
        use_upstream_429_hints=False,
    )
    blocks = await r.state.get_rate_limit_blocks(PROVIDER_CLOUD, MODEL, "default")
    ttl = max(int((b["blocked_until"] - datetime.now(UTC)).total_seconds())
              for b in blocks)
    assert 30 < ttl <= 60


@pytest.mark.asyncio
async def test_backwards_compat_no_argument_passed():
    """Calls without use_upstream_429_hints behave identically to pre-port
    code on direct cloud providers (where default is True)."""
    r = Router()
    await r.record_outcome(
        provider=PROVIDER_CLOUD, model=MODEL,
        success=False, status_code=429, retry_after_seconds=120,
        error_message="rate limit",
    )
    blocks = await r.state.get_rate_limit_blocks(PROVIDER_CLOUD, MODEL, "default")
    ttl = max(int((b["blocked_until"] - datetime.now(UTC)).total_seconds())
              for b in blocks)
    assert 90 < ttl <= 120


# ---------------------------------------------------------------------------
# Regression coverage (Codex audit MED #3): non-429 paths must NOT depend on
# the use_upstream_429_hints toggle.
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_proxy_403_opens_circuit_indefinitely_regardless_of_hints():
    """Proxy + 403 still opens circuit indefinitely even with hints disabled."""
    r = Router()
    await r.record_outcome(
        provider=PROVIDER_PROXY, model=MODEL,
        success=False, status_code=403,
        error_message="invalid key",
        use_upstream_429_hints=False,
    )
    circuit = await r.state.get_circuit(PROVIDER_PROXY, MODEL, "default")
    assert circuit is not None
    assert circuit.get("status") == "open"
    assert circuit.get("retry_at") is None


@pytest.mark.asyncio
async def test_cloud_5xx_streak_opens_circuit_regardless_of_hints():
    """Cloud + 5xx streak trips circuit irrespective of toggle."""
    r = Router(error_streak_to_open=3)
    for _ in range(3):
        await r.record_outcome(
            provider=PROVIDER_CLOUD, model=MODEL,
            success=False, status_code=503,
            error_message="gateway error",
            use_upstream_429_hints=False,
        )
    circuit = await r.state.get_circuit(PROVIDER_CLOUD, MODEL, "default")
    assert circuit is not None
    assert circuit.get("status") == "open"
    assert circuit.get("retry_at") is not None


@pytest.mark.asyncio
async def test_proxy_429_no_retry_after_falls_back_to_60s():
    """Codex audit LOW #2: proxy + None retry_after + default disabled -> 60s."""
    r = Router()
    await r.record_outcome(
        provider=PROVIDER_PROXY, model=MODEL,
        success=False, status_code=429,
        retry_after_seconds=None,
        error_message="rate limit",
    )
    blocks = await r.state.get_rate_limit_blocks(PROVIDER_PROXY, MODEL, "default")
    ttl = max(int((b["blocked_until"] - datetime.now(UTC)).total_seconds())
              for b in blocks)
    assert 30 < ttl <= 60


# ---------------------------------------------------------------------------
# Router-level default coverage (Codex audit MED #1).
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_router_level_default_false_applies_to_unknown_providers():
    """Router(use_upstream_429_hints=False) applies even to direct cloud
    providers where per-provider default would be True."""
    r = Router(use_upstream_429_hints=False)
    await r.record_outcome(
        provider=PROVIDER_CLOUD, model=MODEL,
        success=False, status_code=429, retry_after_seconds=3600,
        error_message="rate limit",
    )
    blocks = await r.state.get_rate_limit_blocks(PROVIDER_CLOUD, MODEL, "default")
    ttl = max(int((b["blocked_until"] - datetime.now(UTC)).total_seconds())
              for b in blocks)
    assert 30 < ttl <= 60


@pytest.mark.asyncio
async def test_per_call_override_wins_over_router_default():
    """Router default False + per-call True -> True wins (Retry-After honored)."""
    r = Router(use_upstream_429_hints=False)
    await r.record_outcome(
        provider=PROVIDER_CLOUD, model=MODEL,
        success=False, status_code=429, retry_after_seconds=300,
        error_message="rate limit",
        use_upstream_429_hints=True,
    )
    blocks = await r.state.get_rate_limit_blocks(PROVIDER_CLOUD, MODEL, "default")
    ttl = max(int((b["blocked_until"] - datetime.now(UTC)).total_seconds())
              for b in blocks)
    assert 250 < ttl <= 300


@pytest.mark.asyncio
async def test_router_default_none_falls_back_to_per_provider():
    """Router(use_upstream_429_hints=None) (the default) lets per-provider
    policy decide. Proxy provider -> False -> Retry-After discarded."""
    r = Router()  # explicit None
    assert r.use_upstream_429_hints is None
    await r.record_outcome(
        provider=PROVIDER_PROXY, model=MODEL,
        success=False, status_code=429, retry_after_seconds=1800,
        error_message="rate limit",
    )
    blocks = await r.state.get_rate_limit_blocks(PROVIDER_PROXY, MODEL, "default")
    ttl = max(int((b["blocked_until"] - datetime.now(UTC)).total_seconds())
              for b in blocks)
    assert 30 < ttl <= 60
