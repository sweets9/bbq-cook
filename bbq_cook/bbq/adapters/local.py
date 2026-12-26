"""Adapters that run inside the app: simulator, manual entry and replay."""
from __future__ import annotations

import asyncio
import time
from typing import Optional

from ..models import Reading, Q_OK
from ..sim import KamadoSim
from .base import Adapter, Publish

MAX_SPEED = 3600.0      # API limit (the UI offers x1..x60; tests use more)


class SimAdapter(Adapter):
    """Runs the kamado simulator in simulated time at `speed` x real time.
    Its clock is the simulated clock, so the whole cook (planner, alarms,
    timers) runs at that speed."""
    name = "sim"

    def __init__(self, sim: KamadoSim, speed: float = 1.0, reading_s: float = 15.0, tick_s: float = 0.25) -> None:
        super().__init__()
        self.sim = sim
        self.speed = max(0.0, min(MAX_SPEED, float(speed)))
        self.reading_s = reading_s
        self.tick_s = tick_s
        self._task: Optional[asyncio.Task] = None
        self._publish: Optional[Publish] = None
        self.paused = False
        self.lock = asyncio.Lock()

    def now(self) -> float:
        return self.sim.s.t

    def set_speed(self, speed: float) -> None:
        self.speed = max(0.0, min(MAX_SPEED, float(speed)))

    async def start(self, publish: Publish) -> None:
        self._publish = publish
        self._set("ok", f"simulator x{self.speed:g}")
        self._task = asyncio.create_task(self._run(), name="sim-adapter")

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
            self._task = None
        self._set("stopped")

    async def _run(self) -> None:
        last = time.monotonic()
        budget = 0.0
        while True:
            await asyncio.sleep(self.tick_s)
            now = time.monotonic()
            dt = min(5.0, now - last)
            last = now
            if self.paused or self.speed <= 0:
                continue
            budget += dt * self.speed
            # emit one batch per reading interval of simulated time; cap work per tick
            n = 0
            while budget >= self.reading_s and n < 400:
                async with self.lock:
                    self.sim.advance_to(self.sim.s.t + self.reading_s)
                    rs = self.sim.readings()
                budget -= self.reading_s
                n += 1
                if self._publish:
                    await self._publish(rs)
                    if rs:
                        self._set("ok", f"simulator x{self.speed:g}", rs[-1].ts)
            if n >= 400:
                budget = 0.0   # can't keep up: drop the backlog rather than spiral


class ManualAdapter(Adapter):
    """Temperatures typed in by the owner (e.g. read off the Inkbird app)."""
    name = "manual"

    def __init__(self) -> None:
        super().__init__()
        self._publish: Optional[Publish] = None

    async def start(self, publish: Publish) -> None:
        self._publish = publish
        self._set("ok", "manual entry")

    async def stop(self) -> None:
        self._set("stopped")

    async def submit(self, temps: dict[str, Optional[float]], ts: Optional[float] = None) -> list[Reading]:
        ts = ts or time.time()
        rs = []
        for probe, v in temps.items():
            if v is None or v == "":
                continue
            rs.append(Reading(probe, float(v), ts, Q_OK))
        if rs and self._publish:
            await self._publish(rs)
            self._set("ok", "manual entry", ts)
        return rs


class ReplayAdapter(Adapter):
    """Feeds a recorded cook through the engine at `speed`. The clock is the
    recording's clock, so a 12 h cook replays in 12 min at x60."""
    name = "replay"

    def __init__(self, readings: list[Reading], speed: float = 60.0, tick_s: float = 0.25,
                 start_ts: Optional[float] = None) -> None:
        super().__init__()
        self.readings = sorted(readings, key=lambda r: r.ts)
        self.speed = max(0.0, min(MAX_SPEED, float(speed)))
        self.tick_s = tick_s
        self.t = start_ts if start_ts is not None else (self.readings[0].ts if self.readings else time.time())
        self.i = 0
        while self.i < len(self.readings) and self.readings[self.i].ts <= self.t:
            self.i += 1
        self._task: Optional[asyncio.Task] = None
        self._publish: Optional[Publish] = None
        self.paused = False

    @property
    def finished(self) -> bool:
        return self.i >= len(self.readings)

    def now(self) -> float:
        return self.t

    def set_speed(self, speed: float) -> None:
        self.speed = max(0.0, min(MAX_SPEED, float(speed)))

    def state(self) -> dict:
        return {"t": self.t, "i": self.i, "speed": self.speed}

    async def start(self, publish: Publish) -> None:
        self._publish = publish
        self._set("ok", f"replay x{self.speed:g}")
        self._task = asyncio.create_task(self._run(), name="replay-adapter")

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
            self._task = None
        self._set("stopped")

    async def step_to(self, t_end: float) -> None:
        batch: list[Reading] = []
        while self.i < len(self.readings) and self.readings[self.i].ts <= t_end:
            r = self.readings[self.i]
            if batch and r.ts != batch[-1].ts:
                self.t = batch[-1].ts
                if self._publish:
                    await self._publish(batch)
                batch = []
            batch.append(r)
            self.i += 1
        if batch:
            self.t = batch[-1].ts
            if self._publish:
                await self._publish(batch)
        self.t = max(self.t, t_end) if not self.finished else self.t

    async def _run(self) -> None:
        last = time.monotonic()
        while not self.finished:
            await asyncio.sleep(self.tick_s)
            now = time.monotonic()
            dt = min(5.0, now - last)
            last = now
            if self.paused or self.speed <= 0:
                continue
            await self.step_to(self.t + dt * self.speed)
        self._set("ok", "replay finished", self.t)
