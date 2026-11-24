from __future__ import annotations

from datetime import UTC, datetime
from decimal import ROUND_FLOOR, Decimal

from .config import Config
from .models import ONE, ZERO, Account, Position, Quote, Signal


def roll_day(account: Account, now_ms: int) -> None:
    if now_ms < account.clock_ms:
        return  # Backfilled candles must never reset today's counters.
    account.clock_ms = now_ms
    day = datetime.fromtimestamp(now_ms / 1000, UTC).date().isoformat()
    if day != account.day:
        account.day = day
        account.day_start_equity = account.equity()
        account.day_entries = 0
        account.loss_streak = 0
        account.day_halted = ""
        # next_entry_ms and permanent drawdown halt intentionally survive UTC rollover.


def update_limits(account: Account, cfg: Config) -> str:
    equity = account.equity()
    account.peak_equity = max(account.peak_equity, equity)
    if equity <= 0:
        account.halted = "nonpositive_equity"
    elif (
        equity
        <= account.peak_equity
        - min(account.peak_equity, cfg.risk.capital_limit) * cfg.risk.max_drawdown_pct
    ):
        account.halted = "max_drawdown"
    if account.halted:
        return account.halted
    if (
        cfg.risk.daily_loss_pct > 0
        and equity
        <= account.day_start_equity
        - min(account.day_start_equity, cfg.risk.capital_limit) * cfg.risk.daily_loss_pct
    ):
        account.day_halted = "daily_loss_limit"
    if (
        cfg.risk.max_consecutive_losses > 0
        and account.loss_streak >= cfg.risk.max_consecutive_losses
    ):
        account.day_halted = account.day_halted or "consecutive_losses"
    return account.day_halted


def entry_gate(
    account: Account,
    cfg: Config,
    signal: Signal,
    quote: Quote,
    now_ms: int,
    *,
    manual_approved: bool = False,
) -> str:
    if signal.manual_only and not manual_approved:
        return "manual_approval_required"
    if cfg.external.block_new_entries:
        return "external_account_not_reconciled"
    if signal.symbol in cfg.external.known_open_symbols:
        return "external_position_on_symbol"
    if cfg.kill_file.exists():
        return "kill_switch"
    halted = update_limits(account, cfg)
    if halted:
        return halted
    if signal.symbol in account.positions:
        return "already_open"
    if len(account.positions) >= cfg.risk.max_positions:
        return "position_limit"
    if now_ms < account.next_entry_ms:
        return "cooldown"
    if cfg.risk.max_entries_per_day > 0 and account.day_entries >= cfg.risk.max_entries_per_day:
        return "daily_entry_limit"
    if not 0 <= now_ms - signal.end_ms <= cfg.feed.max_signal_age_ms:
        return "stale_signal"
    if not -cfg.feed.max_clock_skew_ms <= now_ms - quote.timestamp_ms <= cfg.feed.max_quote_age_ms:
        return "stale_or_future_quote"
    if quote.symbol != signal.symbol:
        return "quote_symbol_mismatch"
    if quote.spread_bps > cfg.risk.max_spread_bps:
        return "wide_spread"
    if abs(quote.mid / signal.reference - ONE) * 10_000 > cfg.risk.max_entry_deviation_bps:
        return "price_moved"
    return ""


def size_position(
    account: Account,
    cfg: Config,
    signal: Signal,
    quote: Quote,
    now_ms: int,
    *,
    manual_approved: bool = False,
) -> tuple[Position | None, str]:
    reason = entry_gate(account, cfg, signal, quote, now_ms, manual_approved=manual_approved)
    if reason:
        return None, reason
    r = cfg.risk
    slip = r.slippage_bps / 10_000
    sign = ONE if signal.side == "long" else -ONE
    entry = (quote.ask if signal.side == "long" else quote.bid) * (ONE + sign * slip)
    exit_stop = signal.stop * (ONE - sign * slip)
    exit_target = signal.target * (ONE - sign * slip)
    if signal.side == "long" and not signal.stop < entry < signal.target:
        return None, "invalid_long_protection"
    if signal.side == "short" and not signal.target < entry < signal.stop:
        return None, "invalid_short_protection"
    funding_unit = entry * r.funding_hourly * Decimal(r.max_hold_minutes) / 60
    loss_unit = (entry - exit_stop) * sign + (entry + exit_stop) * r.fee_rate + funding_unit
    reward_unit = (exit_target - entry) * sign - (entry + exit_target) * r.fee_rate - funding_unit
    if loss_unit <= 0 or reward_unit < loss_unit * r.min_net_reward_risk:
        return None, "insufficient_net_reward_risk"
    equity = min(account.equity(), r.capital_limit)
    daily_left = (
        (
            account.equity()
            - account.day_start_equity
            + min(account.day_start_equity, r.capital_limit) * r.daily_loss_pct
        )
        if r.daily_loss_pct > 0
        else equity
    )
    drawdown_left = (
        account.equity()
        - account.peak_equity
        + min(account.peak_equity, r.capital_limit) * r.max_drawdown_pct
    )
    risk_left = min(equity * r.total_risk_pct, daily_left, drawdown_left) - sum(
        (p.risk for p in account.positions.values()), ZERO
    )
    per_trade = r.manual_per_trade_pct if manual_approved else r.per_trade_pct
    budget = min(equity * per_trade, risk_left)
    current_notional = sum(
        (p.quantity * account.marks.get(s, p.entry) for s, p in account.positions.items()), ZERO
    )
    notional_left = equity * r.max_notional_pct - current_notional
    exit_reserve = sum(
        (
            p.quantity
            * p.entry
            * (r.fee_rate + r.funding_hourly * Decimal(r.max_hold_minutes) / 60)
            for p in account.positions.values()
        ),
        ZERO,
    )
    cash_left = min(account.cash, equity) - account.reserved_margin - r.reserve_quote - exit_reserve
    if min(budget, notional_left, cash_left) <= 0:
        return None, "no_risk_or_cash_budget"
    quantity = min(
        budget / loss_unit,
        notional_left / entry,
        cash_left / (entry / r.leverage + entry * r.fee_rate + funding_unit),
    )
    rules = cfg.markets[signal.symbol]
    quantity = (quantity / rules.qty_step).to_integral_value(rounding=ROUND_FLOOR) * rules.qty_step
    # Never round UP to meet a venue minimum or increase leverage to fit a $5 balance.
    notional = entry * quantity
    margin = notional / r.leverage
    if quantity < rules.min_qty or margin < rules.min_margin or notional < rules.min_notional:
        return None, "below_minimum_under_risk_limit"
    fee = notional * r.fee_rate
    return Position(
        signal.symbol,
        signal.side,
        quantity,
        entry,
        signal.stop,
        signal.target,
        margin,
        quantity * loss_unit,
        now_ms,
        now_ms,
        fee,
        signal.key,
    ), ""
