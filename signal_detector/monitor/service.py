"""Keeps several connections per watch, runs a detector on each and writes recordings.

A watch listens on its chosen receiver and on nearby backups at the same time, each with its own detector, so it stays
alive when one of them fails. An anomaly heard by more than one of them is recorded once.
"""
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
from ..geo.geodesy import distance_km
from ..kiwi.client import KiwiError, check_listen, fetch_status, stream_audio
from .detector import Detector

log = logging.getLogger(__name__)
SPARE_CHANNELS = 1     # a watch occupies a volunteer's receiver for hours: never take the last free channel
RETRY_S = (60, 300, 900, 3600)
STABLE_S = 600         # a connection that lasted this long resets the retry delay
SNAPSHOT_S = 10        # audio kept so that a location can be asked for at any moment
FAILOVER_S = 5         # pause before trying another receiver
BACKUP_MAX_KM = 1500   # a backup further away is unlikely to hear the same signal
BACKUP_SEPARATION_KM = 20  # receivers at one site tend to fail together
STATE_ORDER = ("recording", "listening", "learning", "connecting", "retrying", "waiting")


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


class _Watch:
    """Runtime state shared by the connections of one watch."""

    def __init__(self, w: dict, count: int):
        self.w = w
        self.slots: list[dict] = [{"state": "waiting", "detail": ""} for _ in range(count)]
        self.task: asyncio.Task | None = None
        self.owner: int | None = None  # slot that is recording
        self.handover = False          # the recording receiver was lost while the anomaly went on
        self.last_event = -1e9


class MonitorService:
    def __init__(self, cfg: AppConfig, db: Database, broadcast: Callable[[str, dict], Awaitable[None]],
                 register: Callable[..., Awaitable[dict]], finished: Callable[[int], Awaitable[None]]):
        self.cfg, self.db, self.broadcast, self.register, self.finished = cfg, db, broadcast, register, finished
        self.runs: dict[int, _Watch] = {}
        self.states: dict[int, dict] = {}
        self.claimed: dict[str, tuple[int, int]] = {}    # receiver -> (watch, slot): one connection per receiver
        self.connected: dict[tuple[int, int], str] = {}
        self.failed: dict[str, tuple[int, float, str]] = {}  # receiver -> failures, retry at (monotonic), reason
        self._started = False
        self.recent: dict[tuple[int, int], tuple[float, deque]] = {}  # (watch, slot) -> (sample rate, last blocks)
        self.listeners: dict[int, set[asyncio.Queue]] = {}

    def start(self) -> None:
        self._started = True
        self.sync()

    async def stop(self) -> None:
        self._started = False
        tasks = [r.task for r in self.runs.values()]
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    def active_receivers(self) -> set[str]:
        return set(self.connected.values())

    def status(self, w: dict) -> dict:
        return self.states.get(w["id"]) or {"id": w["id"], "state": "stopped" if not w["enabled"] else "waiting", "detail": "",
                                            "receivers": []}

    def sync(self) -> None:
        """Start and stop tasks to match the stored watches."""
        if not self._started:
            return
        cfg = self.db.detector_settings()
        limit, count = cfg.max_watches, cfg.receivers_per_watch
        enabled = [w for w in self.db.watches() if w["enabled"]]
        run = {w["id"]: w for w in enabled[:limit]}
        for i in [i for i, r in self.runs.items() if i not in run or len(r.slots) != count]:
            self.runs.pop(i).task.cancel()
            self.states.pop(i, None)
        self.states = {i: s for i, s in self.states.items() if i in run}
        for w in enabled[limit:]:
            self.states[w["id"]] = {"id": w["id"], "state": "waiting", "detail": f"Limit of {limit} simultaneous watches reached",
                                    "receivers": []}
        for i, w in run.items():
            if i not in self.runs:
                self.failed.pop(w["receiver_id"], None)  # started by a person: try the chosen receiver now
                self.runs[i] = r = _Watch(w, count)
                r.task = asyncio.create_task(self._watch(r))

    async def _state(self, run: _Watch, slot: int, state: str, detail: str = "", receiver_id: str | None = None, **extra) -> None:
        i = run.w["id"]
        if self.runs.get(i) is not run:
            return  # stopped meanwhile
        rx = self.db.receiver(receiver_id) if receiver_id else None
        run.slots[slot] = {"receiver_id": receiver_id, "name": rx and rx["name"], "state": state, "detail": detail, **extra}
        best = min(run.slots, key=lambda s: STATE_ORDER.index(s["state"]))
        self.states[i] = s = {"id": i, "state": best["state"], "detail": best["detail"], "receivers": list(run.slots)}
        await self.broadcast("watch", s)

    def _candidates(self, run: _Watch, slot: int) -> list[dict]:
        """Receivers this connection may use: the chosen one first, then the nearest suitable ones."""
        w, freq = run.w, run.w["frequency_khz"]
        primary = self.db.receiver(w["receiver_id"])
        if not primary:
            return []
        reserved = {o["receiver_id"] for o in self.db.watches() if o["enabled"] and o["id"] != w["id"]}
        others = [self.db.receiver(r) for r, (i, n) in self.claimed.items() if i == w["id"] and n != slot]

        def usable(r: dict) -> bool:
            return bool(r["available"] and r["id"] not in self.claimed and r["id"] not in reserved)

        def dist(a: dict, b: dict) -> float:
            return float(distance_km(a["lat"], a["lon"], b["lat"], b["lon"]))

        backups = [
            (d, r["id"], r) for r in self.db.receivers()
            if r["id"] != primary["id"] and usable(r) and (r["ext_api"] or 0) > 0
            and not r["freq_offset_khz"] and r["freq_min_khz"] + 5 <= freq <= r["freq_max_khz"] - 5
            and (r["users_max"] or 0) - (r["users"] or 0) > SPARE_CHANNELS
            and (d := dist(primary, r)) <= BACKUP_MAX_KM
            and all(dist(r, o) >= BACKUP_SEPARATION_KM for o in others if o)]
        return ([primary] if usable(primary) else []) + [r for _, _, r in sorted(backups)]

    async def _watch(self, run: _Watch) -> None:
        await asyncio.gather(*(self._slot(run, slot) for slot in range(len(run.slots))))

    async def _slot(self, run: _Watch, slot: int) -> None:
        """One of the watch's connections. When its receiver fails it moves on to another one."""
        key = (run.w["id"], slot)
        await asyncio.sleep(slot * 0.2)  # let the chosen receiver be claimed first
        while True:
            now = time.monotonic()
            candidates = self._candidates(run, slot)
            rx = next((r for r in candidates if self.failed.get(r["id"], (0, 0, ""))[1] <= now), None)
            if not rx:
                waits = [self.failed[r["id"]] for r in candidates if r["id"] in self.failed]
                if waits:
                    _, at, reason = min(waits, key=lambda f: f[1])
                    delay = max(at - now, 1)
                    detail = f"{reason}. Next attempt in {max(1, round(delay / 60))} min"
                else:
                    delay, detail = RETRY_S[0], "No suitable receiver is free"
                await self._state(run, slot, "retrying", detail)
                await asyncio.sleep(min(delay, RETRY_S[0]))
                continue
            self.claimed[rx["id"]] = key
            reason = None
            try:
                await self._state(run, slot, "connecting", receiver_id=rx["id"])
                check_listen(await fetch_status(rx, self.cfg.allow_private_receivers), SPARE_CHANNELS)
                await self._listen(run, slot, rx)
            except KiwiError as e:
                reason = str(e)
            except Exception:
                log.exception("watch %s failed", run.w["id"])
                reason = "internal error, see the server log"
            finally:
                self.claimed.pop(rx["id"], None)
            if reason is None:
                continue  # handed over to the watch that chose this receiver
            failures = 0 if time.monotonic() - now > STABLE_S else self.failed.get(rx["id"], (0, 0, ""))[0]
            reason = f"{reason[0].upper()}{reason[1:]}"
            self.failed[rx["id"]] = failures + 1, time.monotonic() + RETRY_S[min(failures, len(RETRY_S) - 1)], reason
            await self._state(run, slot, "retrying", reason, receiver_id=rx["id"])
            await asyncio.sleep(FAILOVER_S)

    def _source(self, watch_id: int) -> tuple[int, int] | None:
        """The connection that stands for the watch: the recording one, else the first that delivers audio."""
        run, live = self.runs.get(watch_id), sorted(k for k in self.recent if k[0] == watch_id)
        if run and (watch_id, run.owner) in live:
            return watch_id, run.owner
        return live[0] if live else None

    def _share(self, key: tuple[int, int], rate: float, x: np.ndarray) -> None:
        """Keep the last seconds and feed whoever listens in the browser. No extra receiver channel is used."""
        _, blocks = self.recent.setdefault(key, (rate, deque()))
        blocks.append(x)
        while sum(map(len, blocks)) - len(blocks[0]) >= SNAPSHOT_S * rate:
            blocks.popleft()
        if key != self._source(key[0]):
            return
        for q in self.listeners.get(key[0], ()):
            if not q.full():  # a slow browser loses audio, the watch never waits for it
                q.put_nowait((rate, x.tobytes()))

    async def snapshot(self, w: dict) -> dict | None:
        """Turn the last seconds of a connected watch into an event, on request."""
        key = self._source(w["id"])
        if not key:
            return None
        rate, blocks = self.recent[key]
        path = f"recordings/{int(time.time())}-{secrets.token_hex(6)}.wav"
        rec = Recording(self.cfg.data_dir / path, rate)
        rec.write(np.concatenate(blocks))
        rec.close()
        return await self.register(
            detected_at=time.time(), frequency_khz=w["frequency_khz"], mode=w["mode"], receiver_id=self.connected[key],
            station=w["label"], kind="manual", description="Location requested by hand", score=None,
            recording_path=path, recording_state="saved", watch_id=w["id"])

    async def _listen(self, run: _Watch, slot: int, rx: dict) -> None:
        w, key = run.w, (run.w["id"], slot)
        cfg: DetectorSettings = self.db.detector_settings()
        det: Detector | None = None
        rec: Recording | None = None
        event_id, pre, pre_len, clock = None, deque(), 0, 0
        last_beat, last_state = 0.0, 0.0
        anomaly = None  # the change this receiver is currently hearing
        self.connected[key] = rx["id"]

        async def finish() -> None:
            nonlocal rec, event_id
            if rec:
                rec.close()
                self.db.update_event(event_id, ended_at=time.time(), recording_state="saved")
                rec, done = None, event_id
                event_id, run.owner = None, None
                await self.finished(done)

        async def begin() -> None:
            nonlocal rec, event_id, pre_len
            run.owner, run.handover, run.last_event = slot, False, time.monotonic()
            path = f"recordings/{int(time.time())}-{secrets.token_hex(6)}.wav"
            rec = Recording(self.cfg.data_dir / path, det.hop)
            rec.write(np.concatenate(pre))  # on disk before anybody is told
            pre.clear()
            pre_len = 0
            e = await self.register(
                detected_at=time.time(), frequency_khz=w["frequency_khz"], mode=w["mode"], receiver_id=rx["id"],
                station=w["label"], kind=anomaly.kind, description=anomaly.description, score=anomaly.score,
                recording_path=path, recording_state="recording", watch_id=w["id"])
            event_id = e["id"]

        try:
            async with aclosing(stream_audio(rx, w["frequency_khz"], w["mode"], self.cfg.allow_private_receivers)) as stream:
                async for rate, x, rssi in stream:
                    det = det or Detector(cfg, rate, 700 if w["mode"] == "cw" else 4400 if w["mode"] in ("am", "nbfm") else 2700)
                    clock += len(x)
                    self._share(key, rate, x)
                    if rec:
                        rec.write(x)
                    else:
                        pre.append(x)
                        pre_len += len(x)
                        while pre_len - len(pre[0]) >= (cfg.preroll_s + cfg.confirm_s) * rate:
                            pre_len -= len(pre.popleft())
                    for c in det.feed(x, rssi):
                        if c.type == "end":
                            anomaly = None
                            if run.owner == slot:
                                await finish()
                        else:
                            anomaly = c
                            if run.owner is None and time.monotonic() - run.last_event >= cfg.min_event_gap_s:
                                await begin()
                    if anomaly and run.handover and run.owner is None:
                        await begin()  # carry on where the lost receiver stopped
                    now = time.monotonic()
                    if now - last_beat > 60:
                        last_beat = now
                        self.db.heartbeat(rx["id"], w["frequency_khz"], w["mode"], w["label"])
                        await self.broadcast("monitor", {"receiver_id": rx["id"], "frequency_khz": w["frequency_khz"]})
                    if now - last_state > 1:
                        last_state = now
                        if any(o["enabled"] and o["id"] != w["id"] and o["receiver_id"] == rx["id"] for o in self.db.watches()):
                            return  # another watch chose this receiver: give it up
                        await self._state(run, slot, "recording" if rec else "learning" if det.learning else "listening",
                                          receiver_id=rx["id"], level_dbm=round(det.level, 1), score=round(det.score, 1), threshold=cfg.threshold)
            raise KiwiError("stream ended")
        finally:
            self.connected.pop(key, None)
            self.recent.pop(key, None)
            if run.owner == slot:
                run.handover = True
                if event_id is None:  # interrupted while registering
                    run.owner = None
                    if rec:
                        rec.close()
                        rec = None
            await asyncio.shield(finish())
