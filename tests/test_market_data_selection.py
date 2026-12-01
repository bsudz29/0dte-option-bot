import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

from zero_dte import cli


async def test_service_uses_only_selected_provider_and_never_creates_quote_backup(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ALPACA_API_KEY", "test-paper-key")
    monkeypatch.setenv("ALPACA_SECRET_KEY", "test-paper-secret")
    monkeypatch.setenv("WEBHOOK_URL", "")
    monkeypatch.setattr(cli, "stop_event", asyncio.Event)
    provider = SimpleNamespace(name="robinhood", quality="real", close=AsyncMock())
    broker = SimpleNamespace(close=AsyncMock())
    monkeypatch.setattr(cli, "provider_from_env", lambda directory: provider)
    monkeypatch.setattr(cli, "AlpacaPaperBroker", lambda *args: broker)
    def unexpected_backup(*args, **kwargs):
        raise AssertionError("A Robinhood-only engine must not create an Alpaca market-data client")
    monkeypatch.setattr(cli, "AlpacaData", unexpected_backup)
    runner = AsyncMock()
    monkeypatch.setattr(cli, "run_engine", runner)
    await cli.engine_service()
    assert runner.await_count == 1
    assert runner.await_args.args[1:3] == (broker, provider)
    assert runner.await_args.kwargs["fallback"] is None
    provider.close.assert_awaited_once()
    broker.close.assert_awaited_once()
