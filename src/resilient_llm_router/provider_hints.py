"""
Per-provider default policy for "trust upstream 429 metadata" toggle.

Port of OmniRoute PR #2133 (`useUpstream429BreakerHints`, merged into
OmniRoute release/v3.8.0 by diegosouzapw on 2026-05-10) into the AI Engine
resilience layer.

Why
---
A 429 response from a direct cloud provider (openai, anthropic, groq, cerebras,
mistral, gemini, xai, deepseek, sambanova, fireworks, together, perplexity,
nvidia) carries authoritative `Retry-After` and quota-keyword body content.
The resilience layer is right to trust both signals.

A 429 from a reverse-proxy / CLI-backed / self-hosted upstream
(cliproxyapi, openrouter, requesty, litellm, ollama, lm-studio, vllm, llama-cpp,
text-generation-webui, or any provider id with a `claude-code-` prefix) is
suspect: the intermediary may have fabricated `Retry-After` or echoed a
quota keyword that does not reflect the underlying account state.

When the toggle resolves to False:
  - `Retry-After` is discarded; 429 falls back to a hard 60s rate-limit block.
  - quota-keyword matching is short-circuited; 429 cannot mark quota exhausted.
The 401/403 indefinite-circuit-open path and 5xx error-streak path are
untouched — those signals don't depend on upstream cooperation.

Resolution order
----------------
    user override (boolean) wins if set (True or False),
    otherwise the per-provider default below.

`None` means "not user-set" and triggers the default lookup.
"""

from __future__ import annotations

# Reverse-proxy upstreams: forwarded 429 metadata cannot be trusted.
_UPSTREAM_PROXY_PROVIDERS: frozenset[str] = frozenset({
    "cliproxyapi",
    "openrouter",
    "requesty",
    "litellm",
})

# Self-hosted / local runtime providers.
_SELF_HOSTED_PROVIDERS: frozenset[str] = frozenset({
    "ollama",
    "lm-studio",
    "lmstudio",
    "vllm",
    "llama-cpp",
    "llamacpp",
    "text-generation-webui",
    "tgi",
    "localai",
})


def _is_claude_code_compatible(provider_id: str) -> bool:
    """Providers exposed via the `claude-code-` prefix proxy."""
    return provider_id.startswith("claude-code-")


def default_use_upstream_429_breaker_hints(provider_id: str) -> bool:
    """
    Conservative per-provider default for `use_upstream_429_hints`.

    Returns False for providers whose 429 metadata may be forwarded by an
    intermediary (proxy, self-hosted runtime, CLI wrapper). Returns True for
    direct cloud providers where the upstream response is authoritative.
    """
    if not provider_id:
        return True  # unknown -> trust by default; matches v1 behaviour.
    pid = provider_id.lower()
    if pid in _UPSTREAM_PROXY_PROVIDERS:
        return False
    if pid in _SELF_HOSTED_PROVIDERS:
        return False
    if _is_claude_code_compatible(pid):
        return False
    return True


def resolve_use_upstream_429_hints(
    provider_id: str, user_value: bool | None,
) -> bool:
    """
    Resolve the effective decision: user override wins if set (True or False),
    otherwise fall back to the per-provider default.

    `None` means "not user-set".
    """
    if user_value is not None:
        return user_value
    return default_use_upstream_429_breaker_hints(provider_id)
