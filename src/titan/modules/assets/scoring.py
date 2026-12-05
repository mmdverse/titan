import math
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from statistics import mean, pstdev
from typing import Any

from pydantic import BaseModel, Field, model_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from titan.db.models import (
    ApiHealthLog,
    AssetRanking,
    AssetRotationHistory,
    AssetScore,
    Contract,
    DataQualityReport,
    MarketTicker,
    OrderBookSnapshot,
)
from titan.domain.enums import AssetTier
from titan.exchange.toobit.client import ToobitPublicClient


class ScoringWeights(BaseModel):
    liquidity: float = Field(default=25, ge=0, le=100)
    volume: float = Field(default=20, ge=0, le=100)
    volatility: float = Field(default=15, ge=0, le=100)
    spread: float = Field(default=15, ge=0, le=100)
    open_interest: float = Field(default=10, ge=0, le=100)
    funding: float = Field(default=5, ge=0, le=100)
    data_quality: float = Field(default=5, ge=0, le=100)
    reliability: float = Field(default=5, ge=0, le=100)

    @model_validator(mode="after")
    def total_must_be_100(self) -> "ScoringWeights":
        total = sum(self.model_dump().values())
        if not math.isclose(total, 100.0):
            raise ValueError(f"asset scoring weights must sum to 100, got {total}")
        return self


class HardFilterConfig(BaseModel):
    min_quote_volume_24h: float = Field(default=100_000, ge=0)
    max_spread_bps: float = Field(default=15, gt=0)
    min_depth_notional: float = Field(default=20_000, ge=0)
    min_history_bars: int = Field(default=200, ge=20)
    min_data_quality: float = Field(default=95, ge=0, le=100)
    max_daily_range_percent: float = Field(default=60, gt=0)
    min_core_score: float = Field(default=60, ge=0, le=100)
    require_open_interest: bool = True


@dataclass(slots=True)
class AssetEvaluation:
    contract: Contract
    score: float
    components: dict[str, float]
    eligible: bool
    failures: list[str]
    quote_volume: float | None
    spread_bps: float | None
    depth_notional: float | None
    daily_range_percent: float | None
    history_bars: int
    data_quality: float | None
    funding_rate: float | None
    open_interest_notional: float | None
    opportunity_score: float = 0.0
    opportunity_reasons: list[str] | None = None


def _float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if math.isfinite(result) else None


def _percentile_scores(values: dict[int, float | None], *, inverse: bool = False) -> dict[int, float]:
    valid = {key: value for key, value in values.items() if value is not None and math.isfinite(value)}
    if not valid:
        return {key: 0.0 for key in values}
    ordered = sorted(valid.items(), key=lambda item: item[1])
    denominator = max(1, len(ordered) - 1)
    ranks: dict[int, float] = {}
    position = 0
    while position < len(ordered):
        end = position
        while end + 1 < len(ordered) and ordered[end + 1][1] == ordered[position][1]:
            end += 1
        percentile = ((position + end) / 2) / denominator
        if inverse:
            percentile = 1 - percentile
        for index in range(position, end + 1):
            ranks[ordered[index][0]] = percentile
        position = end + 1
    return {key: ranks.get(key, 0.0) for key in values}


def _log_values(values: dict[int, float | None]) -> dict[int, float | None]:
    return {
        key: math.log1p(value) if value is not None and value >= 0 else None for key, value in values.items()
    }


async def _latest_tickers(session: AsyncSession) -> dict[int, MarketTicker]:
    from titan.modules.market_data.queries import latest_tickers_by_contract

    return await latest_tickers_by_contract(session)


async def _history_stats(session: AsyncSession, observed_at: datetime) -> dict[int, dict[str, Any]]:
    from titan.modules.market_data.queries import SCORING_CANDLE_COLUMNS, window_candle_select

    # Stream in contract order, retaining one contract rather than the entire
    # 45-day market history. The existing calculation is intentionally unchanged.
    since = observed_at - timedelta(days=45)
    query = window_candle_select(
        session.get_bind().dialect.name,
        timeframe="1h",
        since=since,
        columns=SCORING_CANDLE_COLUMNS,
    ).execution_options(yield_per=1000)
    result = await session.stream(query)
    stats: dict[int, dict[str, Any]] = {}
    current_id: int | None = None
    values: list[Any] = []

    def finalize(contract_id: int, rows: list[Any]) -> None:
        quote_volumes = [float(row.quote_volume) for row in rows if row.quote_volume is not None]
        consistency = 0.0
        if len(quote_volumes) >= 20 and mean(quote_volumes) > 0:
            consistency = max(0.0, min(1.0, 1 - pstdev(quote_volumes) / mean(quote_volumes)))
        ranges = [
            float((row.high - row.low) / row.close * 100) for row in rows[-24:] if row.close and row.close > 0
        ]
        stats[contract_id] = {
            "bars": len(rows),
            "volume_consistency": consistency,
            "average_hourly_range_percent": mean(ranges) if ranges else None,
            "latest_24h_quote_volume": sum(quote_volumes[-24:]) if quote_volumes else None,
            "average_24h_quote_volume": (
                mean([sum(quote_volumes[i : i + 24]) for i in range(0, len(quote_volumes) - 23, 24)])
                if len(quote_volumes) >= 24
                else None
            ),
        }

    try:
        async for row in result:
            if current_id is not None and row.contract_id != current_id:
                finalize(current_id, values)
                values = []
            current_id = row.contract_id
            values.append(row)
        if current_id is not None:
            finalize(current_id, values)
    finally:
        await result.close()
    return stats


async def _latest_quality(session: AsyncSession) -> dict[int, DataQualityReport]:
    from titan.modules.market_data.queries import latest_quality_by_contract

    return await latest_quality_by_contract(session)


async def _oi_changes(session: AsyncSession, observed_at: datetime) -> dict[int, float]:
    from titan.modules.market_data.queries import recent_oi_by_contract

    grouped = await recent_oi_by_contract(session, limit=2, since=observed_at - timedelta(days=2))
    changes: dict[int, float] = {}
    for contract_id, values in grouped.items():
        if len(values) >= 2 and values[1] > 0:
            changes[contract_id] = float((values[0] - values[1]) / values[1] * 100)
    return changes


async def capture_order_books(
    session: AsyncSession,
    client: ToobitPublicClient,
    contracts: list[Contract],
    observed_at: datetime,
) -> dict[int, dict[str, float | None]]:
    import asyncio

    results = await asyncio.gather(
        *(client.order_book(contract.symbol, limit=20) for contract in contracts), return_exceptions=True
    )
    metrics: dict[int, dict[str, float | None]] = {}
    failures = 0
    for contract, result in zip(contracts, results, strict=True):
        if isinstance(result, BaseException):
            failures += 1
            continue
        bid_depth = sum(float(price * quantity) for price, quantity in result.bids)
        ask_depth = sum(float(price * quantity) for price, quantity in result.asks)
        best_bid = result.bids[0][0] if result.bids else None
        best_ask = result.asks[0][0] if result.asks else None
        spread_bps = None
        if best_bid is not None and best_ask is not None and best_bid > 0 and best_ask >= best_bid:
            midpoint = (best_bid + best_ask) / 2
            spread_bps = float((best_ask - best_bid) / midpoint * 10_000) if midpoint > 0 else None
        imbalance = (bid_depth - ask_depth) / (bid_depth + ask_depth) if bid_depth + ask_depth > 0 else 0.0
        session.add(
            OrderBookSnapshot(
                contract_id=contract.id,
                observed_at=observed_at,
                # Full 20-level depth is aggregated into the notional/imbalance columns below;
                # no reader consumes raw level arrays from DB, so retain top-of-book only.
                bids=[[str(price), str(quantity)] for price, quantity in result.bids[:1]],
                asks=[[str(price), str(quantity)] for price, quantity in result.asks[:1]],
                spread_bps=Decimal(str(spread_bps)) if spread_bps is not None else None,
                bid_depth_notional=Decimal(str(bid_depth)),
                ask_depth_notional=Decimal(str(ask_depth)),
                imbalance=Decimal(str(imbalance)),
            )
        )
        metrics[contract.id] = {
            "bid_depth": bid_depth,
            "ask_depth": ask_depth,
            "depth_notional": min(bid_depth, ask_depth),
            "spread_bps": spread_bps,
            "imbalance": imbalance,
        }
    session.add(
        ApiHealthLog(
            service="toobit-orderbook-batch",
            healthy=failures < len(contracts),
            latency_ms=client.metrics.get("last_latency_ms"),
            error=None if failures == 0 else f"{failures}/{len(contracts)} order-book requests failed",
        )
    )
    await session.flush()
    return metrics


async def evaluate_assets(
    session: AsyncSession,
    client: ToobitPublicClient,
    *,
    observed_at: datetime | None = None,
    weights: ScoringWeights | None = None,
    filters: HardFilterConfig | None = None,
    fetch_orderbooks: bool = True,
) -> list[AssetEvaluation]:
    weights = weights or ScoringWeights()
    filters = filters or HardFilterConfig()
    observed_at = observed_at or datetime.now(tz=UTC)
    contracts = (
        await session.scalars(
            select(Contract).where(
                Contract.is_active.is_(True),
                Contract.is_crypto.is_(True),
                Contract.quote_asset == "USDT",
                Contract.settle_asset == "USDT",
                Contract.contract_type == "PERPETUAL",
            )
        )
    ).all()
    if not contracts:
        return []
    tickers = await _latest_tickers(session)
    history = await _history_stats(session, observed_at)
    quality = await _latest_quality(session)
    oi_changes = await _oi_changes(session, observed_at)
    orderbooks: dict[int, dict[str, float | None]] = {}
    if fetch_orderbooks:

        def liquidity_key(contract: Contract) -> float:
            ticker = tickers.get(contract.id)
            if ticker is None or ticker.quote_volume_24h is None:
                return -1.0
            value = _float(ticker.quote_volume_24h)
            return value if value is not None else -1.0

        liquid_candidates = sorted(contracts, key=liquidity_key, reverse=True)[:200]
        # All DB reads above are complete; release the read tx before 200 order-book HTTP calls.
        await session.commit()
        orderbooks = await capture_order_books(session, client, liquid_candidates, observed_at)

    raw: dict[int, dict[str, float | None]] = {}
    for contract in contracts:
        ticker = tickers.get(contract.id)
        book = orderbooks.get(contract.id, {})
        hist = history.get(contract.id, {})
        quote_volume = _float(ticker.quote_volume_24h) if ticker else None
        spread_bps = book.get("spread_bps")
        if spread_bps is None and ticker:
            spread_bps = _float(ticker.spread_bps)
        depth = book.get("depth_notional")
        if depth is None and ticker and ticker.bid_quantity is not None and ticker.ask_quantity is not None:
            bid_notional = _float(ticker.bid_quantity * ticker.bid_price) if ticker.bid_price else None
            ask_notional = _float(ticker.ask_quantity * ticker.ask_price) if ticker.ask_price else None
            if bid_notional is not None and ask_notional is not None:
                depth = min(bid_notional, ask_notional)
        last = _float(ticker.last_price) if ticker else None
        high = _float(ticker.high_24h) if ticker else None
        low = _float(ticker.low_24h) if ticker else None
        daily_range = (
            (high - low) / last * 100
            if high is not None and low is not None and last is not None and last > 0
            else None
        )
        open_interest_base = _float(ticker.open_interest) if ticker else None
        open_interest_notional = (
            open_interest_base * last
            if open_interest_base is not None and last is not None and last > 0
            else None
        )
        raw[contract.id] = {
            "quote_volume": quote_volume,
            "depth": depth,
            "spread_bps": spread_bps,
            "open_interest_notional": open_interest_notional,
            "funding_rate": _float(ticker.funding_rate) if ticker else None,
            "daily_range": daily_range,
            "volume_consistency": hist.get("volume_consistency"),
            "history_bars": hist.get("bars", 0),
            "data_quality": _float(quality[contract.id].score) if contract.id in quality else None,
            "last_price": last,
            "stale": 1.0 if ticker is None or ticker.is_stale else 0.0,
            "oi_change": oi_changes.get(contract.id),
            "latest_24h_quote_volume": hist.get("latest_24h_quote_volume"),
            "average_24h_quote_volume": hist.get("average_24h_quote_volume"),
            "average_hourly_range": hist.get("average_hourly_range_percent"),
        }

    volume_ranks = _percentile_scores(_log_values({key: value["quote_volume"] for key, value in raw.items()}))
    depth_ranks = _percentile_scores(_log_values({key: value["depth"] for key, value in raw.items()}))
    oi_ranks = _percentile_scores(
        _log_values({key: value["open_interest_notional"] for key, value in raw.items()})
    )
    spread_ranks = _percentile_scores({key: value["spread_bps"] for key, value in raw.items()}, inverse=True)

    evaluations: list[AssetEvaluation] = []
    for contract in contracts:
        values = raw[contract.id]
        quote_volume = values["quote_volume"]
        depth = values["depth"]
        spread_bps = values["spread_bps"]
        daily_range = values["daily_range"]
        history_bars = int(values["history_bars"] or 0)
        data_quality = values["data_quality"]
        funding_rate = values["funding_rate"]
        open_interest_notional = values["open_interest_notional"]

        volatility_score = 0.0
        if daily_range is not None:
            if daily_range <= 15:
                volatility_score = min(1.0, daily_range / 8)
            else:
                volatility_score = max(0.0, 1 - (daily_range - 15) / 45)
        funding_score = max(0.0, 1 - abs(funding_rate) / 0.003) if funding_rate is not None else 0.0
        reliability = 1.0
        if values["stale"]:
            reliability -= 0.7
        if contract.metadata_json is None:
            reliability -= 0.3
        reliability = max(0.0, reliability)
        components = {
            "liquidity": weights.liquidity * depth_ranks[contract.id],
            "volume": weights.volume
            * (0.75 * volume_ranks[contract.id] + 0.25 * float(values["volume_consistency"] or 0)),
            "volatility": weights.volatility * volatility_score,
            "spread": weights.spread * spread_ranks[contract.id],
            "open_interest": weights.open_interest * oi_ranks[contract.id],
            "funding": weights.funding * funding_score,
            "data_quality": weights.data_quality * ((data_quality or 0) / 100),
            "reliability": weights.reliability * reliability,
        }
        score = round(sum(components.values()), 4)
        failures: list[str] = []
        if quote_volume is None or quote_volume < filters.min_quote_volume_24h:
            failures.append("INSUFFICIENT_VOLUME")
        if spread_bps is None or spread_bps > filters.max_spread_bps:
            failures.append("EXCESSIVE_OR_UNKNOWN_SPREAD")
        if depth is None or depth < filters.min_depth_notional:
            failures.append("INSUFFICIENT_ORDER_BOOK_DEPTH")
        if history_bars < filters.min_history_bars:
            failures.append("INSUFFICIENT_HISTORY")
        if data_quality is None or data_quality < filters.min_data_quality:
            failures.append("POOR_DATA_QUALITY")
        if daily_range is None or daily_range > filters.max_daily_range_percent:
            failures.append("UNCONTROLLABLE_OR_UNKNOWN_VOLATILITY")
        if values["stale"]:
            failures.append("STALE_OR_MISSING_TICKER")
        if filters.require_open_interest and open_interest_notional is None:
            failures.append("MISSING_OPEN_INTEREST")
        if not contract.tick_size or not contract.step_size or not contract.contract_size:
            failures.append("INVALID_CONTRACT_METADATA")

        opportunity_reasons: list[str] = []
        opportunity_components: list[float] = []
        average_volume = values["average_24h_quote_volume"]
        latest_volume = values["latest_24h_quote_volume"]
        if average_volume and latest_volume and average_volume > 0:
            ratio = latest_volume / average_volume
            if ratio >= 1.5:
                opportunity_reasons.append("VOLUME_EXPANSION")
                opportunity_components.append(min(1.0, ratio / 3))
        average_range = values["average_hourly_range"]
        if average_range and daily_range and average_range > 0:
            expansion = daily_range / (average_range * 24)
            if expansion >= 1.5:
                opportunity_reasons.append("VOLATILITY_EXPANSION")
                opportunity_components.append(min(1.0, expansion / 3))
        if values["oi_change"] is not None and abs(values["oi_change"]) >= 5:
            opportunity_reasons.append("OI_EXPANSION" if values["oi_change"] > 0 else "OI_CONTRACTION")
            opportunity_components.append(min(1.0, abs(values["oi_change"]) / 20))
        if funding_rate is not None and abs(funding_rate) >= 0.001:
            opportunity_reasons.append("FUNDING_ANOMALY")
            opportunity_components.append(min(1.0, abs(funding_rate) / 0.003))
        if daily_range is not None and daily_range >= 10 and quote_volume is not None:
            opportunity_reasons.append("LARGE_DAILY_MOVEMENT")
            opportunity_components.append(min(1.0, daily_range / 30))
        opportunity_score = max(opportunity_components, default=0.0)

        evaluations.append(
            AssetEvaluation(
                contract=contract,
                score=score,
                components=components,
                eligible=not failures,
                failures=failures,
                quote_volume=quote_volume,
                spread_bps=spread_bps,
                depth_notional=depth,
                daily_range_percent=daily_range,
                history_bars=history_bars,
                data_quality=data_quality,
                funding_rate=funding_rate,
                open_interest_notional=open_interest_notional,
                opportunity_score=opportunity_score,
                opportunity_reasons=opportunity_reasons,
            )
        )
    return evaluations


async def persist_asset_scores(
    session: AsyncSession,
    evaluations: list[AssetEvaluation],
    observed_at: datetime,
    *,
    rollup_hourly: bool = True,
) -> None:
    from titan.modules.market_data.queries import is_hourly_anchor, latest_states_by_key

    previous: dict[tuple[Any, ...], tuple[Any, ...]] = {}
    anchor = not rollup_hourly or is_hourly_anchor(observed_at)
    if rollup_hourly and not anchor and evaluations:
        previous = await latest_states_by_key(
            session,
            model=AssetScore,
            key_columns=(AssetScore.contract_id,),
            value_columns=(AssetScore.eligible, AssetScore.hard_filter_failures),
            contract_ids=[ev.contract.id for ev in evaluations],
        )
    for evaluation in evaluations:
        # Contract.asset_score is consumed live by strategies/core-intelligence; skip no-op ORM
        # dirtying so unchanged contracts are not row-locked against concurrent SMD quality writes.
        new_score = Decimal(str(evaluation.score))
        if evaluation.contract.asset_score != new_score:
            evaluation.contract.asset_score = new_score
        if not anchor:
            prior = previous.get((evaluation.contract.id,))
            if (
                prior is not None
                and prior[0] == evaluation.eligible
                and list(prior[1] or []) == list(evaluation.failures)
            ):
                continue
        session.add(
            AssetScore(
                contract_id=evaluation.contract.id,
                observed_at=observed_at,
                total_score=Decimal(str(evaluation.score)),
                components=evaluation.components,
                eligible=evaluation.eligible,
                hard_filter_failures=evaluation.failures,
            )
        )
    await session.flush()


async def select_tiers(
    session: AsyncSession,
    evaluations: list[AssetEvaluation],
    *,
    observed_at: datetime | None = None,
    filters: HardFilterConfig | None = None,
    max_core: int = 50,
    max_watchlist: int = 30,
    hysteresis_rank_buffer: int = 15,
    replacement_threshold: float = 3.0,
    minimum_holding_hours: int = 6,
) -> dict[str, Any]:
    filters = filters or HardFilterConfig()
    observed_at = observed_at or datetime.now(tz=UTC)
    previous_state = {
        evaluation.contract.id: (
            evaluation.contract.tier,
            evaluation.contract.rank,
            evaluation.contract.asset_score,
        )
        for evaluation in evaluations
    }
    eligible = sorted(
        (evaluation for evaluation in evaluations if evaluation.eligible),
        key=lambda item: (-item.score, item.contract.symbol),
    )
    for rank, evaluation in enumerate(eligible, start=1):
        evaluation.contract.rank = rank
    eligible_ids = {evaluation.contract.id for evaluation in eligible}
    for evaluation in evaluations:
        if evaluation.contract.id not in eligible_ids:
            evaluation.contract.rank = None

    current_core = {
        evaluation.contract.id: evaluation
        for evaluation in evaluations
        if evaluation.contract.tier == AssetTier.CORE and evaluation.eligible
    }
    from titan.modules.market_data.queries import (
        is_hourly_anchor,
        latest_core_rotation_entries,
        latest_states_by_key,
    )

    last_core_entry = {
        contract_id: value.replace(tzinfo=UTC) if value.tzinfo is None else value
        for contract_id, value in (await latest_core_rotation_entries(session)).items()
    }

    selected = [evaluation for evaluation in eligible if evaluation.score >= filters.min_core_score][
        :max_core
    ]
    selected_ids = {evaluation.contract.id for evaluation in selected}
    protected: list[AssetEvaluation] = []
    for contract_id, evaluation in current_core.items():
        rank = evaluation.contract.rank or 10_000
        held_hours = (
            (observed_at - last_core_entry[contract_id]).total_seconds() / 3600
            if contract_id in last_core_entry
            else minimum_holding_hours
        )
        if held_hours < minimum_holding_hours:
            protected.append(evaluation)
        elif rank <= max_core + hysteresis_rank_buffer and evaluation.score >= filters.min_core_score - 5:
            protected.append(evaluation)

    for incumbent in sorted(protected, key=lambda item: item.contract.rank or 10_000, reverse=True):
        if incumbent.contract.id in selected_ids:
            continue
        replaceable = [item for item in selected if item.contract.id not in current_core]
        if not replaceable:
            continue
        weakest_new = min(replaceable, key=lambda item: item.score)
        if incumbent.score >= weakest_new.score - replacement_threshold:
            selected.remove(weakest_new)
            selected_ids.remove(weakest_new.contract.id)
            selected.append(incumbent)
            selected_ids.add(incumbent.contract.id)

    selected = sorted(selected, key=lambda item: (-item.score, item.contract.symbol))[:max_core]
    selected_ids = {evaluation.contract.id for evaluation in selected}
    for rank, evaluation in enumerate(selected, start=1):
        if evaluation.contract.rank != rank:
            evaluation.contract.rank = rank

    watchlist_candidates = [
        evaluation
        for evaluation in eligible
        if evaluation.contract.id not in selected_ids and evaluation.opportunity_score >= 0.5
    ]
    watchlist_candidates.sort(key=lambda item: (-item.opportunity_score, -item.score, item.contract.symbol))
    watchlist = watchlist_candidates[:max_watchlist]
    watchlist_ids = {evaluation.contract.id for evaluation in watchlist}

    anchor = is_hourly_anchor(observed_at)
    previous_rankings: dict[tuple[Any, ...], tuple[Any, ...]] = {}
    if not anchor and evaluations:
        previous_rankings = await latest_states_by_key(
            session,
            model=AssetRanking,
            key_columns=(AssetRanking.contract_id,),
            value_columns=(AssetRanking.tier, AssetRanking.rank),
            contract_ids=[ev.contract.id for ev in evaluations],
        )

    changes: list[dict[str, Any]] = []
    for evaluation in evaluations:
        contract = evaluation.contract
        old_tier, old_rank, old_score = previous_state[contract.id]
        if contract.id in selected_ids:
            new_tier = AssetTier.CORE
            reason = f"Eligible quality rank {contract.rank} with score {evaluation.score:.2f}"
        elif contract.id in watchlist_ids:
            new_tier = AssetTier.WATCHLIST
            reason = "Opportunity: " + ", ".join(evaluation.opportunity_reasons or [])
        elif not evaluation.eligible:
            new_tier = (
                AssetTier.DATA_ERROR
                if "STALE_OR_MISSING_TICKER" in evaluation.failures
                else AssetTier.UNIVERSE
            )
            reason = "Not Core eligible: " + ", ".join(evaluation.failures)
        else:
            new_tier = AssetTier.UNIVERSE
            reason = f"Eligible but outside Core/Watchlist; score {evaluation.score:.2f}"
        if contract.tier != new_tier:
            contract.tier = new_tier
        if contract.selection_reason != reason:
            contract.selection_reason = reason
        if old_tier != new_tier:
            session.add(
                AssetRotationHistory(
                    contract_id=contract.id,
                    observed_at=observed_at,
                    from_tier=old_tier,
                    to_tier=new_tier,
                    old_rank=old_rank,
                    new_rank=contract.rank,
                    old_score=old_score,
                    new_score=Decimal(str(evaluation.score)),
                    reason=reason,
                )
            )
            changes.append(
                {
                    "symbol": contract.symbol,
                    "from": old_tier,
                    "to": new_tier,
                    "rank": contract.rank,
                    "score": evaluation.score,
                    "reason": reason,
                }
            )
        if not anchor:
            prior = previous_rankings.get((contract.id,))
            if prior is not None:
                prev_tier, prev_rank = prior[0], prior[1]
                meaningful_rank_change = (prev_rank or 10_000) <= 80 or (contract.rank or 10_000) <= 80
                if str(prev_tier) == str(new_tier) and not (
                    meaningful_rank_change and prev_rank != contract.rank
                ):
                    continue
        session.add(
            AssetRanking(
                contract_id=contract.id,
                observed_at=observed_at,
                tier=new_tier,
                rank=contract.rank,
                score=Decimal(str(evaluation.score)),
                reason=reason,
            )
        )
    await session.flush()
    return {
        "observed_at": observed_at,
        "scored": len(evaluations),
        "eligible": len(eligible),
        "core": len(selected),
        "watchlist": len(watchlist),
        "core_symbols": [evaluation.contract.symbol for evaluation in selected],
        "watchlist_symbols": [evaluation.contract.symbol for evaluation in watchlist],
        "changes": changes,
        "top": [
            {
                "rank": rank,
                "symbol": evaluation.contract.symbol,
                "score": evaluation.score,
                "components": evaluation.components,
                "quote_volume": evaluation.quote_volume,
                "spread_bps": evaluation.spread_bps,
                "depth_notional": evaluation.depth_notional,
            }
            for rank, evaluation in enumerate(selected, start=1)
        ],
    }


async def refresh_asset_intelligence(
    session: AsyncSession,
    client: ToobitPublicClient,
    *,
    observed_at: datetime | None = None,
    weights: ScoringWeights | None = None,
    filters: HardFilterConfig | None = None,
    fetch_orderbooks: bool = True,
) -> dict[str, Any]:
    observed_at = observed_at or datetime.now(tz=UTC)
    evaluations = await evaluate_assets(
        session,
        client,
        observed_at=observed_at,
        weights=weights,
        filters=filters,
        fetch_orderbooks=fetch_orderbooks,
    )
    await persist_asset_scores(session, evaluations, observed_at)
    return await select_tiers(session, evaluations, observed_at=observed_at, filters=filters)


__all__ = [
    "AssetEvaluation",
    "HardFilterConfig",
    "ScoringWeights",
    "capture_order_books",
    "evaluate_assets",
    "persist_asset_scores",
    "refresh_asset_intelligence",
    "select_tiers",
]
