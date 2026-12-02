from __future__ import annotations

import asyncio
import gzip
import json
from collections import Counter, deque
from datetime import UTC, datetime, timedelta
from pathlib import Path
from time import monotonic

from .broker import ReplayBroker
from .engine import Engine
from .models import SUPPORTED_SYMBOLS, Bar, Contract, EngineState, Quote, Settings, money
from .rules import ET, choose_contract, eligible_contracts, qualifying


class ReplayStore:
    def __init__(self):
        self.trades: deque[dict] = deque(maxlen=200)
        self.trade_count = self.wins = 0
        self.gross_profit = self.gross_loss = self.total_pnl = 0.0
        self.contract_evaluations = {"attempts": 0, "selected": 0, "rejected": 0,
            "eligible": 0, "rejected_contracts": 0, "rejection_counts": Counter(),
            "entry_decisions": Counter()}

    def load(self):
        return EngineState(), {}

    def save(self, state, indicator=None, *, trade=None):
        if trade:
            self.trades.append(trade)
            self.trade_count += 1
            self.wins += trade["pnl"] > 0
            self.total_pnl += trade["pnl"]
            self.gross_profit += max(0, trade["pnl"])
            self.gross_loss += max(0, -trade["pnl"])

    def event(self, kind, payload):
        stats = self.contract_evaluations
        if kind == "contract_evaluation":
            summary = payload["summary"]
            stats["attempts"] += 1
            stats[payload["outcome"]] += 1
            stats["eligible"] += summary["eligible_count"]
            stats["rejected_contracts"] += summary["rejected_count"]
            stats["rejection_counts"].update(summary["rejection_counts"])
        elif kind == "entry_decision":
            stats["entry_decisions"][f'{payload["stage"]}/{payload["outcome"]}'] += 1

    def record(self, *_):
        pass


class BacktestInterrupted(RuntimeError):
    pass


def quote_interval_gap(quote: Quote | None, previous: datetime | None, at: datetime,
                       max_age: int, *, for_exit: bool) -> bool:
    """A newly received book cannot repair an already unobserved stale interval."""
    return bool(previous is not None and at > previous and (
        quote is None or not (quote.valid_for_exit if for_exit else quote.valid)
        or not quote.fresh(at, max_age)))


def timestamp(raw: str) -> datetime:
    result = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    if result.tzinfo is None:
        raise ValueError("Dataset timestamps must include a timezone")
    return result.astimezone(UTC)


def dataset_records(path: Path):
    opener = gzip.open if path.suffix == ".gz" else open
    with opener(path, "rt") as stream:
        number = 0
        while line := stream.readline(1024 * 1024 + 1):
            number += 1
            if len(line) > 1024 * 1024:
                raise ValueError(f"Dataset line {number} exceeds 1 MB")
            if line.strip():
                try:
                    yield number, json.loads(line)
                except json.JSONDecodeError as error:
                    raise ValueError(f"Invalid JSON on dataset line {number}") from error


async def run_backtest(path: Path, config: Settings, *, latency_ms: int = 250,
                       slippage: float = 0, stop: asyncio.Event | None = None) -> dict:
    if not 0 <= latency_ms <= 60000 or not 0 <= slippage <= 1:
        raise ValueError("Invalid latency/slippage")
    records = dataset_records(path)
    try:
        _, manifest = next(records)
    except StopIteration as error:
        raise ValueError("Empty dataset") from error
    if (manifest.get("kind") != "manifest" or manifest.get("schema_version") != 1
        or manifest.get("underlying") not in SUPPORTED_SYMBOLS or not manifest.get("source")):
        raise ValueError("A schema_version=1 supported ETF manifest with source must be the first record")
    underlying = manifest["underlying"]
    if underlying not in config.enabled_symbols:
        raise ValueError("Enable the dataset's underlying before replaying it")
    # Each normalized dataset represents one underlying, even when live scanning uses a watchlist.
    config = config.model_copy(update={"symbol": underlying, "enabled_symbols": [underlying]})
    trusted_quotes = manifest.get("quote_quality") == "real" and manifest.get("complete_quotes") is True
    store, broker = ReplayStore(), ReplayBroker()
    engine = Engine(store, broker)  # type: ignore[arg-type]
    s = engine.state
    s.settings = config
    from .indicator import BiasIndicator

    engine.indicator = BiasIndicator(config)
    s.paused, s.reconciled, s.connected = False, True, True
    s.provider = str(manifest["source"])
    s.feed_quality = "real" if trusted_quotes else "synthetic"
    contracts: dict[str, Contract] = {}
    quotes: dict[str, Quote] = {}
    counts: Counter = Counter()
    skips: Counter = Counter()
    previous_at = first_at = last_at = None
    equity_high, drawdown, exposure_seconds = 200.0, 0.0, 0.0
    coverage_gaps = 0
    signals: list[dict] = []
    last_yield = monotonic()

    for number, record in records:
        if number % 500 == 0 or monotonic() - last_yield >= .05:
            await asyncio.sleep(0)
            last_yield = monotonic()
        if stop is not None and stop.is_set():
            raise BacktestInterrupted("Backtest interrupted")
        at = timestamp(record["at"])
        if previous_at and at < previous_at:
            raise ValueError(f"Dataset is not chronologically ordered at line {number}")
        if s.position and previous_at:
            exposure_seconds += (at - previous_at).total_seconds()
        first_at = first_at or at
        last_at = at
        active_symbol = s.position.contract.symbol if s.position else s.order.symbol if s.order else None
        interval_gap = False
        for_exit = not (s.order and s.order.side == "buy")
        max_age = (s.position.settings if s.position else config).quote_max_age_seconds
        if active_symbol:
            interval_gap = quote_interval_gap(quotes.get(active_symbol), previous_at, at, max_age, for_exit=for_exit)
        previous_at = at
        if len(broker.orders) > 64:
            broker.orders = {k: o for k, o in broker.orders.items() if not o.terminal or (
                s.order and k == s.order.client_id
            )}
        day = at.astimezone(ET).date()
        # Bounded caches: expiry metadata and quotes from prior days are no longer needed.
        contracts = {k: c for k, c in contracts.items() if c.expiration >= day or (
            s.position and s.position.contract.symbol == k
        )}
        quotes = {k: q for k, q in quotes.items() if k in contracts}
        kind = record["kind"]
        counts[kind] += 1
        if kind == "quote":
            q = Quote.model_validate(record["quote"])
            if q.timestamp != at:
                raise ValueError(f"Quote event time must equal quote timestamp at line {number}")
            if q.symbol not in contracts:
                raise ValueError(f"Quote precedes contract metadata at line {number}")
            if q.quality != "real":
                trusted_quotes = False
                s.feed_quality = "synthetic"
            quotes[q.symbol] = q
        if active_symbol:
            active_quote = quotes.get(active_symbol)
            valid_book = active_quote and (active_quote.valid_for_exit if for_exit else active_quote.valid)
            if interval_gap or not valid_book or not active_quote or not active_quote.fresh(at, max_age):
                coverage_gaps += 1
        if kind == "contract":
            c = Contract.model_validate({"underlying": underlying, **record["contract"]})
            if c.underlying != underlying or c.symbol[:-15] != underlying:
                raise ValueError("Contract underlying does not match dataset manifest")
            if c.known_at is None:
                c.known_at = at
            if c.known_at > at:
                raise ValueError(f"Future-known contract at line {number}")
            contracts[c.symbol] = c
        elif kind == "quote":
            order = s.order
            working = broker.orders.get(order.client_id) if order else None
            valid_book = q.valid if order and order.side == "buy" else q.valid_for_exit
            if (order and working and not working.terminal and order.symbol == q.symbol and valid_book
                and at >= order.created_at + timedelta(milliseconds=latency_ms)):
                price = q.ask + slippage if order.side == "buy" else q.bid - slippage
                marketable = price <= order.limit_price + 1e-9 if order.side == "buy" else (
                    price >= order.limit_price - 1e-9
                )
                if price > 0 and marketable:
                    broker.fill(order.client_id, price, at)
            await engine.manage(quotes, at)
        elif kind == "bar":
            bar = Bar.model_validate({"symbol": underlying, **record["bar"]})
            if bar.symbol != underlying:
                raise ValueError("Bar underlying does not match dataset manifest")
            if bar.available_at != at:
                raise ValueError(f"Bar events must occur at candle close at line {number}")
            previous = s.last_bar
            entries = not record.get("warmup", False)
            setup = await engine.on_bar(bar, at, list(contracts.values()), quotes,
                                        entries=entries, defer_entry=True)
            # Rejected bars leave the engine on the previous accepted candle and bias.
            evaluated = entries and s.last_bar is not previous
            signal = evaluated and qualifying(config, s.bias, bar, previous)
            if (evaluated and (config.require_alignment or config.require_session_pivots) and not signal
                and qualifying(config.model_copy(update={"require_alignment": False,
                                                         "require_session_pivots": False}), s.bias, bar, previous)):
                counts["alignment_blocks"] += 1
            if signal:
                counts["signals"] += 1
                if len(signals) < 200:
                    signals.append({"at": at.isoformat(), "direction": s.bias.direction,
                                    "conviction": s.bias.conviction})
                if setup is not None:
                    eligible = eligible_contracts(list(contracts.values()), direction=s.bias.direction,
                                                  spot=bar.close, at=at, state=s)
                    selected = choose_contract(eligible, quotes, direction=s.bias.direction,
                                               spot=bar.close, at=at, state=s)
                    if selected:
                        # A farther strike cannot displace the selected candidate. Equal
                        # distances still need quotes because spread breaks that tie.
                        distance = abs(selected[0].strike - bar.close)
                        eligible = [c for c in eligible
                                    if abs(c.strike - bar.close) <= distance + 1e-9]
                    if not eligible or any(
                        c.symbol not in quotes or not quotes[c.symbol].fresh(
                            at, config.quote_max_age_seconds
                        ) or not quotes[c.symbol].valid for c in eligible
                    ):
                        coverage_gaps += 1
            if setup is not None:
                await engine.enter_setups([setup], at, {underlying: list(contracts.values())}, quotes)
            if evaluated:
                skips[s.skip_reason] += 1
            await engine.manage(quotes, at)
        else:
            raise ValueError(f"Unknown record kind at line {number}: {kind}")
        equity_high = max(equity_high, s.equity)
        drawdown = max(drawdown, equity_high - s.equity)
        if len(contracts) > 1000:
            raise ValueError("Dataset exceeds the 1000-active-contract memory bound")

    unresolved = s.position is not None or s.order is not None
    valid_pnl = (trusted_quotes and counts["quote"] > 0 and coverage_gaps == 0 and not unresolved
                 and s.bias.ready and not manifest.get("synthetic_fixture", False))
    trades = list(store.trades)
    if not valid_pnl:
        trades = [{**trade, "pnl": None} for trade in trades]
    duration = (last_at - first_at).total_seconds() if first_at and last_at else 0
    return {
        "mode": "QUOTE_REPLAY" if valid_pnl else "SIGNALS_ONLY",
        "valid_options_pnl": valid_pnl,
        "source": manifest["source"], "synthetic_fixture": manifest.get("synthetic_fixture", False),
        "start": first_at.isoformat() if first_at else None,
        "end": last_at.isoformat() if last_at else None,
        "settings": config.model_dump(), "latency_ms": latency_ms, "slippage": slippage,
        "coverage": {"bars": counts["bar"], "quotes": counts["quote"],
                     "contracts": counts["contract"], "gaps": coverage_gaps,
                     "complete_quotes_declared": manifest.get("complete_quotes", False),
                     "indicator_warmed": s.bias.ready,
                     "open_exposure": unresolved},
        "signals": counts["signals"], "signal_examples": signals,
        "alignment_blocks": counts["alignment_blocks"],
        "trade_count": store.trade_count, "trades": trades, "skips": dict(skips),
        "contract_evaluations": store.contract_evaluations,
        "pnl": money(s.realized) if valid_pnl else None,
        "return_pct": s.realized / 200 * 100 if valid_pnl else None,
        "max_drawdown": money(drawdown) if valid_pnl else None,
        "win_rate": store.wins / store.trade_count * 100 if store.trade_count and valid_pnl else None,
        "expectancy": money(store.total_pnl / store.trade_count) if store.trade_count and valid_pnl else None,
        "profit_factor": store.gross_profit / store.gross_loss if store.gross_loss and valid_pnl else None,
        "exposure_pct": exposure_seconds / duration * 100 if duration and valid_pnl else None,
        "note": "Quote-driven simulation, not a profitability guarantee" if valid_pnl else (
            "Options P&L withheld: require real, complete quotes with no coverage gaps or open exposure"
        ),
    }


def dataset_path(directory: Path, name: str) -> Path:
    if not name or Path(name).name != name or not name.endswith((".jsonl", ".jsonl.gz")):
        raise ValueError("Select a .jsonl or .jsonl.gz dataset filename")
    root = (directory / "datasets").resolve()
    path = (root / name).resolve()
    if path.parent != root or not path.is_file():
        raise ValueError("Dataset not found inside the datasets directory")
    return path
