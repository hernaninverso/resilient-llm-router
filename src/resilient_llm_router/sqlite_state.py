"""
SQLite-backed State implementation. Production-ready for single-host
deployments (asyncio + aiosqlite). For multi-host, use the Postgres
backend.

The schema mirrors MemoryState 1:1 with three tables. The headline
correctness contract — atomic ``record_circuit_failure`` — is enforced
inside one ``BEGIN IMMEDIATE`` transaction.

Activation:
    pip install resilient-llm-router[sqlite]

Usage:
    from resilient_llm_router import router
    from resilient_llm_router.sqlite_state import SqliteState

    state = SqliteState(":memory:")          # tests
    # state = SqliteState("./resilience.db") # production
    await state.init()
    r = router(state=state)
    await state.close()  # on shutdown
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

try:
    import aiosqlite
except ImportError as e:  # pragma: no cover
    raise ImportError(
        "SqliteState requires aiosqlite. Install with: "
        "pip install 'resilient-llm-router[sqlite]'"
    ) from e


_SCHEMA = """
CREATE TABLE IF NOT EXISTS rate_limits (
    provider TEXT NOT NULL,
    model TEXT NOT NULL,
    credential_alias TEXT NOT NULL DEFAULT 'default',
    dimension TEXT NOT NULL,
    blocked_until_utc TEXT,
    bucket_used INTEGER DEFAULT 0,
    bucket_limit INTEGER DEFAULT 0,
    bucket_window_s INTEGER DEFAULT 60,
    updated_at_utc TEXT NOT NULL,
    PRIMARY KEY (provider, model, credential_alias, dimension)
);
CREATE INDEX IF NOT EXISTS idx_rl_blocked
    ON rate_limits(blocked_until_utc);

CREATE TABLE IF NOT EXISTS quotas (
    provider TEXT NOT NULL,
    model TEXT NOT NULL,
    credential_alias TEXT NOT NULL DEFAULT 'default',
    period TEXT NOT NULL,
    limit_type TEXT NOT NULL,
    limit_value INTEGER NOT NULL,
    current_usage INTEGER DEFAULT 0,
    period_start_utc TEXT NOT NULL,
    period_end_utc TEXT NOT NULL,
    exhausted INTEGER DEFAULT 0,
    last_429_at_utc TEXT,
    updated_at_utc TEXT NOT NULL,
    PRIMARY KEY (provider, model, credential_alias, period, limit_type)
);
CREATE INDEX IF NOT EXISTS idx_q_provider ON quotas(provider, exhausted);

CREATE TABLE IF NOT EXISTS circuits (
    provider TEXT NOT NULL,
    model TEXT NOT NULL,
    credential_alias TEXT NOT NULL DEFAULT 'default',
    status TEXT NOT NULL DEFAULT 'closed',
    error_streak INTEGER DEFAULT 0,
    success_streak INTEGER DEFAULT 0,
    last_error TEXT,
    last_error_at_utc TEXT,
    opened_at_utc TEXT,
    retry_at_utc TEXT,
    updated_at_utc TEXT NOT NULL,
    PRIMARY KEY (provider, model, credential_alias)
);
CREATE INDEX IF NOT EXISTS idx_c_status ON circuits(status);
"""


def _iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC).isoformat()


def _parse(s: str | None) -> datetime | None:
    if not s:
        return None
    return datetime.fromisoformat(s).astimezone(UTC)


class SqliteState:
    """Production-ready single-host state backend.

    Concurrency: SQLite serializes writers but allows multiple readers via
    WAL mode. ``record_circuit_failure`` uses ``BEGIN IMMEDIATE`` so the
    increment + status decision is one atomic step (the contract that fixed
    audit HIGH #2).
    """

    def __init__(self, db_path: str = ":memory:") -> None:
        self.db_path = db_path
        self._db: aiosqlite.Connection | None = None

    async def init(self) -> None:
        """Open the DB, set WAL mode, and ensure schema.

        ``isolation_level=None`` puts sqlite3 into autocommit mode so we
        can issue ``BEGIN IMMEDIATE`` manually for the atomic
        record_circuit_failure path. Without this, sqlite3's implicit
        DML transactions would conflict ("cannot start a transaction
        within a transaction").
        """
        self._db = await aiosqlite.connect(self.db_path, isolation_level=None)
        await self._db.execute("PRAGMA journal_mode=WAL")
        await self._db.execute("PRAGMA synchronous=NORMAL")
        await self._db.execute("PRAGMA foreign_keys=ON")
        await self._db.executescript(_SCHEMA)

    async def close(self) -> None:
        if self._db is not None:
            await self._db.close()
            self._db = None

    def _conn(self) -> aiosqlite.Connection:
        if self._db is None:
            raise RuntimeError("SqliteState.init() was not awaited.")
        return self._db

    # ---- rate_limit ----
    async def get_rate_limit_blocks(
        self, provider: str, model: str, credential_alias: str,
    ) -> list[dict[str, Any]]:
        now_iso = _iso(datetime.now(UTC))
        async with self._conn().execute(
            """
            SELECT dimension, blocked_until_utc, bucket_used, bucket_limit,
                   bucket_window_s, updated_at_utc
            FROM rate_limits
            WHERE provider = ? AND model = ? AND credential_alias = ?
              AND blocked_until_utc IS NOT NULL
              AND blocked_until_utc > ?
            """, (provider, model, credential_alias, now_iso),
        ) as cur:
            rows = await cur.fetchall()
        return [{
            "dimension": r[0],
            "blocked_until": _parse(r[1]),
            "bucket_used": r[2], "bucket_limit": r[3], "bucket_window_s": r[4],
            "updated_at": _parse(r[5]),
        } for r in rows]

    async def bump_rate_limit_block(
        self, provider: str, model: str, dimension: str,
        ttl_seconds: int, credential_alias: str = "default",
    ) -> None:
        now = datetime.now(UTC)
        blocked_until = now + timedelta(seconds=max(ttl_seconds, 1))
        await self._conn().execute(
            """
            INSERT INTO rate_limits
                (provider, model, credential_alias, dimension,
                 blocked_until_utc, updated_at_utc)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(provider, model, credential_alias, dimension)
            DO UPDATE SET blocked_until_utc = excluded.blocked_until_utc,
                          updated_at_utc = excluded.updated_at_utc
            """,
            (provider, model, credential_alias, dimension,
             _iso(blocked_until), _iso(now)),
        )

    # ---- quota ----
    async def get_quota_state(
        self, provider: str, model: str, credential_alias: str,
    ) -> list[dict[str, Any]]:
        async with self._conn().execute(
            """
            SELECT period, limit_type, limit_value, current_usage,
                   period_start_utc, period_end_utc, exhausted, last_429_at_utc
            FROM quotas
            WHERE provider = ? AND model = ? AND credential_alias = ?
            """, (provider, model, credential_alias),
        ) as cur:
            rows = await cur.fetchall()

        now = datetime.now(UTC)
        active: list[dict[str, Any]] = []
        rolled: list[tuple] = []  # rows to UPDATE after rollover loop

        for r in rows:
            row = {
                "period": r[0], "limit_type": r[1],
                "limit_value": r[2], "current_usage": r[3],
                "period_start": _parse(r[4]),
                "period_end": _parse(r[5]),
                "exhausted": bool(r[6]),
                "last_429_at": _parse(r[7]),
            }
            # audit MED #7: roll forward in a loop.
            if row["period_end"] and row["period_end"] <= now:
                row["current_usage"] = 0
                row["exhausted"] = False
                while row["period_end"] <= now:
                    if row["period"] == "daily":
                        row["period_start"] = row["period_end"]
                        row["period_end"] = row["period_end"] + timedelta(days=1)
                    elif row["period"] == "monthly":
                        start = row["period_end"]
                        if start.month == 12:
                            end = start.replace(year=start.year + 1, month=1)
                        else:
                            end = start.replace(month=start.month + 1)
                        row["period_start"] = start
                        row["period_end"] = end
                    else:
                        break
                rolled.append((row["current_usage"], row["exhausted"],
                               _iso(row["period_start"]),
                               _iso(row["period_end"]), _iso(now),
                               provider, model, credential_alias,
                               row["period"], row["limit_type"]))
            active.append(row)

        # Persist rollovers in one transaction.
        if rolled:
            await self._conn().executemany(
                """
                UPDATE quotas
                SET current_usage = ?, exhausted = ?,
                    period_start_utc = ?, period_end_utc = ?, updated_at_utc = ?
                WHERE provider = ? AND model = ? AND credential_alias = ?
                  AND period = ? AND limit_type = ?
                """, rolled,
            )
            await self._conn().commit()
        return active

    async def bump_quota_usage(
        self, provider: str, model: str, period: str, limit_type: str,
        increment: int, credential_alias: str = "default",
    ) -> None:
        now_iso = _iso(datetime.now(UTC))
        await self._conn().execute(
            """
            UPDATE quotas
            SET current_usage = current_usage + ?, updated_at_utc = ?
            WHERE provider = ? AND model = ? AND credential_alias = ?
              AND period = ? AND limit_type = ?
              AND period_end_utc > ?
            """, (increment, now_iso, provider, model, credential_alias,
                  period, limit_type, now_iso),
        )

    async def mark_quota_exhausted(
        self, provider: str, model: str, credential_alias: str = "default",
        period: str | None = None,
    ) -> None:
        """Mark quota records exhausted. See MemoryState.mark_quota_exhausted."""
        now = datetime.now(UTC)
        now_iso = _iso(now)
        if period:
            cur = await self._conn().execute(
                """
                UPDATE quotas
                SET exhausted = 1, last_429_at_utc = ?, updated_at_utc = ?
                WHERE provider = ? AND model = ? AND credential_alias = ?
                  AND period = ?
                """, (now_iso, now_iso, provider, model, credential_alias, period),
            )
            if cur.rowcount == 0:
                await self._synthesize_exhausted(provider, model,
                                                  credential_alias, period, now)
        else:
            await self._conn().execute(
                """
                UPDATE quotas
                SET exhausted = 1, last_429_at_utc = ?, updated_at_utc = ?
                WHERE provider = ? AND model = ? AND credential_alias = ?
                """, (now_iso, now_iso, provider, model, credential_alias),
            )

    async def _synthesize_exhausted(
        self, provider: str, model: str, credential_alias: str,
        period: str, now: datetime,
    ) -> None:
        """When 429-quota arrives but no row exists for that period, create one."""
        if period == "monthly":
            start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
            end = (start.replace(year=start.year + 1, month=1)
                   if start.month == 12
                   else start.replace(month=start.month + 1))
        else:
            start = now.replace(hour=0, minute=0, second=0, microsecond=0)
            end = start + timedelta(days=1)
        await self._conn().execute(
            """
            INSERT INTO quotas
                (provider, model, credential_alias, period, limit_type,
                 limit_value, current_usage, period_start_utc, period_end_utc,
                 exhausted, last_429_at_utc, updated_at_utc)
            VALUES (?, ?, ?, ?, 'tokens', 0, 0, ?, ?, 1, ?, ?)
            ON CONFLICT(provider, model, credential_alias, period, limit_type)
            DO UPDATE SET exhausted = 1,
                          last_429_at_utc = excluded.last_429_at_utc,
                          updated_at_utc = excluded.updated_at_utc
            """,
            (provider, model, credential_alias, period,
             _iso(start), _iso(end), _iso(now), _iso(now)),
        )

    async def upsert_quota_cap(
        self, *, provider: str, model: str, period: str, limit_type: str,
        limit_value: int, period_start: datetime, period_end: datetime,
        credential_alias: str = "default",
    ) -> None:
        now_iso = _iso(datetime.now(UTC))
        # Reset usage if we crossed into a new period window.
        await self._conn().execute(
            """
            INSERT INTO quotas
                (provider, model, credential_alias, period, limit_type,
                 limit_value, current_usage, period_start_utc, period_end_utc,
                 exhausted, updated_at_utc)
            VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?, 0, ?)
            ON CONFLICT(provider, model, credential_alias, period, limit_type)
            DO UPDATE SET
                limit_value = excluded.limit_value,
                period_start_utc = excluded.period_start_utc,
                period_end_utc = excluded.period_end_utc,
                updated_at_utc = excluded.updated_at_utc,
                current_usage = CASE WHEN quotas.period_end_utc < ? THEN 0
                                     ELSE quotas.current_usage END,
                exhausted = CASE WHEN quotas.period_end_utc < ? THEN 0
                                 ELSE quotas.exhausted END
            """,
            (provider, model, credential_alias, period, limit_type,
             limit_value, _iso(period_start), _iso(period_end), now_iso,
             now_iso, now_iso),
        )

    # ---- circuit ----
    async def get_circuit(
        self, provider: str, model: str, credential_alias: str,
    ) -> dict[str, Any] | None:
        async with self._conn().execute(
            """
            SELECT status, error_streak, success_streak, last_error,
                   last_error_at_utc, opened_at_utc, retry_at_utc, updated_at_utc
            FROM circuits
            WHERE provider = ? AND model = ? AND credential_alias = ?
            """, (provider, model, credential_alias),
        ) as cur:
            row = await cur.fetchone()
        if row is None:
            return None
        return {
            "status": row[0],
            "error_streak": row[1],
            "success_streak": row[2],
            "last_error": row[3],
            "last_error_at": _parse(row[4]),
            "opened_at": _parse(row[5]),
            "retry_at": _parse(row[6]),
            "updated_at": _parse(row[7]),
        }

    async def upsert_circuit(
        self, *, provider: str, model: str, status: str,
        credential_alias: str = "default",
        last_error: str | None = None,
        retry_at: datetime | None = None,
        error_streak: int | None = None,
        success_streak: int | None = None,
        increment_error_streak: bool = False,
    ) -> None:
        # Implemented as a transaction so the read+update is consistent.
        await self._conn().execute("BEGIN IMMEDIATE")
        try:
            existing = await self.get_circuit(provider, model, credential_alias)
            now = datetime.now(UTC)
            if increment_error_streak:
                new_streak = (existing.get("error_streak", 0) if existing else 0) + 1
            elif error_streak is not None:
                new_streak = error_streak
            elif existing:
                new_streak = existing.get("error_streak", 0)
            else:
                new_streak = 0
            new_success = (success_streak if success_streak is not None
                           else (existing.get("success_streak", 0) if existing else 0))
            new_last_error = (last_error if last_error is not None
                              else (existing.get("last_error") if existing else None))
            new_last_error_at = (now if last_error else
                                  (existing.get("last_error_at") if existing else None))
            if status == "open":
                opened_at = (existing.get("opened_at", now)
                              if existing and existing.get("status") == "open"
                              else now)
            else:
                opened_at = None

            await self._conn().execute(
                """
                INSERT INTO circuits
                    (provider, model, credential_alias, status, error_streak,
                     success_streak, last_error, last_error_at_utc,
                     opened_at_utc, retry_at_utc, updated_at_utc)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(provider, model, credential_alias) DO UPDATE SET
                    status = excluded.status,
                    error_streak = excluded.error_streak,
                    success_streak = excluded.success_streak,
                    last_error = excluded.last_error,
                    last_error_at_utc = excluded.last_error_at_utc,
                    opened_at_utc = excluded.opened_at_utc,
                    retry_at_utc = excluded.retry_at_utc,
                    updated_at_utc = excluded.updated_at_utc
                """,
                (provider, model, credential_alias, status, new_streak, new_success,
                 new_last_error, _iso(new_last_error_at),
                 _iso(opened_at), _iso(retry_at), _iso(now)),
            )
            await self._conn().commit()
        except Exception:
            await self._conn().rollback()
            raise

    async def record_circuit_failure(
        self, *, provider: str, model: str, credential_alias: str,
        threshold: int, open_retry_after_s: int,
        last_error: str | None,
    ) -> dict[str, Any]:
        """Atomically increment error_streak and decide status (audit HIGH #2).

        Implemented as a SINGLE atomic UPSERT statement with CASE
        expressions. SQLite serializes writers via WAL, and a single
        statement is atomic by definition, so we avoid the BEGIN/COMMIT
        pattern entirely — concurrent callers all observe a consistent
        post-increment view.
        """
        now = datetime.now(UTC)
        retry_at = now + timedelta(seconds=max(open_retry_after_s, 1))
        now_iso = _iso(now)
        retry_at_iso = _iso(retry_at)
        # All placeholders are numbered (?1..?7) so we can re-use values
        # in the CASE expressions without passing them multiple times.
        await self._conn().execute(
            """
            INSERT INTO circuits
                (provider, model, credential_alias, status, error_streak,
                 success_streak, last_error, last_error_at_utc,
                 opened_at_utc, retry_at_utc, updated_at_utc)
            VALUES (
                ?2, ?3, ?4,
                CASE WHEN 1 >= ?1 THEN 'open' ELSE 'closed' END,
                1,
                0,
                ?5,
                ?6,
                CASE WHEN 1 >= ?1 THEN ?6 ELSE NULL END,
                CASE WHEN 1 >= ?1 THEN ?7 ELSE NULL END,
                ?6
            )
            ON CONFLICT(provider, model, credential_alias) DO UPDATE SET
                error_streak = circuits.error_streak + 1,
                status = CASE
                    WHEN circuits.error_streak + 1 >= ?1 THEN 'open'
                    ELSE circuits.status
                END,
                retry_at_utc = CASE
                    WHEN circuits.error_streak + 1 >= ?1 THEN ?7
                    ELSE circuits.retry_at_utc
                END,
                opened_at_utc = CASE
                    WHEN circuits.error_streak + 1 >= ?1
                         AND circuits.status != 'open' THEN ?6
                    ELSE circuits.opened_at_utc
                END,
                success_streak = 0,
                last_error = COALESCE(?5, circuits.last_error),
                last_error_at_utc = ?6,
                updated_at_utc = ?6
            """,
            (
                threshold,         # ?1
                provider,          # ?2
                model,             # ?3
                credential_alias,  # ?4
                last_error,        # ?5
                now_iso,           # ?6
                retry_at_iso,      # ?7
            ),
        )
        # Return a sentinel — callers that need the actual state should
        # call get_circuit() afterwards. The router itself doesn't use
        # the return value of record_circuit_failure.
        return {"status": "see_get_circuit", "error_streak": -1}

    async def list_open_due_circuits(
        self, *, credential_alias: str = "default", limit: int = 50,
    ) -> list[tuple[str, str]]:
        """Return (provider, model) for circuits that are open and ready to retry."""
        now_iso = _iso(datetime.now(UTC))
        async with self._conn().execute(
            """
            SELECT provider, model FROM circuits
            WHERE credential_alias = ? AND status = 'open'
              AND retry_at_utc IS NOT NULL AND retry_at_utc <= ?
            LIMIT ?
            """,
            (credential_alias, now_iso, limit),
        ) as cur:
            rows = await cur.fetchall()
        return [(r[0], r[1]) for r in rows]
