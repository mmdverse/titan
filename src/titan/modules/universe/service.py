from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Any, cast

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from titan.db.models import Contract, Exchange
from titan.domain.enums import AssetTier
from titan.modules.universe.classification import classify_asset
from titan.modules.universe.schemas import ContractSpec, UniverseSyncResult


def to_decimal(value: Any) -> Decimal | None:
    if value is None or value == "":
        return None
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return result if result.is_finite() else None


def _filter(raw: dict, filter_type: str) -> dict:
    return next((item for item in raw.get("filters", []) if item.get("filterType") == filter_type), {})


_LISTING_KEYS = ("launchTime", "onboardTime", "listingTime", "launchTimestamp")


def _parse_listed_at(raw: dict[str, Any]) -> datetime | None:
    """Extract the contract listing timestamp (milliseconds since epoch) if the exchange exposes it.

    Toobit ``exchangeInfo`` exposes ``launchTime`` only for some contracts; older listings omit it.
    Never invent a listing date from price history — an unverifiable start is not a verified one.
    """
    for key in _LISTING_KEYS:
        value = raw.get(key)
        if value is None:
            continue
        try:
            millis = int(str(value).strip())
        except (TypeError, ValueError):
            continue
        if millis <= 0:
            continue
        try:
            return datetime.fromtimestamp(millis / 1000, tz=UTC)
        except (OverflowError, OSError, ValueError):
            continue
    return None


def parse_contract(raw: dict) -> ContractSpec:
    symbol = str(raw.get("symbol", ""))
    if not symbol:
        raise ValueError("contract has no symbol")
    contract_type_raw = str(
        raw.get("contractType") or raw.get("contract_type") or raw.get("type") or ""
    ).upper()
    expiry_raw = raw.get("expiryDate") or raw.get("deliveryTime") or raw.get("expireTime")
    has_expiry = False
    if expiry_raw not in (None, "", 0, "0"):
        try:
            has_expiry = float(str(expiry_raw)) > 0
        except (TypeError, ValueError):
            has_expiry = True
    perpetual = contract_type_raw in {"PERPETUAL", "PERPETUAL_SWAP", "SWAP"} or (
        not contract_type_raw and not has_expiry and "-SWAP-" in symbol
    )
    base = str(raw.get("underlying") or raw.get("baseAsset") or "")
    quote = str(raw.get("quoteAsset") or "")
    settle = str(raw.get("marginToken") or "")
    classification = classify_asset(raw, base)
    price_filter = _filter(raw, "PRICE_FILTER")
    lot_filter = _filter(raw, "LOT_SIZE")
    notional_filter = _filter(raw, "MIN_NOTIONAL")
    tick_size = to_decimal(price_filter.get("tickSize"))
    step_size = to_decimal(lot_filter.get("stepSize"))
    min_quantity = to_decimal(lot_filter.get("minQty"))
    contract_size = to_decimal(raw.get("contractMultiplier"))
    is_usdt_perpetual = (
        classification.is_crypto
        and quote == "USDT"
        and settle == "USDT"
        and raw.get("inverse") is False
        and perpetual
    )
    is_crypto_perpetual = (
        classification.is_crypto
        and perpetual
        and raw.get("inverse") is False
        and quote == settle
        and quote in {"USDT", "USDC", "USD"}
    )
    metadata_valid = all(
        value is not None and value > 0 for value in (tick_size, step_size, min_quantity, contract_size)
    )
    leverages = [
        value
        for value in (to_decimal(item.get("maxLeverage")) for item in raw.get("riskLimits", []))
        if value is not None
    ]
    return ContractSpec(
        symbol=symbol,
        internal_symbol=f"{base}/{quote}:{settle}" if base and quote and settle else symbol,
        base_asset=base,
        quote_asset=quote,
        settle_asset=settle,
        contract_type="PERPETUAL" if perpetual else "UNKNOWN",
        trading_status=str(raw.get("status") or "UNKNOWN"),
        is_active=raw.get("status") == "TRADING" and not has_expiry,
        is_usdt_perpetual=is_usdt_perpetual,
        is_crypto_perpetual=is_crypto_perpetual,
        asset_class=classification.asset_class,
        is_crypto=classification.is_crypto,
        classification_reason=classification.reason,
        metadata_valid=metadata_valid,
        tick_size=tick_size,
        step_size=step_size,
        min_quantity=min_quantity,
        max_quantity=to_decimal(lot_filter.get("maxQty")),
        min_notional=to_decimal(notional_filter.get("minNotional")),
        contract_size=contract_size,
        max_leverage=max(cast(list[Decimal], leverages)) if leverages else None,
        listed_at=_parse_listed_at(raw),
        raw=raw,
    )




async def get_or_create_exchange(session: AsyncSession, rest_url: str, websocket_url: str) -> Exchange:
    exchange = await session.scalar(select(Exchange).where(Exchange.code == "toobit"))
    if exchange is None:
        exchange = Exchange(
            code="toobit",
            name="Toobit",
            rest_url=rest_url,
            websocket_url=websocket_url,
            is_active=True,
        )
        session.add(exchange)
        await session.flush()
    return exchange


async def sync_universe(
    session: AsyncSession,
    exchange_info: dict[str, Any],
    *,
    observed_at: datetime | None = None,
    rest_url: str = "https://api.toobit.com",
    websocket_url: str = "wss://stream.toobit.com/quote/ws/v1",
) -> UniverseSyncResult:
    raw_contracts = exchange_info.get("contracts")
    if not isinstance(raw_contracts, list) or not raw_contracts:
        raise ValueError("Toobit exchangeInfo did not contain a non-empty contracts list")
    observed_at = observed_at or datetime.now(tz=UTC)
    exchange = await get_or_create_exchange(session, rest_url, websocket_url)
    existing = {
        row.symbol: row
        for row in (await session.scalars(select(Contract).where(Contract.exchange_id == exchange.id))).all()
    }
    seen: set[str] = set()
    created = updated = deactivated = excluded = eligible_count = active_count = 0
    crypto_count = floor_monitorable = excluded_non_crypto = 0
    changes: list[dict] = []

    for raw in raw_contracts:
        try:
            spec = parse_contract(raw)
        except (TypeError, ValueError) as exc:
            changes.append(
                {"symbol": str(raw.get("symbol", "UNKNOWN")), "change": "INVALID_METADATA", "error": str(exc)}
            )
            continue
        seen.add(spec.symbol)
        active_count += int(spec.is_active)
        eligible_count += int(spec.is_active and spec.is_usdt_perpetual and spec.metadata_valid)
        crypto_count += int(spec.is_active and spec.is_crypto)
        floor_monitorable += int(spec.is_active and spec.is_crypto_perpetual and spec.metadata_valid)
        contract = existing.get(spec.symbol)
        is_new = contract is None
        if contract is None:
            contract = Contract(exchange_id=exchange.id, symbol=spec.symbol, first_seen_at=observed_at)
            session.add(contract)
            created += 1
        else:
            updated += 1

        metadata_json = dict(spec.raw)
        if not is_new:
            previous_metadata = contract.metadata_json or {}
            try:
                history_generation = int(previous_metadata.get("_atl_generation", 0) or 0)
            except (TypeError, ValueError):
                history_generation = 0
            if not contract.is_active and spec.is_active:
                history_generation += 1
            if history_generation:
                metadata_json["_atl_generation"] = history_generation

        contract.internal_symbol = spec.internal_symbol
        contract.base_asset = spec.base_asset
        contract.quote_asset = spec.quote_asset
        contract.settle_asset = spec.settle_asset
        contract.contract_type = spec.contract_type
        contract.trading_status = spec.trading_status
        contract.is_active = spec.is_active
        contract.asset_class = spec.asset_class
        contract.is_crypto = spec.is_crypto
        contract.tick_size = spec.tick_size
        contract.step_size = spec.step_size
        contract.min_quantity = spec.min_quantity
        contract.max_quantity = spec.max_quantity
        contract.min_notional = spec.min_notional
        contract.contract_size = spec.contract_size
        contract.max_leverage = spec.max_leverage
        contract.listed_at = spec.listed_at
        contract.last_seen_at = observed_at
        contract.metadata_json = metadata_json

        if not spec.is_active:
            contract.tier = AssetTier.EXCLUDED
            contract.exclusion_reason = f"Exchange status/expiry is {spec.trading_status}"
            excluded += 1
        elif not spec.is_crypto:
            contract.tier = AssetTier.EXCLUDED
            contract.exclusion_reason = spec.classification_reason
            contract.rank = None
            excluded += 1
            excluded_non_crypto += 1
        elif not spec.is_crypto_perpetual:
            contract.tier = AssetTier.EXCLUDED
            contract.exclusion_reason = "Outside supported crypto perpetual scope"
            excluded += 1
        elif not spec.metadata_valid:
            contract.tier = AssetTier.DATA_ERROR
            contract.exclusion_reason = "Missing or invalid tick size, step size, quantity, or contract size"
            excluded += 1
        else:
            contract.exclusion_reason = None
            if contract.tier in {AssetTier.EXCLUDED, AssetTier.DATA_ERROR} or contract.tier is None:
                contract.tier = AssetTier.UNIVERSE
        if is_new:
            changes.append({"symbol": spec.symbol, "change": "DISCOVERED", "tier": contract.tier})
        elif contract.tier == AssetTier.EXCLUDED:
            changes.append({"symbol": spec.symbol, "change": "EXCLUDED", "reason": contract.exclusion_reason})

    for symbol, contract in existing.items():
        if symbol not in seen and contract.is_active:
            contract.is_active = False
            contract.trading_status = "NOT_RETURNED_BY_EXCHANGE"
            contract.tier = AssetTier.EXCLUDED
            contract.exclusion_reason = "Contract disappeared from exchangeInfo"
            deactivated += 1
            changes.append({"symbol": symbol, "change": "DEACTIVATED"})

    await session.flush()
    return UniverseSyncResult(
        discovered=len(raw_contracts),
        active=active_count,
        eligible_usdt_perpetual=eligible_count,
        created=created,
        updated=updated,
        deactivated=deactivated,
        excluded=excluded,
        observed_at=observed_at,
        changes=changes,
        crypto_contracts=crypto_count,
        floor_monitorable=floor_monitorable,
        excluded_non_crypto=excluded_non_crypto,
    )
