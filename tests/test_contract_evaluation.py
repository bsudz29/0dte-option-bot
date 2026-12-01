from datetime import timedelta
from decimal import Decimal
from itertools import permutations
from random import Random

import pytest

from zero_dte.diagnostics import ContractEvaluationSummary
from zero_dte.models import EngineState, Settings, money, tick_price
from zero_dte.rules import ET, choose_contract, evaluate_contracts


def previous_selection(contracts, quotes, *, direction, spot, at, state, symbol=None):
    """Frozen pre-diagnostics comparator. Keep independent of the evaluator and its helpers."""
    c = state.settings
    kind = "call" if direction == "long" else "put"
    candidates = []
    for contract in contracts:
        if (not contract.tradable or contract.multiplier != 100 or contract.kind != kind
            or contract.underlying != (symbol or c.symbol) or contract.expiration != at.astimezone(ET).date()
            or (contract.known_at and contract.known_at > at)
            or abs(contract.strike - spot) / spot * 100 > c.max_strike_distance_pct):
            continue
        q = quotes.get(contract.symbol)
        if q is None or not q.valid or not q.fresh(at, c.quote_max_age_seconds):
            continue
        spread, mid = q.ask - q.bid, (q.ask + q.bid) / 2
        entry = tick_price(q.ask, contract.tick, buy=True)
        premium = money(entry * 100)
        stop = float(Decimal(str(entry)) * (1 - Decimal(str(c.initial_stop_pct)) / 100))
        stop_bid = tick_price(stop, contract.tick, buy=False)
        target = Decimal(str(stop_bid)) - Decimal(str(c.exit_buffer_cents))
        stop_limit = max(contract.tick, tick_price(float(target), contract.tick, buy=False)) if stop_bid > 0 else 0
        planned = money((entry - stop_limit) * 100) + 2 * c.estimated_fee_per_side
        if (spread > c.max_spread_absolute + 1e-9 or spread / mid * 100 > c.max_spread_pct
            or premium > c.max_premium or premium + 2 * c.estimated_fee_per_side > 200 + state.realized
            or planned > c.daily_loss_limit + state.day_pnl + 1e-9):
            continue
        candidates.append((abs(contract.strike - spot), spread, contract.symbol, contract, q))
    return min(candidates, key=lambda item: item[:3])[3:] if candidates else None


@pytest.mark.parametrize("side,symbol", [("long", "SPY"), ("short", "QQQ"), ("long", "IWM")])
def test_random_chains_match_previous_selection_and_summary_is_reorder_stable(at, contract, quote, side, symbol):
    rng = Random(42)
    state = EngineState(settings=Settings(symbol=symbol, exit_buffer_cents=.015), config_version=8)
    args = dict(direction=side, symbol=symbol, spot=100, at=at, state=state)
    for _ in range(15):
        chain, quotes = [], {}
        for i in range(40):
            name = f"{symbol}-{i:02d}"
            chain.append(contract.model_copy(update={
                "symbol": name, "underlying": symbol, "kind": rng.choice(("call", "put")),
                "strike": rng.choice((96, 99, 100, 101, 104, 120)), "tick": rng.choice((.01, .05)),
            }))
            ask = rng.choice((.011, .20, .499, .50, .501, .60, .90))
            if rng.randrange(6):
                quotes[name] = quote.model_copy(update={
                    "symbol": name, "ask": ask, "bid": max(0., ask-rng.choice((.01, .03, .05, .10))),
                    "timestamp": at-timedelta(seconds=rng.choice((-1, 0, 9, 10, 11))),
                    "quality": rng.choice(("real", "indicative", "synthetic")),
                })
        expected = previous_selection(chain, quotes, **args)
        selected, summary = evaluate_contracts(chain, quotes, **args)
        assert selected == expected == choose_contract(chain, quotes, **args)
        assert summary.selected_symbol == (expected[0].symbol if expected else None)
        assert summary.config_version == 8 and len(summary.examples) <= 3
        assert summary.rejected_count + summary.accepted_count == summary.eligible_count
        assert summary.eligible_count + sum(summary.metadata_exclusion_counts.values()) == len(chain)
        assert ContractEvaluationSummary.model_validate_json(summary.model_dump_json()) == summary
        rng.shuffle(chain)
        assert evaluate_contracts(chain, quotes, **args) == (selected, summary)


def test_quality_failures_overlap_without_entering_financial_stats(at, contract, quote):
    chain = [contract.model_copy(update={"symbol": s}) for s in ("a", "b", "c")]
    quotes = {
        "b": quote.model_copy(update={"symbol": "b", "bid": .50, "ask": .49, "bid_size": 0, "ask_size": 0,
                                     "timestamp": at-timedelta(seconds=11)}),
        "c": quote.model_copy(update={"symbol": "c", "bid": 0., "ask": .01, "bid_size": 0,
                                     "timestamp": at+timedelta(seconds=1)}),
    }
    selected, result = evaluate_contracts(chain, quotes, direction="long", spot=715, at=at, state=EngineState())
    assert selected is None and result.selected_symbol is None
    assert result.universe_count == result.eligible_count == result.rejected_count == 3
    assert result.accepted_count == result.fresh_executable_count == 0
    assert result.cheapest_executable is result.tightest_spread_within_budget is None
    assert result.rejection_counts == {"missing_quote": 1, "stale_quote": 1, "crossed_quote": 1,
                                       "zero_bid_size": 2, "zero_ask_size": 1, "zero_bid": 1, "future_quote": 1}
    assert [e.quote_age_seconds for e in result.examples] == [None, 11, -1]
    assert all(e.spread_absolute is e.spread_pct is e.premium is e.planned_loss is None for e in result.examples)
    assert "2 of 3 eligible contracts had no bid size" in result.message()


def test_metadata_exclusions_form_a_partition_and_use_new_york_expiry(at, contract, quote):
    evening = at.replace(hour=1)
    right_day = evening.astimezone(ET).date()
    base = contract.model_copy(update={"expiration": right_day, "known_at": evening, "strike": 105})
    wrong = [
        ("not_tradable", {"tradable": False, "kind": "put"}),
        ("multiplier", {"multiplier": 10}), ("kind", {"kind": "put"}),
        ("underlying", {"underlying": "IWM"}), ("expiration", {"expiration": evening.date()}),
        ("future_known", {"known_at": evening+timedelta(microseconds=1)}), ("strike_distance", {"strike": 105.01}),
    ]
    chain = [base.model_copy(update={"symbol": reason, **changes}) for reason, changes in wrong] + [base]
    q = quote.model_copy(update={"timestamp": evening, "quality": "indicative"})
    chosen, result = evaluate_contracts(chain, {base.symbol: q}, direction="long", spot=100,
                                        at=evening, state=EngineState())
    assert chosen == (base, q)  # Later engine checks handle feed quality.
    assert result.metadata_exclusion_counts == dict.fromkeys((reason for reason, _ in wrong), 1)
    assert result.universe_count == 8 and result.eligible_count == result.accepted_count == 1
    assert result.rejected_count == 0 and not result.rejection_counts


def test_all_financial_checks_are_counted_and_minima_have_distinct_universes(at, contract, quote):
    prices = {"cheap": (.05, .20), "within": (.39, .40), "cash": (.59, .59), "many": (.61, .90)}
    chain = [contract.model_copy(update={"symbol": name}) for name in prices]
    quotes = {name: quote.model_copy(update={"symbol": name, "bid": bid, "ask": ask})
              for name, (bid, ask) in prices.items()}
    # $50 cash and $1 remaining loss budget. Even the tightest affordable quote fails the risk check.
    state = EngineState(realized=-150, day_start_realized=-131, config_version=4)
    chosen, result = evaluate_contracts(chain, quotes, direction="long", spot=715, at=at, state=state)
    assert chosen is None and result.fresh_executable_count == result.rejected_count == 4
    assert result.thresholds.available_cash == 50 and result.thresholds.remaining_loss_budget == 1
    assert result.rejection_counts == {"spread_absolute": 2, "spread_pct": 2, "premium_cap": 1,
                                       "cash_exhausted": 2, "loss_budget": 4}
    assert result.cheapest_executable.symbol == "cheap" and result.cheapest_executable.premium == 20
    assert result.tightest_spread_within_budget.symbol == "within"
    assert result.tightest_spread_within_budget.rejection_reasons == ["loss_budget"]
    assert "4 of 4 eligible contracts exceeded the remaining modeled loss budget" in result.message()


def test_tick_rounding_spread_tolerance_and_cutoff_equality(at, contract, quote):
    c = contract.model_copy(update={"tick": .05})
    q = quote.model_copy(update={"bid": .4509999995, "ask": .501, "timestamp": at-timedelta(seconds=10)})
    settings = Settings(max_premium=55, max_spread_pct=30, daily_loss_limit=15.06, exit_buffer_cents=.02)
    state = EngineState(settings=settings)
    args = dict(direction="long", spot=715, at=at, state=state)
    selected, summary = evaluate_contracts([c], {c.symbol: q}, **args)
    assert selected == (c, q) == previous_selection([c], {c.symbol: q}, **args)
    sample = summary.examples[0]
    assert sample.premium == 55 and sample.planned_loss == pytest.approx(15.06)
    assert sample.quote_age_seconds == 10 and summary.accepted_count == 1
    state.settings.max_premium = 54.99
    state.settings.daily_loss_limit = 15.05
    selected, summary = evaluate_contracts([c], {c.symbol: q}, **args)
    assert selected is None
    assert summary.rejection_counts == {"premium_cap": 1, "loss_budget": 1}
    assert summary.cheapest_executable is not None and summary.tightest_spread_within_budget is None


def test_equidistant_contracts_rank_by_unrounded_spread_then_symbol(at, contract, quote):
    chain = [contract.model_copy(update={"symbol": name, "strike": strike}) for name, strike in
             (("a", 714), ("b", 716), ("z", 714))]
    quotes = {c.symbol: quote.model_copy(update={"symbol": c.symbol, "bid": .46 if c.symbol == "a" else .49})
              for c in chain}
    args = dict(direction="long", spot=715, at=at, state=EngineState())
    for order in permutations(chain):
        selected, summary = evaluate_contracts(list(order), quotes, **args)
        assert selected[0].symbol == "b"
        assert summary.accepted_count == 3
        assert summary.message().startswith("Selected b. 3 of 3")


def test_empty_and_entirely_ineligible_universes(at, contract):
    args = dict(direction="short", spot=715, at=at, state=EngineState())
    for chain, exclusions in [([], {}), ([contract], {"kind": 1})]:
        selected, summary = evaluate_contracts(chain, {}, **args)
        assert selected is summary.selected_symbol is None
        assert summary.universe_count == len(chain) and summary.eligible_count == summary.rejected_count == 0
        assert summary.examples == [] and summary.metadata_exclusion_counts == exclusions
        assert summary.message() and "0 of 0" not in summary.message()


def test_identical_provider_records_do_not_inflate_unique_rejections(at, contract, quote):
    state = EngineState()
    expensive = contract.model_copy(update={'symbol':'expensive','strike':716})
    costly_quote = quote.model_copy(update={'symbol':'expensive','bid':.80,'ask':.81})
    chain = [expensive,contract,contract.model_copy(),expensive.model_copy()]
    quotes = {contract.symbol:quote,'expensive':costly_quote}
    expected = previous_selection(chain, quotes, direction='long',spot=715,at=at,state=state)
    selected, summary = evaluate_contracts(chain, quotes, direction='long',spot=715,at=at,state=state)
    assert selected == expected
    assert summary.universe_count == 4 and summary.metadata_exclusion_counts == {'duplicate_record':2}
    assert summary.eligible_count == 2 and summary.accepted_count == summary.rejected_count == 1
    assert summary.rejection_counts == {'premium_cap':1}


def test_cent_cash_boundary_uses_rounded_ledger_cash(contract,quote,at):
    from zero_dte.models import EngineState, Settings
    from zero_dte.rules import evaluate_contracts
    state=EngineState(settings=Settings(estimated_fee_per_side=.05),realized=-198.9,day_start_realized=-198.9)
    q=quote.model_copy(update={'bid':.01,'ask':.01})
    selected,summary=evaluate_contracts([contract],{contract.symbol:q},direction='long',spot=715,
                                      at=at,state=state)
    assert selected is not None
    assert 'cash_exhausted' not in summary.rejection_counts
    assert summary.thresholds.available_cash == 1.1


def test_spread_percentage_boundary_tolerates_binary_roundoff(contract,quote,at):
    state=EngineState(settings=Settings(max_spread_pct=20))
    q=quote.model_copy(update={'bid':.09,'ask':.11})
    chosen,summary=evaluate_contracts([contract],{contract.symbol:q},direction='long',spot=715,at=at,state=state)
    assert chosen is not None and 'spread_pct' not in summary.rejection_counts
