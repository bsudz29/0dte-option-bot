import json
import math
from datetime import datetime, timedelta

import pytest

from zero_dte.backtest import run_backtest
from zero_dte.models import Settings


def write_dataset(tmp_path, rows, **manifest):
    path = tmp_path / "test.jsonl"
    header = {"kind": "manifest", "schema_version": 1, "underlying": "SPY",
              "source": "Unit-test fixture, not real market observations",
              "quote_quality": "real", "complete_quotes": True, **manifest}
    path.write_text("\n".join(json.dumps(r) for r in [header, *rows]) + "\n")
    return path


async def test_no_quotes_withholds_pnl_and_reports_coverage(tmp_path, at):
    from .conftest import candle

    rows = []
    for i in range(100):
        bar = candle(at + timedelta(minutes=i), close=715 + i * .01)
        rows.append({"kind": "bar", "at": bar.available_at.isoformat(),
                     "bar": bar.model_dump(mode="json")})
    result = await run_backtest(write_dataset(tmp_path, rows), Settings())
    assert result["pnl"] is None
    assert result["mode"] == "SIGNALS_ONLY"
    assert result["coverage"]["bars"] == 100
    assert result["valid_options_pnl"] is False


async def test_no_lookahead_or_time_travel_accepted(tmp_path, at, contract, quote):
    c = {"kind": "contract", "at": at.isoformat(), "contract": contract.model_dump(mode="json")}
    q = {"kind": "quote", "at": (at - timedelta(seconds=1)).isoformat(),
         "quote": quote.model_dump(mode="json")}
    with pytest.raises(ValueError, match="chronologically"):
        await run_backtest(write_dataset(tmp_path, [c, q]), Settings())
    q["at"] = at.isoformat()
    c["contract"]["known_at"] = (at + timedelta(seconds=1)).isoformat()
    with pytest.raises(ValueError, match="Future-known"):
        await run_backtest(write_dataset(tmp_path, [c, q]), Settings())


async def test_forming_candle_is_rejected(tmp_path, at):
    from .conftest import candle

    bar = candle(at)
    with pytest.raises(ValueError, match="candle close"):
        await run_backtest(write_dataset(tmp_path, [{"kind": "bar", "at": at.isoformat(),
                                                    "bar": bar.model_dump(mode="json")}]), Settings())


async def test_filtered_bars_cannot_report_signals_from_prior_session(tmp_path, at):
    from zero_dte.models import Bar
    from zero_dte.rules import ET

    settings = Settings(extended_hours=False, lookback=20, entry_preset="confirmed_transition")
    start = at.astimezone(ET).replace(hour=10, minute=0)
    rows = []
    # A rising sequence of confirmed pivots reaches an aligned long on the final bar.
    for i in range(54):
        close = 714 + i * .005 + math.sin(i / 4) * .08
        bar = Bar(timestamp=start + timedelta(minutes=i), open=close-.07, high=close+.01,
                  low=close-.08, close=close, volume=100000)
        rows.append({"kind": "bar", "at": bar.available_at.isoformat(),
                     "bar": bar.model_dump(mode="json"), "warmup": i < 53})
    signal_time = bar.available_at.isoformat()
    # Both premarket candles are filtered. Comparing their prices with yesterday's
    # ready bias would invent a second aligned signal and an alignment failure.
    tomorrow = start + timedelta(days=1)
    for hour, minute, price, interpolated in [(4, 0, close, False), (4, 1, 700, False),
                                               (10, 0, close, True)]:
        ignored = Bar(timestamp=tomorrow.replace(hour=hour, minute=minute), open=price,
                      high=price, low=price, close=price, volume=0, interpolated=interpolated)
        rows.append({"kind": "bar", "at": ignored.available_at.isoformat(),
                     "bar": ignored.model_dump(mode="json")})

    report = await run_backtest(write_dataset(tmp_path, rows), settings)
    assert report["signals"] == 1
    assert report["signal_examples"] == [{"at": signal_time, "direction": "long", "conviction": 4}]
    assert report["alignment_blocks"] == 0
    assert report["coverage"]["bars"] == len(rows)
    # The in-window interpolated candle cannot introduce another missing-contract gap.
    assert report["coverage"]["gaps"] == 1


async def test_quote_requires_metadata_and_real_coverage(tmp_path, at, contract, quote):
    q = {"kind": "quote", "at": at.isoformat(), "quote": quote.model_dump(mode="json")}
    with pytest.raises(ValueError, match="precedes contract"):
        await run_backtest(write_dataset(tmp_path, [q]), Settings())
    c = {"kind": "contract", "at": at.isoformat(), "contract": contract.model_dump(mode="json")}
    result = await run_backtest(write_dataset(tmp_path, [c, q], complete_quotes=False), Settings())
    assert result["pnl"] is None
    result = await run_backtest(write_dataset(tmp_path, [c, q]), Settings())
    assert result["pnl"] is None  # one quote with no indicator history cannot establish performance


def complete_records(at, contract, quote):
    from zero_dte.models import Bar

    start = at.replace(hour=13)
    c = contract.model_copy(update={"known_at": start})
    records = [{"kind": "contract", "at": start.isoformat(),
                "contract": c.model_dump(mode="json")}]
    for i in range(240):
        time = start + timedelta(minutes=i)
        close = 714 + i * .005 + math.sin(i / 4) * .08
        bar = Bar(timestamp=time, open=close-.07, high=close+.01, low=close-.08,
                  close=close, volume=100000)
        available = bar.available_at
        records.append({"kind": "bar", "at": available.isoformat(),
                        "bar": bar.model_dump(mode="json"), "warmup": i < 94})
        for offset in (-.1, .5, 2, 10, 18, 26, 34, 42, 50, 58):
            q = quote.model_copy(update={"timestamp": available + timedelta(seconds=offset)})
            records.append({"kind": "quote", "at": q.timestamp.isoformat(),
                            "quote": q.model_dump(mode="json")})
    records.sort(key=lambda r: r["at"])
    return records


@pytest.mark.parametrize("daily_cap", [5, None])
async def test_complete_replay_obeys_latency_budget_entry_limit_and_fees(tmp_path, at, contract, quote, daily_cap):
    records = complete_records(at, contract, quote)
    result = await run_backtest(write_dataset(tmp_path, records), Settings(max_entries_per_day=daily_cap))
    if daily_cap is None:
        assert result["trade_count"] > 5
    else:
        assert result["trade_count"] == 5
    assert result["pnl"] == pytest.approx(-1.06*result["trade_count"])
    assert result["expectancy"] == pytest.approx(-1.06)
    assert all(".500000" in t["entry_time"] for t in result["trades"])
    assert all(t["entry_price"] * 100 <= 60 for t in result["trades"])
    synthetic = await run_backtest(write_dataset(tmp_path, records, synthetic_fixture=True), Settings())
    assert synthetic["pnl"] is None
    assert all(t["pnl"] is None for t in synthetic["trades"])


@pytest.mark.parametrize('coverage', ['missing_far', 'crossed_far', 'missing_near'])
async def test_replay_coverage_follows_selection_priority(tmp_path, at, contract, quote, coverage):
    records = complete_records(at, contract, quote)
    start = at.replace(hour=13)
    strike = 714.6 if coverage == 'missing_near' else 740
    other = contract.model_copy(update={'strike':strike, 'known_at':start,
        'symbol':f'SPY{at:%y%m%d}C{round(strike*1000):08d}'})
    records.append({'kind':'contract','at':start.isoformat(),'contract':other.model_dump(mode='json')})
    if coverage == 'crossed_far':
        for row in list(records):
            if row['kind'] == 'quote':
                q = {**row['quote'], 'symbol':other.symbol, 'bid':.05, 'ask':.04}
                records.append({'kind':'quote','at':row['at'],'quote':q})
    records.sort(key=lambda row:row['at'])
    result = await run_backtest(write_dataset(tmp_path, records), Settings(max_entries_per_day=5))
    assert result['trade_count'] == 5
    if coverage == 'missing_near':
        assert result['coverage']['gaps'] > 0 and result['pnl'] is None
    else:
        assert result['coverage']['gaps'] == 0
        assert result['pnl'] == pytest.approx(-5.3)


async def test_replay_detects_unobserved_quote_gap_while_exposed(tmp_path, at, contract, quote):
    records = complete_records(at, contract, quote)
    # Keep quotes around candle closes but remove observations between them.
    records = [row for row in records if row['kind'] != 'quote'
               or datetime.fromisoformat(row['at']).second in (0, 2, 59)]
    result = await run_backtest(write_dataset(tmp_path, records), Settings(max_entries_per_day=5))
    assert result['trade_count'] == 5
    assert result['coverage']['gaps'] > 0 and result['pnl'] is None


async def test_replay_accepts_bid_only_held_and_sell_books_but_requires_ask_to_buy(
    tmp_path, at, contract, quote
):
    records = complete_records(at, contract, quote)
    settings = Settings(max_entries_per_day=1)
    baseline = await run_backtest(write_dataset(tmp_path, records), settings)
    assert baseline["trade_count"] == 1 and baseline["valid_options_pnl"]
    trade = baseline["trades"][0]
    entry, exit_at = [datetime.fromisoformat(trade[key]) for key in ("entry_time", "exit_time")]
    bid_only = 0
    for row in records:
        if row["kind"] == "quote" and entry < datetime.fromisoformat(row["at"]) <= exit_at:
            row["quote"].update(ask=0, ask_size=0)
            bid_only += 1
    assert bid_only > 1  # Includes observations while held and the closing fill.
    result = await run_backtest(write_dataset(tmp_path, records), settings)
    assert result["coverage"]["gaps"] == 0
    assert result["valid_options_pnl"] and not result["coverage"]["open_exposure"]
    assert result["trade_count"] == 1 and result["pnl"] == baseline["pnl"]
    for key in ("entry_time", "exit_time", "entry_price", "exit_price", "fees", "reason", "settings"):
        assert result["trades"][0][key] == trade[key]
    for row in records:
        if row["kind"] == "quote":
            row["quote"].update(ask=0, ask_size=0)
    invalid_entry = await run_backtest(write_dataset(tmp_path, records), settings)
    assert invalid_entry["trade_count"] == 0
    assert invalid_entry["coverage"]["gaps"] > 0 and invalid_entry["pnl"] is None
