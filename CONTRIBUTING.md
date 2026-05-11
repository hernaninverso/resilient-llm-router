# Contributing

This is an alpha library. Contributions are welcome and read in good faith.

## Quick path

```bash
git clone https://github.com/hernaninverso/resilient-llm-router.git
cd resilient-llm-router
python3.11 -m venv .venv && source .venv/bin/activate
pip install -e ".[test,sqlite]"
pytest -v
python examples/persistence_demo.py   # should show 1440 vs 0
```

## What to send

### Bug reports
Open an issue with:
- Python version
- Backend (`memory` or `sqlite`)
- Minimal reproducer (a script under 30 lines that triggers the bug)
- Expected vs actual

If you can attach a failing test in `tests/` that's even better.

### New providers in `caps.toml`
A PR adding caps for a new provider must:
1. Add the entry to `src/resilient_llm_router/caps.toml`
2. Cite the public source for the limits (URL in PR description)
3. Add at least one test exercising the cap (a unit test is fine —
   no live API call required)
4. Tag yourself as the de-facto owner in the PR description. If your
   provider's caps go stale (no commit / response from you for 90 days
   to a related issue), the cap may be archived to `caps_archive.toml`.

### Bug fixes
Same as above, plus a regression test that fails before your fix and
passes after. The CI matrix runs Python 3.11, 3.12, and 3.13 — make sure
your patch passes on all three.

### New features
Open an RFC issue first describing the use case and proposed API. Patches
that change the public API without a prior RFC will not be merged. The
pre-1.0.0 versions are not bound by semver, but that's a reason to be
cautious, not careless.

## What NOT to send (yet)

- Hosted / SaaS proposals — out of scope, not happening.
- Marketing / "rebrand" suggestions — please open an issue with reasoning before sending a
  PR.
- Drive-by linting changes spanning the whole codebase — please file
  an issue first.
- Dependency additions without a strong case. Zero required deps is a
  feature.

## Style

- Type hints everywhere. `from __future__ import annotations` is fine.
- Async-first. No blocking I/O on the router path.
- No external state in module globals. State lives in `MemoryState` /
  `SqliteState` (or your subclass).
- Comments explain WHY, not WHAT. Identifiers carry the WHAT.
- 100-character soft line limit. We're not religious about it.

## Testing rules

- `tests/test_router.py` covers the in-memory backend.
- `tests/test_sqlite_state.py` covers SQLite-specific behavior. Backend
  parity is enforced by the shared Router test set running against both.
- Concurrency tests must use `asyncio.gather(*[…])` with at least 5
  parallel calls.
- No live API tests in `tests/`. Use cassettes / fixtures / mocks.

## Code review

- One maintainer review approves a merge. If a PR sits more than 7 days
  without a reply, ping the maintainer in the PR — sometimes it slips.
- Concurrency / state-machine changes require a regression test that
  demonstrates the race or invariant being preserved. Two HIGH-severity
  bugs were caught in the initial implementation by an adversarial
  review before publishing — both are now regression-tested. The
  expectation is that future state-machine changes come with the same
  rigor.

## Security disclosures

Don't open public issues for security bugs. See [SECURITY.md](./SECURITY.md).

## License

By contributing you agree your patch ships under the project's MIT license.
