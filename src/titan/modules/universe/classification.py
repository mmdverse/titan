"""Metadata-driven asset classification for Toobit contracts.

Symbol text is never used to decide whether an instrument is a cryptocurrency.  The
classifier uses exchange-provided category/RWA flags and the contract's ``underlying``
(base-asset) metadata.  A small reference set is required for instruments such as metals,
indices and fiat pairs whose economic exposure is not a crypto asset even when the exchange
does not set ``isRwa``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

CRYPTO = "CRYPTO"
FOREX = "FOREX"
METAL = "METAL"
INDEX = "INDEX"
COMMODITY = "COMMODITY"
TRADFI = "TRADFI"
UNKNOWN = "UNKNOWN"

FIAT_BASES = {
    "AED",
    "ARS",
    "AUD",
    "BRL",
    "CAD",
    "CHF",
    "CLP",
    "CNY",
    "CZK",
    "DKK",
    "EUR",
    "GBP",
    "HKD",
    "HUF",
    "IDR",
    "ILS",
    "INR",
    "JPY",
    "KRW",
    "MXN",
    "MYR",
    "NOK",
    "NZD",
    "PHP",
    "PLN",
    "RON",
    "SAR",
    "SEK",
    "SGD",
    "THB",
    "TRY",
    "TWD",
    "USD",
    "USDBRL",
    "USDJPY",
    "GBPUSD",
    "EURUSD",
    "ZAR",
}
METAL_BASES = {
    "XAG",
    "XAU",
    "XPD",
    "XPT",
    "XAUT",
    "PAXG",
    "GOLD",
    "SILVER",
    "PLATINUM",
    "PALLADIUM",
    "GLD",
    "SLV",
    "SLVON",
}
INDEX_BASES = {
    "SPX",
    "SPX500",
    "US500",
    "SP500",
    "NDX",
    "NAS100",
    "US100",
    "DJI",
    "US30",
    "RUT",
    "US2000",
    "DAX",
    "GER40",
    "FTSE",
    "UK100",
    "CAC",
    "EU50",
    "STOXX50",
    "NIKKEI",
    "JP225",
    "HSI",
    "HK50",
    "HSCHKD",
    "ASX200",
    "IBOV",
    "VIX",
}
COMMODITY_BASES = {
    "WTI",
    "USOIL",
    "UKOIL",
    "BRENT",
    "NATGAS",
    "NGAS",
    "COPPER",
    "XCU",
    "CORN",
    "WHEAT",
    "SOYBEAN",
    "SUGAR",
    "COFFEE",
    "COCOA",
    "COTTON",
}
KNOWN_CRYPTO_CATEGORIES = {
    "POW",
    "LAYER 1/2",
    "GAMEFI",
    "MEME",
    "PAYMENTS",
    "RWA",
    "STORAGE",
    "INFRASTRUCTURE",
    "METAVERSE",
    "DEFI",
    "AI",
    "NFT",
    "NEW",
    "DEPIN",
    "ORACLE",
    "PRIVACY",
    "FAN TOKEN",
    "LAUNCHPOOL",
    "INNOVATION",
}


@dataclass(frozen=True, slots=True)
class AssetClassification:
    asset_class: str
    is_crypto: bool
    reason: str


def _strings(value: Any) -> set[str]:
    if isinstance(value, str):
        return {value.strip().upper()} if value.strip() else set()
    if isinstance(value, (list, tuple, set)):
        return {str(item).strip().upper() for item in value if str(item).strip()}
    return set()


def _reference_base(base: str) -> str:
    """Normalize known wrapped-unit prefixes without using symbol-name patterns."""
    upper = base.upper()
    for prefix in ("1000000", "10000", "1000", "1M"):
        if upper.startswith(prefix) and len(upper) > len(prefix):
            return upper[len(prefix) :]
    return upper


def classify_asset(raw: dict[str, Any], base_asset: str) -> AssetClassification:
    categories = _strings(raw.get("categories") or raw.get("category"))
    rwa_type = str(raw.get("rwaType") or raw.get("rwa_type") or "").strip().upper()
    is_rwa = raw.get("isRwa") is True or str(raw.get("isRwa")).lower() == "true" or bool(rwa_type)
    base = str(raw.get("underlying") or base_asset or "").strip().upper()
    reference = _reference_base(base)
    category_text = " ".join(sorted(categories))

    if "FOREX" in categories or reference in FIAT_BASES:
        return AssetClassification(FOREX, False, f"Fiat/forex exposure from metadata ({base})")
    if reference in METAL_BASES or any(word in category_text for word in ("METAL", "PRECIOUS")):
        return AssetClassification(METAL, False, f"Metal exposure from base-asset metadata ({base})")
    if reference in INDEX_BASES or any(word in category_text for word in ("INDEX", "INDICES")):
        return AssetClassification(INDEX, False, f"Equity-index exposure from metadata ({base})")
    if reference in COMMODITY_BASES or any(
        word in category_text for word in ("COMMODITY", "COMMODITIES", "ENERGY", "AGRICULTURE")
    ):
        return AssetClassification(COMMODITY, False, f"Commodity exposure from metadata ({base})")
    if is_rwa or "TRADFI" in categories:
        detail = rwa_type or "TradFi"
        return AssetClassification(TRADFI, False, f"Real-world/TradFi instrument ({detail})")
    # Toobit regularly adds category labels.  An unknown label is not evidence of a
    # non-crypto instrument; only explicit RWA/TradFi/reference-asset evidence excludes.
    return AssetClassification(CRYPTO, True, "Cryptocurrency contract metadata")


__all__ = [
    "AssetClassification",
    "COMMODITY",
    "CRYPTO",
    "FOREX",
    "INDEX",
    "METAL",
    "TRADFI",
    "UNKNOWN",
    "classify_asset",
]
