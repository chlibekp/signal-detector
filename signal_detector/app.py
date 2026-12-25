"""HTTP API, WebSocket hub and page routes."""
from __future__ import annotations

import asyncio
import json
import logging
import math
import secrets
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal

from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, Query, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .config import AppConfig, GeoSettings
from .db import Database
from .discord import Discord
from .geo.engine import GeolocationEngine, summary
from .kiwi.directory import fetch_directory

log = logging.getLogger(__name__)
STATIC = Path(__file__).parent / "static"
MAX_RECORDING = 200 * 2**20
Mode = Literal["usb", "lsb", "am", "cw", "iq", "nbfm"]


class Hub:
    def __init__(self):
        self.clients: set[WebSocket] = set()

    async def broadcast(self, type_: str, data) -> None:
        msg = json.dumps({"type": type_, "data": data})

        async def send(ws):
            try:
                await asyncio.wait_for(ws.send_text(msg), 5)
            except Exception:
                self.clients.discard(ws)
        await asyncio.gather(*(send(w) for w in list(self.clients)))


class ManualResult(BaseModel):
    lat: float = Field(ge=-90, le=90, allow_inf_nan=False)
    lon: float = Field(ge=-180, le=180, allow_inf_nan=False)
    uncertainty_km: float = Field(gt=0, le=20000, allow_inf_nan=False)
    note: str = Field("", max_length=500)


class Heartbeat(BaseModel):
    receiver_id: str = Field(max_length=200)
    frequency_khz: float = Field(gt=0, le=32000, allow_inf_nan=False)
    mode: Mode = "usb"
    label: str | None = Field(None, max_length=200)


def create_app(cfg: AppConfig | None = None, discord: Discord | None = None) -> FastAPI:
    cfg = cfg or AppConfig()
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    (cfg.data_dir / "recordings").mkdir(exist_ok=True)
    db, hub, discord = Database(cfg.data_dir / "signal.db"), Hub(), discord or Discord(cfg)
    pending: dict[int, asyncio.Task] = {}   # first Discord message per event
    background: set[asyncio.Task] = set()
    directory = {"updated_at": None, "error": None}

    def spawn(coro) -> asyncio.Task:
        t = asyncio.create_task(coro)
        background.add(t)
        t.add_done_callback(background.discard)
        return t

    async def on_result(event: dict, geo: dict) -> None:
        if event["id"] in pending:  # the update needs the id of the first message
            await asyncio.wait([pending[event["id"]]], timeout=30)
        await discord.send_geolocation(db.event(event["id"]), geo, db.geo_settings().discord_mode)

    engine = GeolocationEngine(cfg, db, hub.broadcast, on_result)

    async def refresh_directory() -> None:
        while True:
            try:
                rows = await fetch_directory(cfg.directory_url)
                if not rows:
                    raise ValueError("empty receiver list")
                db.replace_directory(rows)
                directory.update(updated_at=time.time(), error=None)
                await hub.broadcast("receivers", {"count": len(rows)})
            except Exception as e:
                # keep the last known list
                directory["error"] = type(e).__name__
                log.warning("receiver directory refresh failed: %r", e)
            await asyncio.sleep(cfg.directory_refresh_s)

    @asynccontextmanager
    async def lifespan(_):
        engine.start()
        task = asyncio.create_task(refresh_directory())
        yield
        task.cancel()
        await engine.stop()
        await asyncio.gather(task, *background, return_exceptions=True)
        db.close()

    app = FastAPI(title="Signal Detector", lifespan=lifespan)
    app.state.db, app.state.engine = db, engine

    def authorised(authorization: str = Header("")) -> None:
        if cfg.api_token and not secrets.compare_digest(authorization.encode(), f"Bearer {cfg.api_token}".encode()):
            raise HTTPException(401, "Missing or wrong API token")

    write = [Depends(authorised)]

    def get_event(event_id: int) -> dict:
        e = db.event(event_id)
        if not e:
            raise HTTPException(404, "No such event")
        return e

    def public_event(e: dict) -> dict:
        r = {k: v for k, v in e.items() if k not in ("recording_path", "discord_message_id")}
        r["has_recording"] = bool(e["recording_path"])
        return r

    @app.get("/api/config")
    def config():
        return {"tile_url": cfg.tile_url, "tile_attribution": cfg.tile_attribution, "simulation": cfg.simulation,
                "auth_required": bool(cfg.api_token), "directory": directory}

    @app.get("/api/receivers")
    def receivers():
        return db.receivers()

    @app.get("/api/events")
    def events(limit: int = Query(200, ge=1, le=2000), since: float = 0):
        return [public_event(e) for e in db.events(limit, since)]

    @app.post("/api/events", status_code=201, dependencies=write)
    async def create_event(
        frequency_khz: float = Form(gt=0, le=32000), mode: Mode = Form("usb"), detected_at: float | None = Form(None),
        bandwidth_hz: float | None = Form(None, gt=0, le=12000), receiver_id: str | None = Form(None, max_length=200),
        station: str | None = Form(None, max_length=200), kind: str = Form("anomaly", max_length=60),
        description: str = Form("", max_length=2000), score: float | None = Form(None), recording: UploadFile | None = File(None),
    ):
        """Entry point for the detector. The recording is stored before geolocation is even queued."""
        now = time.time()
        detected_at = now if detected_at is None else detected_at
        if not math.isfinite(frequency_khz) or not 0 < detected_at <= now + 60 or (score is not None and not math.isfinite(score)):
            raise HTTPException(422, "Invalid number")
        path = None
        if recording is not None:
            path = f"recordings/{int(now)}-{secrets.token_hex(6)}.wav"
            size, target = 0, cfg.data_dir / path
            with target.open("wb") as fh:
                while chunk := await recording.read(2**20):
                    size += len(chunk)
                    if size > MAX_RECORDING or (size == len(chunk) and not (chunk[:4] == b"RIFF" and chunk[8:12] == b"WAVE")):
                        break
                    fh.write(chunk)
                else:
                    chunk = None
            if chunk or not size:
                target.unlink()
                raise HTTPException(422, "Recording must be a WAV file of at most 200 MB")
        e = db.add_event(detected_at=detected_at, frequency_khz=frequency_khz, mode=mode, bandwidth_hz=bandwidth_hz,
                         receiver_id=receiver_id, station=station, kind=kind, description=description, score=score, recording_path=path)
        await hub.broadcast("event", public_event(e))

        async def announce():
            mid = await discord.send_event(e)
            if mid:
                db.update_event(e["id"], discord_message_id=mid)
        pending[e["id"]] = t = spawn(announce())
        t.add_done_callback(lambda _: pending.pop(e["id"], None))
        geo = engine.submit(e) if db.geo_settings().auto_geolocation else None
        return {**public_event(e), "geolocation_id": geo and geo["id"]}

    @app.get("/api/events/{event_id}")
    def event(event_id: int):
        e = get_event(event_id)
        return {**public_event(e), "receiver": db.receiver(e["receiver_id"]) if e["receiver_id"] else None,
                "geolocations": db.geolocations(event_id)}

    @app.get("/api/events/{event_id}/recording")
    def event_recording(event_id: int):
        e = get_event(event_id)
        if not e["recording_path"]:
            raise HTTPException(404, "No recording")
        return FileResponse(cfg.data_dir / e["recording_path"], media_type="audio/wav")

    @app.post("/api/events/{event_id}/geolocate", status_code=202, dependencies=write)
    async def geolocate(event_id: int, recompute: bool = False):
        e = get_event(event_id)
        if any(g["calculation_status"] not in ("complete", "failed") for g in db.geolocations(event_id)):
            raise HTTPException(409, "A calculation for this event is already running")
        geo = engine.submit(e, "recompute" if recompute else "manual")
        await hub.broadcast("geolocation", summary(geo))
        return summary(geo)

    @app.get("/api/geolocations")
    def geolocations(limit: int = Query(200, ge=1, le=1000)):
        return [summary(g) for g in db.geolocations(limit=limit)]

    @app.get("/api/geolocations/{geo_id}")
    def geolocation(geo_id: int):
        g = db.geolocation(geo_id)
        if not g:
            raise HTTPException(404, "No such geolocation")
        return g

    @app.post("/api/geolocations/{geo_id}/manual-result", status_code=201, dependencies=write)
    async def manual_result(geo_id: int, body: ManualResult):
        return summary(await engine.add_manual_result(geolocation(geo_id), body.lat, body.lon, body.uncertainty_km, body.note))

    @app.get("/api/monitors")
    def monitors():
        return db.monitors()

    @app.put("/api/monitors", dependencies=write)
    async def heartbeat(body: Heartbeat):
        """Called by a monitor at least every 3 minutes while it listens to a frequency."""
        db.heartbeat(body.receiver_id, body.frequency_khz, body.mode, body.label)
        await hub.broadcast("monitor", body.model_dump())
        return {"ok": True}

    @app.get("/api/settings/geolocation")
    def settings():
        return {"values": db.geo_settings().model_dump(), "schema": GeoSettings.model_json_schema()["properties"]}

    @app.put("/api/settings/geolocation", dependencies=write)
    def save_settings(body: GeoSettings):
        db.save_geo_settings(body)
        return body

    @app.websocket("/ws")
    async def ws(sock: WebSocket):
        await sock.accept()
        hub.clients.add(sock)
        try:
            while True:
                await sock.receive_text()
        except WebSocketDisconnect:
            pass
        finally:
            hub.clients.discard(sock)

    @app.get("/", include_in_schema=False)
    def root():
        return RedirectResponse("/overview")

    for route, page in (("/overview", "overview"), ("/tracking", "tracking"), ("/events/{event_id}", "event"), ("/settings", "settings")):
        app.add_api_route(route, lambda page=page: FileResponse(STATIC / f"{page}.html"), include_in_schema=False)
    app.mount("/static", StaticFiles(directory=STATIC), name="static")
    return app
