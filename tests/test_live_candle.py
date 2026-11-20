from datetime import timedelta

from fastapi.testclient import TestClient

from zero_dte.api import create_app
from zero_dte.broker import ReplayBroker
from zero_dte.engine import Engine
from zero_dte.models import Bar, SpotQuote, now_utc
from zero_dte.storage import Store


def test_samples_move_display_without_changing_signals(tmp_path):
    engine = Engine(Store(tmp_path), ReplayBroker())
    at = now_utc().replace(second=20, microsecond=0)
    original_bias = engine.state.bias.model_dump()
    original_indicator = engine.indicator.dump()
    def sample(price, seconds):
        return SpotQuote(price=price, timestamp=at+timedelta(seconds=seconds), source="fixture")
    engine.observe_spot(sample(715, 0), at)
    engine.observe_spot(sample(716, 1), at+timedelta(seconds=1))
    engine.observe_spot(sample(714, 2), at+timedelta(seconds=2))
    candle = engine.state.forming_candle
    assert (candle.open, candle.high, candle.low, candle.close) == (715, 716, 714, 714)
    assert candle.observations == 3
    engine.observe_spot(sample(714, 2), at+timedelta(seconds=3))  # duplicate
    engine.observe_spot(sample(720, 1), at+timedelta(seconds=3))  # out of order
    engine.observe_spot(sample(720, -20), at)  # stale
    engine.observe_spot(sample(720, 10), at)  # future
    assert candle.observations == 3 and candle.close == 714
    assert engine.state.bias.model_dump() == original_bias
    assert engine.indicator.dump() == original_indicator
    assert engine.state.bars == [] and engine.state.last_bar is None
    assert not engine.state.order and not engine.broker.orders
    later = at+timedelta(minutes=1)
    engine.observe_spot(SpotQuote(price=717, timestamp=later, source="fixture"), later)
    assert engine.state.forming_candle.open == 717
    assert engine.state.forming_candle.observations == 1


async def test_official_closed_bar_replaces_sample_without_extra_indicator_update(tmp_path):
    engine = Engine(Store(tmp_path), ReplayBroker())
    moment = now_utc().replace(second=0, microsecond=0)-timedelta(minutes=1)
    sample_at = moment+timedelta(seconds=20)
    engine.observe_spot(SpotQuote(price=710, timestamp=sample_at, source="fixture"), sample_at)
    official = Bar(timestamp=moment, open=711, high=713, low=710, close=712, volume=1000)
    await engine.on_bar(official, now_utc(), [], {}, entries=False)
    assert engine.state.forming_candle is None
    assert engine.state.last_bar == official
    assert len(engine.indicator.bars) == 1


def test_api_hides_stale_previous_minute_and_completed_forming_samples(tmp_path, monkeypatch):
    import zero_dte.api as api
    at = now_utc().replace(second=20, microsecond=0)
    monkeypatch.setattr(api, "now_utc", lambda: at)
    app = create_app(tmp_path, password="test-password-with-24-chars")
    engine = Engine(app.state.store, ReplayBroker())
    engine.observe_spot(SpotQuote(price=715, timestamp=at, source="fixture"), at)
    engine.persist()
    with TestClient(app) as client:
        client.post("/api/login", json={"password": "test-password-with-24-chars"})
        assert client.get("/api/status").json()["forming_candle"]["close"] == 715
        monkeypatch.setattr(api, "now_utc", lambda: at+timedelta(seconds=16))
        data = client.get("/api/status").json()
        assert not data["live_quote_fresh"] and data["forming_candle"] is None
        monkeypatch.setattr(api, "now_utc", lambda: at)
        engine.state.last_bar = Bar(timestamp=at.replace(second=0), open=714,
                                    high=716, low=714, close=715, volume=1000)
        engine.persist()
        assert client.get("/api/status").json()["forming_candle"] is None
        engine.state.last_bar = None
        # A trade can be fresh but belong to the previous minute.
        engine.state.live_quote.timestamp = at.replace(second=59)
        engine.persist()
        monkeypatch.setattr(api, "now_utc", lambda: at.replace(second=59)+timedelta(seconds=2))
        assert client.get("/api/status").json()["forming_candle"] is None
