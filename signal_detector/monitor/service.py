"""Keeps one connection per watch, runs the detector and writes recordings."""
from __future__ import annotations

import asyncio
import logging
import secrets
import time
import wave
from collections import deque
from contextlib import aclosing
from pathlib import Path
from typing import Awaitable, Callable

import numpy as np

from ..config import AppConfig, DetectorSettings
from ..db import Database
from ..kiwi.client import KiwiError, check_listen, fetch_status, stream_audio
from .detector import Detector

log = logging.getLogger(__name__)
SPARE_CHANNELS = 1     # a watch occupies a volunteer's receiver for hours: never take the last free channel
RETRY_S = (60, 300, 900, 3600)
STABLE_S = 600         # a connection that lasted this long resets the retry delay
SNAPSHOT_S = 10        # audio kept so that a location can be asked for at any moment


class Recording:
    """WAV that is valid on disk after every write."""

    def __init__(self, path: Path, rate: float):
        self.f = path.open("wb")
        self.w = wave.open(self.f, "wb")
        self.w.setnchannels(1)
        self.w.setsampwidth(2)
        self.w.setframerate(round(rate))

    def write(self, x: np.ndarray) -> None:
        self.w.writeframes(x.tobytes())
        self.f.flush()

    def close(self) -> None:
        self.w.close()
        self.f.close()


class MonitorService:
    def __init__(self, cfg: AppConfig, db: Database, broadcast: Callable[[str, dict], Awaitable[None]],
                 register: Callable[..., Awaitable[dict]], finished: Callable[[int], Awaitable[None]]):
        self.cfg, self.db, self.broadcast, self.register, self.finished = cfg, db, broadcast, register, finished
        self.tasks: dict[int, asyncio.Task] = {}
        self.states: dict[int, dict] = {}
        self.connected: dict[int, str] = {}
        self._started = False
        self.recent: dict[int, tuple[float, deque]] = {}            # watch -> (sample rate, last blocks)
        self.listeners: dict[int, set[asyncio.Queue]] = {}

    def start(self) -> None:
        self._started = True
        self.sync()

    async def stop(self) -> None:
        self._started = False
        tasks = list(self.tasks.values())
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    def active_receivers(self) -> set[str]:
        return set(self.connected.values())

    def status(self, w: dict) -> dict:
        return self.states.get(w["id"]) or {"id": w["id"], "state": "stopped" if not w["enabled"] else "waiting", "detail": ""}

    def sync(self) -> None:
        """Start and stop tasks to match the stored watches."""
        if not self._started:
            return
        limit = self.db.detector_settings().max_watches
        enabled = [w for w in self.db.watches() if w["enabled"]]
        run = {w["id"]: w for w in enabled[:limit]}
        for i in [i for i in self.tasks if i not in run]:
            self.tasks.pop(i).cancel()
            self.states.pop(i, None)
        self.states = {i: s for i, s in self.states.items() if i in run}
        for w in enabled[limit:]:
            self.states[w["id"]] = {"id": w["id"], "state": "waiting", "detail": f"Limit of {limit} simultaneous watches reached"}
        for i, w in run.items():
            if i not in self.tasks:
                self.tasks[i] = asyncio.create_task(self._watch(w))

    async def _state(self, w: dict, state: str, detail: str = "", **extra) -> None:
        if self.tasks.get(w["id"]) is not asyncio.current_task():
            return  # stopped meanwhile
        self.states[w["id"]] = s = {"id": w["id"], "state": state, "detail": detail, **extra}
        await self.broadcast("watch", s)

    async def _watch(self, w: dict) -> None:
        failures = 0
        while True:
            begun = time.monotonic()
            try:
                rx = self.db.receiver(w["receiver_id"])
                if not rx or not rx["available"]:
                    raise KiwiError("receiver is not online in the directory")
                await self._state(w, "connecting")
                check_listen(await fetch_status(rx, self.cfg.allow_private_receivers), SPARE_CHANNELS)
                await self._listen(w, rx)
                reason = "stream ended"
            except KiwiError as e:
                reason = str(e)
            except Exception:
                log.exception("watch %s failed", w["id"])
                reason = "internal error, see the server log"
            failures = 0 if time.monotonic() - begun > STABLE_S else failures
            delay = RETRY_S[min(failures, len(RETRY_S) - 1)]
            failures += 1
            await self._state(w, "retrying", f"{reason[0].upper()}{reason[1:]}. Next attempt in {delay // 60} min")
            await asyncio.sleep(delay)

    def _share(self, watch_id: int, rate: float, x: np.ndarray) -> None:
        """Keep the last seconds and feed whoever listens in the browser. No extra receiver channel is used."""
        _, blocks = self.recent.setdefault(watch_id, (rate, deque()))
        blocks.append(x)
        while sum(map(len, blocks)) - len(blocks[0]) >= SNAPSHOT_S * rate:
            blocks.popleft()
        for q in self.listeners.get(watch_id, ()):
            if not q.full():  # a slow browser loses audio, the watch never waits for it
                q.put_nowait((rate, x.tobytes()))

    async def snapshot(self, w: dict) -> dict | None:
        """Turn the last seconds of a connected watch into an event, on request."""
        if w["id"] not in self.connected or w["id"] not in self.recent:
            return None
        rate, blocks = self.recent[w["id"]]
        path = f"recordings/{int(time.time())}-{secrets.token_hex(6)}.wav"
        rec = Recording(self.cfg.data_dir / path, rate)
        rec.write(np.concatenate(blocks))
        rec.close()
        return await self.register(
            detected_at=time.time(), frequency_khz=w["frequency_khz"], mode=w["mode"], receiver_id=self.connected[w["id"]],
            station=w["label"], kind="manual", description="Location requested by hand", score=None,
            recording_path=path, recording_state="saved", watch_id=w["id"])

    async def _listen(self, w: dict, rx: dict) -> None:
        cfg: DetectorSettings = self.db.detector_settings()
        det: Detector | None = None
        rec: Recording | None = None
        event_id, pre, pre_len, clock = None, deque(), 0, 0
        last_event, last_beat, last_state = -1e9, 0.0, 0.0
        self.connected[w["id"]] = rx["id"]

        async def finish() -> None:
            nonlocal rec, event_id
            if rec:
                rec.close()
                self.db.update_event(event_id, ended_at=time.time(), recording_state="saved")
                rec, done = None, event_id
                event_id = None
                await self.finished(done)

        try:
            async with aclosing(stream_audio(rx, w["frequency_khz"], w["mode"], self.cfg.allow_private_receivers)) as stream:
                async for rate, x, rssi in stream:
                    det = det or Detector(cfg, rate, 700 if w["mode"] == "cw" else 4400 if w["mode"] in ("am", "nbfm") else 2700)
                    clock += len(x)
                    self._share(w["id"], rate, x)
                    if rec:
                        rec.write(x)
                    else:
                        pre.append(x)
                        pre_len += len(x)
                        while pre_len - len(pre[0]) >= (cfg.preroll_s + cfg.confirm_s) * rate:
                            pre_len -= len(pre.popleft())
                    for c in det.feed(x, rssi):
                        if c.type == "end":
                            await finish()
                        elif not rec and clock / rate - last_event >= cfg.min_event_gap_s:
                            last_event = clock / rate
                            path = f"recordings/{int(time.time())}-{secrets.token_hex(6)}.wav"
                            rec = Recording(self.cfg.data_dir / path, rate)
                            rec.write(np.concatenate(pre))  # on disk before anybody is told
                            pre.clear()
                            pre_len = 0
                            e = await self.register(
                                detected_at=time.time(), frequency_khz=w["frequency_khz"], mode=w["mode"], receiver_id=rx["id"],
                                station=w["label"], kind=c.kind, description=c.description, score=c.score,
                                recording_path=path, recording_state="recording", watch_id=w["id"])
                            event_id = e["id"]
                    now = time.monotonic()
                    if now - last_beat > 60:
                        last_beat = now
                        self.db.heartbeat(rx["id"], w["frequency_khz"], w["mode"], w["label"])
                        await self.broadcast("monitor", {"receiver_id": rx["id"], "frequency_khz": w["frequency_khz"]})
                    if now - last_state > 1:
                        last_state = now
                        await self._state(w, "recording" if rec else "learning" if det.learning else "listening",
                                          level_dbm=round(det.level, 1), score=round(det.score, 1), threshold=cfg.threshold)
        finally:
            self.connected.pop(w["id"], None)
            self.recent.pop(w["id"], None)
            if rec and event_id is None:  # interrupted while registering
                rec.close()
                rec = None
            await asyncio.shield(finish())
