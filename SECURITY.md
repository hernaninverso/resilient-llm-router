# Security

## Reporting a vulnerability

**Do not open a public issue.**

Email **hernan@inverso.cloud** with:
- Affected file / function
- Reproduction steps (a minimal script is ideal)
- Impact (what a malicious caller can do)
- Suggested mitigation (optional)

PGP key available on request to that address.

## Triage

Best-effort, typically <7 days for HIGH severity. No SLA.

You will receive an acknowledgement within 72 hours. If you don't, ping
again — sometimes mail filters eat things.

## Coordinated disclosure timeline

- **Day 0:** report received
- **Day 0–7:** triage + reproduction + severity assignment
- **Day 7–30:** fix in private branch + tests
- **Day 30:** fix released; CVE requested if applicable
- **Day 90 (or earlier with reporter agreement):** public advisory

If a fix is blocked by a third-party (provider rate-limit catalog
update, etc.), the reporter is informed and the timeline is extended.

## Known security-relevant trade-offs

These are intentional today. Proposed changes welcome via RFC.

### `last_error` may store provider error bodies

By default, `Router(store_error_body=True)` keeps the truncated
provider error body in `last_error` to aid diagnostics. Provider error
bodies sometimes contain prompt fragments, request IDs, or partial API
keys that the provider echoed back.

**Mitigation:** if your prompts ever contain PII or secrets, set
`Router(store_error_body=False)` so only `http_<status>` is stored.
This is documented in the README.

### `MemoryState` is not multi-process / thread-safe

The default backend is a Python dict, intended for single-process
asyncio. If you fork or spawn multiple workers, each has its own
disconnected view of state.

**Mitigation:** use `SqliteState` (single-host) or the upcoming Postgres
backend for any deployment with workers > 1.

### Caps catalog is best-effort

`caps.toml` reflects observed public limits as of the date of last
update. Providers change their free-tier limits without notice.
Out-of-date caps lead to under-skipping (you hit the actual cap before
the lib expects it) or over-skipping (you skip when capacity is still
available).

**Mitigation:** trust `Retry-After` headers > caps.toml when both are
present. Header auto-detect is on the Phase 1 roadmap.

### `record_outcome()` accepts arbitrary error_message

The router parses `error_message` with regex to detect quota keywords.
A maliciously crafted error string from a compromised upstream could
spoof "monthly quota exhausted" to make the router skip a healthy
provider.

**Mitigation:** the impact is bounded — a spoofed quota only blocks
that one (provider, model, credential) until the period rolls over.
It cannot escalate privileges, leak data, or affect other parts of
the application. Document this in your runbook if you treat upstream
providers as untrusted.

## What is NOT a vulnerability

- Reports against `examples/` files. They're illustrative, not
  production-quality.
- Performance issues (memory growth with high cardinality, etc.).
  These are correctness/scalability concerns, not security. Open a
  regular issue.
- "The lib lets me do X" where X is documented behavior.
- Issues in transitive dependencies that don't affect the lib's
  surface. Forward those to the upstream project.

## Hall of fame

(empty so far — be the first.)
