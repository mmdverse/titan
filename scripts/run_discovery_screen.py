"""Run a frozen-parameter, net-of-cost screening pass on TITAN's saved Toobit data.

This is a research utility, not a worker job and not an order-placement path. Run with
``python scripts/run_discovery_screen.py [data/titan.db] [output.json]``.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import sys
from datetime import timedelta
from pathlib import Path
from typing import Any

import pandas as pd
from sqlalchemy import select

from titan.core.config import Settings
from titan.db.models import BacktestRun, Contract
from titan.db.session import Database
from titan.modules.research.backtest import BacktestConfig, BacktestReport, run_backtest
from titan.modules.research.lab import DISCOVERY_SET, attach_higher_timeframe_bias, register_lab_catalog
from titan.modules.research.service import persist_backtest
from titan.modules.strategies import get_strategy

SYMBOLS = ("BTC-SWAP-USDT", "ETH-SWAP-USDT")
TIMEFRAMES = ("1m", "3m", "5m", "15m")
DIRECTIONS = ("LONG", "SHORT")


def _read_frame(connection: sqlite3.Connection, symbol: str, timeframe: str) -> pd.DataFrame:
    rows = pd.read_sql_query(
        """SELECT c.min_notional AS min_order_notional,c.step_size AS quantity_step_size,
                  c.min_quantity AS minimum_quantity,m.open_time,m.open,m.high,m.low,m.close,m.volume,
                  m.quote_volume,
                  m.taker_buy_base_volume,m.taker_buy_quote_volume
           FROM market_candles m JOIN contracts c ON c.id=m.contract_id
           WHERE c.symbol=? AND c.is_crypto=1 AND c.asset_class='CRYPTO'
             AND c.contract_type IN ('PERPETUAL','SWAP','PERP')
             AND c.trading_status='TRADING' AND c.is_active=1
             AND m.timeframe=? AND m.is_closed=1
           ORDER BY m.open_time""",
        connection,
        params=(symbol, timeframe),
        parse_dates=["open_time"],
    )
    if rows.empty:
        return pd.DataFrame()
    rows["open_time"] = pd.to_datetime(rows["open_time"], utc=True)
    for column in ("min_order_notional", "quantity_step_size", "minimum_quantity"):
        values = pd.to_numeric(rows[column], errors="coerce").dropna()
        rows.attrs[column] = float(values.iloc[0]) if not values.empty else 0.0
    rows = rows.drop(columns=["min_order_notional", "quantity_step_size", "minimum_quantity"])
    rows = rows.drop_duplicates("open_time", keep="last").set_index("open_time").sort_index()
    for column in rows.columns:
        rows[column] = pd.to_numeric(rows[column], errors="coerce")
    return rows.dropna(subset=["open", "high", "low", "close", "volume"])


def run(database_path: Path) -> tuple[dict[str, Any], list[tuple[str, str, str, str, BacktestReport]]]:
    connection = sqlite3.connect(f"file:{database_path}?mode=ro", uri=True)
    report: dict[str, Any] = {
        "suite_id": "strategy-discovery-frozen-2026-12-02-v2-19-strategies",
        "method": (
            "Frozen-default parameters; chronological 40% train / 20% validation / 40% OOS; "
            "each segment has independent 210-bar warmup and no parameter tuning."
        ),
        "costs": {
            "taker_fee_each_side": 0.0006,
            "slippage_bps_each_fill_base": 2.0,
            "impact": "backtest participation-impact model from quote volume",
            "funding": "actual Toobit observations required",
            "spread": "historical full-depth spread unavailable; not separately charged",
            "max_bar_quote_volume_participation": 0.01,
            "minimum_contract_notional": "exchange contract metadata where available",
            "stress_case": "double taker fee and base slippage",
        },
        "data": {},
        "trial_count": 0,
        "trials": [],
        "final_validation": (
            "NONE; one fixed chronological split is only a screening pass. "
            "No strategy passed independent walk-forward and forward-paper promotion gates."
        ),
    }
    persisted_reports: list[tuple[str, str, str, str, BacktestReport]] = []
    try:
        for symbol in SYMBOLS:
            hourly_frame = _read_frame(connection, symbol, "1h")
            for timeframe in TIMEFRAMES:
                frame = _read_frame(connection, symbol, timeframe)
                key = f"{symbol}:{timeframe}"
                if frame.empty:
                    report["data"][key] = {"bars": 0}
                    continue
                contract_limits = {
                    "min_order_notional": float(frame.attrs.get("min_order_notional", 0.0)),
                    "quantity_step_size": float(frame.attrs.get("quantity_step_size", 0.0)),
                    "minimum_quantity": float(frame.attrs.get("minimum_quantity", 0.0)),
                }
                frame = attach_higher_timeframe_bias(frame, hourly_frame, timeframe)
                frame.attrs.update(contract_limits)
                train_end = int(len(frame) * 0.40)
                validation_end = int(len(frame) * 0.60)
                segments = {
                    "TRAIN": frame.iloc[:train_end].copy(),
                    "VALIDATION": frame.iloc[train_end:validation_end].copy(),
                    "OOS": frame.iloc[validation_end:].copy(),
                }
                gaps = int(
                    (
                        frame.index.to_series().diff().dropna()
                        != timedelta(minutes={"1m": 1, "3m": 3, "5m": 5, "15m": 15}[timeframe])
                    ).sum()
                )
                funding_rows = pd.read_sql_query(
                    """SELECT f.funding_time,f.rate FROM funding_history f
                       JOIN contracts c ON c.id=f.contract_id WHERE c.symbol=?
                       ORDER BY f.funding_time""",
                    connection,
                    params=(symbol,),
                    parse_dates=["funding_time"],
                )
                funding_rows["funding_time"] = pd.to_datetime(funding_rows["funding_time"], utc=True)
                funding_by_segment: dict[str, list[tuple[Any, float]]] = {}
                segment_metadata: dict[str, Any] = {}
                blocked_segments: list[str] = []
                for stage, segment in segments.items():
                    events = [
                        (row.funding_time.to_pydatetime(), float(row.rate))
                        for row in funding_rows.itertuples(index=False)
                        if row.funding_time >= segment.index[0] and row.funding_time <= segment.index[-1]
                    ]
                    funding_by_segment[stage] = events
                    segment_metadata[stage] = {
                        "bars": len(segment),
                        "usable_after_210_bar_warmup": max(0, len(segment) - 210),
                        "start_utc": segment.index[0].isoformat(),
                        "end_utc": segment.index[-1].isoformat(),
                        "actual_funding_events": len(events),
                    }
                    if len(segment) < 215 or not events:
                        blocked_segments.append(stage)
                report["data"][key] = {
                    "bars_total": len(frame),
                    "start_utc": frame.index[0].isoformat(),
                    "end_utc": frame.index[-1].isoformat(),
                    "missing_or_irregular_intervals": gaps,
                    "segments": segment_metadata,
                    "hourly_context_source": (
                        "closed Toobit 1h candles; 20/50 EMA regime as-of lower-bar close"
                    ),
                    "contract_limits": contract_limits,
                }
                if blocked_segments:
                    for item in DISCOVERY_SET:
                        for direction in DIRECTIONS:
                            report["trials"].append(
                                {
                                    "symbol": symbol,
                                    "timeframe": timeframe,
                                    "strategy": item["strategy"],
                                    "direction": direction,
                                    "status": "BLOCKED_INSUFFICIENT_DATA_OR_FUNDING",
                                    "blocked_segments": blocked_segments,
                                }
                            )
                    continue
                config = BacktestConfig(
                    taker_fee_rate=0.0006,
                    maker_fee_rate=0.0002,
                    base_slippage_bps=2.0,
                    max_slippage_bps=75.0,
                    funding_mode="ACTUAL_REQUIRED",
                    warmup_bars=210,
                    max_bar_volume_participation=0.01,
                    min_order_notional=contract_limits["min_order_notional"],
                    quantity_step_size=contract_limits["quantity_step_size"],
                    minimum_quantity=contract_limits["minimum_quantity"],
                )
                stress_config = BacktestConfig(
                    taker_fee_rate=0.0012,
                    maker_fee_rate=0.0004,
                    base_slippage_bps=4.0,
                    max_slippage_bps=75.0,
                    funding_mode="ACTUAL_REQUIRED",
                    warmup_bars=210,
                    max_bar_volume_participation=0.01,
                    min_order_notional=contract_limits["min_order_notional"],
                    quantity_step_size=contract_limits["quantity_step_size"],
                    minimum_quantity=contract_limits["minimum_quantity"],
                )
                for item in DISCOVERY_SET:
                    for direction in DIRECTIONS:
                        name = item["strategy"]
                        try:
                            segment_reports: dict[str, BacktestReport] = {}
                            for stage, segment in segments.items():
                                segment_reports[stage] = run_backtest(
                                    segment,
                                    get_strategy(name),
                                    direction=direction,
                                    timeframe=timeframe,
                                    config=config,
                                    funding_events=funding_by_segment[stage],
                                )
                            oos_report = segment_reports["OOS"]
                            stress_backtest = run_backtest(
                                segments["OOS"],
                                get_strategy(name),
                                direction=direction,
                                timeframe=timeframe,
                                config=stress_config,
                                funding_events=funding_by_segment["OOS"],
                            )
                            persisted_reports.extend(
                                [
                                    (symbol, timeframe, direction, stage, stage_report)
                                    for stage, stage_report in segment_reports.items()
                                ]
                            )
                            persisted_reports.append(
                                (symbol, timeframe, direction, "OOS_DOUBLE_COST", stress_backtest)
                            )
                            report["trials"].append(
                                {
                                    "symbol": symbol,
                                    "timeframe": timeframe,
                                    "strategy": name,
                                    "direction": direction,
                                    "family_hypothesis": item["hypothesis"],
                                    "status": "SCREENED",
                                    "segments": {
                                        stage: {
                                            "data_start": item_report.data_start.isoformat(),
                                            "data_end": item_report.data_end.isoformat(),
                                            "fingerprint": item_report.data_fingerprint,
                                            "metrics": item_report.metrics,
                                            "warnings": item_report.warnings,
                                        }
                                        for stage, item_report in segment_reports.items()
                                    },
                                    "metrics": oos_report.metrics,
                                    "fingerprint": oos_report.data_fingerprint,
                                    "double_cost_stress": {
                                        "metrics": stress_backtest.metrics,
                                        "data_fingerprint": stress_backtest.data_fingerprint,
                                    },
                                    "costs": {
                                        "fees": oos_report.metrics["total_fees"],
                                        "slippage": oos_report.metrics["total_slippage"],
                                        "funding": oos_report.metrics["total_funding"],
                                    },
                                }
                            )
                        except (ValueError, KeyError) as error:
                            report["trials"].append(
                                {
                                    "symbol": symbol,
                                    "timeframe": timeframe,
                                    "strategy": name,
                                    "direction": direction,
                                    "status": "BLOCKED_OR_ERROR",
                                    "reason": str(error),
                                }
                            )
        report["trial_count"] = len(report["trials"])
        report["stress_case_count"] = len([item for item in report["trials"] if item["status"] == "SCREENED"])
        report["backtest_simulations"] = report["trial_count"] * 3 + report["stress_case_count"]
        report["frozen_strategies"] = [item["strategy"] for item in DISCOVERY_SET]
        report["symbols"] = list(SYMBOLS)
        report["timeframes"] = list(TIMEFRAMES)
        report["directions"] = list(DIRECTIONS)
        return report, persisted_reports
    finally:
        connection.close()


async def _persist_results(
    database_url: str,
    records: list[tuple[str, str, str, str, BacktestReport]],
) -> dict[str, int]:
    settings = Settings(database_url=database_url)
    database = Database(settings)
    inserted = existing = 0
    try:
        async with database.session() as session:
            definitions = await register_lab_catalog(session)
            contract_cache: dict[str, Contract] = {}
            for symbol, timeframe, direction, lab_stage, report in records:
                contract = contract_cache.get(symbol)
                if contract is None:
                    contract = await session.scalar(select(Contract).where(Contract.symbol == symbol))
                    if contract is None:
                        raise ValueError(f"contract missing during persistence: {symbol}")
                    contract_cache[symbol] = contract
                definition = definitions[report.strategy]
                prior = await session.scalar(
                    select(BacktestRun.id).where(
                        BacktestRun.strategy_id == definition.id,
                        BacktestRun.contract_id == contract.id,
                        BacktestRun.direction == direction,
                        BacktestRun.timeframe == timeframe,
                        BacktestRun.data_fingerprint == report.data_fingerprint,
                    )
                )
                if prior is not None:
                    existing += 1
                    continue
                run = await persist_backtest(
                    session,
                    strategy=definition,
                    contract=contract,
                    report=report,
                    direction=direction,
                    timeframe=timeframe,
                )
                run.parameters = {
                    **run.parameters,
                    "lab": {
                        "stage": lab_stage,
                        "suite": "strategy-discovery-frozen-2026-12-02-v2-19-strategies",
                        "execution": "PAPER_BACKTEST_ONLY",
                    },
                }
                inserted += 1
    finally:
        await database.dispose()
    return {"inserted_runs": inserted, "already_present": existing}


def main() -> None:
    args = [arg for arg in sys.argv[1:] if arg != "--persist"]
    persist = "--persist" in sys.argv[1:]
    database_path = Path(args[0]) if args else Path("data/titan.db")
    output_path = Path(args[1]) if len(args) > 1 else Path("docs/reports/strategy-discovery-screen.json")
    result, persisted_reports = run(database_path)
    if persist:
        database_url = f"sqlite+aiosqlite:///{database_path.absolute()}"
        result["database_persistence"] = asyncio.run(_persist_results(database_url, persisted_reports))
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(result, indent=2, ensure_ascii=False, default=str) + "\n")
    screened = sum(1 for trial in result["trials"] if trial["status"] == "SCREENED")
    print(
        json.dumps(
            {
                "output": str(output_path),
                "trials": result["trial_count"],
                "screened": screened,
                "backtest_simulations": result["backtest_simulations"],
                "database_persistence": result.get("database_persistence"),
            }
        )
    )


if __name__ == "__main__":
    main()
