import gzip
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from zero_dte.api import create_app
from zero_dte.cli import atomic_dataset, export_recordings, fetch_bars
from zero_dte.http_limits import SECURITY_HEADERS


@pytest.mark.parametrize('headers,status', [({'Content-Length':'invalid'},400),
    ({'Content-Length':'-1'},400),({'Origin':'https://other.example'},403)])
def test_security_headers_on_early_refusals(tmp_path,headers,status):
    client=TestClient(create_app(tmp_path,password='isolated-test-password'))
    response=client.post('/api/login',content=b'{}',headers=headers)
    assert response.status_code == status
    for key,value in SECURITY_HEADERS.items():
        assert response.headers[key] == value
    assert response.headers['cache-control'] == 'no-store'


def test_parallel_login_failures_are_counted_without_lost_updates(tmp_path):
    with TestClient(create_app(tmp_path,password='isolated-test-password')) as client:
        def attempt(_):
            return client.post('/api/login',json={'password':'incorrect'}).status_code
        with ThreadPoolExecutor(max_workers=20) as pool:
            statuses=list(pool.map(attempt,range(20)))
        assert statuses.count(401) == 10 and statuses.count(429) == 10


def test_atomic_dataset_failure_and_concurrent_publication(tmp_path):
    target=tmp_path/'dataset.jsonl.gz'
    with pytest.raises(RuntimeError), atomic_dataset(target) as stream:
        stream.write('partial')
        assert not target.exists()
        raise RuntimeError('failed export')
    assert not list(tmp_path.iterdir())
    with pytest.raises(FileExistsError):
        with atomic_dataset(target) as second:
            second.write('second')
            with atomic_dataset(target) as first:
                first.write('first')
    with gzip.open(target,'rt') as stream:
        assert stream.read() == 'first'
    assert list(tmp_path.iterdir()) == [target]


def test_export_closes_sort_connection_and_removes_temporary_files(tmp_path,monkeypatch):
    import zero_dte.cli as cli
    monkeypatch.setattr(cli,'directory',lambda:tmp_path)
    original=sqlite3.connect
    opened=[]
    def connect(*args,**kwargs):
        connection=original(*args,**kwargs)
        opened.append(connection)
        return connection
    monkeypatch.setattr(cli.sqlite3,'connect',connect)
    export_recordings(SimpleNamespace(output='export.jsonl.gz',symbol='SPY'))
    for connection in opened:
        with pytest.raises(sqlite3.ProgrammingError):
            connection.execute('SELECT 1')
    with gzip.open(tmp_path/'datasets/export.jsonl.gz','rt') as stream:
        assert json.loads(stream.readline())['kind'] == 'manifest'
    assert len(list((tmp_path/'datasets').iterdir())) == 1


async def test_fetch_failure_never_publishes_a_partial_dataset(tmp_path,at,monkeypatch):
    import zero_dte.cli as cli
    provider=SimpleNamespace(stock_feed='iex',bars=AsyncMock(side_effect=[[],RuntimeError('failed fetch')]),
                             close=AsyncMock())
    monkeypatch.setattr(cli,'AlpacaData',lambda *args,**kwargs:provider)
    monkeypatch.setattr(cli,'directory',lambda:tmp_path)
    monkeypatch.setattr(cli,'now_utc',lambda:at)
    with pytest.raises(RuntimeError):
        await fetch_bars(SimpleNamespace(start='2026-11-15T15:00:00+00:00',end=at.isoformat(),
            output='fetch.jsonl.gz',symbol='SPY'))
    assert not list((tmp_path/'datasets').iterdir())
    provider.close.assert_awaited_once()
