from datetime import datetime, timedelta

import pytest

from zero_dte.models import Bar, Contract, Quote


@pytest.fixture
def at():
    return datetime.fromisoformat("2026-11-19T15:00:00+00:00")


@pytest.fixture
def contract(at):
    return Contract(symbol="SPY261119C00715000", strike=715, kind="call",
                    expiration=at.date(), known_at=at - timedelta(hours=1))


@pytest.fixture
def quote(at, contract):
    return Quote(symbol=contract.symbol, timestamp=at, bid=.49, ask=.5, bid_size=10, ask_size=10)


def candle(at, close=715, **kwargs):
    return Bar(timestamp=at, open=close - .04, high=close + .05, low=close - .06,
               close=close, volume=100000, **kwargs)
