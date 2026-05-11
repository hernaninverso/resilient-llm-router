"""resilient-llm-router — multi-provider LLM routing with 3-state resilience.

The bug: when a provider returns 429, single-state routers (LiteLLM, ClawRouter,
OmniRoute) cannot tell rate-limit from quota-exhausted. They retry uselessly
for hours. This lib separates rate_limit (60s TTL) from quota (period_end TTL)
from circuit (transient health) so the router skips exhausted providers
correctly until the period rolls over.

Run `python examples/persistence_demo.py` to see 1440 wasted calls in 24h
become 0.
"""

from .core import Decision, Router, router

__all__ = ["Decision", "Router", "router"]
__version__ = "0.2.0"
