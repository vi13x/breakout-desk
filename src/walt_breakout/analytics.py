"""Closed-trade research metrics. No exchange client, ledger mutation or trading."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import re
from collections import defaultdict
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation, localcontext
from functools import wraps
from statistics import median

MAX_ROWS = 10_000
MAX_TIMESTAMP = 253_402_300_799_999
ZERO = Decimal(0)
LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:/-]{0,95}")
STRATEGIES = {"breakout", "trend_pullback", "range_reversal", "adaptive", "manual_ticket"}


def _precise(function):
    @wraps(function)
    def wrapped(*args, **kwargs):
        with localcontext() as context:
            context.prec = 80
            return function(*args, **kwargs)

    return wrapped


def _decimal(value, field, *, nonnegative=False, positive=False):
    if isinstance(value, bool) or not isinstance(value, str | int | float | Decimal):
        raise ValueError(f"Invalid {field}")
    if isinstance(value, str) and len(value) > 100:
        raise ValueError(f"Invalid {field}")
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise ValueError(f"Invalid {field}") from None
    if (
        not result.is_finite()
        or abs(result) > Decimal("1e30")
        or result != 0
        and abs(result) < Decimal("1e-30")
    ):
        raise ValueError(f"Invalid {field}")
    if nonnegative and result < 0 or positive and result <= 0:
        raise ValueError(f"Invalid {field}")
    return result


def _money(value):
    if value is None:
        return None
    return format(value.normalize(), "f") if value else "0"


def _timestamp(value, field):
    if type(value) is not int or not 0 <= value <= MAX_TIMESTAMP:
        raise ValueError(f"Invalid {field}")
    return value


def _label(value, field, default=None):
    if value in (None, "") and default is not None:
        return default
    if not isinstance(value, str) or not LABEL.fullmatch(value):
        raise ValueError(f"Invalid {field}")
    return value


def _bounded_rows(rows):
    if not isinstance(rows, list | tuple):
        raise ValueError("Rows must be a list")
    return rows[:MAX_ROWS], len(rows) > MAX_ROWS


def _utc(stamp):
    return datetime.fromtimestamp(stamp / 1000, UTC)


def _stable_id(row, profile, event_id=None):
    if type(event_id) is int and event_id >= 0:
        return f"paper:{profile}:{event_id}"
    fields = ("symbol", "side", "opened_ms", "closed_ms", "entry", "exit", "quantity", "net_pnl")
    payload = {key: str(row.get(key)) for key in fields}
    digest = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()[:24]
    return f"paper:{profile}:{digest}"


def _signal_metadata(raw):
    if not isinstance(raw, dict):
        return None, {}
    try:
        symbol = _label(raw.get("symbol"), "signal symbol")
        interval, side = raw.get("interval"), raw.get("side")
        if interval not in {"1m", "5m"} or side not in {"long", "short"}:
            return None, {}
        stamp = _timestamp(raw.get("end_ms"), "signal time")
        strategy = raw.get("strategy", "breakout")
        if strategy not in STRATEGIES:
            strategy = "unknown"
        key = f"{symbol}:{interval}:{stamp}:{side}"
        if strategy != "breakout" or raw.get("manual_only") is True:
            key += f":{strategy}:{'manual' if raw.get('manual_only') is True else 'auto'}"
        return key, {"strategy": strategy}
    except (ValueError, TypeError):
        return None, {}


def _event(raw):
    event_id, stamp = None, None
    if isinstance(raw, tuple | list) and len(raw) == 2 and isinstance(raw[1], dict):
        stamp, payload = raw
    elif isinstance(raw, dict):
        payload = raw.get("event", raw)
        event_id = raw.get("id")
        stamp = raw.get("time_ms", raw.get("timestamp_ms"))
        if stamp is None and isinstance(raw.get("time"), int | float):
            seconds = _decimal(raw["time"], "event time", nonnegative=True)
            stamp = int(seconds * 1000)
    else:
        raise ValueError("Invalid event shape")
    if not isinstance(payload, dict):
        raise ValueError("Invalid event payload")
    kind = payload.get("type")
    if kind == "paper_close":
        stamp = payload.get("closed_ms", stamp)
    elif kind == "paper_open":
        stamp = payload.get("opened_ms", stamp)
    if stamp is None and kind == "signal" and isinstance(payload.get("signal"), dict):
        stamp = payload["signal"].get("end_ms")
    return _timestamp(stamp, "event time"), event_id, payload


@_precise
def normalize_paper_events(events, profile="paper"):
    """Join recorded opens/closes, retaining only whitelisted analytical fields."""
    profile = _label(profile, "profile")
    rows, truncated = _bounded_rows(events)
    prepared, issues, seen_events = [], [], set()
    invalid_events = duplicate_events = ignored = 0
    for index, raw in enumerate(rows):
        try:
            stamp, ident, payload = _event(raw)
            if payload.get("type") in {"paper_open", "paper_close", "signal"}:
                if type(ident) is int and ident >= 0:
                    if ident in seen_events:
                        duplicate_events += 1
                        continue
                    seen_events.add(ident)
                prepared.append((stamp, index, ident, payload))
            else:
                ignored += 1
        except (ValueError, TypeError):
            invalid_events += 1
            if len(issues) < 100:
                issues.append({"index": index, "code": "invalid_event"})
    prepared.sort(key=lambda row: (row[0], row[1]))
    active, signals, trades, seen = {}, {}, [], set()
    invalid, duplicates, orphan_closes = invalid_events, duplicate_events, 0
    for stamp, index, ident, payload in prepared:
        kind = payload.get("type")
        if kind == "signal":
            key, metadata = _signal_metadata(payload.get("signal"))
            if key:
                signals[key] = metadata
            continue
        if kind == "paper_open":
            try:
                symbol = _label(payload.get("symbol"), "symbol")
                if payload.get("side") not in {"long", "short"}:
                    raise ValueError("Invalid side")
                metadata = dict(signals.get(payload.get("signal"), {}))
                if payload.get("strategy") in STRATEGIES:
                    metadata["strategy"] = payload["strategy"]
                active[symbol] = (stamp, payload, metadata)
            except (ValueError, TypeError):
                invalid += 1
            continue
        try:
            symbol = _label(payload.get("symbol"), "symbol")
            match = active.get(symbol)
            opened = payload.get("opened_ms")
            if opened is None and match is not None:
                opened = match[0]
            matching = bool(
                match is not None
                and match[0] == opened
                and match[1].get("side") == payload.get("side")
            )
            metadata = match[2] if matching else {}
            strategy = payload.get("strategy", metadata.get("strategy", "unknown"))
            strategy = strategy if strategy in STRATEGIES else "unknown"
            candidate = {
                key: payload[key]
                for key in (
                    "symbol",
                    "side",
                    "entry",
                    "exit",
                    "quantity",
                    "gross_pnl",
                    "net_pnl",
                    "entry_fee",
                    "exit_fee",
                    "funding",
                    "reason",
                )
                if key in payload
            }
            candidate.update(
                profile=profile,
                source="paper",
                strategy=strategy,
                opened_ms=opened,
                closed_ms=stamp,
            )
            if matching and "entry_fee" not in candidate and "entry_fee" in match[1]:
                candidate["entry_fee"] = match[1]["entry_fee"]
            candidate["id"] = _stable_id(candidate, profile, ident)
            trade = _normal_trade(candidate)
            if trade["id"] in seen:
                duplicates += 1
                continue
            seen.add(trade["id"])
            trades.append(trade)
            if matching:
                active.pop(symbol, None)
            else:
                orphan_closes += 1
        except (ValueError, TypeError):
            invalid += 1
            if len(issues) < 100:
                issues.append({"index": index, "code": "invalid_closed_trade"})
    return {
        "trades": trades,
        "issues": issues,
        "counts": {
            "input": len(rows),
            "closed": len(trades),
            "invalid": invalid,
            "duplicates": duplicates,
            "orphan_closes": orphan_closes,
            "unclosed_symbols": len(active),
            "ignored": ignored,
            "truncated": truncated,
        },
        "scope": "recorded_paper_closes_only",
    }


def _normal_trade(raw):
    if not isinstance(raw, dict):
        raise ValueError("Invalid trade")
    symbol = _label(raw.get("symbol"), "symbol")
    side = raw.get("side")
    if not isinstance(side, str) or side not in {"long", "short"}:
        raise ValueError("Invalid side")
    opened = _timestamp(raw.get("opened_ms"), "opening time")
    closed = _timestamp(raw.get("closed_ms", raw.get("timestamp_ms")), "closing time")
    if closed < opened:
        raise ValueError("Closing time precedes opening time")
    entry = _decimal(raw.get("entry"), "entry", positive=True)
    exit_price = _decimal(raw.get("exit"), "exit", positive=True)
    quantity = _decimal(raw.get("quantity"), "quantity", positive=True)
    net = _decimal(raw.get("net_pnl"), "net PnL")
    calculated_gross = (exit_price - entry) * quantity * (1 if side == "long" else -1)
    gross = _decimal(raw.get("gross_pnl", calculated_gross), "gross PnL")
    costs = {}
    for key in ("entry_fee", "exit_fee", "funding"):
        value = raw.get(key)
        costs[key] = None if value is None else _decimal(value, key, nonnegative=key != "funding")
    fees = (
        None
        if costs["entry_fee"] is None or costs["exit_fee"] is None
        else (costs["entry_fee"] + costs["exit_fee"])
    )
    explicit_costs = None if fees is None or costs["funding"] is None else fees + costs["funding"]
    source = _label(raw.get("source"), "source", "paper")
    profile = _label(raw.get("profile"), "profile", "paper")
    strategy = _label(raw.get("strategy"), "strategy", "unknown")
    reason = _label(raw.get("reason"), "reason", "unknown")
    ident = raw.get("id")
    if ident in (None, ""):
        ident = _stable_id(raw, profile)
    if isinstance(ident, bool):
        raise ValueError("Invalid trade id")
    ident = str(ident)
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:/-]{0,159}", ident):
        raise ValueError("Invalid trade id")
    return {
        "id": ident,
        "profile": profile,
        "source": source,
        "symbol": symbol,
        "side": side,
        "strategy": strategy,
        "reason": reason,
        "opened_ms": opened,
        "closed_ms": closed,
        "timestamp_ms": closed,
        "opened_utc": _utc(opened).isoformat(),
        "closed_utc": _utc(closed).isoformat(),
        "entry": _money(entry),
        "exit": _money(exit_price),
        "quantity": _money(quantity),
        "gross_pnl": _money(gross),
        "net_pnl": _money(net),
        **{key: _money(value) for key, value in costs.items()},
        "fees": _money(fees),
        "total_costs": _money(gross - net),
        "reported_costs": _money(explicit_costs),
        "costs_known": explicit_costs is not None,
        "cost_mismatch": explicit_costs is not None
        and abs(gross - net - explicit_costs) > Decimal("1e-12"),
        "gross_mismatch": abs(gross - calculated_gross) > Decimal("1e-12"),
        "hold_minutes": _money(Decimal(closed - opened) / 60_000),
    }


def _validated_trades(rows):
    values, truncated = _bounded_rows(rows)
    output, seen, issues, invalid, duplicates = [], set(), [], 0, 0
    for index, raw in enumerate(values):
        try:
            row = _normal_trade(raw)
            if row["id"] in seen:
                duplicates += 1
                continue
            seen.add(row["id"])
            output.append(row)
        except (ValueError, TypeError):
            invalid += 1
            if len(issues) < 100:
                issues.append({"index": index, "code": "invalid_closed_trade"})
    output.sort(key=lambda row: (row["closed_ms"], row["id"]))
    return (
        output,
        {
            "input": len(values),
            "valid": len(output),
            "invalid": invalid,
            "duplicates": duplicates,
            "truncated": truncated,
        },
        issues,
    )


def _date_limit(value, field, *, end=False):
    if not isinstance(value, str):
        raise ValueError(f"Invalid {field}")
    try:
        parsed = date.fromisoformat(value)
        if end:
            if parsed == date.max:
                return MAX_TIMESTAMP + 1
            parsed += timedelta(days=1)
        return int(datetime(parsed.year, parsed.month, parsed.day, tzinfo=UTC).timestamp() * 1000)
    except (ValueError, OverflowError):
        raise ValueError(f"Invalid {field}") from None


def _filter_values(filters):
    if filters is None:
        return {}
    if not isinstance(filters, dict) or filters.keys() - {
        "symbol",
        "symbols",
        "side",
        "sides",
        "strategy",
        "strategies",
        "source",
        "profile",
        "date_from",
        "date_to",
        "from_ms",
        "to_ms",
        "search",
        "min_net_pnl",
        "max_net_pnl",
    }:
        raise ValueError("Invalid trade filters")
    values = {}
    for single, plural in (("symbol", "symbols"), ("side", "sides"), ("strategy", "strategies")):
        value = filters.get(plural, filters.get(single))
        if value in (None, "", []):
            continue
        items = [value] if isinstance(value, str) else value
        if not isinstance(items, list | tuple) or len(items) > 100:
            raise ValueError(f"Invalid {plural}")
        items = {_label(item, plural) for item in items}
        if single == "side" and items - {"long", "short"}:
            raise ValueError("Invalid sides")
        values[plural] = items
    for key in ("source", "profile"):
        if filters.get(key) not in (None, ""):
            values[key] = _label(filters[key], key)
    if filters.get("from_ms") is not None:
        values["start"] = _timestamp(filters["from_ms"], "from_ms")
    if filters.get("to_ms") is not None:
        values["end"] = _timestamp(filters["to_ms"], "to_ms") + 1
    if filters.get("date_from"):
        values["start"] = max(
            values.get("start", 0), _date_limit(filters["date_from"], "date_from")
        )
    if filters.get("date_to"):
        values["end"] = min(
            values.get("end", MAX_TIMESTAMP + 1),
            _date_limit(filters["date_to"], "date_to", end=True),
        )
    if values.get("start", 0) >= values.get("end", MAX_TIMESTAMP + 1):
        raise ValueError("Date interval is empty or reversed")
    search = filters.get("search", "")
    if not isinstance(search, str) or len(search) > 128:
        raise ValueError("Invalid search")
    values["search"] = search.strip().casefold()
    for key in ("min_net_pnl", "max_net_pnl"):
        if filters.get(key) not in (None, ""):
            values[key] = _decimal(filters[key], key)
    if values.get("min_net_pnl", Decimal("-1e30")) > values.get("max_net_pnl", Decimal("1e30")):
        raise ValueError("PnL interval is reversed")
    return values


def _select(rows, filters):
    values = _filter_values(filters)
    output = []
    for row in rows:
        if any(
            row[single] not in values[plural]
            for single, plural in (
                ("symbol", "symbols"),
                ("side", "sides"),
                ("strategy", "strategies"),
            )
            if plural in values
        ):
            continue
        if any(row[key] != values[key] for key in ("source", "profile") if key in values):
            continue
        if not values.get("start", 0) <= row["closed_ms"] < values.get("end", MAX_TIMESTAMP + 1):
            continue
        if (
            values.get("search")
            and values["search"]
            not in " ".join(row[key] for key in ("id", "symbol", "strategy", "reason")).casefold()
        ):
            continue
        pnl = Decimal(row["net_pnl"])
        if pnl < values.get("min_net_pnl", Decimal("-1e30")) or pnl > values.get(
            "max_net_pnl", Decimal("1e30")
        ):
            continue
        output.append(row)
    return output


@_precise
def filter_trades(trades, filters=None):
    rows, _, _ = _validated_trades(trades)
    return _select(rows, filters)


def _ratio(numerator, denominator):
    return _money(numerator / denominator) if denominator > 0 else None


def _summary(rows):
    pnl = [Decimal(row["net_pnl"]) for row in rows]
    gross = [Decimal(row["gross_pnl"]) for row in rows]
    wins, losses = [value for value in pnl if value > 0], [value for value in pnl if value < 0]
    holds = [Decimal(row["hold_minutes"]) for row in rows]
    winning, losing = sum(wins, ZERO), -sum(losses, ZERO)
    win_run = loss_run = best_win_run = best_loss_run = 0
    for value in pnl:
        win_run = win_run + 1 if value > 0 else 0
        loss_run = loss_run + 1 if value < 0 else 0
        best_win_run, best_loss_run = max(best_win_run, win_run), max(best_loss_run, loss_run)
    fees = sum((Decimal(row["fees"]) for row in rows if row["fees"] is not None), ZERO)
    funding = sum((Decimal(row["funding"]) for row in rows if row["funding"] is not None), ZERO)
    average_win = winning / len(wins) if wins else ZERO
    average_loss = losing / len(losses) if losses else ZERO
    return {
        "trades": len(rows),
        "wins": len(wins),
        "losses": len(losses),
        "breakeven": len(rows) - len(wins) - len(losses),
        "net_pnl": _money(sum(pnl, ZERO)),
        "gross_pnl": _money(sum(gross, ZERO)),
        "gross_profit": _money(sum((value for value in gross if value > 0), ZERO)),
        "gross_loss": _money(-sum((value for value in gross if value < 0), ZERO)),
        "winning_pnl": _money(winning),
        "losing_pnl": _money(losing),
        "profit_factor": _ratio(winning, losing),
        "profit_factor_basis": "net_closed_pnl",
        "win_rate_pct": _money(Decimal(len(wins)) * 100 / len(rows)) if rows else None,
        "expectancy": _money(sum(pnl, ZERO) / len(rows)) if rows else None,
        "average_win": _money(average_win) if wins else None,
        "average_loss": _money(average_loss) if losses else None,
        "payoff_ratio": _ratio(average_win, average_loss),
        "median_pnl": _money(median(pnl)) if pnl else None,
        "best_trade": _money(max(pnl)) if pnl else None,
        "worst_trade": _money(min(pnl)) if pnl else None,
        "known_fees": _money(fees),
        "known_funding": _money(funding),
        "total_costs": _money(sum((Decimal(row["total_costs"]) for row in rows), ZERO)),
        "cost_breakdown_complete": all(row["costs_known"] for row in rows),
        "unknown_cost_trades": sum(not row["costs_known"] for row in rows),
        "cost_mismatch_trades": sum(row["cost_mismatch"] for row in rows),
        "gross_mismatch_trades": sum(row["gross_mismatch"] for row in rows),
        "average_hold_minutes": _money(sum(holds, ZERO) / len(rows)) if rows else None,
        "median_hold_minutes": _money(median(holds)) if holds else None,
        "exposure_minutes": _money(sum(holds, ZERO)),
        "max_win_streak": best_win_run,
        "max_loss_streak": best_loss_run,
    }


def _equity(rows, initial):
    equity, peak = initial, initial
    maximum, maximum_pct = ZERO, None
    curve = []
    for row in rows:
        equity += Decimal(row["net_pnl"])
        peak = max(peak, equity)
        drawdown = peak - equity
        percentage = drawdown / peak * 100 if peak > 0 else None
        maximum = max(maximum, drawdown)
        if percentage is not None:
            maximum_pct = max(maximum_pct or ZERO, percentage)
        curve.append(
            {
                "timestamp_ms": row["closed_ms"],
                "trade_id": row["id"],
                "equity": _money(equity),
                "net_pnl": row["net_pnl"],
                "drawdown": _money(drawdown),
                "drawdown_pct": _money(percentage),
            }
        )
    return curve, equity, maximum, maximum_pct


def _groups(rows, key):
    grouped = defaultdict(list)
    for row in rows:
        grouped[str(key(row))].append(row)
    return [{"key": label, **_summary(values)} for label, values in sorted(grouped.items())]


def _periods(rows, initial, monthly=False):
    groups = defaultdict(list)
    for row in rows:
        label = _utc(row["closed_ms"]).strftime("%Y-%m" if monthly else "%Y-%m-%d")
        groups[label].append(row)
    result, opening = [], initial
    for label, values in sorted(groups.items()):
        summary = _summary(values)
        closing = opening + Decimal(summary["net_pnl"])
        result.append(
            {
                "period": label,
                **summary,
                "opening_equity": _money(opening),
                "closing_equity": _money(closing),
                "return_pct": _ratio((closing - opening) * 100, opening),
            }
        )
        opening = closing
    return result


class TradeAnalytics:
    @_precise
    def analyse(self, trades, initial_equity="5", filters=None):
        initial = _decimal(initial_equity, "initial equity", nonnegative=True)
        normalized, counts, issues = _validated_trades(trades)
        rows = _select(normalized, filters)
        counts["filtered"] = len(normalized) - len(rows)
        curve, equity, drawdown, drawdown_pct = _equity(rows, initial)
        summary = _summary(rows)
        summary.update(
            initial_equity=_money(initial),
            closing_equity=_money(equity),
            return_pct=_ratio((equity - initial) * 100, initial),
            max_drawdown=_money(drawdown),
            max_drawdown_pct=_money(drawdown_pct),
        )
        hold_groups = []
        for label, low, high in (
            ("0-5m", 0, 5),
            ("5-15m", 5, 15),
            ("15-60m", 15, 60),
            ("1-4h", 60, 240),
            ("4h+", 240, None),
        ):
            selected = [
                row
                for row in rows
                if Decimal(row["hold_minutes"]) >= low
                and (high is None or Decimal(row["hold_minutes"]) < high)
            ]
            hold_groups.append({"key": label, **_summary(selected)})
        return {
            "scope": "closed_trades_only",
            "timezone": "UTC",
            "equity_basis": "initial_equity_plus_selected_closed_pnl",
            "unrealized_pnl_included": False,
            "counts": counts,
            "issues": issues,
            "summary": summary,
            "equity_curve": curve,
            "daily": _periods(rows, initial),
            "monthly": _periods(rows, initial, monthly=True),
            "by_symbol": _groups(rows, lambda row: row["symbol"]),
            "by_strategy": _groups(rows, lambda row: row["strategy"]),
            "by_side": _groups(rows, lambda row: row["side"]),
            "by_reason": _groups(rows, lambda row: row["reason"]),
            "by_weekday": _groups(rows, lambda row: _utc(row["closed_ms"]).weekday()),
            "by_hour": _groups(rows, lambda row: f"{_utc(row['closed_ms']).hour:02d}"),
            "hold_distribution": hold_groups,
            "trades": rows,
        }

    analyze = analyse


@_precise
def analyse_execution_history(history):
    rows, truncated = _bounded_rows(history)
    statuses, kinds = defaultdict(int), defaultdict(int)
    unique, latencies, invalid = set(), [], 0
    for row in rows:
        if not isinstance(row, dict):
            invalid += 1
            continue
        ident = row.get("id")
        if not isinstance(ident, str | int) or isinstance(ident, bool):
            invalid += 1
            continue
        ident = str(ident)
        if ident in unique:
            continue
        unique.add(ident)
        state = row.get("state", "unknown")
        kind = row.get("kind", "unknown")
        state = state if isinstance(state, str) and LABEL.fullmatch(state) else "unknown"
        kind = kind if isinstance(kind, str) and LABEL.fullmatch(kind) else "unknown"
        statuses[state] += 1
        kinds[kind] += 1
        created, finished = row.get("created_ms"), row.get("confirmed_ms")
        if (
            type(created) is int
            and type(finished) is int
            and 0 <= created <= finished <= MAX_TIMESTAMP
        ):
            latencies.append(Decimal(finished - created))
    return {
        "scope": "walt_execution_records_only",
        "operations": len(unique),
        "statuses": dict(sorted(statuses.items())),
        "kinds": dict(sorted(kinds.items())),
        "unmeasurable_realized_pnl": len(unique),
        "realized_pnl": None,
        "latency_samples": len(latencies),
        "mean_confirmation_ms": _money(sum(latencies, ZERO) / len(latencies))
        if latencies
        else None,
        "median_confirmation_ms": _money(median(latencies)) if latencies else None,
        "invalid": invalid,
        "truncated": truncated,
    }


CSV_FIELDS = (
    "id",
    "profile",
    "source",
    "symbol",
    "side",
    "strategy",
    "opened_utc",
    "closed_utc",
    "entry",
    "exit",
    "quantity",
    "gross_pnl",
    "net_pnl",
    "entry_fee",
    "exit_fee",
    "funding",
    "fees",
    "total_costs",
    "hold_minutes",
    "reason",
    "notes",
    "tags",
)


def safe_csv_cell(value):
    text = "" if value is None else str(value)
    leading = text.lstrip(" \t\r\n\ufeff")
    if leading.startswith(("=", "+", "-", "@")) and not re.fullmatch(
        r"-?[0-9]+(?:\.[0-9]+)?", text
    ):
        return "'" + text
    if text.startswith(("\t", "\r", "\n")):
        return "'" + text
    return text


@_precise
def export_trades_csv(trades, journal=None, *, filters=None, include_bom=True):
    if type(include_bom) is not bool or journal is not None and not isinstance(journal, dict):
        raise ValueError("Invalid export options")
    rows = filter_trades(trades, filters)
    output = io.StringIO(newline="")
    if include_bom:
        output.write("\ufeff")
    writer = csv.DictWriter(output, fieldnames=CSV_FIELDS, lineterminator="\r\n")
    writer.writeheader()
    for row in rows:
        metadata = (journal or {}).get(row["id"], {})
        metadata = metadata if isinstance(metadata, dict) else {}
        values = {key: row.get(key, "") for key in CSV_FIELDS}
        values["notes"] = str(metadata.get("notes", ""))[:4000]
        tags = metadata.get("tags", [])
        values["tags"] = (
            " | ".join(str(tag)[:32] for tag in tags[:12]) if isinstance(tags, list) else ""
        )
        writer.writerow({key: safe_csv_cell(value) for key, value in values.items()})
    return output.getvalue()
