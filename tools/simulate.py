"""Local stand-in for a network of KiwiSDRs, for tests and demos. Nothing here touches a real receiver.

    python -m tools.simulate            # starts simulated receivers + the app on :8000 and fires one event
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import struct
import tempfile
import time
import wave
import zlib
from dataclasses import dataclass
from http import HTTPStatus
from pathlib import Path
from urllib.parse import quote

import numpy as np
from websockets.asyncio.server import serve
from websockets.datastructures import Headers
from websockets.exceptions import ConnectionClosed
from websockets.http11 import Response

from signal_detector.geo.geodesy import C_KM_S, distance_km
from signal_detector.geo.propagation import sky_path_km

FS, BUF_S, BLOCK = 12000, 64, 512


def _stable(s: str) -> int:
    return zlib.crc32(s.encode())


def band_noise(rng, seconds: int, bw: float) -> np.ndarray:
    n = FS * seconds
    spec = np.fft.fft(rng.normal(size=n) + 1j * rng.normal(size=n))
    spec[np.abs(np.fft.fftfreq(n, 1 / FS)) > bw / 2] = 0
    x = np.fft.ifft(spec)
    return x / np.sqrt((np.abs(x) ** 2).mean())


def speech_like(seed: int, bw: float = 2400) -> np.ndarray:
    """Band noise with formant-like tilt and syllabic envelope; periodic in BUF_S."""
    rng = np.random.default_rng(seed)
    x = band_noise(rng, BUF_S, bw)
    n = len(x)
    f = np.fft.fftfreq(n, 1 / FS)
    x = np.fft.ifft(np.fft.fft(x) * (0.3 + np.exp(-((f + 500) / 500) ** 2)))
    e = np.fft.irfft(np.fft.rfft(rng.normal(size=n)) * (np.fft.rfftfreq(n, 1 / FS) < 4), n)
    x = x * (0.25 + np.clip(e / e.std(), 0, None))
    return x / np.sqrt((np.abs(x) ** 2).mean())


@dataclass
class Rx:
    name: str
    lat: float
    lon: float
    snr_db: float = 20
    hears: bool = True
    other_signal: bool = False    # a different transmission on the same frequency
    status: dict | None = None    # overrides for /status and the directory
    gps_age: int = 2
    port: int = 0


class SimNetwork:
    def __init__(self, tx: tuple[float, float], receivers: list[Rx], sky_height_km: float | None = None, seed: int = 1,
                 second_path: float = 0.0, signal: np.ndarray | None = None):
        self.tx, self.receivers, self.height = tx, receivers, sky_height_km
        self.rng = np.random.default_rng(seed)
        self.signal = speech_like(seed) if signal is None else signal
        self.other = speech_like(seed + 99)
        self.second_path = second_path
        self.on = True             # is the transmitter on the air (audio streams only)
        self.audio_speed = 1.0     # audio streams run this many times faster than real time
        self.connections: list[str] = []
        self.commands: list[str] = []
        self.servers = []

    def _wave(self, rx: Rx) -> np.ndarray:
        s = self.other if rx.other_signal else self.signal
        d = float(distance_km(*self.tx, rx.lat, rx.lon))
        f = np.fft.fftfreq(len(s), 1 / FS)
        spec = np.fft.fft(s)

        def delayed(path_km):
            return np.fft.ifft(spec * np.exp(-2j * np.pi * f * path_km / C_KM_S))
        if self.height is None:
            x = delayed(d)
        else:
            hops = 1 if d < 3000 else 2
            x = delayed(float(sky_path_km(d, self.height, hops)) + self.rng.normal() * 15)
            if self.second_path:
                x = x + self.second_path * delayed(float(sky_path_km(d, self.height, hops + 1)))
        x = x * np.exp(2j * np.pi * self.rng.random()) * (10 ** (rx.snr_db / 20) if rx.hears else 0)
        return (x + band_noise(self.rng, BUF_S, 11000)) * 300

    def status(self, rx: Rx) -> dict:
        return {"status": "active", "offline": "no", "name": f"SIMULATED {rx.name}", "users": "0", "users_max": "8", "ext_api": "4",
                "gps": f"({rx.lat:.6f}, {rx.lon:.6f})", "gps_good": "8", "fixes_min": "20", "tdoa_ch": "4", "tdoa_id": "",
                "bands": "0-30000000", "freq_offset": "0.000", "loc": rx.name, "snr": "25,30", "antenna": "simulated", **(rx.status or {})}

    async def start(self) -> None:
        for rx in self.receivers:
            buf = await asyncio.to_thread(self._wave, rx)
            srv = await serve(self._handler(rx, buf), "127.0.0.1", 0, compression=None, process_request=self._http(rx), ping_interval=None)
            rx.port = srv.sockets[0].getsockname()[1]
            self.servers.append(srv)

    async def stop(self) -> None:
        for s in self.servers:
            s.close()
            await s.wait_closed()

    def directory_js(self) -> str:
        return "// SIMULATED\nvar kiwisdr_com =\n" + json.dumps(
            [{**self.status(r), "url": f"http://127.0.0.1:{r.port}"} for r in self.receivers]) + "\n;\n"

    def _http(self, rx):
        def process(_, request):
            if request.path == "/status":
                body = "\n".join(f"{k}={v}" for k, v in self.status(rx).items()).encode()
                return Response(HTTPStatus.OK, "OK", Headers({"Content-Length": str(len(body)), "Connection": "close"}), body)
        return process

    def _handler(self, rx, buf):
        async def run(ws):
            try:
                await stream(ws)
            except ConnectionClosed:
                pass  # client has what it needs

        async def stream(ws):
            self.connections.append(rx.name)
            assert ws.request.path.endswith("/SND")
            assert (await ws.recv()).startswith("SET auth t=kiwi")
            cfg = quote(json.dumps({"rx_gps": f"({rx.lat:.6f}, {rx.lon:.6f})"}))
            for m in ("client_public_ip=127.0.0.1", "badp=0", "version_maj=1 version_min=902", f"load_cfg={cfg}",
                      "audio_rate=12000 sample_rate=12000.000"):
                await ws.send(b"MSG " + m.encode())
            while True:
                m = await ws.recv()
                self.commands.append(m)
                if m.startswith("SET mod=iq"):
                    break
                if m.startswith("SET mod="):
                    return await self._audio(ws, rx)
            rate = 12000 + (_stable(rx.name) % 100) / 100  # each receiver's own clock
            t0 = (time.time() + 18 - 315964800) % (7 * 86400) + (_stable(rx.name) % 997) / 997
            q = self.rng.normal(size=4000) * 0.5e-6
            for b in range(BUF_S * FS // BLOCK):
                t = t0 + b * BLOCK / rate
                pos = (t + np.arange(BLOCK) / rate) * FS
                i = np.floor(pos).astype(int)
                u = pos - i
                y = np.zeros(BLOCK, complex)
                for k in range(-7, 9):
                    y += buf[(i + k) % len(buf)] * np.sinc(k - u) * np.cos(np.pi * (k - u) / 16) ** 2
                d = np.empty(2 * BLOCK)
                d[0::2], d[1::2] = y.real, y.imag
                ts = t + q[b]
                rssi = -110 + rx.snr_db
                await ws.send(b"SND" + struct.pack("<BI", 0x08, b) + struct.pack(">H", int((rssi + 127) * 10))
                              + struct.pack("<BBII", rx.gps_age, 0, int(ts), int((ts % 1) * 1e9))
                              + np.clip(np.round(d), -32768, 32767).astype(">i2").tobytes())
                if b % 20 == 0:
                    await asyncio.sleep(0)
        return run

    async def _audio(self, ws, rx: Rx) -> None:
        """AGC-levelled USB audio, as a browser user would hear it."""
        n = np.arange(len(self.signal))
        tone = (self.signal * np.exp(2j * np.pi * 1500 * n / FS)).real
        start = time.monotonic()
        for b in range(10**9):
            i = b * BLOCK % len(tone)
            x, level = self.rng.normal(size=BLOCK) * 0.3, -110 + self.rng.normal() * 0.8
            if self.on and rx.hears:
                x, level = x * 0.2 + np.resize(tone[i:i + BLOCK], BLOCK), level + rx.snr_db
            await ws.send(b"SND" + struct.pack("<BI", 0, b) + struct.pack(">H", int((level + 127) * 10))
                          + np.clip(x * 6000, -32768, 32767).astype(">i2").tobytes())
            await asyncio.sleep(max(0, start + (b + 1) * BLOCK / FS / self.audio_speed - time.monotonic()))

    def usb_recording(self, path: Path, seconds: int = 12) -> None:
        """What a detector tuned to the dial frequency in USB would have recorded."""
        n = seconds * FS
        a = (self.signal[:n] * np.exp(2j * np.pi * 1500 * np.arange(n) / FS)).real
        with wave.open(str(path), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(FS)
            w.writeframes((a / np.abs(a).max() * 20000).astype("<i2").tobytes())


EUROPE = [Rx("Prague", 50.08, 14.44, 24), Rx("Hamburg", 53.55, 10.0, 22), Rx("Vienna", 48.21, 16.37, 20), Rx("Warsaw", 52.23, 21.01, 18),
          Rx("Zurich", 47.37, 8.54, 17), Rx("Copenhagen", 55.68, 12.57, 16), Rx("Budapest", 47.5, 19.04, 15), Rx("Lyon", 45.76, 4.84, 12),
          Rx("Oslo", 59.91, 10.75, 12), Rx("London", 51.5, -0.12, 14), Rx("Closed", 49.5, 11.0, 20, status={"ext_api": "0"}),
          Rx("NoGPS", 51.0, 7.0, 20, status={"fixes_min": "0"}), Rx("Offline", 44.4, 26.1, status={"offline": "yes"})]


async def demo(port: int, sky: bool, far: bool, watch: bool) -> None:
    import httpx
    import uvicorn
    from signal_detector.app import create_app
    from signal_detector.config import AppConfig
    net = SimNetwork((15.0, 75.0) if far else (51.2, 12.3), EUROPE, 290 if sky else None)
    await net.start()
    tmp = Path(tempfile.mkdtemp(prefix="signal-sim-"))
    (tmp / "dir.js").write_text(net.directory_js())
    cfg = AppConfig(data_dir=tmp / "data", directory_url=str(tmp / "dir.js"), public_base_url=f"http://127.0.0.1:{port}",
                    discord_webhook_url="", api_token="", allow_private_receivers=True, simulation=True)
    server = uvicorn.Server(uvicorn.Config(create_app(cfg), host="127.0.0.1", port=port, log_level="warning"))
    task = asyncio.create_task(server.serve())
    await asyncio.sleep(2)
    net.usb_recording(tmp / "rec.wav")
    origin = f"127.0.0.1:{net.receivers[0].port}"
    async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", trust_env=False) as c:
        if watch:
            net.on, net.audio_speed = False, 8
            await c.post("/api/watches", json={"receiver_id": origin, "frequency_khz": 5000 if sky else 1600, "label": "Simulated"})
            print(f"SIMULATION running on http://127.0.0.1:{port}/monitor, signal toggles every 15 s (data in {tmp})", flush=True)
            while not task.done():
                await asyncio.sleep(15)
                net.on = not net.on
            return
        await c.put("/api/monitors", json={"receiver_id": origin, "frequency_khz": 5000 if sky else 1600, "mode": "usb", "label": "Simulated"})
        await c.post("/api/events", data={"frequency_khz": 5000 if sky else 1600, "mode": "usb", "receiver_id": origin,
                                          "description": "Simulated transmission"}, files={"recording": (tmp / "rec.wav").open("rb")})
    print(f"SIMULATION running on http://127.0.0.1:{port} (data in {tmp})", flush=True)
    await task


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--port", type=int, default=int(os.environ.get("PORT", "8000")))
    p.add_argument("--ground", action="store_true", help="ground-wave scenario on 1600 kHz instead of sky wave on 5000 kHz")
    p.add_argument("--far", action="store_true", help="transmitter far outside the receiver network: no location can be given")
    p.add_argument("--watch", action="store_true", help="run the detector on a signal that comes and goes, at 8x speed")
    a = p.parse_args()
    asyncio.run(demo(a.port, not a.ground, a.far, a.watch))
