"""Read-only portfolio scenarios and quality checks over public market snapshots."""

from __future__ import annotations

from collections import Counter
from decimal import Decimal, localcontext

from .models import dec, jsonable

ZERO = Decimal(0)


def number(value):
    if isinstance(value, bool) or value is None:
        return None
    try:
        return dec(value)
    except (TypeError, ValueError):
        return None


def fresh_price(market, symbol, now_ms, max_age_ms=5_000):
    ticker = market.get("tickers", {}).get(symbol, {})
    stamp = ticker.get("updated_ms")
    value = number(ticker.get("price"))
    supported = any(
        isinstance(row, dict) and row.get("symbol") == symbol and row.get("available") is True
        for row in market.get("catalog", [])
    )
    if (
        market.get("connection_status") != "live"
        or market.get("stale") is not False
        or not supported
        or type(stamp) is not int
        or not 0 <= now_ms - stamp <= max_age_ms
        or value is None
        or value <= 0
    ):
        return None
    return value


def market_quality(market, now_ms):
    if type(now_ms) is not int or now_ms < 0:
        raise ValueError("Некорректное время оценки рынка")
    catalog = market.get("catalog", [])
    if not isinstance(catalog, list) or len(catalog) > 5_000:
        raise ValueError("Неверный каталог рынков")
    connected = market.get("connection_status") == "live" and market.get("stale") is False
    counts = Counter()
    rows, movers, funding, spreads = [], [], [], []
    seen = set()
    for item in catalog:
        if not isinstance(item, dict) or not isinstance(item.get("symbol"), str):
            continue
        symbol = item["symbol"]
        if symbol in seen:
            continue
        seen.add(symbol)
        ticker = market.get("tickers", {}).get(symbol, {})
        price = number(ticker.get("price"))
        stamp = ticker.get("updated_ms")
        age = now_ms - stamp if type(stamp) is int else None
        if item.get("available") is not True:
            state = "unsupported"
        elif not connected:
            state = "disconnected"
        elif age is None or price is None or price <= 0:
            state = "missing"
        elif age < 0:
            state = "future"
        elif age <= 5_000:
            state = "fresh"
        elif age <= 15_000:
            state = "aging"
        else:
            state = "stale"
        counts[state] += 1
        row = {
            "symbol": symbol,
            "state": state,
            "age_ms": age,
            "price": price if state == "fresh" else None,
            "reason": str(item.get("reason", ""))[:300],
            "provider_symbol": item.get("provider_symbol"),
        }
        rows.append(row)
        if state != "fresh":
            continue
        change = number(ticker.get("change24h"))
        if change is not None:
            movers.append({"symbol": symbol, "change_pct": change, "price": price})
        rate = number(ticker.get("funding"))
        if rate is not None:
            funding.append(
                {
                    "symbol": symbol,
                    "hourly_fraction": rate,
                    "payer": "long" if rate > 0 else "short" if rate < 0 else "none",
                }
            )
        spread = number(ticker.get("spread_bps"))
        book_at = ticker.get("book_updated_ms")
        if (
            spread is not None
            and spread >= 0
            and type(book_at) is int
            and 0 <= now_ms - book_at <= 5_000
        ):
            spreads.append({"symbol": symbol, "spread_bps": spread})
    count = len(rows)
    ages = sorted(row["age_ms"] for row in rows if row["state"] in {"fresh", "aging", "stale"})
    return jsonable(
        {
            "timestamp_ms": now_ms,
            "source": "Hyperliquid public",
            "total": count,
            "counts": dict(counts),
            "fresh_fraction": Decimal(counts["fresh"]) / count if count else None,
            "median_age_ms": (
                ages[len(ages) // 2]
                if len(ages) % 2
                else (ages[len(ages) // 2 - 1] + ages[len(ages) // 2]) / 2
            )
            if ages
            else None,
            "p95_age_ms": ages[(95 * len(ages) + 99) // 100 - 1] if ages else None,
            "rows": sorted(rows, key=lambda row: (row["state"] == "fresh", row["symbol"])),
            "gainers": sorted(movers, key=lambda row: row["change_pct"], reverse=True)[:10],
            "losers": sorted(movers, key=lambda row: row["change_pct"])[:10],
            "funding_watch": sorted(
                funding, key=lambda row: abs(row["hourly_fraction"]), reverse=True
            )[:10],
            "spread_watch": sorted(spreads, key=lambda row: row["spread_bps"], reverse=True)[:10],
        }
    )


def portfolio_report(positions, account, market, risk, now_ms, *, mode="paper", contracts=None):
    if mode not in {"paper", "walt"} or not isinstance(positions, list) or len(positions) > 100:
        raise ValueError("Неверный набор позиций")
    contracts = contracts or {}
    capital_limit = number(risk.get("capital_limit")) or Decimal(5)
    if capital_limit <= 0:
        raise ValueError("Капитал должен быть положительным")
    per_trade = number(risk.get("per_trade_pct")) or Decimal(".005")
    total_limit = number(risk.get("total_risk_pct")) or Decimal(".01")
    available = number(account.get("available") if mode == "walt" else account.get("cash"))
    available = max(ZERO, available) if available is not None else None
    rows, issues = [], []
    for raw in positions:
        if not isinstance(raw, dict):
            issues.append("invalid_position")
            continue
        symbol, side = raw.get("symbol"), raw.get("side")
        quantity, entry, margin = map(
            number, (raw.get("quantity"), raw.get("entry"), raw.get("margin"))
        )
        if (
            not isinstance(symbol, str)
            or side not in {"long", "short"}
            or any(value is None or value <= 0 for value in (quantity, entry, margin))
        ):
            issues.append("invalid_position")
            continue
        sign = Decimal(1) if side == "long" else Decimal(-1)
        mark = fresh_price(market, symbol, now_ms)
        contract = contracts.get(symbol, {})
        fee = number(contract.get("taker_fee_pct", risk.get("fee_rate", ".0009")))
        slip = number(contract.get("price_slippage"))
        if slip is None:
            configured = number(risk.get("slippage_bps"))
            slip = (Decimal(10) if configured is None else configured) / 10_000
        carry_rate = number(
            contract.get("funding_rate_hourly", risk.get("funding_hourly", ".0001"))
        )
        hold_minutes = number(risk.get("max_hold_minutes", 60))
        stop = number(raw.get("stop"))
        estimated_risk = None
        if (
            stop is not None
            and stop > 0
            and fee is not None
            and 0 <= fee < 1
            and 0 <= slip < 1
            and carry_rate is not None
            and hold_minutes is not None
            and hold_minutes > 0
        ):
            stop_fill = stop * (1 - sign * slip)
            unit_loss = max(
                ZERO,
                (entry - stop_fill) * sign
                + (entry + stop_fill) * fee
                + entry * abs(carry_rate) * hold_minutes / 60,
            )
            estimated_risk = quantity * unit_loss
        else:
            issues.append(f"unknown_stop_risk:{symbol}")
        if mode == "walt" and not contract:
            issues.append(f"assumed_costs:{symbol}")
        rows.append(
            {
                "symbol": symbol,
                "side": side,
                "quantity": quantity,
                "entry": entry,
                "margin": margin,
                "stop": stop,
                "price": mark,
                "notional": quantity * (mark if mark is not None else entry),
                "notional_basis": "public_price" if mark is not None else "entry_price",
                "pnl_estimate": (mark - entry) * quantity * sign if mark is not None else None,
                "estimated_stop_risk": estimated_risk,
                "cost_basis": "venue_metadata" if contract else "paper_assumptions",
            }
        )
    margin_total = sum((row["margin"] for row in rows), ZERO)
    exposure_complete = len(rows) == len(positions)
    book_equity = available + margin_total if available is not None else None
    if mode == "walt" and not exposure_complete:
        # A skipped position may reserve margin and incur losses. The remaining
        # rows cannot establish the entire account's equity or risk allowance.
        book_equity = None
    if mode == "paper":
        # Paper cash includes reserved margin; it must never be added twice.
        book_equity = number(account.get("equity"))
        if book_equity is None:
            book_equity = available
    unrealized_losses = None
    allocation_basis = book_equity
    if mode == "walt":
        if all(row["pnl_estimate"] is not None for row in rows):
            unrealized_losses = sum((max(ZERO, -row["pnl_estimate"]) for row in rows), ZERO)
            allocation_basis = book_equity - unrealized_losses if book_equity is not None else None
        else:
            allocation_basis = None
    allocated = (
        min(capital_limit, max(ZERO, allocation_basis)) if allocation_basis is not None else None
    )
    nominal = sum((row["notional"] for row in rows), ZERO)
    longs = sum((row["notional"] for row in rows if row["side"] == "long"), ZERO)
    shorts = nominal - longs
    complete_risk = exposure_complete and all(
        row["estimated_stop_risk"] is not None for row in rows
    )
    total_risk = sum((row["estimated_stop_risk"] for row in rows), ZERO) if complete_risk else None
    by_symbol = {}
    for row in rows:
        by_symbol[row["symbol"]] = by_symbol.get(row["symbol"], ZERO) + row["notional"]
    hhi = (
        sum(((value / nominal) ** 2 for value in by_symbol.values()), ZERO) if nominal > 0 else None
    )
    shocks = []
    for percent in map(Decimal, ("-.10", "-.05", "-.02", "-.01", ".01", ".02", ".05", ".10")):
        pnl = sum(
            (row["notional"] * percent * (1 if row["side"] == "long" else -1) for row in rows), ZERO
        )
        shocks.append(
            {
                "move_pct": percent * 100,
                "linear_pnl": pnl,
                "book_equity_after": book_equity + pnl if book_equity is not None else None,
            }
        )
    return jsonable(
        {
            "mode": mode,
            "rows": rows,
            "positions": len(rows),
            "input_positions": len(positions),
            "exposure_complete": exposure_complete,
            "book_equity": book_equity,
            "allocated_capital": allocated,
            "unrealized_losses_estimate": unrealized_losses,
            "margin_total": margin_total,
            "gross_notional": nominal,
            "long_notional": longs,
            "short_notional": shorts,
            "net_notional": longs - shorts,
            "hhi": hhi,
            "effective_positions": 1 / hhi if hhi else None,
            "estimated_stop_risk": total_risk,
            "risk_budget": allocated * total_limit if allocated is not None else None,
            "per_trade_budget": allocated * per_trade if allocated is not None else None,
            "risk_utilization": total_risk / (allocated * total_limit)
            if total_risk is not None and allocated is not None and allocated * total_limit > 0
            else None,
            "shocks": shocks,
            "issues": list(dict.fromkeys(issues)),
            "warnings": [
                "Оценка использует публичные цены и модель издержек. Лимиты не меняются.",
                "Сценарии не моделируют SL/TP, ликвидацию или гэпы. Это не прогноз.",
            ],
        }
    )


def correlation_matrix(histories, *, min_samples=30):
    """Pearson correlation of aligned arithmetic close-to-close returns."""
    if not isinstance(histories, dict) or not 2 <= len(histories) <= 6:
        raise ValueError("Для сравнения нужны от 2 до 6 рынков")
    if type(min_samples) is not int or not 3 <= min_samples <= 5_000:
        raise ValueError("Неверный минимум наблюдений")
    series, issues = {}, []
    for symbol, bars in histories.items():
        if not isinstance(symbol, str) or not isinstance(bars, list) or len(bars) > 5_000:
            raise ValueError("Неверная история для корреляции")
        closes = {}
        for bar in bars:
            if not isinstance(bar, dict):
                raise ValueError("Неверный формат свечи")
            stamp, close = bar.get("time"), number(bar.get("close"))
            if type(stamp) is not int or stamp < 0 or stamp % 60 or close is None or close <= 0:
                raise ValueError("Неверное время или цена свечи")
            if stamp in closes:
                raise ValueError("Повтор времени в истории")
            closes[stamp] = close
        ordered = sorted(closes)
        series[symbol] = {
            at: closes[at] / closes[before] - 1
            for before, at in zip(ordered, ordered[1:], strict=False)
            if at - before == 60
        }
    symbols = sorted(series)
    cells = []
    for left in symbols:
        for right in symbols:
            stamps = sorted(series[left].keys() & series[right].keys())
            coefficient = None
            if len(stamps) >= min_samples:
                with localcontext() as context:
                    context.prec = 40
                    xs = [series[left][at] for at in stamps]
                    ys = [series[right][at] for at in stamps]
                    mx, my = sum(xs) / len(xs), sum(ys) / len(ys)
                    covariance = sum(
                        ((x - mx) * (y - my) for x, y in zip(xs, ys, strict=False)), ZERO
                    )
                    vx = sum(((x - mx) ** 2 for x in xs), ZERO)
                    vy = sum(((y - my) ** 2 for y in ys), ZERO)
                    if vx > 0 and vy > 0:
                        coefficient = max(
                            Decimal(-1), min(Decimal(1), covariance / (vx * vy).sqrt())
                        )
                    else:
                        issues.append(f"zero_variance:{left}:{right}")
            else:
                issues.append(f"insufficient_samples:{left}:{right}")
            cells.append(
                {"left": left, "right": right, "samples": len(stamps), "correlation": coefficient}
            )
    return jsonable(
        {
            "symbols": symbols,
            "cells": cells,
            "min_samples": min_samples,
            "method": "aligned_arithmetic_returns",
            "issues": issues,
            "warning": "Историческая корреляция нестабильна и не гарантирует защиту от убытка.",
        }
    )
