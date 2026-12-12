"""Live Immediate-Entry-Trigger service: trade ticks → gates → shadow signals.

Hosted as a background task in the worker (``TITAN_HUNTER_TRIGGER_ENABLED``,
default false). Consumes ``trade`` events from the Hunter data-plane bus, keeps a
60s pressure window per candidate symbol, runs the seven gates (pure engine),
writes ``hunter_signals`` rows, and monitors them on Last Price (SL/TP/expiry,
stop-first ties). Entry-quality milestones/MFE/MAE come from the shared
``EntryQualityRecorder`` (P0-1) — forward-only, never simulated.

Shadow/DB only: nothing here touches Telegram or any trading path.
"""

from __future__ import annotations

import asyncio
import json
from collections import deque
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from sqlalchemy import text

from titan.core.config import Settings
from titan.core.logging import get_logger
from titan.db.models import HunterSignal
from titan.db.session import Database
from titan.hunter.data.events import TradeTick
from titan.hunter.trigger.engine import TriggerInput, evaluate
from titan.hunter.trigger.gates import parse_csv_ints, passes_time_gate
from titan.hunter.trigger.monitor import check_signal_managed
from titan.hunter.trigger.price_action import analyze_price_action

EPISODE_RELOAD_SECONDS = 60
PRESSURE_WINDOW_SECONDS = 60
PA_CACHE_SECONDS = 60
COOLDOWN_MINUTES = 30
BAR_LOOKBACK = 30


def _as_dict(value: object) -> dict:
    """JSON column as dict (raw text() rows return a JSON string on SQLite)."""
    if isinstance(value, dict):
        return value
    if isinstance(value, str) and value:
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def _as_datetime(value: object) -> datetime:
    """Timezone-aware datetime from a raw text() row value (str on SQLite)."""
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    if isinstance(value, str):
        try:
            dt = datetime.fromisoformat(value)
        except ValueError as exc:
            raise ValueError(f"unparseable timestamp: {value!r}") from exc
        return dt if dt.tzinfo else dt.replace(tzinfo=UTC)
    raise ValueError(f"unparseable timestamp: {value!r}")


@dataclass
class _Episode:
    episode_id: int
    contract_id: int
    symbol: str
    direction: str
    timeframe: str
    predicted_price: float
    predicted_at: datetime
    start_zone_low: float
    start_zone_high: float
    horizon_hours: float
    features: dict[str, float]
    signs: dict[str, bool]


@dataclass
class _ActiveSignal:
    signal_id: int
    contract_id: int
    symbol: str
    direction: str
    sl: float
    tp: float
    detected_at: datetime
    expire_at: datetime | None = None  # None = no time expiry (owner policy)
    entry: float = 0.0
    be_armed: bool = False
    partial_taken: bool = False


class HunterTriggerService:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.log = get_logger("hunter-trigger")
        self._database: Database | None = None
        self._episodes: dict[int, dict[str, _Episode]] = {}
        self._by_symbol: dict[str, dict[str, _Episode]] = {}
        self._episodes_loaded_at: datetime | None = None
        self._pressure: dict[str, deque[tuple[float, float]]] = {}
        self._last_price: dict[str, float] = {}
        self._active: dict[int, _ActiveSignal] = {}
        self._cooldown_until: dict[tuple[int, str], datetime] = {}
        self._pa_cache: dict[tuple[int, str, str], tuple[datetime, object]] = {}
        self.counters = {
            "ticks": 0,
            "candidates_checked": 0,
            "signals_created": 0,
            "sl_hits": 0,
            "tp_hits": 0,
            "expired": 0,
            "quality_finalized": 0,
            "be_armed": 0,
            "partials": 0,
            "timeout_dismissed": 0,
        }

    # ------------------------------------------------------------------ setup

    async def _load_episodes(self) -> None:
        assert self._database is not None
        async with self._database.session() as session:
            rows = (
                await session.execute(
                    text(
                        """
                        SELECT w.id, w.contract_id, c.symbol, w.direction, w.timeframe,
                               w.predicted_price, w.predicted_at, w.start_zone_low,
                               w.start_zone_high, w.horizon_hours, w.features, w.signs
                        FROM hunter_premove_watch w
                        JOIN contracts c ON c.id = w.contract_id
                        WHERE w.status = 'PREDICTED'
                        """
                    )
                )
            ).all()
        allowed_tfs = {
            t.strip() for t in (self.settings.hunter_trigger_timeframes or "").split(",") if t.strip()
        }
        episodes: dict[int, dict[str, _Episode]] = {}
        for r in rows:
            if allowed_tfs and str(r[4]) not in allowed_tfs:
                continue  # only validation-backed timeframes emit live signals
            predicted_at = _as_datetime(r[6])
            feat_raw = _as_dict(r[10])
            episodes.setdefault(int(r[1]), {})[str(r[3])] = _Episode(
                episode_id=int(r[0]),
                contract_id=int(r[1]),
                symbol=str(r[2]),
                direction=str(r[3]),
                timeframe=str(r[4]),
                predicted_price=float(r[5]),
                predicted_at=predicted_at,
                start_zone_low=float(r[7]),
                start_zone_high=float(r[8]),
                horizon_hours=float(r[9] or 2.0),
                features={k: float(v) for k, v in feat_raw.items() if isinstance(v, (int, float))},
                signs=_as_dict(r[11]),
            )
        self._episodes = episodes
        by_symbol: dict[str, dict[str, _Episode]] = {}
        for cands in episodes.values():
            for ep in cands.values():
                by_symbol.setdefault(ep.symbol, {})[ep.direction] = ep
        self._by_symbol = by_symbol
        self._episodes_loaded_at = datetime.now(tz=UTC)

    async def _load_active_signals(self) -> None:
        """Restore open signals after a worker restart (no time expiry — an
        entered signal may live for days and must keep being monitored)."""
        assert self._database is not None
        async with self._database.session() as session:
            rows = (
                await session.execute(
                    text(
                        """
                        SELECT id, contract_id, symbol, direction, sl_price, tp_price,
                               detected_at, detected_price
                        FROM hunter_signals
                        WHERE status = 'SIGNALLED'
                        ORDER BY id
                        """
                    )
                )
            ).all()
        for r in rows:
            self._active[int(r[1])] = _ActiveSignal(
                signal_id=int(r[0]),
                contract_id=int(r[1]),
                symbol=str(r[2]),
                direction=str(r[3]),
                sl=float(r[4]),
                tp=float(r[5]),
                detected_at=_as_datetime(r[6]),
                expire_at=None,
                entry=float(r[7]),
            )
        if rows:
            self.log.info("hunter_signals_restored", count=len(rows))

    # ------------------------------------------------------------- tick path

    def _pressure_ratio(self, symbol: str, baseline_per_min: float | None) -> float | None:
        if not baseline_per_min or baseline_per_min <= 0:
            return None
        window = self._pressure.get(symbol)
        if not window:
            return 0.0
        cutoff = datetime.now(tz=UTC).timestamp() - PRESSURE_WINDOW_SECONDS
        while window and window[0][0] < cutoff:
            window.popleft()
        total = sum(q for _ts, q in window)
        return total / baseline_per_min

    async def _fetch_bars(self, contract_id: int, timeframe: str) -> list[tuple[float, float, float, float]]:
        assert self._database is not None
        async with self._database.session() as session:
            rows = (
                await session.execute(
                    text(
                        """
                        SELECT open, high, low, close FROM market_candles
                        WHERE contract_id = :cid AND timeframe = :tf AND is_closed = TRUE
                        ORDER BY open_time DESC LIMIT :n
                        """
                    ),
                    {"cid": contract_id, "tf": timeframe, "n": BAR_LOOKBACK},
                )
            ).all()
        return [(float(r[0]), float(r[1]), float(r[2]), float(r[3])) for r in reversed(rows)]

    async def _on_tick(self, tick: TradeTick) -> None:
        self.counters["ticks"] += 1
        price = float(tick.price)
        ts = tick.ts if tick.ts.tzinfo else tick.ts.replace(tzinfo=UTC)
        self._last_price[tick.symbol] = price
        window = self._pressure.setdefault(tick.symbol, deque(maxlen=400))
        window.append((ts.timestamp(), float(tick.qty)))

        contract_episodes = self._by_symbol.get(tick.symbol)
        if contract_episodes is None:
            return

        cid = next(iter(contract_episodes.values())).contract_id
        active = self._active.get(cid)
        if active is not None and active.symbol == tick.symbol:
            await self._monitor_active(active, price, ts)
            return
        now = datetime.now(tz=UTC)
        for direction in ("up", "down"):
            key = (cid, direction)
            until = self._cooldown_until.get(key)
            if until and now < until:
                continue
            ep = contract_episodes.get(direction)
            if ep is None:
                continue
            self.counters["candidates_checked"] += 1
            await self._maybe_trigger(ep, price, ts)

    async def _monitor_active(self, active: _ActiveSignal, price: float, ts: datetime) -> None:
        now = datetime.now(tz=UTC)
        status, note, be_armed, partial_taken, event = check_signal_managed(
            direction=active.direction,
            entry_price=active.entry,
            sl_price=active.sl,
            tp_price=active.tp,
            price=price,
            now=now,
            detected_at=active.detected_at,
            expire_at=active.expire_at,
            management=self.settings.hunter_trigger_management,
            be_armed=active.be_armed,
            partial_taken=active.partial_taken,
        )
        active.be_armed, active.partial_taken = be_armed, partial_taken
        if event is not None:
            # Internal accounting only — management nudges are NOT notified
            # (owner policy: no extra notifications beyond the signal and its
            # TP/SL/expiry replies).
            self.counters[{"BREAKEVEN_ARMED": "be_armed", "PARTIAL_2R": "partials"}[event]] += 1
            self.log.info(
                "hunter_signal_managed",
                signal_id=active.signal_id,
                symbol=active.symbol,
                event=event,
                price=price,
            )
        if status is None:
            return
        assert self._database is not None
        async with self._database.session() as session:
            row = await session.get(HunterSignal, active.signal_id)
            if row is not None and row.status == "SIGNALLED":
                entered = row.user_decision == "ENTERED"
                row.status = status
                row.closed_at = ts
                row.close_price = Decimal(str(price))
                row.evidence = {**(row.evidence or {}), "close_note": note}
                await session.commit()
                if self.settings.hunter_telegram_enabled:
                    try:
                        from titan.modules.notifications.telegram import (
                            delete_hunter_messages,
                            notify_hunter_transition,
                        )

                        if entered:
                            await notify_hunter_transition(
                                session, self.settings, signal_id=active.signal_id, status=status
                            )
                        else:
                            # Never entered -> no follow-ups: the message itself
                            # disappears instead of announcing an outcome.
                            await delete_hunter_messages(session, self.settings, active.signal_id)
                        await session.commit()
                    except Exception:  # noqa: BLE001 — notification must never break monitoring
                        self.log.warning("hunter_telegram_send_failed", signal_id=active.signal_id)
        self._active.pop(active.contract_id, None)
        self._cooldown_until[(active.contract_id, active.direction)] = now + timedelta(
            minutes=COOLDOWN_MINUTES
        )
        self.counters[{"SL_HIT": "sl_hits", "TP_HIT": "tp_hits", "EXPIRED": "expired"}[status]] += 1
        self.log.info(
            "hunter_signal_closed",
            signal_id=active.signal_id,
            symbol=active.symbol,
            direction=active.direction,
            status=status,
            price=price,
        )

    async def _maybe_trigger(self, ep: _Episode, price: float, ts: datetime) -> None:
        # cheap pre-gate before any DB round trip: direction must have started.
        # The drift/executability gate is the engine's job (its reference is the
        # setup's confirmation extreme, not the zone edge).
        if ep.direction == "up":
            moving = price >= ep.start_zone_high
        else:
            moving = price <= ep.start_zone_low
        if not moving:
            return

        # price-action confirmation (cached briefly — the same setup is re-checked
        # on every tick once the cheap gates pass)
        cache_key = (ep.contract_id, ep.timeframe, ep.direction)
        now = datetime.now(tz=UTC)
        cached = self._pa_cache.get(cache_key)
        if cached and (now - cached[0]).total_seconds() < PA_CACHE_SECONDS:
            pa = cached[1]
        else:
            bars = await self._fetch_bars(ep.contract_id, ep.timeframe)
            if len(bars) < 6:
                return
            pa = analyze_price_action(bars, ep.direction)
            self._pa_cache[cache_key] = (now, pa)

        inp = TriggerInput(
            episode_id=ep.episode_id,
            direction=ep.direction,
            timeframe=ep.timeframe,
            predicted_price=ep.predicted_price,
            episode_age_hours=(now - ep.predicted_at).total_seconds() / 3600.0,
            horizon_hours=ep.horizon_hours,
            start_zone_low=ep.start_zone_low,
            start_zone_high=ep.start_zone_high,
            features=ep.features,
            price=price,
            pressure_ratio=self._pressure_ratio(ep.symbol, ep.features.get("base_vol_per_min")),
            pa=pa,
            allow_momentum=self.settings.hunter_trigger_momentum_enabled,
            entry_style=self.settings.hunter_trigger_entry_style,
            min_net_rr=self.settings.hunter_min_planned_net_rr,
        )
        decision = evaluate(inp)
        if decision is None:
            return
        await self._create_signal(ep, decision, price, ts)

    async def _create_signal(self, ep: _Episode, decision, price: float, ts: datetime) -> None:
        assert self._database is not None
        # quality gate (battery-validated 2026-12-11): noise hours/weekdays are
        # skipped entirely — no signal row, no message (owner: quality > quantity).
        if not passes_time_gate(
            int(ts.timestamp() * 1000),
            parse_csv_ints(self.settings.hunter_skip_hours_utc),
            parse_csv_ints(self.settings.hunter_skip_weekdays_utc),
        ):
            self.counters["signals_time_gated"] = self.counters.get("signals_time_gated", 0) + 1
            return
        zone = decision.entry_zone
        if zone is None or not zone.valid:
            # geometry/width invalid: no signal row, no message (silence is valid)
            self.counters["signals_zone_invalid"] = self.counters.get("signals_zone_invalid", 0) + 1
            return
        plan = decision.plan
        async with self._database.session() as session:
            row = HunterSignal(
                contract_id=ep.contract_id,
                symbol=ep.symbol,
                episode_id=ep.episode_id,
                direction=ep.direction,
                timeframe=ep.timeframe,
                status="SIGNALLED",
                detected_at=ts,
                detected_price=Decimal(str(price)),
                entry_zone_low=Decimal(str(zone.low)),
                entry_zone_high=Decimal(str(zone.high)),
                sl_price=Decimal(str(plan.sl)),
                tp_price=Decimal(str(plan.tp)),
                target_basis=plan.target_basis,
                gross_rr=Decimal(str(plan.gross_rr)),
                net_rr=Decimal(str(plan.net_rr)),
                risk_pct=Decimal("1"),
                evidence={
                    "gates": dict(decision.gates),
                    "quality_gates": {
                        "min_net_rr": self.settings.hunter_min_planned_net_rr,
                        "skip_hours_utc": self.settings.hunter_skip_hours_utc,
                        "skip_weekdays_utc": self.settings.hunter_skip_weekdays_utc,
                    },
                    "trigger": dict(decision.evidence),
                    "episode_signs": dict(ep.signs),
                    "costs_pct": plan.costs_pct,
                    "predicted_price": ep.predicted_price,
                    # informational only — there is no time expiry (owner policy);
                    # the signal closes only when TP or SL resolves it.
                    "planned_horizon_hours": ep.horizon_hours * 2.0,
                },
            )
            session.add(row)
            await session.flush()
            signal_id = int(row.id)
            await session.commit()
        self._active[ep.contract_id] = _ActiveSignal(
            signal_id=signal_id,
            contract_id=ep.contract_id,
            symbol=ep.symbol,
            direction=ep.direction,
            sl=plan.sl,
            tp=plan.tp,
            detected_at=ts,
            expire_at=None,
            entry=float(price),
        )
        data_service = get_trigger_data_service()
        if data_service is not None:
            data_service.quality.register(
                str(signal_id),
                ep.symbol,
                "LONG" if ep.direction == "up" else "SHORT",
                ts,
                Decimal(str(price)),
                price_at_detection=Decimal(str(price)),
            )
        self.counters["signals_created"] += 1
        if self.settings.hunter_telegram_enabled:
            try:
                from titan.modules.notifications.telegram import notify_hunter_signal

                async with self._database.session() as session:
                    await notify_hunter_signal(session, self.settings, signal_id)
                    await session.commit()
            except Exception:  # noqa: BLE001 — notification must never break the engine
                self.log.warning("hunter_telegram_send_failed", signal_id=signal_id)
        self.log.info(
            "hunter_signal_created",
            signal_id=signal_id,
            symbol=ep.symbol,
            direction=ep.direction,
            timeframe=ep.timeframe,
            price=price,
            sl=plan.sl,
            tp=plan.tp,
            net_rr=plan.net_rr,
            basis=plan.target_basis,
        )

    # --------------------------------------------------------- maintenance

    async def _maintenance(self, now: datetime | None = None) -> None:
        assert self._database is not None
        now = now or datetime.now(tz=UTC)
        if (
            self._episodes_loaded_at is None
            or (now - self._episodes_loaded_at).total_seconds() >= EPISODE_RELOAD_SECONDS
        ):
            await self._load_episodes()
        # time expiry removed (owner policy): signals live until TP/SL resolves
        # them; the tick path closes them and `_load_active_signals` restores
        # them after a restart. `_decision_sweep` still handles message hygiene.
        await self._decision_sweep(now)
        # finalize due entry-quality records
        data_service = get_trigger_data_service()
        if data_service is not None:
            for signal_id in data_service.quality.due(now):
                record = data_service.quality.finalize(signal_id)
                if record is None:
                    continue
                async with self._database.session() as session:
                    row = await session.get(HunterSignal, int(signal_id))
                    if row is not None:
                        row.quality = record.as_dict()
                        await session.commit()
                self.counters["quality_finalized"] += 1

    async def _decision_sweep(self, now: datetime) -> None:
        """Owner-decision lifecycle (restart-safe, DB-driven):

        1. undecided signals past the decision window -> message deleted,
           signal closed as TIMEOUT and never tracked again;
        2. active entries whose row was closed elsewhere (bot skip) -> untracked;
        3. failed message deletions are retried while the row is recent.
        """
        assert self._database is not None
        from titan.modules.notifications.telegram import (
            delete_hunter_messages,
            dismiss_hunter_signal,
        )

        cutoff = now - timedelta(minutes=self.settings.hunter_decision_timeout_minutes)
        async with self._database.session() as session:
            pending = (
                await session.execute(
                    text(
                        """
                        SELECT id FROM hunter_signals
                        WHERE status = 'SIGNALLED' AND user_decision IS NULL
                          AND detected_at < :cutoff
                        """
                    ),
                    {"cutoff": cutoff},
                )
            ).all()
            for (signal_id,) in pending:
                result = await dismiss_hunter_signal(
                    session, self.settings, int(signal_id), decision="TIMEOUT"
                )
                if result.get("status") == "DISMISSED":
                    self.counters["timeout_dismissed"] += 1
                    self.log.info("hunter_signal_timeout", signal_id=int(signal_id))
            # untrack active entries closed by anyone else (e.g. bot skip)
            for active in list(self._active.values()):
                row = await session.get(HunterSignal, active.signal_id)
                if row is not None and row.status != "SIGNALLED":
                    self._untrack(active, now)
            # retry deletions that failed earlier (rows stay recent for 24h)
            retry = (
                await session.execute(
                    text(
                        """
                        SELECT id FROM hunter_signals
                        WHERE message_deleted_at IS NULL
                          AND (user_decision IS NULL
                               OR user_decision IN ('SKIPPED', 'TIMEOUT'))
                          AND (status = 'SKIPPED'
                               OR status IN ('TP_HIT', 'SL_HIT', 'EXPIRED'))
                          AND detected_at > :day_ago
                        """
                    ),
                    {"day_ago": now - timedelta(hours=24)},
                )
            ).all()
            for (signal_id,) in retry:
                await delete_hunter_messages(session, self.settings, int(signal_id))
            await session.commit()

    def _untrack(self, active: _ActiveSignal, now: datetime) -> None:
        self._active.pop(active.contract_id, None)
        self._cooldown_until[(active.contract_id, active.direction)] = now + timedelta(
            minutes=COOLDOWN_MINUTES
        )

    async def _maintenance_loop(self) -> None:
        while True:
            await asyncio.sleep(10)
            try:
                await self._maintenance()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.log.error("hunter_trigger_maintenance_failed", error=str(exc))

    async def _consume(self, subscription) -> None:
        async for tick in subscription:
            try:
                await self._on_tick(tick)  # type: ignore[arg-type]
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.log.error("hunter_trigger_tick_failed", error=str(exc))

    async def run(self, database: Database) -> None:
        self._database = database
        await self._load_episodes()
        await self._load_active_signals()
        from titan.hunter.data.service import get_hunter_service

        while True:
            service = get_hunter_service()
            if service is not None:
                break
            await asyncio.sleep(5)
        subscription = service.bus.subscribe("trade", maxsize=512)
        set_trigger_service(self)
        self.log.info(
            "hunter_trigger_started",
            episodes=sum(len(v) for v in self._episodes.values()),
        )
        try:
            await asyncio.gather(
                self._consume(subscription),
                self._maintenance_loop(),
            )
        finally:
            subscription.close()
            set_trigger_service(None)


# ------------------------------------------------------------------ plumbing

_trigger_service: HunterTriggerService | None = None


def set_trigger_service(service: HunterTriggerService | None) -> None:
    global _trigger_service
    _trigger_service = service


def get_trigger_service() -> HunterTriggerService | None:
    return _trigger_service


def get_trigger_data_service():
    """The live data-plane service (owns the shared EntryQualityRecorder + bus)."""
    from titan.hunter.data.service import get_hunter_service

    return get_hunter_service()
