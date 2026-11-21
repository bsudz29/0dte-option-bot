import pytest

from zero_dte.broker import ReplayBroker
from zero_dte.engine import Engine
from zero_dte.storage import Store

from .test_candidate_ranking import setups_for


async def test_estimate_inputs_and_result_survive_order_fill_and_restart(tmp_path, at):
    engine = Engine(Store(tmp_path), ReplayBroker())
    setups, contracts, quotes = await setups_for(engine, at, {'SPY':4})
    await engine.enter_setups(setups, at, contracts, quotes)
    research = engine.state.order.entry_research
    assert research.status == 'estimated'
    assert research.strike == 100 and research.kind == 'call'
    assert research.spot == 100 and research.mid == .495
    assert research.spot_at == research.quote_at == at
    assert research.rate == research.dividend_yield == 0
    assert 0 < research.delta < 1 and 0 < research.iv <= 5
    engine.broker.fill(engine.state.order.client_id, .5, at)
    restored = Engine(engine.store, engine.broker)
    await restored.reconcile()
    assert restored.state.position.entry_research == research
    assert restored.state.entry_research == research
    from fastapi.testclient import TestClient

    from zero_dte.api import create_app
    app = create_app(tmp_path, password='research-test-password')
    with TestClient(app) as client:
        client.post('/api/login', json={'password':'research-test-password'}).raise_for_status()
        snapshot = client.get('/api/status').json()
    assert snapshot['markets']['SPY']['entry_research']['strike'] == 100
    assert snapshot['position']['entry_research']['delta'] == research.delta


@pytest.mark.parametrize('failure', ['unavailable', 'calculation_error', 'diagnostic_error', 'recording_error'])
async def test_research_never_changes_candidate_or_trading_permission(tmp_path, at, monkeypatch, failure):
    import zero_dte.engine as module
    engine = Engine(Store(tmp_path), ReplayBroker())
    setups, contracts, quotes = await setups_for(engine, at, {'SPY':3, 'QQQ':4})
    def fail(*_, **__):
        raise RuntimeError('private internal error')
    if failure == 'unavailable':
        monkeypatch.setattr(module, 'session_close', lambda _: None)
    elif failure == 'calculation_error':
        monkeypatch.setattr(module, 'estimate_greeks', fail)
    elif failure == 'diagnostic_error':
        # A previous estimate must not accidentally attach to a different attempt.
        engine.record_research(setups[1], contracts['QQQ'][0], quotes[contracts['QQQ'][0].symbol], at)
        monkeypatch.setattr(engine, 'record_research', fail)
    else:
        monkeypatch.setattr(engine.store, 'record', fail)
    # Order journaling is mandatory; only research recording is best effort.
    if failure == 'recording_error':
        original_record = Store.record
        def fail_research(kind, payload):
            if kind == 'greeks_research':
                fail()
            return original_record(engine.store, kind, payload)
        monkeypatch.setattr(engine.store, 'record', fail_research)
    await engine.enter_setups(setups, at, contracts, quotes)
    assert engine.state.order.symbol.startswith('QQQ')
    assert len(engine.broker.orders) == 1 and engine.market('QQQ').entry_signal.attempts == 1
    assert engine.market('SPY').entry_signal.attempts == 0
    if failure == 'diagnostic_error':
        assert engine.state.order.entry_research is None
        assert engine.market('QQQ').entry_research is None
    elif failure in {'unavailable', 'calculation_error'}:
        assert engine.state.order.entry_research.status == 'unavailable'
