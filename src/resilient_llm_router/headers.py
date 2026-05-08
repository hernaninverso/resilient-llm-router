"""
Provider-specific HTTP header parsers for rate-limit auto-detection.

Many providers publish their current rate-limit budget in response headers
that follow either the Groq/OpenAI/Anthropic conventions or the IETF
RateLimit draft (`RateLimit-Limit`, `RateLimit-Remaining`, `RateLimit-Reset`).
When the caller passes those headers to ``record_outcome``, we extract:

- the dimension that's nearest exhaustion (e.g. tokens/min vs requests/min)
- a TTL hint if a reset is imminent

This means even providers NOT in caps.toml still get accurate routing as
long as their response headers are forwarded.

Nothing here calls the network. The parser takes a plain dict (case-
insensitive) of headers from the caller's HTTP client.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta


@dataclass(frozen=True)
class HeaderInsight:
    """What we extracted from a provider's response headers.

    `requests_remaining` / `tokens_remaining` are post-call values when
    available. `requests_reset_s` is seconds until the limit window
    rolls over (per-minute or per-day, whichever the header reports).
    """
    requests_limit: int | None = None
    requests_remaining: int | None = None
    requests_reset_s: int | None = None
    tokens_limit: int | None = None
    tokens_remaining: int | None = None
    tokens_reset_s: int | None = None
    retry_after_s: int | None = None
    near_exhaustion: bool = False  # remaining/limit < 5%

    def is_empty(self) -> bool:
        return all(v in (None, False) for v in self.__dict__.values())


def _ci_get(headers: dict[str, str] | None, *names: str) -> str | None:
    """Case-insensitive header lookup."""
    if not headers:
        return None
    lower = {k.lower(): v for k, v in headers.items()}
    for n in names:
        v = lower.get(n.lower())
        if v is not None:
            return v
    return None


def _parse_int(s: str | None) -> int | None:
    if s is None:
        return None
    try:
        return int(float(s))
    except (TypeError, ValueError):
        return None


def _parse_reset_seconds(s: str | None) -> int | None:
    """Parse a reset-window value into seconds.

    Accepts:
    - integer seconds:                ``"60"``
    - integer ms:                     suffix ``ms``
    - ISO-8601 timestamp (RFC 3339):  ``"2026-05-08T03:00:00Z"``
    - HTTP date:                      ``"Wed, 08 May 2026 03:00:00 GMT"``
    - "Xs", "Xm", "Xh"                Groq-style relative
    """
    if s is None:
        return None
    s = s.strip()
    if not s:
        return None

    # Groq-style: "60s", "1m", "2h"
    if s and s[-1].lower() in ("s", "m", "h"):
        unit = s[-1].lower()
        try:
            n = float(s[:-1])
        except ValueError:
            n = None
        if n is not None:
            return int(n * {"s": 1, "m": 60, "h": 3600}[unit])

    # ms suffix: "1500ms"
    if s.endswith("ms"):
        try:
            return max(1, int(float(s[:-2]) / 1000))
        except ValueError:
            return None

    # Plain integer (could be epoch seconds or relative seconds; we assume
    # relative if it's reasonably small).
    val = _parse_int(s)
    if val is not None:
        if val > 10_000_000_000:  # epoch ms
            target = datetime.fromtimestamp(val / 1000, tz=UTC)
            return max(0, int((target - datetime.now(UTC)).total_seconds()))
        if val > 1_700_000_000:  # epoch seconds (after 2023-11-15)
            target = datetime.fromtimestamp(val, tz=UTC)
            return max(0, int((target - datetime.now(UTC)).total_seconds()))
        return val

    # ISO 8601 / RFC 3339
    try:
        target = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if target.tzinfo is None:
            target = target.replace(tzinfo=UTC)
        return max(0, int((target - datetime.now(UTC)).total_seconds()))
    except ValueError:
        pass

    # HTTP date
    try:
        from email.utils import parsedate_to_datetime
        target = parsedate_to_datetime(s)
        if target.tzinfo is None:
            target = target.replace(tzinfo=UTC)
        return max(0, int((target - datetime.now(UTC)).total_seconds()))
    except (TypeError, ValueError):
        pass

    return None


def parse_headers(headers: dict[str, str] | None) -> HeaderInsight:
    """Return an HeaderInsight from a provider's response headers.

    Recognized dialects (probed in order):

    1. **Groq / OpenAI** (`x-ratelimit-*`, with ``-tokens`` / ``-requests``
       suffixes for the dimension):
       - ``x-ratelimit-limit-requests``, ``x-ratelimit-remaining-requests``
       - ``x-ratelimit-reset-requests`` (Groq: ``"60s"``)
       - ``x-ratelimit-limit-tokens``, ``x-ratelimit-remaining-tokens``
       - ``x-ratelimit-reset-tokens``
    2. **Anthropic** (``anthropic-ratelimit-*-{limit,remaining,reset}``).
    3. **IETF draft** (`RateLimit-Limit`, `RateLimit-Remaining`,
       `RateLimit-Reset`, single dimension — assumed requests).
    4. **Retry-After** standalone (used when no other header dialect fits;
       e.g. Cerebras returns this on 429 alone).

    All fields are best-effort. Missing headers leave the corresponding
    attribute as ``None``.
    """
    if not headers:
        return HeaderInsight()

    insight = {
        "requests_limit": None, "requests_remaining": None, "requests_reset_s": None,
        "tokens_limit": None, "tokens_remaining": None, "tokens_reset_s": None,
        "retry_after_s": None,
    }

    # 1. Groq / OpenAI dialect
    for dim in ("requests", "tokens"):
        lim = _parse_int(_ci_get(headers, f"x-ratelimit-limit-{dim}"))
        rem = _parse_int(_ci_get(headers, f"x-ratelimit-remaining-{dim}"))
        rst = _parse_reset_seconds(_ci_get(headers, f"x-ratelimit-reset-{dim}"))
        if lim is not None:
            insight[f"{dim}_limit"] = lim
        if rem is not None:
            insight[f"{dim}_remaining"] = rem
        if rst is not None:
            insight[f"{dim}_reset_s"] = rst

    # 2. Anthropic dialect (if not yet populated)
    for dim in ("requests", "tokens"):
        if insight[f"{dim}_limit"] is None:
            insight[f"{dim}_limit"] = _parse_int(
                _ci_get(headers, f"anthropic-ratelimit-{dim}-limit"),
            )
        if insight[f"{dim}_remaining"] is None:
            insight[f"{dim}_remaining"] = _parse_int(
                _ci_get(headers, f"anthropic-ratelimit-{dim}-remaining"),
            )
        if insight[f"{dim}_reset_s"] is None:
            insight[f"{dim}_reset_s"] = _parse_reset_seconds(
                _ci_get(headers, f"anthropic-ratelimit-{dim}-reset"),
            )

    # 3. IETF draft (single dim, assumed requests)
    if insight["requests_limit"] is None:
        insight["requests_limit"] = _parse_int(_ci_get(headers, "ratelimit-limit"))
    if insight["requests_remaining"] is None:
        insight["requests_remaining"] = _parse_int(
            _ci_get(headers, "ratelimit-remaining"),
        )
    if insight["requests_reset_s"] is None:
        insight["requests_reset_s"] = _parse_reset_seconds(
            _ci_get(headers, "ratelimit-reset"),
        )

    # 4. Retry-After standalone
    insight["retry_after_s"] = _parse_reset_seconds(_ci_get(headers, "retry-after"))

    # Compute near_exhaustion flag: ANY dimension at <5% remaining.
    near = False
    for dim in ("requests", "tokens"):
        lim = insight[f"{dim}_limit"]
        rem = insight[f"{dim}_remaining"]
        if lim and lim > 0 and rem is not None and rem / lim < 0.05:
            near = True
            break
    return HeaderInsight(**insight, near_exhaustion=near)
