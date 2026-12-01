from __future__ import annotations

import math
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_DOWN, ROUND_UP, Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


def now_utc() -> datetime:
    return datetime.now(UTC)


def money(value: float) -> float:
    return float(Decimal(str(value)).quantize(Decimal("0.01")))


def tick_price(value: float, tick: float, *, buy: bool) -> float:
    unit = Decimal(str(tick))
    return float((Decimal(str(value)) / unit).to_integral_value(
        rounding=ROUND_UP if buy else ROUND_DOWN
    ) * unit)


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


Symbol = Literal["SPY", "QQQ", "IWM"]
SUPPORTED_SYMBOLS = ("SPY", "QQQ", "IWM")
MAX_STRIKE_DISTANCE_PCT = 10.0


class Settings(Model):
    symbol: Symbol = "SPY"
    enabled_symbols: list[Symbol] = Field(default_factory=lambda: ["SPY"], min_length=1, max_length=3)
    entry_preset: Literal["confirmed_breakout", "confirmed_transition", "probable_breakout"] = (
        "confirmed_breakout"
    )
    extended_hours: bool = True
    require_alignment: bool = True
    require_session_pivots: bool = False
    lookback: int = Field(default=90, ge=20, le=200)
    momentum_bars: int = Field(default=4, ge=2, le=10)
    max_premium: float = Field(default=60, gt=0, le=200)
    daily_loss_limit: float = Field(default=20, gt=0, le=200)
    initial_stop_pct: float = Field(default=15, ge=1, le=80)
    trailing_activation_pct: float = Field(default=15, ge=1, le=200)
    trailing_distance_pct: float = Field(default=10, ge=1, le=50)
    take_profit_pct: float | None = Field(default=None, ge=5, le=200)
    break_even_activation_pct: float | None = Field(default=None, ge=5, le=50)
    exit_buffer_cents: float = Field(default=0, ge=0, le=.05, description="Dollars per option share below bid")
    max_hold_minutes: int = Field(default=10, ge=1, le=60)
    entry_start: str = "09:35"
    entry_end: str = "15:30"
    flatten_time: str = "15:45"
    cooldown_minutes: int = Field(default=5, ge=0, le=60)
    max_entries_per_day: int | None = Field(default=None, ge=1, le=50)
    max_strike_distance_pct: float = Field(default=5, gt=0, le=MAX_STRIKE_DISTANCE_PCT)
    max_spread_absolute: float = Field(default=0.05, gt=0, le=0.25)
    max_spread_pct: float = Field(default=10, gt=0, le=30)
    estimated_fee_per_side: float = Field(default=0.03, ge=0, le=5)
    quote_max_age_seconds: int = Field(default=10, ge=1, le=60)

    @model_validator(mode="before")
    @classmethod
    def legacy_symbol(cls, value):
        if isinstance(value, dict) and "enabled_symbols" not in value:
            value = {**value, "enabled_symbols": [value.get("symbol", "SPY")]}
        return value

    @field_validator("enabled_symbols")
    @classmethod
    def unique_symbols(cls, value: list[Symbol]) -> list[Symbol]:
        if len(set(value)) != len(value):
            raise ValueError("Select each market once")
        return value

    @field_validator("entry_start", "entry_end", "flatten_time")
    @classmethod
    def valid_time(cls, value: str) -> str:
        parsed = datetime.strptime(value, "%H:%M")
        if parsed.strftime("%H:%M") != value:
            raise ValueError("Use HH:MM in Eastern time")
        return value

    @model_validator(mode="after")
    def valid_window(self) -> Settings:
        if self.symbol not in self.enabled_symbols:
            raise ValueError("The primary symbol must be enabled")
        if self.entry_end > "15:30":
            raise ValueError("Entry end must be at or before 15:30 ET")
        if not "09:30" <= self.entry_start < self.entry_end < self.flatten_time <= "15:45":
            raise ValueError("Require 09:30 <= entry start < entry end < flatten <= 15:45 ET")
        return self


class Bar(Model):
    symbol: Symbol = "SPY"
    timestamp: datetime
    open: float = Field(gt=0)
    high: float = Field(gt=0)
    low: float = Field(gt=0)
    close: float = Field(gt=0)
    volume: float = Field(ge=0)
    interpolated: bool = False

    @field_validator("timestamp")
    @classmethod
    def aware(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.second or value.microsecond:
            raise ValueError("Bar timestamp must be a timezone-aware minute start")
        return value.astimezone(UTC)

    @model_validator(mode="after")
    def valid_ohlc(self) -> Bar:
        if self.low > min(self.open, self.close) or self.high < max(self.open, self.close):
            raise ValueError("Invalid OHLC range")
        return self

    @property
    def available_at(self) -> datetime:
        return self.timestamp + timedelta(minutes=1)


class Contract(Model):
    provider_id: str | None = None
    symbol: str
    underlying: Symbol = "SPY"
    expiration: date
    strike: float = Field(gt=0)
    kind: Literal["call", "put"]
    multiplier: int = 100
    tick: float = Field(default=0.01, gt=0)
    tradable: bool = True
    known_at: datetime | None = None

    @field_validator("known_at")
    @classmethod
    def aware_known_at(cls, value: datetime | None) -> datetime | None:
        if value is not None and value.tzinfo is None:
            raise ValueError("Contract known_at must include a timezone")
        return value.astimezone(UTC) if value else value


class Quote(Model):
    symbol: str
    timestamp: datetime
    bid: float = Field(ge=0)
    ask: float = Field(ge=0)
    bid_size: int = Field(ge=0)
    ask_size: int = Field(ge=0)
    quality: Literal["real", "indicative", "synthetic"] = "real"
    source: str | None = Field(default=None, max_length=80)

    @field_validator("timestamp")
    @classmethod
    def aware(cls, value: datetime) -> datetime:
        if value.tzinfo is None:
            raise ValueError("Quote timestamp must include a timezone")
        return value.astimezone(UTC)

    def fresh(self, at: datetime, max_age: int) -> bool:
        return 0 <= (at - self.timestamp).total_seconds() <= max_age

    @property
    def valid(self) -> bool:
        return (math.isfinite(self.bid) and math.isfinite(self.ask)
                and self.ask >= self.bid > 0 and self.bid_size > 0 and self.ask_size > 0)

    @property
    def valid_for_exit(self) -> bool:
        return (math.isfinite(self.bid) and math.isfinite(self.ask) and self.bid > 0
                and self.bid_size > 0 and (self.ask == 0 or self.ask >= self.bid))


class SpotQuote(Model):
    symbol: Symbol = "SPY"
    price: float = Field(gt=0)
    timestamp: datetime
    source: str
    quality: Literal["real", "limited", "synthetic"] = "real"

    @field_validator("timestamp")
    @classmethod
    def aware(cls, value: datetime) -> datetime:
        if value.tzinfo is None:
            raise ValueError("Trade timestamp must include a timezone")
        return value.astimezone(UTC)


class FormingCandle(Model):
    timestamp: datetime
    open: float
    high: float
    low: float
    close: float
    updated_at: datetime
    observations: int = 1
    origin: Literal["sampled_trades"] = "sampled_trades"


class Bias(Model):
    session_vwap_samples: int = Field(default=0, ge=0)
    direction: Literal["long", "short", "flat"] = "flat"
    conviction: int = 0
    trend_level: int = 0
    momentum_long: int = 0
    momentum_short: int = 0
    vwap: float | None = None
    vwap_slope: float | None = None
    ema9: float | None = None
    ema20: float | None = None
    ema50: float | None = None
    strength_ratio: float = 0
    regression_span: float | None = None
    structure_direction: Literal["long", "short", "flat"] = "flat"
    last_pivot_high: float | None = None
    last_pivot_low: float | None = None
    session_pivots_ready: bool = False
    session_structure_direction: Literal["long", "short", "flat"] = "flat"
    session_last_pivot_high: float | None = None
    session_last_pivot_low: float | None = None
    ema_stack: str = "Mixed"
    vwap_label: str = "Warming up"
    momentum_label: str = "Weak / Mixed"
    ready: bool = False


class EntryAlignment(Model):
    status: Literal["aligned", "conflict", "warming_up", "no_bias"] = "warming_up"
    direction: Literal["long", "short", "flat"] = "flat"
    checks: dict[str, bool] = Field(default_factory=dict)
    reasons: list[str] = Field(default_factory=list)


class ChartIndicatorPoint(Model):
    timestamp: datetime
    vwap: float | None
    ema9: float | None
    ema20: float | None
    ema50: float | None

    @classmethod
    def from_bias(cls, bar: Bar, bias: Bias) -> ChartIndicatorPoint:
        return cls(timestamp=bar.timestamp, vwap=bias.vwap, ema9=bias.ema9,
                   ema20=bias.ema20, ema50=bias.ema50)


class AlertStatus(Model):
    status: Literal["disabled", "untested", "healthy", "degraded"] = "disabled"
    provider: Literal["discord", "telegram", "ntfy", "generic"] | None = None
    started_at: datetime | None = None
    last_success_at: datetime | None = None
    last_failure_at: datetime | None = None
    last_failure_reason: Literal["Invalid configuration", "HTTP transport unavailable", "Delivery failed",
                                 "Queue full", "Shutdown deadline", "Worker stopped", "Status unavailable"] | None = None
    delivered: int = Field(default=0, ge=0)
    failed: int = Field(default=0, ge=0)
    dropped: int = Field(default=0, ge=0)
    queued: int = Field(default=0, ge=0)
    in_flight: bool = False


class NotificationEvent(Model):
    id: str
    kind: Literal["entry_fill", "exit_fill", "daily_halt"]
    timestamp: datetime
    message: str


class EntryResearch(Model):
    at: datetime
    contract_symbol: str
    strike: float
    kind: Literal["call", "put"]
    spot: float
    spot_at: datetime
    quote_at: datetime
    mid: float
    maturity: datetime | None = None
    status: Literal["estimated", "unavailable"]
    delta: float | None = None
    iv: float | None = None
    reason: str | None = None
    model: str = "black_scholes_merton_european"
    rate: float = 0
    dividend_yield: float = 0
    year_basis: str = "ACT/365F"


class Order(Model):
    definitive_refusal: bool = False
    unknown_since: datetime | None = None
    broker_error: str | None = None
    replaces: str | None = None
    replaced_by: str | None = None
    client_id: str
    symbol: str
    side: Literal["buy", "sell"]
    limit_price: float = Field(gt=0)
    status: str = "intent"
    broker_id: str | None = None
    filled_qty: int = 0
    filled_price: float = 0
    created_at: datetime
    updated_at: datetime
    reason: str = ""
    signal_id: str | None = None
    entry_spot: float | None = Field(default=None, gt=0)
    entry_research: EntryResearch | None = None
    execution_quote: Quote | None = None

    @property
    def terminal(self) -> bool:
        return self.status in {"filled", "canceled", "expired", "rejected"}


class Position(Model):
    broker_flat_confirmed: bool = False
    closing_reason: str | None = None
    exit_rejections: int = 0
    next_exit_retry_at: datetime | None = None
    entry_quote: Quote | None = None
    contract: Contract
    entry_price: float
    entry_spot: float | None = Field(default=None, gt=0)
    entry_research: EntryResearch | None = None
    entry_time: datetime
    entry_fee: float
    settings: Settings
    config_version: int
    high_bid: float = 0
    trailing_active: bool = False
    break_even_active: bool = False
    last_bid: float | None = None
    last_quote_at: datetime | None = None


class EntrySignal(Model):
    id: str
    direction: Literal["long", "short"]
    config_version: int
    attempts: int = Field(default=0, ge=0, le=2)
    retry_pending: bool = False


class MarketState(Model):
    entry_research: EntryResearch | None = None
    entry_signal: EntrySignal | None = None
    last_bar: Bar | None = None
    bias: Bias = Field(default_factory=Bias)
    previous_qualifying: bool = False
    previous_direction: str = "flat"
    bars: list[Bar] = Field(default_factory=list)
    indicator_points: list[ChartIndicatorPoint] = Field(default_factory=list, max_length=360)
    live_quote: SpotQuote | None = None
    forming_candle: FormingCandle | None = None
    live_quote_error: str | None = None
    market_data_requested_at: datetime | None = None
    market_data_received_at: datetime | None = None
    market_connected: bool = False
    market_error: str | None = None
    skip_reason: str = "Waiting for data"


class EngineState(MarketState):
    backup_feed_status: Literal["unknown", "healthy", "degraded", "disabled"] = "unknown"
    backup_feed_error: str | None = None
    backup_feed_checked_at: datetime | None = None
    entry_diagnostics_health: dict[str, int] = Field(default_factory=lambda: {"queued": 0, "failed": 0, "dropped": 0})
    alert_status: AlertStatus = Field(default_factory=AlertStatus)
    notification_events: list[NotificationEvent] = Field(default_factory=list, max_length=100)
    mode: Literal["PAPER"] = "PAPER"
    paused: bool = True
    pause_reason: str = "Start paused; configure credentials and resume when ready"
    halted_date: str | None = None
    session_date: str | None = None
    realized: float = 0
    day_start_realized: float = 0
    entries_today: int = 0
    last_entry_at: datetime | None = None
    position: Position | None = None
    order: Order | None = None
    order_contract: Contract | None = None
    flatten_requested: bool = False
    settings: Settings = Field(default_factory=Settings)
    pending_settings: Settings | None = None
    config_version: int = 1
    entry_policy_version: Literal[0, 1] = 1
    settings_revision: int = 1
    applied_commands: dict[str, str] = Field(default_factory=dict)
    provider: str = "unconfigured"
    feed_quality: str = "unconfigured"
    connected: bool = False
    reconciled: bool = False
    error: str | None = None
    heartbeat: datetime | None = None
    markets: dict[Symbol, MarketState] = Field(default_factory=dict)

    @property
    def unrealized(self) -> float:
        p = self.position
        return money((p.last_bid - p.entry_price) * 100) if p and p.last_bid is not None else 0

    @property
    def equity(self) -> float:
        return money(200 + self.realized + self.unrealized)

    @property
    def day_pnl(self) -> float:
        return money(self.realized - self.day_start_realized + self.unrealized)


def finite_number(value: object) -> float:
    number = float(value)  # type: ignore[arg-type]
    if not math.isfinite(number):
        raise ValueError("Non-finite market value")
    return number
