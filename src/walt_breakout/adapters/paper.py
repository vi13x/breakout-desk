from __future__ import annotations

from decimal import Decimal

from ..config import Config
from ..models import ONE, Account, Candle, Position, Quote


class PaperBroker:
    def __init__(self, config: Config):
        self.config = config

    def open_position(self, account: Account, position: Position) -> dict:
        if position.symbol in account.positions:
            raise ValueError("Duplicate position")
        account.cash -= position.entry_fee
        account.positions[position.symbol] = position
        account.day_entries += 1
        return {
            "type": "paper_open",
            "symbol": position.symbol,
            "side": position.side,
            "quantity": position.quantity,
            "entry": position.entry,
            "stop": position.stop,
            "target": position.target,
            "risk": position.risk,
            "entry_fee": position.entry_fee,
            "signal": position.signal_key,
            "signal_key": position.signal_key,
            "opened_ms": position.opened_ms,
            "margin": position.margin,
        }

    def accrue(self, account: Account, position: Position, now_ms: int) -> None:
        elapsed = max(0, now_ms - position.last_cost_ms)
        # Deliberately conservative fixed adverse carry for BOTH directions, not actual funding.
        cost = (
            position.entry
            * position.quantity
            * self.config.risk.funding_hourly
            * Decimal(elapsed)
            / 3_600_000
        )
        account.cash -= cost
        position.funding += cost
        position.last_cost_ms = max(position.last_cost_ms, now_ms)

    def close_at(
        self, account: Account, symbol: str, reference: Decimal, now_ms: int, reason: str
    ) -> dict:
        p = account.positions[symbol]
        self.accrue(account, p, now_ms)
        exit_price = reference * (ONE - p.sign * self.config.risk.slippage_bps / 10_000)
        exit_fee = exit_price * p.quantity * self.config.risk.fee_rate
        gross = p.pnl(exit_price)
        net = gross - p.entry_fee - exit_fee - p.funding
        account.cash += gross - exit_fee  # Entry fee/carry already debited.
        del account.positions[symbol]
        account.loss_streak = account.loss_streak + 1 if net < 0 else 0
        account.next_entry_ms = max(
            account.next_entry_ms, now_ms + self.config.risk.cooldown_seconds * 1000
        )
        return {
            "type": "paper_close",
            "symbol": symbol,
            "side": p.side,
            "quantity": p.quantity,
            "entry": p.entry,
            "exit": exit_price,
            "gross_pnl": gross,
            "net_pnl": net,
            "entry_fee": p.entry_fee,
            "exit_fee": exit_fee,
            "funding": p.funding,
            "reason": reason,
            "opened_ms": p.opened_ms,
            "closed_ms": now_ms,
            "signal_key": p.signal_key,
        }

    def close_position(
        self, account: Account, symbol: str, quote: Quote, now_ms: int, reason: str
    ) -> dict:
        p = account.positions[symbol]
        return self.close_at(
            account, symbol, quote.bid if p.side == "long" else quote.ask, now_ms, reason
        )

    def on_quote(self, account: Account, quote: Quote, now_ms: int) -> dict | None:
        account.marks[quote.symbol] = quote.mid
        p = account.positions.get(quote.symbol)
        if p is None:
            return None
        self.accrue(account, p, now_ms)
        price = quote.bid if p.side == "long" else quote.ask
        stop = price <= p.stop if p.side == "long" else price >= p.stop
        target = price >= p.target if p.side == "long" else price <= p.target
        timed_out = now_ms - p.opened_ms >= self.config.risk.max_hold_minutes * 60_000
        if stop or target or timed_out:
            return self.close_position(
                account,
                quote.symbol,
                quote,
                now_ms,
                "stop_loss" if stop else "take_profit" if target else "time_exit",
            )
        return None

    def on_bar(self, account: Account, candle: Candle) -> dict | None:
        """Conservative OHLC recovery / intraminute protection. Stop wins if both touched.

        Never use the entry bar's pre-entry extremes. A restored position is replayed
        only through full subsequent 1m candles. Unknown entry-bar path stays unknown.
        """
        p = account.positions.get(candle.symbol)
        if p is None or candle.interval != "1m":
            return None
        if candle.end_ms <= p.last_bar_end_ms or candle.start_ms < p.opened_ms:
            return None
        p.last_bar_end_ms = candle.end_ms
        stop = candle.low <= p.stop if p.side == "long" else candle.high >= p.stop
        target = candle.high >= p.target if p.side == "long" else candle.low <= p.target
        if stop:
            # Opening gaps can fill worse than the stop; never assume stop-price guarantee.
            ref = min(candle.open, p.stop) if p.side == "long" else max(candle.open, p.stop)
            return self.close_at(account, candle.symbol, ref, candle.end_ms, "bar_stop_loss")
        if target:
            return self.close_at(account, candle.symbol, p.target, candle.end_ms, "bar_take_profit")
        self.accrue(account, p, candle.end_ms)
        account.marks[candle.symbol] = candle.close
        if candle.end_ms - p.opened_ms >= self.config.risk.max_hold_minutes * 60_000:
            return self.close_at(
                account, candle.symbol, candle.close, candle.end_ms, "bar_time_exit"
            )
        return None
