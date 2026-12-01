"""A bounded worker pool for blocking work called from async handlers (the synchronous vault client, CPU-heavy redaction)."""
from __future__ import annotations

import asyncio
import contextvars
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Any, TypeVar

from convoiq.platform.metrics import REGISTRY

T = TypeVar("T")
_inflight = REGISTRY.gauge("convoiq_pool_inflight", "jobs queued or running", ["pool"])
_rejected = REGISTRY.counter("convoiq_pool_rejected_total", "jobs refused because the pool was full", ["pool"])
_timeouts = REGISTRY.counter("convoiq_pool_timeouts_total", "jobs the caller stopped waiting for", ["pool"])


class PoolBusy(RuntimeError):
    """The pool and its queue are full: shed load instead of queueing without limit."""


class PoolTimeout(RuntimeError):
    """The caller gave up.  A thread cannot be interrupted, so the job may still finish: it must be safe to repeat."""


class BoundedPool:
    def __init__(self, name: str, workers: int, max_pending: int):
        if workers < 1 or max_pending < workers:
            raise ValueError("need workers >= 1 and max_pending >= workers")
        self.name, self.max_pending = name, max_pending
        self._pool = ThreadPoolExecutor(workers, thread_name_prefix=name)
        self._n = 0
        self._lock = threading.Lock()

    def _done(self, _future: Any) -> None:
        with self._lock:
            self._n -= 1
            _inflight.set(self._n, pool=self.name)

    async def run(self, fn: Callable[..., T], *args: Any, timeout: float) -> T:
        with self._lock:
            if self._n >= self.max_pending:
                _rejected.inc(pool=self.name)
                raise PoolBusy(f"{self.name} pool is full")
            self._n += 1
            _inflight.set(self._n, pool=self.name)
        future = self._pool.submit(contextvars.copy_context().run, fn, *args)      # keeps log correlation ids
        future.add_done_callback(self._done)                                         # the slot frees when the THREAD is done
        try:
            return await asyncio.wait_for(asyncio.shield(asyncio.wrap_future(future)), timeout)
        except TimeoutError as e:
            _timeouts.inc(pool=self.name)
            raise PoolTimeout(f"{self.name} job exceeded {timeout}s") from e

    def shutdown(self) -> None:
        self._pool.shutdown(wait=False, cancel_futures=True)
