"""Bounded best-effort SQLite event writer; live entries never await its disk writes."""
from __future__ import annotations

import asyncio
import logging

from .storage import Store

log = logging.getLogger(__name__)


class DiagnosticEvents:
    drain_timeout = 2.0

    def __init__(self, store: Store, capacity: int = 128):
        if capacity < 1:
            raise ValueError('Diagnostic queue capacity must be positive')
        self.store = store
        self._queue: asyncio.Queue[tuple[str, dict]] = asyncio.Queue(maxsize=capacity)
        self._worker: asyncio.Task | None = None
        self._accepting = False
        self.failed = self.dropped = 0

    async def __aenter__(self):
        self._worker = asyncio.create_task(self._run(), name='entry-diagnostics')
        self._accepting = True
        return self

    def emit(self, kind: str, payload: dict):
        if not self._accepting:
            self.dropped += 1
            return False
        try:
            self._queue.put_nowait((kind, payload))
            return True
        except asyncio.QueueFull:
            self.dropped += 1
            if self.dropped == 1:
                log.warning('Entry diagnostics queue full; dropping event summaries')
            return False

    def snapshot(self) -> dict:
        return {'queued':self._queue.qsize(), 'failed':self.failed, 'dropped':self.dropped}

    async def _run(self):
        while True:
            kind, payload = await self._queue.get()
            try:
                await asyncio.to_thread(self.store.event, kind, payload, busy_timeout_ms=50)
            except asyncio.CancelledError:
                self.dropped += 1  # Outcome of an in-flight disk write is unconfirmed.
                raise
            except Exception:
                self.failed += 1
                log.warning('Could not save entry diagnostics')
            finally:
                self._queue.task_done()

    async def __aexit__(self, *_):
        self._accepting = False
        try:
            async with asyncio.timeout(self.drain_timeout):
                await self._queue.join()
        except TimeoutError:
            log.warning('Entry diagnostics shutdown deadline reached')
        finally:
            if self._worker is not None:
                self._worker.cancel()
                await asyncio.gather(self._worker, return_exceptions=True)
            while not self._queue.empty():
                self._queue.get_nowait()
                self.dropped += 1
                self._queue.task_done()
