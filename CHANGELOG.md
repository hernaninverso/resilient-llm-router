# Changelog

All notable changes to `resilient-llm-router` will be documented here.
Format: [Keep a Changelog](https://keepachangelog.com/). Versioning starts
at 0.1.0; semver is enforced from 1.0.0 onwards.

## [Unreleased]

### Added
- `PostgresState` — multi-host backend (asyncpg). Mirrors SqliteState 1:1
  with native `timestamptz` and `BIGINT` columns. Atomic
  `record_circuit_failure` via single DML statement that does
  increment + status decision in one transaction (validated against
  TimescaleDB with 5 concurrent failures converging to streak=5,
  status=open). Activate with `pip install 'resilient-llm-router[postgres]'`.
- Factory shorthand: `router(state="postgres://user:pw@host/db")`.
- `headers.parse_headers()` — auto-detect of rate-limit headers from
  4 dialects (Groq/OpenAI `x-ratelimit-*`, Anthropic, IETF draft,
  Retry-After). When `record_outcome()` receives `response_headers`,
  near-exhaustion (<5% remaining) sets a soft block before the next 429.
- `probes.ProbeDaemon` — optional background asyncio task that scans
  for open circuits with retry_at expired and runs a user-provided
  probe function. On success closes the circuit; on failure backs off
  exponentially. Off by default; user opts in by spawning. Capped
  parallelism via `max_concurrent_probes`.
- `list_open_due_circuits()` method added to all three backends.
- `SqliteState` — production-ready persistent backend (single-host).
  Activate with `pip install 'resilient-llm-router[sqlite]'`. WAL mode,
  isolation_level=None, atomic `record_circuit_failure` via single-statement
  UPSERT with CASE expressions.
- Factory shorthand: `router(state="sqlite::memory:")`,
  `router(state="sqlite:/path/to.db")`. Caller must `await state.init()`.
- 8 SQLite-backed regression tests including persistence across close/open
  cycle and 5-way concurrent failures.
- `Router(store_error_body=False)` opt-in privacy mode (audit MED #8).
- `Router(rate_limit_ttl_cap_s=…)` cap on Retry-After (default 1h, audit MED #4).
- Period inference in 429 quota detection — only the matching daily/monthly
  row is flagged (audit MED #6).
- Quota period rollover loops forward when multiple periods elapsed
  (audit MED #7).
- `MemoryState.prune_expired()` for bounded memory growth (audit MED #3).
- `estimated_input_tokens` + `estimated_output_tokens` factor into the
  near-cap pre-check (audit MED #10).
- `infer_quota_period()` helper exposed for parser introspection.
- CONTRIBUTING.md, SECURITY.md.

### Changed
- Request quota counters now bump on every successful call, not just calls
  with non-zero token usage (audit MED #5).

### Fixed
- **HIGH:** Indefinite circuit (auth 401/403) was not being respected by
  `guard()`. Pre-fix, `retry_at=None` slipped past the `retry_at and
  retry_at > now` check. Now skips with reason `circuit_open_indefinite`.
  (audit HIGH #1.)
- **HIGH:** Race condition in circuit open-at-threshold under `--workers=2`.
  Pre-fix, `_on_failure()` did read-decide-write across two awaits; concurrent
  failures could leave streak ≥ threshold with status='closed'. Now uses
  atomic `record_circuit_failure()` backend method that does increment +
  status decision in a single critical section. (audit HIGH #2.)
- README install URL: `github.com/hernan` → `github.com/eleata` (404 fix).
- README: `router()` does NOT auto-seed; `await r.seed_caps()` is explicit.
- `examples/openai_failover.py`: caller now owns the router instance so
  state actually persists across calls.

### Security
- adversarial pre-launch review applied: two HIGH and six MED bugs were caught and
  fixed. See SECURITY.md for known security-relevant trade-offs.

## [0.2.0] — 2026-05-11

### Added
- `provider_hints` module: per-provider default policy for trusting upstream
  429 metadata (`Retry-After`, quota-keyword body). Direct cloud providers
  default `True`; reverse-proxy / CLI-backed / self-hosted providers default
  `False`. Configurable per call via `use_upstream_429_hints: bool | None`
  on `Router.record_outcome()`.
- `Router.record_outcome(use_upstream_429_hints=...)` parameter. `None` falls
  back to per-provider default; `True`/`False` is an explicit user override.
- When the toggle resolves `False`: upstream `Retry-After` is discarded
  (hard fallback 60s) and quota-keyword body matching is short-circuited,
  preventing a malicious or buggy proxy from parking the candidate out for
  hours via fabricated 429 metadata.

### Rationale
Ported from OmniRoute PR #2133 (merged into `release/v3.8.0` upstream on
2026-05-10). Same 3-state PATCH semantics: True / False / None-unset, where
None resolves to per-provider default at runtime. Backwards-compatible:
existing callers that don't pass the parameter see identical behaviour on
direct cloud providers.

## [0.1.0] — 2026-05-08

### Added
- Initial alpha release.
- 3 orthogonal states per (provider, model, credential_alias):
  rate_limit / quota / circuit.
- `MemoryState` in-process backend (zero deps).
- 5 free providers seeded in `caps.toml`: Groq, Cerebras, Gemini AI Studio,
  NVIDIA NIM, Mistral La Plateforme.
- `examples/persistence_demo.py` — visual proof of 1440 wasted calls in 24h
  (single-state) vs 0 (3-state).
- 23 unit tests passing on Python 3.11 / 3.12 / 3.13.
- README with FAQ + comparison vs LiteLLM / ClawRouter / OmniRoute.
- LICENSE (MIT), MAINTENANCE.md (alpha disclaimer + 30d inactivity rule),
  pyproject.toml.
- GitHub Actions CI matrix.

### Notes
- Pattern first shipped in production inside a private inference gateway
  before extraction.
- The implementation was reviewed against an adversarial prompt before
  publication; two HIGH-severity bugs were caught (auth circuit ignored,
  race in circuit-open decision) and fixed pre-release with regression
  tests.
