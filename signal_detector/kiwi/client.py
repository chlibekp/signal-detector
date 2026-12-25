"""KiwiSDR client: public /status page and GPS-timestamped IQ over the normal /SND websocket.

Protocol as implemented by the project's own kiwiclient/kiwirecorder (`-m iq --kiwi-wav`). We use the non-browser
URI form on purpose: that is how a Kiwi counts us against the operator's `ext_api` limit.
Passwords are never attempted; a refusal is final.
"""
from __future__ import annotations

import asyncio
import ipaddress
import itertools
import json
import socket
import struct
import time
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import unquote

import httpx
import numpy as np
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed, WebSocketException

from .directory import USER_AGENT, num, parse_coords

IDENT = "signal-detector-TDoA"
WEEK_S = 7 * 86400
_ids = itertools.count(int(time.time()))


class KiwiError(Exception):
    """Receiver refused or failed; the message is shown to the user."""


@dataclass
class IQCapture:
    receiver_id: str
    lat: float
    lon: float
    center_khz: float
    sample_rate: float               # nominal rate announced by the receiver
    gps: np.ndarray                  # (blocks, 2): GPS seconds of week, age of last GPS solution [s]
    block_len: np.ndarray            # samples per block
    seq: np.ndarray
    iq: np.ndarray                   # complex64
    rssi_dbm: float | None = None
    started_at: float = 0.0
    meta: dict = field(default_factory=dict)

    def save_wav(self, path: Path) -> None:
        """Same container as `kiwirecorder --kiwi-wav`, so the Octave TDoA tools can read it."""
        data = np.empty(2 * len(self.iq), "<i2")
        data[0::2], data[1::2] = np.round(self.iq.real), np.round(self.iq.imag)
        parts, pos = [], 0
        for (t, age), n in zip(self.gps, self.block_len):
            sec = int(t)
            parts.append(struct.pack("<4sIBBII", b"kiwi", 10, int(age), 0, sec, int(round((t - sec) * 1e9)) % 10**9))
            raw = data[2 * pos:2 * (pos + n)].tobytes()
            parts.append(struct.pack("<4sI", b"data", len(raw)) + raw)
            pos += n
        body = b"".join(parts)
        rate = int(self.sample_rate + 0.5)
        fmt = struct.pack("<4sIHHIIHH", b"fmt ", 16, 1, 2, rate, rate * 4, 4, 16)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(struct.pack("<4sI4s", b"RIFF", 4 + len(fmt) + len(body), b"WAVE") + fmt + body)
        path.with_suffix(".json").write_text(json.dumps({
            "receiver_id": self.receiver_id, "lat": self.lat, "lon": self.lon, "center_khz": self.center_khz,
            "sample_rate": self.sample_rate, "seq": self.seq.tolist(), "rssi_dbm": self.rssi_dbm, "started_at": self.started_at}))

    @classmethod
    def load_wav(cls, path: Path) -> "IQCapture":
        m = json.loads(path.with_suffix(".json").read_text())
        b, pos, gps, lens, chunks = path.read_bytes(), 12, [], [], []
        while pos + 8 <= len(b):
            tag, n = struct.unpack_from("<4sI", b, pos)
            pos += 8
            if tag == b"kiwi":
                age, _, sec, ns = struct.unpack_from("<BBII", b, pos)
                gps.append((sec + ns * 1e-9, age))
            elif tag == b"data":
                d = np.frombuffer(b, "<i2", n // 2, pos).astype(np.float32)
                chunks.append(d[0::2] + 1j * d[1::2])
                lens.append(n // 4)
            pos += n
        return cls(m["receiver_id"], m["lat"], m["lon"], m["center_khz"], m["sample_rate"], np.array(gps), np.array(lens),
                   np.array(m["seq"]), np.concatenate(chunks).astype(np.complex64), m["rssi_dbm"], m["started_at"])


async def resolve(host: str, port: int, allow_private: bool) -> str:
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError:
        raise KiwiError("host name does not resolve") from None
    infos.sort(key=lambda i: i[0] != socket.AF_INET)
    ip = infos[0][4][0]
    if not allow_private and not ipaddress.ip_address(ip).is_global:
        raise KiwiError("host resolves to a non-public address")
    return ip


async def fetch_status(rx: dict, allow_private: bool = False, timeout: float = 8) -> dict:
    """GET /status (key=value lines), the same request the TDoA extension makes before sampling."""
    ip = await resolve(rx["host"], rx["port"], allow_private)
    netloc = f"[{ip}]" if ":" in ip else ip
    if rx["url"].startswith("https:"):
        raise KiwiError("HTTPS receivers are not supported for sampling")
    try:
        async with httpx.AsyncClient(timeout=timeout, trust_env=False) as c:
            r = await c.get(f"http://{netloc}:{rx['port']}/status",
                            headers={"Host": f"{rx['host']}:{rx['port']}", "User-Agent": USER_AGENT})
    except httpx.HTTPError as e:
        raise KiwiError(f"status request failed ({type(e).__name__})") from None
    if r.status_code != 200:
        raise KiwiError(f"status page returned HTTP {r.status_code}")
    return dict(line.split("=", 1) for line in r.text.splitlines() if "=" in line)


def check_status(st: dict, rx: dict, min_fixes: int) -> dict:
    """Raise KiwiError if the operator's configuration or the GPS state rules this receiver out."""
    if st.get("offline") == "yes":
        raise KiwiError("offline")
    if st.get("auth") == "password":
        raise KiwiError("requires a password")
    ext_api, tdoa_ch = num(st.get("ext_api")), num(st.get("tdoa_ch"), int, -1)
    if ext_api is None or ext_api <= 0:
        raise KiwiError("operator does not allow non-browser clients (ext_api)")
    if tdoa_ch <= 0:
        raise KiwiError("operator has TDoA channels or GPS timestamps disabled")
    fixes = num(st.get("fixes_min"), int, 0)
    if fixes < min_fixes:
        raise KiwiError(f"insufficient GPS quality ({fixes} fixes/min)")
    users, users_max = num(st.get("users"), int, 0), num(st.get("users_max"), int, 0)
    if users >= users_max:
        raise KiwiError("all channels in use")
    coords = parse_coords(st.get("gps"))
    if not coords:
        raise KiwiError("no valid coordinates")
    if max(abs(coords[0] - rx["lat"]), abs(coords[1] - rx["lon"])) > 0.05:
        raise KiwiError("coordinates disagree with the public directory")
    return {"lat": coords[0], "lon": coords[1], "gps_fixes_min": fixes, "users": users, "users_max": users_max}


_BADP = {"1": "password required or no open channel", "5": "multiple connections from this address not allowed",
         "6": "database update in progress"}


async def capture_iq(rx: dict, center_khz: float, half_bw_hz: int, seconds: float, max_age_s: int,
                     allow_private: bool = False) -> IQCapture:
    """Record `seconds` of GPS-stamped IQ. The caller applies the overall timeout; cancellation closes the socket."""
    ip = await resolve(rx["host"], rx["port"], allow_private)
    uri = f"ws://{rx['host']}:{rx['port']}/{next(_ids) & 0xFFFFFFFF}/SND"
    started, rate, last_ka = time.time(), None, 0.0
    gps, lens, seqs, chunks, smeter = [], [], [], [], []
    lat, lon, got = rx["lat"], rx["lon"], 0
    try:
        async with connect(uri, host=ip, port=rx["port"], compression=None, max_size=2**20, open_timeout=10,
                           close_timeout=2, ping_interval=None, proxy=None, user_agent_header=USER_AGENT) as ws:
            await ws.send("SET auth t=kiwi p=")
            async for m in ws:
                if isinstance(m, str):
                    m = m.encode()
                tag, body = m[:3], m[3:]
                if tag == b"MSG":
                    for pair in body[1:].decode("utf-8", "replace").split(" "):
                        k, _, v = pair.partition("=")
                        if k == "too_busy":
                            raise KiwiError("all channels in use")
                        if k == "badp" and v != "0":
                            raise KiwiError(_BADP.get(v, f"access refused (badp={v})"))
                        if k == "down":
                            raise KiwiError("receiver is down")
                        if k == "redirect":
                            raise KiwiError("receiver redirected the connection")
                        if k == "load_cfg":
                            try:
                                c = parse_coords(json.loads(unquote(v)).get("rx_gps"))
                            except (ValueError, AttributeError):
                                c = None
                            if c and max(abs(c[0] - lat), abs(c[1] - lon)) > 0.05:
                                raise KiwiError("configured coordinates disagree with its status page")
                        if k == "audio_rate":
                            await ws.send(f"SET AR OK in={int(float(v))} out=44100")
                        if k == "sample_rate":
                            rate = float(v)
                            for cmd in ("SET squelch=0 max=0", f"SET ident_user={IDENT}",
                                        f"SET mod=iq low_cut={-half_bw_hz} high_cut={half_bw_hz} freq={center_khz:.3f}",
                                        "SET agc=1 hang=0 thresh=-100 slope=6 decay=1000 manGain=50",
                                        "SET compression=0", "SET keepalive"):
                                await ws.send(cmd)
                elif tag == b"SND" and rate and len(body) > 17:
                    flags, seq = struct.unpack_from("<BI", body)
                    if not flags & 0x08:  # mono block queued before the switch to IQ mode
                        continue
                    age, _, sec, ns = struct.unpack_from("<BBII", body, 7)
                    d = np.frombuffer(body, ">i2", (len(body) - 17) // 2, 17).astype(np.float32)
                    n = len(d) // 2
                    # the first stereo blocks are left over from the previous user / unsettled filter
                    if len(gps) or got >= 3:
                        gps.append((sec + ns * 1e-9, age))
                        lens.append(n)
                        seqs.append(seq)
                        chunks.append(d[0:2 * n:2] + 1j * d[1:2 * n:2])
                        smeter.append(0.1 * struct.unpack_from(">H", body, 5)[0] - 127)
                        if len(gps) == 1 and age > max_age_s:
                            raise KiwiError("no recent GPS timestamps")
                    got += 1
                    if sum(lens) >= seconds * rate:
                        break
                    if time.time() - last_ka > 1:
                        await ws.send("SET keepalive")
                        last_ka = time.time()
    except (OSError, ConnectionClosed, WebSocketException, TimeoutError) as e:
        raise KiwiError(f"connection failed ({type(e).__name__})") from None
    if sum(lens) < 0.5 * seconds * (rate or 12000):
        raise KiwiError("receiver closed the connection before enough samples arrived")
    ages = np.array(gps)[:, 1]
    if np.median(ages) > max_age_s:
        raise KiwiError("no recent GPS timestamps")
    return IQCapture(rx["id"], lat, lon, center_khz, rate, np.array(gps), np.array(lens), np.array(seqs),
                     np.concatenate(chunks).astype(np.complex64), float(np.median(smeter)), started)
