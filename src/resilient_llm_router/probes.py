"""
Optional background probe daemon for circuit auto-recovery.

The router's failure path opens circuits with a ``retry_at`` timestamp.
Until something successfully calls the provider after that time, the
circuit remains open. In a steady-traffic application that's fine —
the next regular request acts as the probe. But in low-traffic apps,
a single failure can park a provider open for hours longer than
necessary.

The probe daemon fixes this by periodically scanning for circuits whose
``retry_at`` has passed and calling a user-defined probe function. On
success the circuit closes; on failure the daemon advances ``retry_at``
with exponential backoff.

The probe function is YOUR responsibility. It should make the cheapest
possible call to the provider — typically a 1-token completion. The
daemon does not assume any particular client library.

Off by default. Activation:

    from resilient_llm_router import router
    from resilient_llm_router.probes import ProbeDaemon

    r = router()

    async def probe(provider, model):
        try:
            # ... cheapest possible call to that provider ...
            return True, None
        except Exception as e:
            return False, str(e)

    daemon = ProbeDaemon(r, probe_fn=probe, interval_s=30)
    await daemon.start()
    # ... your application runs ...
    await daemon.stop()
"""

from __future__ import annotations

import asyncio
import logging
import random
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta

from .core import Router

log = logging.getLogger("resilient_llm_router.probes")

ProbeFn = Callable[[str, str], Awaitable[tuple[bool, str | None]]]


class ProbeDaemon:
    """Periodically probe open circuits and close them on success.

    Args:
        router: The Router instance whose state to inspect.
        probe_fn: An async callable ``(provider, model) -> (ok, err_message)``.
            Should make the cheapest possible call to the provider.
        interval_s: Base interval between scans, in seconds. Each scan
            adds up to ``interval_s/3`` of jitter so multiple instances
            don't probe in lockstep.
        max_concurrent_probes: Hard cap on parallel probes per scan, so
            the daemon doesn't burst the provider when many circuits
            open at once.
        backoff_base_s: First backoff window after a failed probe.
        backoff_factor: Exponential multiplier per consecutive failure.
        backoff_cap_s: Maximum backoff window.
        credential_alias: Which credential alias to use when reading
            circuits. The default backend doesn't expose a way to
            enumerate aliases, so the probe daemon currently only
            probes the alias passed here.
    """

    def __init__(
        self,
        router: Router,
        probe_fn: ProbeFn,
        *,
        interval_s: int = 30,
        max_concurrent_probes: int = 4,
        backoff_base_s: int = 60,
        backoff_factor: float = 2.0,
        backoff_cap_s: int = 3600,
        credential_alias: str = "default",
    ) -> None:
        self._router = router
        self._probe_fn = probe_fn
        self._interval_s = interval_s
        self._max_concurrent = max_concurrent_probes
        self._backoff_base = backoff_base_s
        self._backoff_factor = backoff_factor
        self._backoff_cap = backoff_cap_s
        self._cred = credential_alias
        self._task: asyncio.Task[None] | None = None
        self._stop = asyncio.Event()
        self._sem = asyncio.Semaphore(max_concurrent_probes)
        self._consecutive_failures: dict[tuple[str, str], int] = {}

    async def start(self) -> None:
        """Spawn the background scan loop. Idempotent."""
        if self._task is not None and not self._task.done():
            return
        self._stop.clear()
        self._task = asyncio.create_task(self._loop(), name="rlr.probe_daemon")

    async def stop(self) -> None:
        """Signal stop and wait for the loop to exit cleanly."""
        if self._task is None:
            return
        self._stop.set()
        try:
            await asyncio.wait_for(self._task, timeout=self._interval_s + 5)
        except TimeoutError:  # pragma: no cover
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        self._task = None

    async def _loop(self) -> None:
        """Run scans on a jittered interval until stopped."""
        while not self._stop.is_set():
            try:
                await self.scan_once()
            except Exception as e:  # noqa: BLE001
                log.exception("Probe scan failed: %s", e)
            jitter = random.uniform(0, self._interval_s / 3)
            try:
                await asyncio.wait_for(self._stop.wait(),
                                       timeout=self._interval_s + jitter)
                # If wait succeeded, stop was set → exit.
                return
            except TimeoutError:
                # Normal path — interval elapsed.
                continue

    async def scan_once(self) -> int:
        """Find open circuits ready to retry and probe them.

        Returns the number of probes executed (mostly useful for tests).
        """
        # The Router doesn't expose a "list all circuits" method on its
        # State protocol because backends differ. We reach into the
        # underlying state with a best-effort lookup. MemoryState exposes
        # an internal dict; SqliteState/PostgresState provide _enumerate
        # methods (added below).
        candidates = await self._enumerate_open_due()
        if not candidates:
            return 0
        log.debug("Probing %d ready circuits", len(candidates))
        await asyncio.gather(*(
            self._probe_one(p, m) for p, m in candidates
        ))
        return len(candidates)

    async def _probe_one(self, provider: str, model: str) -> None:
        async with self._sem:
            ok, err = await self._safe_probe(provider, model)
        key = (provider, model)
        if ok:
            # Circuit recovered. Reset state.
            await self._router.record_outcome(
                provider=provider, model=model,
                credential_alias=self._cred,
                success=True, tokens_in=0, tokens_out=0,
            )
            self._consecutive_failures.pop(key, None)
            log.info("Probe ok: closed circuit %s/%s", provider, model)
        else:
            # Bump consecutive failures and push retry_at out with backoff.
            n = self._consecutive_failures.get(key, 0) + 1
            self._consecutive_failures[key] = n
            backoff = min(
                self._backoff_cap,
                int(self._backoff_base * (self._backoff_factor ** (n - 1))),
            )
            await self._router.state.upsert_circuit(
                provider=provider, model=model,
                credential_alias=self._cred,
                status="open",
                retry_at=datetime.now(UTC) + timedelta(seconds=backoff),
                last_error=f"probe_fail: {err}" if err else "probe_fail",
            )
            log.info("Probe failed for %s/%s, backing off %ds",
                     provider, model, backoff)

    async def _safe_probe(
        self, provider: str, model: str,
    ) -> tuple[bool, str | None]:
        try:
            return await self._probe_fn(provider, model)
        except Exception as e:  # noqa: BLE001
            return False, f"{type(e).__name__}: {e}"

    async def _enumerate_open_due(self) -> list[tuple[str, str]]:
        """Return (provider, model) pairs whose circuit is open and due."""
        state = self._router.state
        # 1. Native enumeration if the backend provides it.
        if hasattr(state, "list_open_due_circuits"):
            return await state.list_open_due_circuits(  # type: ignore[attr-defined]
                credential_alias=self._cred,
            )
        # 2. MemoryState fallback: walk the internal dict.
        if hasattr(state, "_circuits"):
            now = datetime.now(UTC)
            out = []
            for (p, m, c), row in list(state._circuits.items()):
                if c != self._cred:
                    continue
                if row.get("status") == "open":
                    retry_at = row.get("retry_at")
                    if retry_at is not None and retry_at <= now:
                        out.append((p, m))
            return out
        return []
