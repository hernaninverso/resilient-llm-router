"""
Postgres-backed State implementation for multi-host deployments.

The schema mirrors SqliteState 1:1, with native ``timestamptz`` columns
and ``BIGINT`` counters. Atomicity for the headline contract
(``record_circuit_failure``) is enforced by a single DML statement that
does increment + status decision in one transaction — no read-then-write,
no SELECT FOR UPDATE needed.

Activation:
    pip install 'resilient-llm-router[postgres]'

Usage:
    from resilient_llm_router import router
    from resilient_llm_router.postgres_state import PostgresState

    state = PostgresState(
        host="localhost", port=5432, database="rlr",
        user="rlr", password="…",
    )
    await state.init()
    r = router(state=state)
    await state.close()  # on shutdown
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

try:
    import asyncpg
except ImportError as e:  # pragma: no cover
    raise ImportError(
        "PostgresState requires asyncpg. Install with: "
        "pip install 'resilient-llm-router[postgres]'"
    ) from e


_SCHEMA = """
CREATE TABLE IF NOT EXISTS rlr_rate_limits (
    provider TEXT NOT NULL,
    model TEXT NOT NULL,
    credential_alias TEXT NOT NULL DEFAULT 'default',
    dimension TEXT NOT NULL,
    blocked_until TIMESTAMPTZ,
    bucket_used BIGINT DEFAULT 0,
    bucket_limit BIGINT DEFAULT 0,
    bucket_window_s INTEGER DEFAULT 60,
    updated_at TIMESTAMPTZ DEFAULT NOW(),
    PRIMARY KEY (provider, model, credential_alias, dimension)
);
CREATE INDEX IF NOT EXISTS idx_rlr_rl_blocked
    ON rlr_rate_limits(blocked_until)
    WHERE blocked_until IS NOT NULL;

CREATE TABLE IF NOT EXISTS rlr_quotas (
    provider TEXT NOT NULL,
    model TEXT NOT NULL,
    credential_alias TEXT NOT NULL DEFAULT 'default',
    period TEXT NOT NULL,
    limit_type TEXT NOT NULL,
    limit_value BIGINT NOT NULL,
    current_usage BIGINT DEFAULT 0,
    period_start TIMESTAMPTZ NOT NULL,
    period_end TIMESTAMPTZ NOT NULL,
    exhausted BOOLEAN DEFAULT FALSE,
    last_429_at TIMESTAMPTZ,
    updated_at TIMESTAMPTZ DEFAULT NOW(),
    PRIMARY KEY (provider, model, credential_alias, period, limit_type)
);
CREATE INDEX IF NOT EXISTS idx_rlr_quota_provider
    ON rlr_quotas(provider, exhausted);

CREATE TABLE IF NOT EXISTS rlr_circuits (
    provider TEXT NOT NULL,
    model TEXT NOT NULL,
    credential_alias TEXT NOT NULL DEFAULT 'default',
    status TEXT NOT NULL DEFAULT 'closed',
    error_streak INTEGER DEFAULT 0,
    success_streak INTEGER DEFAULT 0,
    last_error TEXT,
    last_error_at TIMESTAMPTZ,
    opened_at TIMESTAMPTZ,
    retry_at TIMESTAMPTZ,
    updated_at TIMESTAMPTZ DEFAULT NOW(),
    PRIMARY KEY (provider, model, credential_alias)
);
CREATE INDEX IF NOT EXISTS idx_rlr_circuit_status
    ON rlr_circuits(status);
"""


class PostgresState:
    """Multi-host state backend (asyncpg).

    Use a small connection pool — most installs need 2-4 connections per
    application worker. The atomic ``record_circuit_failure`` runs in a
    single DML statement so cross-process callers serialize correctly.
    """

    def __init__(
        self,
        *,
        host: str = "localhost",
        port: int = 5432,
        database: str = "rlr",
        user: str = "rlr",
        password: str = "",
        min_size: int = 1,
        max_size: int = 4,
        dsn: str | None = None,
    ) -> None:
        self._dsn = dsn
        self._kwargs = {
            "host": host, "port": port, "database": database,
            "user": user, "password": password,
            "min_size": min_size, "max_size": max_size,
        }
        self._pool: asyncpg.Pool | None = None

    async def init(self) -> None:
        """Open the pool and ensure schema. Idempotent."""
        if self._pool is not None:
            return
        if self._dsn:
            self._pool = await asyncpg.create_pool(
                self._dsn,
                min_size=self._kwargs["min_size"],
                max_size=self._kwargs["max_size"],
            )
        else:
            self._pool = await asyncpg.create_pool(**self._kwargs)
        async with self._pool.acquire() as conn:
            await conn.execute(_SCHEMA)

    async def close(self) -> None:
        if self._pool is not None:
            await self._pool.close()
            self._pool = None

    def _conn_pool(self) -> asyncpg.Pool:
        if self._pool is None:
            raise RuntimeError("PostgresState.init() was not awaited.")
        return self._pool

    # ---- rate_limit ----
    async def get_rate_limit_blocks(
        self, provider: str, model: str, credential_alias: str,
    ) -> list[dict[str, Any]]:
        async with self._conn_pool().acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT dimension, blocked_until, bucket_used, bucket_limit,
                       bucket_window_s, updated_at
                FROM rlr_rate_limits
                WHERE provider = $1 AND model = $2 AND credential_alias = $3
                  AND blocked_until IS NOT NULL
                  AND blocked_until > NOW()
                """, provider, model, credential_alias,
            )
        return [dict(r) for r in rows]

    async def bump_rate_limit_block(
        self, provider: str, model: str, dimension: str,
        ttl_seconds: int, credential_alias: str = "default",
    ) -> None:
        blocked_until = datetime.now(UTC) + timedelta(seconds=max(ttl_seconds, 1))
        async with self._conn_pool().acquire() as conn:
            await conn.execute(
                """
                INSERT INTO rlr_rate_limits
                    (provider, model, credential_alias, dimension,
                     blocked_until, updated_at)
                VALUES ($1, $2, $3, $4, $5, NOW())
                ON CONFLICT (provider, model, credential_alias, dimension)
                DO UPDATE SET blocked_until = EXCLUDED.blocked_until,
                              updated_at = NOW()
                """,
                provider, model, credential_alias, dimension, blocked_until,
            )

    # ---- quota ----
    async def get_quota_state(
        self, provider: str, model: str, credential_alias: str,
    ) -> list[dict[str, Any]]:
        # Codex MED #7: roll forward in a single SQL pass using arithmetic.
        # Daily: advance by N*1d such that period_end > NOW();
        # Monthly: harder to do in pure SQL portably, so we read and roll
        # in Python and write back if needed.
        async with self._conn_pool().acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT period, limit_type, limit_value, current_usage,
                       period_start, period_end, exhausted, last_429_at
                FROM rlr_quotas
                WHERE provider = $1 AND model = $2 AND credential_alias = $3
                """,
                provider, model, credential_alias,
            )
            now = datetime.now(UTC)
            results: list[dict[str, Any]] = []
            updates: list[tuple] = []
            for r in rows:
                row = dict(r)
                if not row.get("period_end"):
                    results.append(row)
                    continue
                if row["period_end"] <= now:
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
                    updates.append((
                        row["current_usage"], row["exhausted"],
                        row["period_start"], row["period_end"],
                        provider, model, credential_alias,
                        row["period"], row["limit_type"],
                    ))
                results.append(row)
            if updates:
                await conn.executemany(
                    """
                    UPDATE rlr_quotas
                    SET current_usage = $1, exhausted = $2,
                        period_start = $3, period_end = $4, updated_at = NOW()
                    WHERE provider = $5 AND model = $6 AND credential_alias = $7
                      AND period = $8 AND limit_type = $9
                    """, updates,
                )
            return results

    async def bump_quota_usage(
        self, provider: str, model: str, period: str, limit_type: str,
        increment: int, credential_alias: str = "default",
    ) -> None:
        async with self._conn_pool().acquire() as conn:
            await conn.execute(
                """
                UPDATE rlr_quotas
                SET current_usage = current_usage + $1, updated_at = NOW()
                WHERE provider = $2 AND model = $3 AND credential_alias = $4
                  AND period = $5 AND limit_type = $6
                  AND period_end > NOW()
                """,
                increment, provider, model, credential_alias, period, limit_type,
            )

    async def mark_quota_exhausted(
        self, provider: str, model: str, credential_alias: str = "default",
        period: str | None = None,
    ) -> None:
        async with self._conn_pool().acquire() as conn:
            if period:
                rows = await conn.fetch(
                    """
                    UPDATE rlr_quotas
                    SET exhausted = TRUE, last_429_at = NOW(), updated_at = NOW()
                    WHERE provider = $1 AND model = $2 AND credential_alias = $3
                      AND period = $4
                    RETURNING 1
                    """,
                    provider, model, credential_alias, period,
                )
                if not rows:
                    await self._synthesize_exhausted(
                        conn, provider, model, credential_alias, period,
                    )
            else:
                await conn.execute(
                    """
                    UPDATE rlr_quotas
                    SET exhausted = TRUE, last_429_at = NOW(), updated_at = NOW()
                    WHERE provider = $1 AND model = $2 AND credential_alias = $3
                    """,
                    provider, model, credential_alias,
                )

    async def _synthesize_exhausted(
        self, conn: asyncpg.Connection,
        provider: str, model: str, credential_alias: str, period: str,
    ) -> None:
        now = datetime.now(UTC)
        if period == "monthly":
            start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
            end = (start.replace(year=start.year + 1, month=1)
                   if start.month == 12
                   else start.replace(month=start.month + 1))
        else:
            start = now.replace(hour=0, minute=0, second=0, microsecond=0)
            end = start + timedelta(days=1)
        await conn.execute(
            """
            INSERT INTO rlr_quotas
                (provider, model, credential_alias, period, limit_type,
                 limit_value, current_usage, period_start, period_end,
                 exhausted, last_429_at, updated_at)
            VALUES ($1, $2, $3, $4, 'tokens', 0, 0, $5, $6, TRUE, NOW(), NOW())
            ON CONFLICT (provider, model, credential_alias, period, limit_type)
            DO UPDATE SET exhausted = TRUE, last_429_at = NOW(), updated_at = NOW()
            """,
            provider, model, credential_alias, period, start, end,
        )

    async def upsert_quota_cap(
        self, *, provider: str, model: str, period: str, limit_type: str,
        limit_value: int, period_start: datetime, period_end: datetime,
        credential_alias: str = "default",
    ) -> None:
        async with self._conn_pool().acquire() as conn:
            await conn.execute(
                """
                INSERT INTO rlr_quotas
                    (provider, model, credential_alias, period, limit_type,
                     limit_value, current_usage, period_start, period_end,
                     exhausted, updated_at)
                VALUES ($1, $2, $3, $4, $5, $6, 0, $7, $8, FALSE, NOW())
                ON CONFLICT (provider, model, credential_alias, period, limit_type)
                DO UPDATE SET
                    limit_value = EXCLUDED.limit_value,
                    period_start = EXCLUDED.period_start,
                    period_end = EXCLUDED.period_end,
                    updated_at = NOW(),
                    current_usage = CASE
                        WHEN rlr_quotas.period_end < NOW() THEN 0
                        ELSE rlr_quotas.current_usage END,
                    exhausted = CASE
                        WHEN rlr_quotas.period_end < NOW() THEN FALSE
                        ELSE rlr_quotas.exhausted END
                """,
                provider, model, credential_alias, period, limit_type,
                limit_value, period_start, period_end,
            )

    # ---- circuit ----
    async def get_circuit(
        self, provider: str, model: str, credential_alias: str,
    ) -> dict[str, Any] | None:
        async with self._conn_pool().acquire() as conn:
            row = await conn.fetchrow(
                """
                SELECT status, error_streak, success_streak, last_error,
                       last_error_at, opened_at, retry_at, updated_at
                FROM rlr_circuits
                WHERE provider = $1 AND model = $2 AND credential_alias = $3
                """,
                provider, model, credential_alias,
            )
        return dict(row) if row else None

    async def upsert_circuit(
        self, *, provider: str, model: str, status: str,
        credential_alias: str = "default",
        last_error: str | None = None,
        retry_at: datetime | None = None,
        error_streak: int | None = None,
        success_streak: int | None = None,
        increment_error_streak: bool = False,
    ) -> None:
        async with self._conn_pool().acquire() as conn:
            await conn.execute(
                """
                INSERT INTO rlr_circuits
                    (provider, model, credential_alias, status, error_streak,
                     success_streak, last_error, last_error_at, opened_at,
                     retry_at, updated_at)
                VALUES ($1::text, $2::text, $3::text, $4::text,
                        COALESCE($5::int, 0), COALESCE($6::int, 0),
                        $7::text,
                        CASE WHEN $7::text IS NOT NULL THEN NOW() ELSE NULL END,
                        CASE WHEN $4::text = 'open' THEN NOW() ELSE NULL END,
                        $8::timestamptz, NOW())
                ON CONFLICT (provider, model, credential_alias) DO UPDATE SET
                    status = EXCLUDED.status,
                    error_streak = CASE
                        WHEN $9::boolean THEN rlr_circuits.error_streak + 1
                        ELSE COALESCE(EXCLUDED.error_streak, rlr_circuits.error_streak)
                    END,
                    success_streak = COALESCE(EXCLUDED.success_streak, rlr_circuits.success_streak),
                    last_error = COALESCE(EXCLUDED.last_error, rlr_circuits.last_error),
                    last_error_at = CASE WHEN EXCLUDED.last_error IS NOT NULL THEN NOW()
                                          ELSE rlr_circuits.last_error_at END,
                    opened_at = CASE
                        WHEN EXCLUDED.status = 'open' AND rlr_circuits.status != 'open'
                            THEN NOW()
                        WHEN EXCLUDED.status = 'closed' THEN NULL
                        ELSE rlr_circuits.opened_at END,
                    retry_at = COALESCE(EXCLUDED.retry_at, rlr_circuits.retry_at),
                    updated_at = NOW()
                """,
                provider, model, credential_alias, status,
                error_streak, success_streak, last_error, retry_at,
                increment_error_streak,
            )

    async def record_circuit_failure(
        self, *, provider: str, model: str, credential_alias: str,
        threshold: int, open_retry_after_s: int,
        last_error: str | None,
    ) -> dict[str, Any]:
        """Atomic increment + status decision in one DML.

        Postgres serializes concurrent writers on the row's PK lock, so
        the CASE expressions read a consistent post-increment view.
        """
        retry_at = datetime.now(UTC) + timedelta(seconds=max(open_retry_after_s, 1))
        async with self._conn_pool().acquire() as conn:
            # Explicit casts so Postgres can resolve the type of CASE
            # expressions whose ELSE branch is NULL.
            await conn.execute(
                """
                INSERT INTO rlr_circuits
                    (provider, model, credential_alias, status, error_streak,
                     success_streak, last_error, last_error_at, opened_at,
                     retry_at, updated_at)
                VALUES (
                    $2::text, $3::text, $4::text,
                    CASE WHEN 1 >= $1::int THEN 'open' ELSE 'closed' END,
                    1,
                    0,
                    $5::text,
                    NOW(),
                    CASE WHEN 1 >= $1::int THEN NOW() ELSE NULL::timestamptz END,
                    CASE WHEN 1 >= $1::int THEN $6::timestamptz ELSE NULL::timestamptz END,
                    NOW()
                )
                ON CONFLICT (provider, model, credential_alias) DO UPDATE SET
                    error_streak = rlr_circuits.error_streak + 1,
                    status = CASE
                        WHEN rlr_circuits.error_streak + 1 >= $1::int THEN 'open'
                        ELSE rlr_circuits.status
                    END,
                    retry_at = CASE
                        WHEN rlr_circuits.error_streak + 1 >= $1::int THEN $6::timestamptz
                        ELSE rlr_circuits.retry_at
                    END,
                    opened_at = CASE
                        WHEN rlr_circuits.error_streak + 1 >= $1::int
                             AND rlr_circuits.status != 'open' THEN NOW()
                        ELSE rlr_circuits.opened_at
                    END,
                    success_streak = 0,
                    last_error = COALESCE($5::text, rlr_circuits.last_error),
                    last_error_at = NOW(),
                    updated_at = NOW()
                """,
                threshold, provider, model, credential_alias, last_error, retry_at,
            )
        return {"status": "see_get_circuit", "error_streak": -1}

    async def list_open_due_circuits(
        self, *, credential_alias: str = "default", limit: int = 50,
    ) -> list[tuple[str, str]]:
        """Return (provider, model) for circuits that are open and ready to retry."""
        async with self._conn_pool().acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT provider, model FROM rlr_circuits
                WHERE credential_alias = $1 AND status = 'open'
                  AND retry_at IS NOT NULL AND retry_at <= NOW()
                LIMIT $2
                """,
                credential_alias, limit,
            )
        return [(r["provider"], r["model"]) for r in rows]
