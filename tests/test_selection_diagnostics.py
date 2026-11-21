from collections import Counter
from datetime import datetime, timedelta

import pytest

import zero_dte.engine as engine_module
from zero_dte.backtest import ReplayStore, run_backtest
from zero_dte.broker import ReplayBroker
from zero_dte.diagnostics import ContractEvaluationSummary
from zero_dte.engine import Engine
from zero_dte.models import Settings
from zero_dte.storage import Store

from .test_backtest import complete_records, write_dataset
from .test_candidate_ranking import setups_for
from .test_entry_retries import prepare, signal_bar, terminal


def events(store, kind):
    return [row["payload"] for row in store.recent("events", 200) if row["kind"] == kind]


@pytest.mark.parametrize("eligible", [True, False])
async def test_one_contract_evaluation_per_actual_signal(tmp_path, at, eligible):
    engine = Engine(Store(tmp_path), ReplayBroker())
    setups, contracts, quotes = await setups_for(engine, at, {"SPY": 4})
    setup = setups[0]
    if not eligible:
        quote = next(iter(quotes.values()))
        quote.bid, quote.ask = .80, .81
    await engine.enter_setups(setups, at, contracts, quotes)
    # A repeated poll of the same completed minute is already accounted for.
    await engine.on_bar(setup.bar, at, contracts["SPY"], quotes)
    assert len(engine.broker.orders) == int(eligible)
    [event] = events(engine.store, "contract_evaluation")
    assert event["symbol"] == "SPY" and event["direction"] == "long"
    assert event["config_version"] == engine.state.config_version
    assert event["provider"] == engine.state.provider and event["feed_quality"] == "real"
    assert datetime.fromisoformat(event["candle_time"]) == setup.bar.timestamp
    assert datetime.fromisoformat(event["evaluated_at"]) == at
    assert event["attempt_id"]
    summary = event["summary"]
    assert summary["eligible_count"] == 1
    assert summary["accepted_count"] == int(eligible)
    assert summary["rejected_count"] == int(not eligible)
    assert summary["selected_symbol"] == (contracts["SPY"][0].symbol if eligible else None)


async def test_retry_of_same_signal_creates_a_distinct_attempt_id(tmp_path, at, contract, quote):
    engine = prepare(Store(tmp_path), ReplayBroker(), at, "SPY")
    await signal_bar(engine, contract, quote, at, 0)
    signal_id = engine.state.order.signal_id
    await terminal(engine, "canceled", at + timedelta(seconds=6))
    await signal_bar(engine, contract, quote, at, 1)
    assert engine.state.order.signal_id == signal_id
    evaluations = events(engine.store, "contract_evaluation")
    assert len(evaluations) == 2
    assert len({e["attempt_id"] for e in evaluations}) == 2
    assert all(signal_id in e["attempt_id"] for e in evaluations)
    submitted = [e for e in events(engine.store, "entry_decision") if e["stage"] == "submission"]
    assert {e["attempt_id"] for e in submitted} == {e["attempt_id"] for e in evaluations}


@pytest.mark.parametrize("event_failure", [None, "database", "serialization", "context"])
async def test_ranking_and_broker_submission_are_independent_of_logging(
    tmp_path, at, monkeypatch, event_failure
):
    engine = Engine(Store(tmp_path), ReplayBroker())
    setups, contracts, quotes = await setups_for(engine, at, {"SPY": 3, "QQQ": 4})
    if event_failure:
        def fail(*_, **__):
            raise OSError("test event store failure")
        if event_failure == "database":
            monkeypatch.setattr(engine.store, "event", fail)
        elif event_failure == "serialization":
            monkeypatch.setattr(ContractEvaluationSummary, "model_dump", fail)
        else:
            monkeypatch.setattr(engine, "diagnostic_context", fail)
    await engine.enter_setups(setups, at, contracts, quotes)
    assert [o.symbol for o in engine.broker.orders.values()] == [contracts["QQQ"][0].symbol]
    assert engine.state.order.symbol == contracts["QQQ"][0].symbol
    assert engine.market("SPY").entry_signal.attempts == 0
    assert engine.market("QQQ").entry_signal.attempts == 1
    if event_failure:
        assert engine.state.entry_diagnostics_health["failed"] > 0
    if not event_failure:
        evaluated = events(engine.store, "contract_evaluation")
        assert Counter(row["symbol"] for row in evaluated) == {"SPY": 1, "QQQ": 1}
        assert len({row["attempt_id"] for row in evaluated}) == 2
        assert all(row["summary"]["accepted_count"] == 1 for row in evaluated)
        assert all(row["summary"]["rejected_count"] == 0 for row in evaluated)
        decisions = events(engine.store, "entry_decision")
        assert any(row["symbol"] == "SPY" and row["stage"] == "ranking" for row in decisions)


@pytest.mark.parametrize(("case", "stage"), [
    ("empty_chain", "discovery"), ("empty_response", "quote_fetch"),
    ("provider_error", "quote_fetch"),
])
async def test_empty_discovery_and_failed_quote_requests_are_distinct(
    tmp_path, at, monkeypatch, case, stage
):
    engine = Engine(Store(tmp_path), ReplayBroker())
    setups, contracts, _ = await setups_for(engine, at, {"SPY": 4})
    monkeypatch.setattr(engine_module, "now_utc", lambda: at)
    if case == "empty_chain":
        contracts["SPY"] = []

    async def quote_loader(_):
        if case == "provider_error":
            raise RuntimeError("https://example.invalid/secret-provider-token")
        return {}

    await engine.enter_setups(setups, at, contracts, {}, quote_loader=quote_loader)
    assert not engine.broker.orders
    decisions = events(engine.store, "entry_decision")
    [failure] = [row for row in decisions if row["stage"] == stage]
    assert failure["symbol"] == "SPY" and failure["reason"]
    assert "secret-provider-token" not in str(decisions)


async def test_nonempty_chain_with_only_ineligible_metadata_is_visible(tmp_path, at):
    engine = Engine(Store(tmp_path), ReplayBroker())
    setups, contracts, quotes = await setups_for(engine, at, {"SPY": 4})
    original = contracts["SPY"][0]
    opposite = original.model_copy(update={"kind": "put", "symbol": original.symbol.replace("C0", "P0")})
    fresh_quote = quotes[original.symbol].model_copy(update={"symbol": opposite.symbol})
    await engine.enter_setups(setups, at, {"SPY": [opposite]}, {opposite.symbol: fresh_quote})
    assert not engine.broker.orders
    [evaluation] = events(engine.store, "contract_evaluation")
    summary = evaluation["summary"]
    assert summary["universe_count"] == 1 and summary["eligible_count"] == 0
    assert summary["metadata_exclusion_counts"] == {"kind": 1}
    assert summary["rejected_count"] == 0 and summary["rejection_counts"] == {}


@pytest.mark.parametrize("case", ["expired_after_account", "insufficient_buying_power"])
async def test_post_quote_entry_blocks_get_a_separate_decision(tmp_path, at, monkeypatch, case):
    clock = [at]
    class Broker(ReplayBroker):
        async def account(self):
            clock[0] += timedelta(seconds=11 if case == "expired_after_account" else 2)
            return {"active": True, "options_level": 2,
                    "buying_power": 1 if case == "insufficient_buying_power" else 200}

    engine = Engine(Store(tmp_path), Broker())
    setups, contracts, quotes = await setups_for(engine, at, {"SPY": 4})
    monkeypatch.setattr(engine_module, "now_utc", lambda: clock[0])

    async def load(_):
        return quotes

    await engine.enter_setups(setups, at, contracts, {}, quote_loader=load)
    assert not engine.broker.orders and engine.state.entry_signal.attempts == 0
    [evaluation] = events(engine.store, "contract_evaluation")
    decisions = events(engine.store, "entry_decision")
    blocked = [row for row in decisions if row["stage"] in {"broker_gate", "entry_gate"}]
    assert len(blocked) == 1 and blocked[0]["attempt_id"] == evaluation["attempt_id"]
    assert blocked[0]["reason"]
    assert datetime.fromisoformat(blocked[0]["evaluated_at"]) == clock[0]


async def test_replay_aggregates_the_engine_evaluations_once(tmp_path, at, contract, quote, monkeypatch):
    records = complete_records(at, contract, quote)
    # The second strike is in range and has fresh, tight quotes, but exceeds the premium cap.
    expensive = contract.model_copy(update={"strike": 716, "symbol": "SPY261119C00716000",
                                            "known_at": at.replace(hour=13)})
    records.append({"kind": "contract", "at": expensive.known_at.isoformat(),
                    "contract": expensive.model_dump(mode="json")})
    for row in list(records):
        if row["kind"] == "quote":
            records.append({"kind": "quote", "at": row["at"], "quote": {
                **row["quote"], "symbol": expensive.symbol, "bid": .80, "ask": .81,
            }})
    # Ensure every quote has an earlier or equal-time contract row, including the added strike.
    records.sort(key=lambda row: (row["at"], row["kind"] != "contract"))
    evaluations, decisions = [], []
    original = ReplayStore.event

    def observe(store, kind, payload):
        if kind == "contract_evaluation":
            evaluations.append(payload)
        if kind == "entry_decision":
            decisions.append(payload)
        return original(store, kind, payload)

    monkeypatch.setattr(ReplayStore, "event", observe)
    report = await run_backtest(write_dataset(tmp_path, records), Settings(max_entries_per_day=5))
    assert report["trade_count"] == 5 and report["coverage"]["gaps"] == 0
    totals = report["contract_evaluations"]
    summaries = [row["summary"] for row in evaluations]
    # The coverage check also searches the universe, but produces zero diagnostic events.
    assert len({row["attempt_id"] for row in evaluations}) == len(summaries) == totals["attempts"]
    assert totals["selected"] == sum(s["selected_symbol"] is not None for s in summaries)
    assert totals["rejected"] == sum(s["selected_symbol"] is None for s in summaries)
    assert totals["eligible"] == sum(s["eligible_count"] for s in summaries)
    assert totals["rejected_contracts"] == sum(s["rejected_count"] for s in summaries) > 0
    reasons = Counter()
    for summary in summaries:
        reasons.update(summary["rejection_counts"])
    assert totals["rejection_counts"] == reasons
    assert totals["entry_decisions"] == Counter(f"{r['stage']}/{r['outcome']}" for r in decisions)


async def test_terminal_event_logging_failure_cannot_prevent_confirmed_retry(tmp_path, at, monkeypatch):
    engine = Engine(Store(tmp_path), ReplayBroker())
    setups, contracts, quotes = await setups_for(engine, at, {'SPY':4})
    await engine.enter_setups(setups, at, contracts, quotes)
    first = engine.state.order
    def unavailable(*_, **__):
        raise OSError('Event storage unavailable')
    monkeypatch.setattr(engine.store, 'event', unavailable)
    engine.broker.orders[first.client_id] = first.model_copy(update={'status':'canceled'})
    await engine.poll_order(at)
    assert engine.state.order is None and engine.state.entry_signal.retry_pending
    from .conftest import candle
    later = at+timedelta(minutes=1)
    q = quotes[first.symbol].model_copy(update={'timestamp':later})
    await engine.on_bar(candle(at, symbol='SPY', close=100.2), later, contracts['SPY'], {q.symbol:q})
    assert len(engine.broker.orders) == 2 and engine.state.entry_signal.attempts == 2
