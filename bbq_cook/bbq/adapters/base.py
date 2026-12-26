"""Sensor adapter interface.

Every adapter turns some source of probe temperatures into normalised
`Reading`s (probe id p1..p4, deg C, epoch-seconds timestamp, quality) and hands
them to a `publish` callback. Adapters never invent data: an unplugged,
unavailable or unparsable probe is published as a Reading with temp_c=None and
a non-"ok" quality, and when the source goes silent the adapter simply stops
publishing so the engine can flag the probe as stale.
"""
from __future__ import annotations

import abc
import time
from typing import Awaitable, Callable, Optional

from ..models import AdapterStatus, Reading

Publish = Callable[[list[Reading]], Awaitable[None]]


class Adapter(abc.ABC):
    name: str = "base"

    def __init__(self) -> None:
        self._status = AdapterStatus(self.name)

    @abc.abstractmethod
    async def start(self, publish: Publish) -> None:
        """Start producing readings (spawn background tasks). Must return promptly."""

    @abc.abstractmethod
    async def stop(self) -> None:
        """Stop all background work. Must be idempotent."""

    def status(self) -> AdapterStatus:
        return self._status

    def now(self) -> float:
        """The adapter's clock. Real adapters use wall time; sim/replay override."""
        return time.time()

    def _set(self, state: str, message: str = "", last_ts: Optional[float] = None) -> None:
        self._status.state = state
        self._status.message = message
        if last_ts is not None:
            self._status.last_reading_ts = last_ts
