"""Wake a held long poll the moment its data changes.

A long poll used to sleep 50 ms, look, and sleep again, for every request
held open: twenty lock-and-stat rounds a second per open page, all day, on a
Raspberry Pi. With one worker for good (AGENTS.md), the writer and the
waiters share a process, so the writer can simply say so. ``notify`` may be
called from any thread (state files are written from threads); ``wait``
returns as soon as a notify lands, or at its timeout. The caller still
looks at the state after a timeout, which is the slow fallback for a file
that changed without a writer in this process (a restore, a hand edit).
"""
from __future__ import annotations

import asyncio
import threading


def _resolve(future: asyncio.Future) -> None:
    if not future.done():
        future.set_result(None)


class Wakeup:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._waiters: set = set()
        self._count = 0

    def count(self) -> int:
        """How many times notify has run. Read it before looking at the
        state and pass it to wait, so a change between the look and the wait
        is not slept through."""
        return self._count

    def notify(self) -> None:
        with self._lock:
            self._count += 1
            waiters = list(self._waiters)
        for loop, future in waiters:
            try:
                loop.call_soon_threadsafe(_resolve, future)
            except RuntimeError:
                pass  # that loop has closed

    async def wait(self, timeout: float, seen: int | None = None) -> None:
        if timeout <= 0:
            await asyncio.sleep(0)
            return
        loop = asyncio.get_running_loop()
        future = loop.create_future()
        entry = (loop, future)
        with self._lock:
            if seen is not None and seen != self._count:
                return
            self._waiters.add(entry)
        try:
            await asyncio.wait_for(future, timeout)
        except asyncio.TimeoutError:
            pass
        finally:
            with self._lock:
                self._waiters.discard(entry)
