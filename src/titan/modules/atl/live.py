"""Instant "new low" (کف جدید) alerts on live trades.

Owner policy (2026-12-11): the ATL engine notifies ONLY when a new low is
actually registered, and it must notify the moment the price touches the floor
— inside the same 1-minute candle, never after candle close. The approach
(«نزدیک شدن») and maybe («شاید») messages are never sent (they stay recorded by
the scanner for audit).

The watcher subscribes to the shared market-data bus (infra reuse; it shares
nothing with the Hunter engine). Anti-duplication is triple-layered:
1. identical ``event_key`` with the engine's close path (unique constraint),
2. a per-contract notification watermark (0.25% meaningful deepening) checked
   inside ``notify_atl_alert`` before any message is sent,
3. an in-memory gate mirroring the same rule so no redundant rows are created.
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from types import SimpleNamespace
from typing import Any

from sqlalchemy.exc import IntegrityError

from titan.core.config import Settings
from titan.core.logging import get_logger
from titan.db.session import Database
from titan.modules.atl.engine import MEANINGFUL_BREAK_PERCENT, _record_event
from titan.modules.notifications.telegram import notify_atl_alert

REFRESH_SECONDS = 120.0


def is_meaningful_new_low(last_notified: str | Decimal | None, price: Decimal) -> bool:
    """True when ``price`` is the first notified low or ≥0.25% deeper than the
    last notified one — the single spam/dup guard shared with the notify layer."""
    if last_notified is None:
        return True
    try:
        baseline = Decimal(str(last_notified))
    except (InvalidOperation, TypeError, ValueError):
        return True
    if baseline <= 0:
        return True
    threshold = baseline * (Decimal(1) - MEANINGFUL_BREAK_PERCENT / Decimal(100))
    return price < threshold


class _Floor:
    __slots__ = (
        "contract", "symbol", "tick_size", "fingerprint", "db_floor",
        "running_low", "wm_level", "history_first_at", "status",
        "history_has_gaps", "details",
    )

    def __init__(self, **kwargs: Any) -> None:
        for key, value in kwargs.items():
            setattr(self, key, value)


class ATLiveWatcher:
    """Tick-driven companion of the ATL scanner: fires the new-low message at
    the moment of the touch and never speaks otherwise."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.log = get_logger("atl-live")
        self._database: Database | None = None
        self._floors: dict[str, _Floor] = {}
        self._last_refresh: datetime | None = None
        self.counters = {"ticks": 0, "touches": 0, "alerts": 0, "suppressed": 0}

    async def _refresh(self) -> None:
        assert self._database is not None
        from sqlalchemy import select

        from titan.db.models import ATLContractState, Contract

        async with self._database.session() as session:
            rows = (
                await session.execute(
                    select(
                        ATLContractState.contract_id,
                        ATLContractState.contract_fingerprint,
                        ATLContractState.atl_price,
                        ATLContractState.status,
                        ATLContractState.history_first_at,
                        ATLContractState.history_has_gaps,
                        ATLContractState.details,
                        Contract.symbol,
                        Contract.tick_size,
                    ).join(Contract, Contract.id == ATLContractState.contract_id)
                    .where(ATLContractState.atl_price.is_not(None), Contract.is_active.is_(True))
                )
            ).all()
        floors: dict[str, _Floor] = {}
        for r in rows:
            try:
                db_floor = Decimal(str(r[2]))
            except (InvalidOperation, TypeError, ValueError):
                continue
            details = dict(r[6] or {})
            previous = self._floors.get(str(r[7]))
            running = db_floor
            if previous is not None:
                running = min(previous.running_low, db_floor)
            floors[str(r[7])] = _Floor(
                contract=SimpleNamespace(id=int(r[0]), symbol=str(r[7]), tick_size=r[8]),
                symbol=str(r[7]),
                tick_size=r[8],
                fingerprint=str(r[1]),
                db_floor=db_floor,
                running_low=running,
                wm_level=details.get("last_notified_atl"),
                history_first_at=r[4],
                status=str(r[3]),
                history_has_gaps=bool(r[5]),
                details=details,
            )
        self._floors = floors
        self._last_refresh = datetime.now(tz=UTC)

    async def _on_tick(self, tick) -> None:  # noqa: ANN001 — TradeTick from the bus
        if getattr(tick, "is_replay", False):
            return
        self.counters["ticks"] += 1
        floor = self._floors.get(tick.symbol)
        if floor is None:
            return
        try:
            price = Decimal(str(tick.price))
        except (InvalidOperation, TypeError, ValueError):
            return
        if price <= 0 or price >= floor.running_low:
            return
        self.counters["touches"] += 1
        previous = floor.running_low
        floor.running_low = price  # track the running low silently
        if not is_meaningful_new_low(floor.wm_level, price):
            self.counters["suppressed"] += 1
            return
        await self._record_touch(floor, previous, price, tick.ts)

    async def _record_touch(
        self, floor: _Floor, previous: Decimal, price: Decimal, ts: datetime
    ) -> None:
        """Record the new-low event and notify instantly (same-minute touch)."""
        assert self._database is not None
        observed_at = ts if ts.tzinfo else ts.replace(tzinfo=UTC)
        try:
            async with self._database.session() as session:
                state = SimpleNamespace(
                    contract_fingerprint=floor.fingerprint,
                    history_first_at=floor.history_first_at,
                    status=floor.status,
                    history_has_gaps=floor.history_has_gaps,
                    details=floor.details,
                )
                event = await _record_event(
                    session,
                    contract=floor.contract,
                    state=state,
                    event_type="ATL_CONFIRMED",
                    observed_at=observed_at,
                    current_price=price,
                    previous_atl=floor.db_floor,
                    new_atl=price,
                    event_details={"source": "live_touch", "previous_low": str(previous)},
                )
                if event is not None:
                    result = await notify_atl_alert(session, self.settings, event.id)
                    if result.get("status") in {"PROCESSED", "DISABLED", "SUPPRESSED"}:
                        floor.wm_level = format(price, "f")
                        self.counters["alerts"] += 1
                        self.log.info(
                            "atl_new_low",
                            symbol=floor.symbol,
                            low=str(price),
                            previous=str(floor.db_floor),
                            notify=result.get("status"),
                        )
                await session.commit()
        except IntegrityError:
            # a concurrent engine-side insert won the unique key — same low,
            # already handled; nothing to do.
            self.counters["suppressed"] += 1
        except Exception as exc:  # noqa: BLE001 — alerting must never crash the plane
            self.log.error("atl_live_alert_failed", symbol=floor.symbol, error=str(exc))

    async def _consume(self, subscription) -> None:  # noqa: ANN001
        async for tick in subscription:
            try:
                await self._on_tick(tick)
            except Exception as exc:  # noqa: BLE001
                self.log.error("atl_live_tick_failed", error=str(exc))

    async def _refresh_loop(self) -> None:
        import asyncio

        while True:
            await asyncio.sleep(REFRESH_SECONDS)
            try:
                await self._refresh()
            except Exception as exc:  # noqa: BLE001
                self.log.error("atl_live_refresh_failed", error=str(exc))

    async def run(self, database: Database) -> None:
        import asyncio

        self._database = database
        await self._refresh()
        from titan.hunter.data.service import get_hunter_service

        while True:
            service = get_hunter_service()
            if service is not None:
                break
            await asyncio.sleep(5)
        subscription = service.bus.subscribe("trade", maxsize=512)
        self.log.info("atl_live_started", floors=len(self._floors))
        try:
            await asyncio.gather(
                self._consume(subscription),
                self._refresh_loop(),
            )
        finally:
            subscription.close()
