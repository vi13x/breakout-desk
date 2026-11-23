from __future__ import annotations

import hashlib
import json
import tomllib
from dataclasses import dataclass, field, fields
from decimal import Decimal
from pathlib import Path

from .models import MarketRules, dec, jsonable
from .strategy_catalog import STRATEGY_MODES


@dataclass(frozen=True)
class StrategyConfig:
    mode: str = "breakout"
    lookback: int = 20
    atr_period: int = 14
    volume_multiplier: Decimal = Decimal("1.5")
    buffer_atr: Decimal = Decimal("0.1")
    stop_atr: Decimal = Decimal("1.5")
    reward_risk: Decimal = Decimal("8")
    min_target_distance_pct: Decimal = Decimal("0.02")
    min_atr_pct: Decimal = Decimal("0.001")
    max_atr_pct: Decimal = Decimal("0.04")
    min_body_fraction: Decimal = Decimal("0.5")
    ema_fast: int = 5
    ema_slow: int = 12


@dataclass(frozen=True)
class AdvancedConfig:
    enabled: bool = False
    rsi_period: int = 14
    rsi_long_min: Decimal = Decimal("50")
    rsi_long_max: Decimal = Decimal("78")
    rsi_short_min: Decimal = Decimal("22")
    rsi_short_max: Decimal = Decimal("50")
    min_efficiency: Decimal = Decimal("0.25")
    min_trend_atr: Decimal = Decimal("0.1")
    min_score: int = 65


@dataclass(frozen=True)
class RiskConfig:
    capital_limit: Decimal = Decimal("5")
    manual_per_trade_pct: Decimal = Decimal("0.005")
    per_trade_pct: Decimal = Decimal("0.005")
    total_risk_pct: Decimal = Decimal("0.01")
    daily_loss_pct: Decimal = Decimal("0.02")
    max_drawdown_pct: Decimal = Decimal("0.05")
    max_notional_pct: Decimal = Decimal("0.4")
    reserve_quote: Decimal = Decimal("0.5")
    min_position_quote: Decimal = Decimal("1.2")
    fee_rate: Decimal = Decimal("0.0009")
    slippage_bps: Decimal = Decimal("10")
    funding_hourly: Decimal = Decimal("0.0001")
    max_spread_bps: Decimal = Decimal("15")
    max_entry_deviation_bps: Decimal = Decimal("25")
    min_net_reward_risk: Decimal = Decimal("1.2")
    leverage: int = 1
    max_positions: int = 1
    max_entries_per_day: int = 3
    max_consecutive_losses: int = 2
    cooldown_seconds: int = 1800
    max_hold_minutes: int = 60


@dataclass(frozen=True)
class FeedConfig:
    candle_grace_ms: int = 2000
    max_quote_age_ms: int = 5000
    max_signal_age_ms: int = 15_000
    max_clock_skew_ms: int = 3000
    silence_seconds: int = 30
    history_bars: int = 180
    recovery_max_bars: int = 4800
    readiness_scope: str = "portfolio"


@dataclass(frozen=True)
class ExternalConfig:
    block_new_entries: bool = True
    known_open_symbols: tuple[str, ...] = ("SOL", "HYPE")
    note: str = "Existing Walt exposure; account reconciliation unavailable to standalone bot"


@dataclass(frozen=True)
class Config:
    profile: str
    initial_balance: Decimal
    state_path: Path
    log_dir: Path
    kill_file: Path
    symbols: tuple[str, ...]
    strategy: StrategyConfig
    risk: RiskConfig
    feed: FeedConfig
    external: ExternalConfig
    markets: dict[str, MarketRules]
    telegram_enabled: bool = False
    provider_symbols: dict[str, str] = field(default_factory=dict)
    advanced: AdvancedConfig = field(default_factory=AdvancedConfig)
    ledger_identity: str | None = None

    @property
    def state_identity(self) -> str:
        if self.ledger_identity is not None:
            return self.ledger_identity
        # Prevent accidental reuse of a ledger with changed risk/strategy/account assumptions.
        payload = jsonable(
            {
                "profile": self.profile,
                "balance": self.initial_balance,
                "symbols": self.symbols,
                "strategy": self.strategy,
                "risk": self.risk,
                "external": self.external,
                "markets": self.markets,
            }
        )
        # The position ceiling is an operational setting; retain legacy max=1
        # identity when it changes, without resetting cash, trades or other limits.
        payload["risk"]["max_positions"] = 1
        # New default fields must not invalidate pre-0.5 paper ledgers.
        if self.risk.capital_limit == Decimal("5"):
            payload["risk"].pop("capital_limit", None)
        if self.risk.manual_per_trade_pct == min(Decimal("0.005"), self.risk.total_risk_pct):
            payload["risk"].pop("manual_per_trade_pct", None)
        if self.strategy.mode == "breakout":
            payload["strategy"].pop("mode", None)
        if self.provider_symbols:
            payload["provider_symbols"] = self.provider_symbols
        # Disabled analysis filters never change legacy paper ledger identities.
        if self.advanced.enabled:
            payload["advanced"] = jsonable(self.advanced)
        return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def section(cls, raw: dict):
    if not isinstance(raw, dict):
        raise ValueError(f"{cls.__name__} must be a TOML table")
    allowed = {f.name: f for f in fields(cls)}
    unknown = raw.keys() - allowed.keys()
    if unknown:
        raise ValueError(f"Unknown {cls.__name__} settings: {sorted(unknown)}")
    converted = dict(raw)
    for key, value in raw.items():
        default = allowed[key].default
        if isinstance(default, Decimal):
            converted[key] = dec(value)
        elif isinstance(default, bool):
            if type(value) is not bool:
                raise ValueError(f"{key} must be a boolean")
        elif isinstance(default, int):
            if type(value) is not int:
                raise ValueError(f"{key} must be an integer")
        elif isinstance(default, tuple):
            if not isinstance(value, list) or not all(isinstance(x, str) for x in value):
                raise ValueError(f"{key} must be an array of symbols")
            converted[key] = tuple(value)
        elif not isinstance(value, str):
            raise ValueError(f"{key} must be text")
    return cls(**converted)


def load_config(path: str | Path) -> Config:
    with Path(path).open("rb") as handle:
        raw = tomllib.load(handle)
    allowed = {"bot", "strategy", "advanced", "risk", "feed", "external", "markets", "telegram"}
    if raw.keys() - allowed:
        raise ValueError(f"Unknown sections: {sorted(raw.keys() - allowed)}")
    bot = raw.get("bot", {})
    if not isinstance(bot, dict):
        raise ValueError("bot must be a TOML table")
    if bot.keys() - {
        "mode",
        "profile",
        "initial_balance",
        "state_path",
        "log_dir",
        "kill_file",
        "symbols",
        "quote_currency",
        "universe",
    }:
        raise ValueError("Unknown bot setting")
    if bot.get("mode", "paper") != "paper":
        raise ValueError("LIVE DISABLED: only mode='paper' is implemented; Walt API unverified")
    if bot.get("quote_currency", "USDT_SIM") != "USDT_SIM":
        raise ValueError("Accounting currency must be USDT_SIM (synthetic, no FX conversion)")
    universe = bot.get("universe", "explicit")
    provider_symbols = {}
    if universe not in {"explicit", "walt_catalog"}:
        raise ValueError("Unknown paper universe")
    if universe == "walt_catalog":
        from .catalog import load_catalog

        folder = Path(path).resolve().parent
        rows = load_catalog(folder / "walt_catalog.json", folder / "market_mappings.json")
        provider_symbols = {r["symbol"]: r["provider_symbol"] for r in rows if r["available"]}
        if not provider_symbols:
            raise ValueError("No verified public mappings for catalog paper trading")
        core = [s for s in ("BTC", "ETH", "SOL", "HYPE") if s in provider_symbols]
        symbols = core + [s for s in provider_symbols if s not in core]
    else:
        symbols = bot.get("symbols", ["BTC", "ETH", "SOL", "HYPE"])
    if (
        not isinstance(symbols, list)
        or not symbols
        or not all(isinstance(s, str) for s in symbols)
        or len(set(symbols)) != len(symbols)
        or (universe == "explicit" and set(symbols) - {"BTC", "ETH", "SOL", "HYPE"})
    ):
        raise ValueError("Use a unique nonempty subset of BTC, ETH, SOL, HYPE")
    telegram = raw.get("telegram", {})
    if not isinstance(telegram, dict):
        raise ValueError("telegram must be a TOML table")
    if telegram.keys() - {"enabled"} or type(telegram.get("enabled", False)) is not bool:
        raise ValueError("telegram.enabled must be boolean")
    market_data = raw.get("markets", {})
    if universe == "walt_catalog":
        folder = Path(path).resolve().parent
        catalog = json.loads((folder / "walt_catalog.json").read_text(encoding="utf-8"))
        market_data = {
            c["base_asset"]: {
                "qty_step": c["step_size"],
                "min_qty": c["min_size_base"],
                "min_margin": c["min_size_quote"],
            }
            for c in catalog["contracts"]
            if c["base_asset"] in symbols
        }
    if not isinstance(market_data, dict) or (
        universe == "explicit" and market_data.keys() - {"BTC", "ETH", "SOL", "HYPE"}
    ):
        raise ValueError("markets must contain only BTC, ETH, SOL, HYPE tables")
    markets = {}
    for symbol in symbols:
        values = market_data.get(symbol)
        if (
            not isinstance(values, dict)
            or values.keys() - {"qty_step", "min_qty", "min_margin", "min_notional"}
            or not {"qty_step", "min_qty", "min_margin"} <= values.keys()
        ):
            raise ValueError(f"Explicit paper market rules required for {symbol}")
        markets[symbol] = MarketRules(**{k: dec(v) for k, v in values.items()})
        rule = markets[symbol]
        if rule.qty_step <= 0 or rule.min_qty <= 0 or rule.min_margin < 0 or rule.min_notional < 0:
            raise ValueError(f"Invalid market rules for {symbol}")
    risk_raw = raw.get("risk", {})
    risk = section(RiskConfig, risk_raw)
    if "manual_per_trade_pct" not in risk_raw and risk.total_risk_pct < risk.manual_per_trade_pct:
        # Old custom configurations may use a total budget below the new manual default.
        from dataclasses import replace

        risk = replace(risk, manual_per_trade_pct=risk.total_risk_pct)
    cfg = Config(
        profile=str(bot.get("profile", "paper-guarded")),
        initial_balance=dec(bot.get("initial_balance", "5")),
        state_path=Path(bot.get("state_path", "data/guarded.sqlite3")),
        log_dir=Path(bot.get("log_dir", "logs")),
        kill_file=Path(bot.get("kill_file", "data/STOP")),
        symbols=tuple(symbols),
        strategy=section(StrategyConfig, raw.get("strategy", {})),
        risk=risk,
        feed=section(FeedConfig, raw.get("feed", {})),
        external=section(ExternalConfig, raw.get("external", {})),
        markets=markets,
        telegram_enabled=telegram.get("enabled", False),
        provider_symbols=provider_symbols,
        advanced=section(AdvancedConfig, raw.get("advanced", {})),
    )
    validate(cfg)
    return cfg


def validate(cfg: Config) -> None:
    r, s, f = cfg.risk, cfg.strategy, cfg.feed
    a = cfg.advanced
    if (
        not 2 <= a.rsi_period <= 100
        or not 0 <= a.rsi_long_min < a.rsi_long_max <= 100
        or not 0 <= a.rsi_short_min < a.rsi_short_max <= 100
        or not 0 <= a.min_efficiency <= 1
        or not 0 <= a.min_trend_atr <= 10
        or not 0 <= a.min_score <= 100
    ):
        raise ValueError("Invalid advanced paper filters")
    if f.readiness_scope not in {"portfolio", "symbol"}:
        raise ValueError("Unknown feed readiness scope")
    if cfg.provider_symbols and (
        set(cfg.provider_symbols) != set(cfg.symbols) or f.readiness_scope != "symbol"
    ):
        raise ValueError("Catalog feed requires verified mapping and symbol readiness")
    if cfg.initial_balance <= 0 or not cfg.profile:
        raise ValueError("Positive virtual balance and profile required")
    for value in (
        r.per_trade_pct,
        r.total_risk_pct,
        r.daily_loss_pct,
        r.max_drawdown_pct,
        r.max_notional_pct,
    ):
        if not 0 < value <= 1:
            raise ValueError("Risk fractions must be in (0, 1]")
    if (
        r.per_trade_pct > r.total_risk_pct
        or r.manual_per_trade_pct > r.total_risk_pct
        or r.leverage != 1
    ):
        raise ValueError("Per-trade risk exceeds total, or leverage differs from safety cap 1x")
    if any(v < 0 for v in (r.reserve_quote, r.fee_rate, r.slippage_bps, r.funding_hourly)):
        raise ValueError("Costs/reserve cannot be negative")
    if r.capital_limit <= 0 or r.manual_per_trade_pct <= 0:
        raise ValueError("Positive capital and manual risk budget required")
    if r.min_position_quote <= 0 or r.min_position_quote > r.capital_limit:
        raise ValueError("Minimum position must fit the allocated capital")
    if s.mode not in STRATEGY_MODES:
        raise ValueError("Unknown strategy mode")
    if r.fee_rate >= 1 or r.slippage_bps >= 1000 or r.funding_hourly >= 1:
        raise ValueError("Unreasonable simulated costs")
    if min(r.max_spread_bps, r.max_entry_deviation_bps, r.min_net_reward_risk) <= 0:
        raise ValueError("Execution filters must be positive")
    if (
        min(
            r.max_positions,
            r.max_entries_per_day,
            r.max_consecutive_losses,
            r.max_hold_minutes,
        )
        <= 0
    ):
        raise ValueError("Positive risk limits required")
    if r.cooldown_seconds < 0:
        raise ValueError("Cooldown cannot be negative")
    if not 2 <= s.atr_period <= 100 or not 2 <= s.lookback <= 100:
        raise ValueError("Indicator periods outside 2..100")
    if not 1 <= s.ema_fast < s.ema_slow <= 100:
        raise ValueError("EMA fast must be less than EMA slow")
    if not 0 < s.min_atr_pct < s.max_atr_pct <= 1 or not 0 <= s.min_body_fraction <= 1:
        raise ValueError("Invalid strategy filters")
    if min(s.volume_multiplier, s.stop_atr, s.reward_risk) <= 0 or s.buffer_atr < 0:
        raise ValueError("Invalid breakout parameters")
    if not 0 <= s.min_target_distance_pct < 1:
        raise ValueError("Invalid minimum target distance")
    if (
        min(
            f.candle_grace_ms,
            f.max_quote_age_ms,
            f.max_signal_age_ms,
            f.max_clock_skew_ms,
            f.silence_seconds,
        )
        <= 0
    ):
        raise ValueError("Positive feed timeouts required")
    if not max(s.lookback + 2, s.atr_period + 3, s.ema_slow + 2) <= f.history_bars <= 1000:
        raise ValueError("Insufficient/excessive history")
    if a.enabled and f.history_bars < a.rsi_period + 1:
        raise ValueError("Insufficient history for advanced RSI")
    if not f.history_bars <= f.recovery_max_bars <= 4800:
        raise ValueError("recovery_max_bars must fit the provider's recent 5000 candle limit")
    if set(cfg.external.known_open_symbols) - {"BTC", "ETH", "SOL", "HYPE"}:
        raise ValueError("Unknown external position symbol")
