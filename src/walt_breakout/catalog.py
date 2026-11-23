"""Verified Walt instrument catalog and explicitly verified public feed mappings.

No automatic aliases or unit multipliers: a public symbol must match the exact
Walt base symbol or its exact HIP-3 suffix. Unmapped instruments remain visible.
"""

from __future__ import annotations

import json
from pathlib import Path

from .app_paths import resource_path

CORE_SYMBOLS = ("BTC", "ETH", "SOL", "HYPE")
FX = {"EURUSD", "GBPUSD", "USDJPY", "USDCHF", "USDKRW", "USDCAD"}
METALS = {"XAU", "XAG", "XCU", "XPD", "XPT"}
ENERGY = {"NATGAS", "BRENTOIL", "WTI"}
INDICES = {"US100"}
KNOWN_CRYPTO = {
    "RIVER",
    "CAP",
    "WEN",
    "FOLKS",
    "1000NOT",
    "1000BONK",
    "1000PEPE",
    "PAXG",
    "GRAM",
    "POL",
}
STOCKS = {
    "HOOD",
    "COIN",
    "NVDA",
    "PLTR",
    "TSLA",
    "AAPL",
    "AMZN",
    "GOOGL",
    "META",
    "MSTR",
    "HYUNDAIUSD",
    "SAMSUNGUSD",
    "MU",
    "CRCL",
    "GME",
    "MRNA",
    "SPY",
    "INTC",
    "AMD",
    "SNDK",
    "ORCL",
    "CRWV",
    "TSM",
    "MRVL",
    "BABA",
    "BE",
    "AVGO",
    "SKHY",
    "NOW",
    "OPENAI",
    "ANTHROPIC",
    "SPCX",
    "SOXL",
    "TENCENT",
    "SMIC",
    "XIAOMI",
    "RKLB",
    "DELL",
    "IBM",
    "NBIS",
    "MINIMAX",
    "ZHIPU",
}


def _category(symbol: str, dex: str | None) -> str:
    if symbol in KNOWN_CRYPTO:
        return "crypto"
    if symbol in FX:
        return "fx"
    if symbol in METALS:
        return "metals"
    if symbol in ENERGY:
        return "energy"
    if symbol in INDICES:
        return "indices"
    if symbol == "US10Y":
        return "rates"
    if symbol in STOCKS:
        return "stocks"
    return "crypto" if dex == "" else "other"


def load_catalog(
    catalog_path: Path | None = None,
    mappings_path: Path | None = None,
    symbols: tuple[str, ...] | None = None,
) -> list[dict]:
    catalog_path = (
        Path(catalog_path)
        if catalog_path is not None
        else resource_path("config/walt_catalog.json")
    )
    mappings_path = (
        Path(mappings_path)
        if mappings_path is not None
        else resource_path("config/market_mappings.json")
    )
    mapping_data = {}
    if mappings_path.is_file():
        raw_mapping = json.loads(mappings_path.read_text(encoding="utf-8"))
        if not isinstance(raw_mapping, dict) or not isinstance(raw_mapping.get("mappings"), dict):
            raise ValueError("Invalid public market mapping catalog")
        mapping_data = raw_mapping["mappings"]
    if symbols is not None:
        if (
            not symbols
            or len(set(symbols)) != len(symbols)
            or not all(isinstance(s, str) and s for s in symbols)
        ):
            raise ValueError("Explicit market symbols must be unique nonempty strings")
        contracts = [{"base_asset": s, "contract_name": s + "-USD-PERP"} for s in symbols]
    elif catalog_path.is_file():
        raw = json.loads(catalog_path.read_text(encoding="utf-8"))
        contracts = raw.get("contracts") if isinstance(raw, dict) else None
        if not isinstance(contracts, list) or not contracts:
            raise ValueError("Invalid Walt contract catalog")
    else:
        contracts = [{"base_asset": s, "contract_name": s + "-USD-PERP"} for s in CORE_SYMBOLS]
    output, seen = [], set()
    for contract in contracts:
        symbol = contract.get("base_asset") if isinstance(contract, dict) else None
        if not isinstance(symbol, str) or not symbol or symbol in seen:
            raise ValueError("Invalid or duplicate Walt base symbol")
        seen.add(symbol)
        mapping = mapping_data.get(symbol)
        if mapping is None and symbol in CORE_SYMBOLS:
            mapping = {"provider_symbol": symbol, "dex": ""}
        provider, dex, reason = None, None, "Нет подтверждённого источника графика"
        if isinstance(mapping, dict):
            candidate = mapping.get("provider_symbol")
            if isinstance(candidate, str) and candidate and candidate.split(":")[-1] == symbol:
                candidate_dex = candidate.split(":", 1)[0] if ":" in candidate else ""
                if mapping.get("dex", candidate_dex) == candidate_dex:
                    provider, dex, reason = candidate, candidate_dex, ""
        output.append(
            {
                "symbol": symbol,
                "name": contract.get("display_name") or contract.get("contract_name") or symbol,
                "contract_id": contract.get("contract_id"),
                "available": provider is not None,
                "provider_symbol": provider,
                "dex": dex,
                "type": _category(symbol, dex),
                "reason": reason,
                "walt_active": contract.get("is_active", True),
                "quote_asset": contract.get("quote_asset", "USD"),
            }
        )
    return output
