# Maintenance Status: ALPHA

This library is maintained best-effort. **No SLAs.**

## Inactivity policy

If 30 days pass without:
- a commit by a maintainer, OR
- a maintainer reply to an open issue,

then this README will display a **public call for co-maintainers** at the
top. After 60 days inactive, the repo is marked `archived` (still
cloneable with the MIT license, no support).

This is enforced by the maintainer in good faith. Anyone can fork at any
point under MIT.

## Security disclosure

- **Email:** hernan@inverso.cloud
- **PGP:** available on request
- **Triage SLA:** best-effort, typically <7 days for high-severity
- **Public disclosure:** 90 days after fix, or on a coordinated date with
  reporter

Please do **not** open a public issue for security reports until a fix
is released.

## Contributions

- **Bug reports:** open an issue with a minimal reproducer
- **New providers:** PR adding entries to `caps.toml` + at least 1 test
  (cassette/recording is fine). The contributor becomes the de-facto
  owner of that provider's caps; if they go inactive 90 days, that
  provider's caps become "stale" and may be archived.
- **Breaking API changes:** open an RFC issue first. Patches that break
  the public API without an RFC will not be merged.
- **Tests required:** every PR needs at least 1 unit test. CI runs
  pytest on Python 3.11/3.12/3.13.

## What you can expect

- **Bug priority** is higher than feature priority.
- **Triage** within ~7 days, fix attempt within ~30 days, both
  best-effort.
- **No** roadmap commitments. Phase 1 features (SQLite, Postgres, probe
  daemon, etc.) ship if validation Phase 0 succeeds; otherwise the lib
  stays at MVP.

## What you should not expect

- 24/7 support.
- Compatibility guarantees with `0.x` versions — semver applies from
  `1.0.0` onwards.
- A managed/hosted version. This is a library, not a service.

## License

MIT. See [LICENSE](./LICENSE).
