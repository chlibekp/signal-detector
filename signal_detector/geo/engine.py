"""Asynchronous geolocation workflow. Recordings are already on disk before anything here runs."""
from __future__ import annotations

import asyncio
import logging
import time
from pathlib import Path
from typing import Awaitable, Callable

from ..config import AppConfig, GeoSettings
from ..db import Database
from ..kiwi.client import IQCapture, KiwiError, capture_iq, check_status, fetch_status
from .confidence import APPROXIMATE, INSUFFICIENT
from .dsp import mode_band
from .geodesy import describe_area, round_coord
from .pipeline import compute
from .selection import manual_plan, select

log = logging.getLogger(__name__)
Broadcast = Callable[[str, dict], Awaitable[None]]


class GeolocationEngine:
    def __init__(self, cfg: AppConfig, db: Database, broadcast: Broadcast, on_result: Callable[[dict, dict], Awaitable[None]]):
        self.cfg, self.db, self.broadcast, self.on_result = cfg, db, broadcast, on_result
        self.queue: asyncio.Queue[tuple[int, str]] = asyncio.Queue()
        self.monitored: Callable[[], set[str]] = set
        self._task: asyncio.Task | None = None

    def start(self) -> None:
        self.db.fail_interrupted()
        self._task = asyncio.create_task(self._worker())

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)

    def submit(self, event: dict, source: str = "auto") -> dict:
        """source: auto | manual (sample again now) | recompute (reuse stored IQ of the last calculation)."""
        geo = self.db.add_geolocation(event, stage_detail="Waiting for a free slot")
        self.queue.put_nowait((geo["id"], source))
        return geo

    def iq_dir(self, geo_id: int) -> Path:
        return self.cfg.data_dir / "iq" / str(geo_id)

    async def _worker(self) -> None:
        # One calculation at a time: keeps the load we put on volunteer-run receivers bounded.
        while True:
            geo_id, source = await self.queue.get()
            geo = self.db.geolocation(geo_id)
            event = self.db.event(geo["event_id"])
            s = self.db.geo_settings()
            try:
                async with asyncio.timeout(s.max_processing_time_s):
                    result = await self._run(geo, event, s, source)
            except TimeoutError:
                result = self._unavailable(f"Processing time limit of {s.max_processing_time_s} s reached")
            except Exception:
                log.exception("geolocation %s failed", geo_id)
                result = self._unavailable("Internal error, see the server log", failed=True)
            result.setdefault("calculation_status", "complete")
            row = self.db.update_geolocation(geo_id, finished_at=time.time(), stage_detail=None, **result)
            await self.broadcast("geolocation", summary(row))
            try:
                await self.on_result(event, row)
            except Exception:
                log.exception("result handler failed for geolocation %s", geo_id)

    @staticmethod
    def _unavailable(reason: str, failed: bool = False) -> dict:
        return {"status": INSUFFICIENT, "method": "UNAVAILABLE", "confidence": 0, "point_reliable": 0, "reasons": [reason],
                "calculation_status": "failed" if failed else "complete"}

    async def _stage(self, geo_id: int, status: str, detail: str, receivers: list[dict] | None = None) -> None:
        fields = {"calculation_status": status, "stage_detail": detail}
        if receivers is not None:
            fields["receivers"] = receivers
        await self.broadcast("geolocation", summary(self.db.update_geolocation(geo_id, **fields)))

    async def _run(self, geo: dict, event: dict, s: GeoSettings, source: str) -> dict:
        gid, f = geo["id"], event["frequency_khz"]
        off, bw = mode_band(event["mode"], event["bandwidth_hz"])
        recording = self.cfg.data_dir / event["recording_path"] if event["recording_path"] else None
        args = (f, event["mode"], event["bandwidth_hz"], event["detected_at"], recording, s)

        if source == "recompute":
            for old in self.db.geolocations(event["id"]):
                files = sorted(self.iq_dir(old["id"]).glob("*.wav"))
                if files:
                    await self._stage(gid, "solving", f"Recomputing from {len(files)} stored IQ recordings")
                    caps = await asyncio.to_thread(lambda: [IQCapture.load_wav(p) for p in files])
                    res = await asyncio.to_thread(compute, caps, *args)
                    res["reasons"].insert(0, f"Recomputed from the IQ recordings of calculation #{old['id']}")
                    return res
            return self._unavailable("No stored IQ recordings for this event")

        await self._stage(gid, "selecting", "Selecting geographically distributed receivers")
        rx = {r["id"]: r for r in self.db.receivers()}
        origin_rx = rx.get(event["receiver_id"])
        origin = (origin_rx["lat"], origin_rx["lon"]) if origin_rx else None
        center = f + off / 1000
        # leave a guard band so the noise floor can be estimated
        half_bw = int(min(5000, bw / 2 * 1.6 + 200))
        plan = manual_plan(select(list(rx.values()), f, origin, event["receiver_id"], s.model_copy(update={"receiver_cooldown_s": 0}),
                                  6), f, center, bw)
        states: dict[str, dict] = {}

        def fail(msg: str) -> dict:
            return {**self._unavailable(msg), "receivers": list(states.values()), "manual_plan": plan}

        late = time.time() - event["detected_at"]
        if source == "auto" and late > s.max_event_age_s:
            return fail(f"Event was already {late:.0f} s old, too late for synchronised sampling")

        caps: list[IQCapture] = []
        result: dict | None = None
        # a monitor already occupies one automated-client channel there; use a second only if the operator allows two
        tried: set[str] = {i for i in self.monitored() if i in rx and (rx[i]["ext_api"] or 0) < 2}
        # A second round replaces receivers that failed or did not hear the signal.
        for round_ in (1, 2):
            matched = result["receiver_ids"] if result else []
            need = s.preferred_receivers - len(matched)
            pool = select(list(rx.values()), f, origin, event["receiver_id"], s, need * 2, tried, [rx[i] for i in matched])
            # correlation needs simultaneous data, so matched receivers must be sampled again in round 2
            again = [rx[i] for i in matched]
            if len(pool) + len(again) < s.min_receivers:
                break
            await self._stage(gid, "checking", f"Checking availability and GPS status (round {round_})", list(states.values()))
            ready = [r for r in await asyncio.gather(*(self._check(r, s, states) for r in pool)) if r]
            tried.update(r["id"] for r in pool)
            use = again + ready[:need]
            for r in ready[need:]:
                states.pop(r["id"], None)
                tried.discard(r["id"])
            if len(use) < s.min_receivers:
                continue
            for r in use:
                states[r["id"]] = self._state(r, "collecting")
            await self._stage(gid, "collecting", f"Collecting {s.sample_seconds} s of synchronised IQ from {len(use)} receivers",
                              list(states.values()))
            got = [c for c in await asyncio.gather(*(self._capture(r, center, half_bw, s, states) for r in use)) if c]
            if len(got) < 2:
                continue
            await self._stage(gid, "solving", f"Matching signals and solving with {len(got)} recordings", list(states.values()))
            res = await asyncio.to_thread(compute, got, *args)
            if result is None or (res["method"] == "TDOA", res["receiver_count"]) >= (result["method"] == "TDOA", result["receiver_count"]):
                result, caps = res, got
            if result["receiver_count"] >= max(s.min_receivers, min(4, s.preferred_receivers)) or round_ == 2:
                break
            if not result["receiver_ids"]:
                break  # nobody else hears it: more connections would only burden receivers

        if result is None:
            return fail(f"Fewer than {s.min_receivers} suitable receivers could be sampled")
        folder = self.iq_dir(gid)
        await asyncio.to_thread(lambda: [c.save_wav(folder / f"{i:02d}.wav") for i, c in enumerate(caps)])
        now = time.time()
        for i in result["receiver_ids"]:
            self.db.update_receiver(i, last_successful_measurement=now)
        for d in result["receivers"]:
            states[d["id"]] = d
        result["receivers"] = list(states.values())
        if source == "manual":
            result["reasons"].append("Sampled on request after the event; the transmission may have changed since")
        if result["status"] == INSUFFICIENT:
            result["manual_plan"] = plan
        return result

    @staticmethod
    def _state(r: dict, state: str, note: str = "") -> dict:
        return {"id": r["id"], "lat": r["lat"], "lon": r["lon"], "state": state, "note": note, "rssi_dbm": None}

    async def _check(self, r: dict, s: GeoSettings, states: dict) -> dict | None:
        try:
            st = check_status(await fetch_status(r, self.cfg.allow_private_receivers), r, s.min_gps_fixes_per_min)
            self.db.update_receiver(r["id"], users=st["users"], users_max=st["users_max"], gps_fixes_min=st["gps_fixes_min"], gps_sync=1)
            return r
        except KiwiError as e:
            states[r["id"]] = self._state(r, "rejected", str(e))
            return None

    async def _capture(self, r: dict, center: float, half_bw: int, s: GeoSettings, states: dict) -> IQCapture | None:
        self.db.update_receiver(r["id"], last_contact=time.time())
        try:
            async with asyncio.timeout(s.tdoa_timeout_s):
                cap = await capture_iq(r, center, half_bw, s.sample_seconds, s.max_gps_solution_age_s, self.cfg.allow_private_receivers)
            states[r["id"]] = self._state(r, "sampled")
            return cap
        except TimeoutError:
            states[r["id"]] = self._state(r, "rejected", "timed out while sampling")
        except KiwiError as e:
            states[r["id"]] = self._state(r, "rejected", str(e))
        return None

    async def add_manual_result(self, geo: dict, lat: float, lon: float, radius_km: float, note: str) -> dict:
        """Result a person read off the KiwiSDR TDoA extension. Stored as its own calculation, capped at APPROXIMATE."""
        event = self.db.event(geo["event_id"])
        limit = self.db.geo_settings().max_uncertainty_km
        ok = radius_km <= limit
        reasons = ["Entered by hand from the KiwiSDR TDoA extension; not verified by this system"] + ([note] if note else [])
        if not ok:
            reasons.insert(0, f"Uncertainty of {radius_km:.0f} km exceeds the limit of {limit:.0f} km")
        rlat, rlon = round_coord(lat, radius_km), round_coord(lon, radius_km)
        row = self.db.add_geolocation(
            event, calculation_status="complete", finished_at=time.time(), method="TDOA_MANUAL", algorithm="KiwiSDR TDoA extension (manual)",
            status=APPROXIMATE if ok else INSUFFICIENT, confidence=None, point_reliable=0,
            lat=rlat if ok else None, lon=rlon if ok else None, uncertainty_km=radius_km if ok else None,
            location_name=describe_area([[lat, lon, 1, 1]]) if ok else None, receiver_ids=[], receivers=[],
            candidates=[{"lat": rlat, "lon": rlon, "radius_km": radius_km, "weight": 1, "kind": "tdoa_manual"}], reasons=reasons)
        await self.broadcast("geolocation", summary(row))
        await self.on_result(event, row)
        return row


def summary(row: dict) -> dict:
    """Row without the heavy fields, for lists and WebSocket messages."""
    return {k: v for k, v in row.items() if k not in ("heatmap", "tdoa", "manual_plan")}
