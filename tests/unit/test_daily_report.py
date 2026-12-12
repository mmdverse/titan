from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from math import inf

import pytest

from titan.db.models import HunterSignal, NotificationSetting
from titan.modules.notifications import telegram
from titan.modules.notifications.daily_report import (
    BtcDrift,
    EngineSnapshot,
    HunterOutcome,
    HunterSnapshot,
    build_daily_results_report,
    collect_hunter_snapshot,
    compute_net_r,
    dispatch_daily_results_report,
    kpis,
    regime_label,
)

NOW = datetime(2026, 12, 11, 4, 30, tzinfo=UTC)


def test_net_r_tp_and_sl_with_costs() -> None:
    # entry 100, stop 99 (risk 1%), target 104 -> gross +4R
    tp = compute_net_r(direction="up", entry=100, sl=99, tp=104, status="TP_HIT", costs_pct=0.1)
    assert tp == pytest.approx(4 - 0.1 / 1.0)
    sl = compute_net_r(direction="up", entry=100, sl=99, tp=104, status="SL_HIT", costs_pct=0.1)
    assert sl == pytest.approx(-1 - 0.1)


def test_net_r_short_direction_and_open_or_malformed() -> None:
    # short: entry 100, stop 101, target 96 -> gross +4R
    assert compute_net_r(
        direction="down", entry=100, sl=101, tp=96, status="TP_HIT", costs_pct=None
    ) == pytest.approx(4.0)
    assert compute_net_r(direction="down", entry=100, sl=101, tp=96, status="SIGNALLED", costs_pct=0) is None
    assert compute_net_r(direction="up", entry=100, sl=100, tp=104, status="TP_HIT", costs_pct=0) is None
    assert compute_net_r(direction="up", entry=0, sl=-1, tp=1, status="SL_HIT", costs_pct=0) is None


def test_kpis_profit_factor_winrate_and_drawdown() -> None:
    result = kpis([2.0, -1.0, -1.0, 3.0])
    assert result["n"] == 4
    assert result["wr"] == pytest.approx(50.0)
    assert result["pf"] == pytest.approx(5.0 / 2.0)
    assert result["avg_r"] == pytest.approx(0.75)
    # equity 2,1,0,3 -> peak 2, trough 0 -> dd 2
    assert result["max_dd"] == pytest.approx(2.0)


def test_kpis_empty_and_all_wins() -> None:
    assert kpis([])["pf"] is None
    assert kpis([1.0, 2.0])["pf"] == inf


def test_regime_label_thresholds_and_missing_data() -> None:
    assert "نامشخص" in regime_label(BtcDrift())
    assert regime_label(BtcDrift(ret_24h_pct=-3.0, ret_7d_pct=-8.0)) == "ریزشی"
    assert regime_label(BtcDrift(ret_24h_pct=3.0, ret_7d_pct=9.0)) == "صعودی"
    assert regime_label(BtcDrift(ret_24h_pct=-0.5, ret_7d_pct=-8.0)) == "خنثی / نوسانی"


def test_report_quiet_day_is_still_reported_with_small_sample_warning() -> None:
    text = build_daily_results_report(
        now=NOW, btc=BtcDrift(-2.0, -6.0), hunter=HunterSnapshot(), engines=EngineSnapshot()
    )
    assert "گزارش روزانهٔ نتایج زنده" in text
    assert "نمونه کم" in text
    assert "ریزشی" in text
    assert "توصیهٔ معاملاتی نیست" in text
    assert "RR≥۱:۴ اثبات نشده" in text


def test_report_lists_outcomes_and_uses_only_gated_era_for_live_kpi() -> None:
    gated = [HunterOutcome("AAA-SWAP-USDT", "up", "TP_HIT", 3.0, NOW, True) for _ in range(30)] + [
        HunterOutcome("BBB-SWAP-USDT", "down", "SL_HIT", -1.0, NOW, True) for _ in range(10)
    ]
    hunter = HunterSnapshot(
        new_24h=4,
        decisions_24h={"ENTERED": 1, "SKIPPED": 1, "TIMEOUT": 1, "AWAITING": 1},
        open_now=2,
        resolved_24h=[HunterOutcome("CCC-SWAP-USDT", "down", "TP_HIT", 4.0, NOW, True)],
        pre_gate_new_24h=179,
        pre_gate_resolved_24h=63,
        pre_gate_r_24h=-24.08,
        gated_resolved=gated,
    )
    text = build_daily_results_report(
        now=NOW, btc=BtcDrift(1.0, 6.0), hunter=hunter, engines=EngineSnapshot(events_24h={"TP1": 2})
    )
    assert "CCC-SWAP-USDT" in text
    assert "n=40" in text
    assert "PF 9.00" in text  # 30 wins x +3R over 10 losses x -1R
    assert "مرجع: n=662" in text
    assert "TP1: 2" in text
    assert "پیش از استقرار گیت" in text
    assert "179 جدید" in text
    assert "۲۴ساعت (تنها" not in text


@pytest.mark.asyncio
async def test_hunter_snapshot_from_db_counts_gated_only_and_window(database) -> None:
    from tests.unit.test_expanded_engines import _contract

    async with database.session() as session:
        contract = await _contract(session, symbol="DRPT-SWAP-USDT")

        def _sig(idx: int, status: str, closed: datetime | None, gated: bool, decision: str | None):
            evidence = {"costs_pct": 0.0}
            if gated:
                evidence["quality_gates"] = {"min_net_rr": 6}
            return HunterSignal(
                contract_id=contract.id,
                symbol="DRPT-SWAP-USDT",
                direction="up",
                timeframe="15m",
                status=status,
                detected_at=NOW - timedelta(hours=2 + idx),
                detected_price=Decimal("100"),
                entry_zone_low=Decimal("99.9"),
                entry_zone_high=Decimal("100.1"),
                sl_price=Decimal("99"),
                tp_price=Decimal("106"),
                target_basis="R",
                gross_rr=Decimal("6"),
                net_rr=Decimal("6"),
                evidence=evidence,
                quality={},
                closed_at=closed,
                user_decision=decision,
            )

        session.add_all(
            [
                _sig(0, "TP_HIT", NOW - timedelta(hours=1), True, "ENTERED"),
                _sig(1, "SL_HIT", NOW - timedelta(hours=3), False, "SKIPPED"),
                _sig(2, "SIGNALLED", None, True, None),
                # resolved long ago: gated, counted in live KPI but not in the 24h list
                _sig(40, "TP_HIT", NOW - timedelta(days=5), True, None),
            ]
        )
        await session.flush()
        snap = await collect_hunter_snapshot(session, now=NOW)

    # gated-only 24h figures; the ungated SL is counted as pre-gate, never as KPI
    assert snap.new_24h == 2
    assert snap.pre_gate_new_24h == 1
    assert snap.decisions_24h.get("ENTERED") == 1
    assert snap.decisions_24h.get("AWAITING") == 1
    assert snap.open_now == 1
    assert len(snap.resolved_24h) == 1
    assert snap.pre_gate_resolved_24h == 1
    assert snap.pre_gate_r_24h < 0
    assert len(snap.gated_resolved) == 2  # gated TP (24h) + gated TP (5 days ago)


@pytest.mark.asyncio
async def test_dispatch_is_disabled_when_toggle_off(database, settings, monkeypatch) -> None:
    called: list[dict] = []

    async def fake_deliver(*args, **kwargs):
        called.append(kwargs)
        return {"status": "PROCESSED", "deliveries": [{"status": "SENT"}]}

    monkeypatch.setattr(telegram, "_deliver", fake_deliver)
    async with database.session() as session:
        session.add(
            NotificationSetting(
                category="DAILY_REPORT",
                enabled=False,
                sensitivity="BALANCED",
                min_score=55,
                timeframes=[],
                stages=[],
                chat_ids=[707],
            )
        )
        result = await dispatch_daily_results_report(session, settings, now=NOW)
    assert result == {"status": "DISABLED", "category": "DAILY_REPORT"}
    assert called == []


@pytest.mark.asyncio
async def test_dispatch_sends_once_per_day_key_when_enabled(database, settings, monkeypatch) -> None:
    called: list[dict] = []

    async def fake_deliver(*args, **kwargs):
        called.append(kwargs)
        return {"status": "PROCESSED", "deliveries": [{"status": "SENT"}]}

    monkeypatch.setattr(telegram, "_deliver", fake_deliver)
    async with database.session() as session:
        session.add(
            NotificationSetting(
                category="DAILY_REPORT",
                enabled=True,
                sensitivity="BALANCED",
                min_score=55,
                timeframes=[],
                stages=[],
                chat_ids=[707],
            )
        )
        result = await dispatch_daily_results_report(session, settings, now=NOW)
    assert result["status"] == "PROCESSED"
    assert len(called) == 1
    assert called[0]["dedupe_key"] == "daily-results-report:2026-12-11"
    assert called[0]["message_type"] == "DAILY_REPORT"
    assert called[0]["chat_ids"] == [707]
    assert "گزارش روزانهٔ نتایج زنده" in called[0]["text"]
