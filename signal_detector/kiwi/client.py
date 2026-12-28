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
from contextlib import aclosing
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
MAX_REDIRECTS = 5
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
    """GET /status (key=value lines), the same request the TDoA extension makes before sampling.

    Redirects are followed, every hop with the same address check. The final scheme, host and port are written
    back into `rx`, so that the websocket which comes next goes to the same place.
    """
    url = httpx.URL(f"{'https' if rx['url'].startswith('https:') else 'http'}://{rx['host']}:{rx['port']}/status")
    try:
        async with httpx.AsyncClient(timeout=timeout, trust_env=False) as c:
            for _ in range(MAX_REDIRECTS + 1):
                port = url.port or (443 if url.scheme == "https" else 80)
                ip = await resolve(url.host, port, allow_private)
                # connect to the checked address, but name the real host in the Host header and in TLS
                r = await c.get(url.copy_with(host=ip), headers={"Host": url.netloc.decode(), "User-Agent": USER_AGENT},
                                extensions={"sni_hostname": url.host})
                location = r.headers.get("location")
                if not (r.is_redirect and location):
                    break
                url = url.join(location)
                if url.scheme not in ("http", "https"):
                    raise KiwiError(f"status page redirects to an unsupported address: {location}")
            else:
                raise KiwiError(f"status page redirects too many times, last to {url}")
    except (httpx.HTTPError, httpx.InvalidURL) as e:
        raise KiwiError(f"status request failed ({type(e).__name__})") from None
    if r.status_code != 200:
        raise KiwiError(f"status page returned HTTP {r.status_code}")
    st = dict(line.split("=", 1) for line in r.text.splitlines() if "=" in line)
    if "users_max" not in st:
        raise KiwiError(f"no KiwiSDR status page at {url}")
    rx.update(url=f"{url.scheme}://{url.netloc.decode()}", host=url.host, port=port)
    return st


def check_listen(st: dict, spare: int = 0) -> None:
    """Rules for any automated connection. `spare`: channels that must stay free for other users."""
    if st.get("offline") == "yes":
        raise KiwiError("offline")
    if st.get("auth") == "password":
        raise KiwiError("requires a password")
    if num(st.get("ext_api"), int, 0) <= 0:
        raise KiwiError("operator does not allow non-browser clients (ext_api)")
    if num(st.get("users"), int, 0) + spare >= num(st.get("users_max"), int, 0):
        raise KiwiError("not enough free channels" if spare else "all channels in use")


def check_status(st: dict, rx: dict, min_fixes: int) -> dict:
    """Raise KiwiError if the operator's configuration or the GPS state rules this receiver out."""
    check_listen(st)
    if num(st.get("tdoa_ch"), int, -1) <= 0:
        raise KiwiError("operator has TDoA channels or GPS timestamps disabled")
    fixes = num(st.get("fixes_min"), int, 0)
    if fixes < min_fixes:
        raise KiwiError(f"insufficient GPS quality ({fixes} fixes/min)")
    users, users_max = num(st.get("users"), int, 0), num(st.get("users_max"), int, 0)
    coords = parse_coords(st.get("gps"))
    if not coords:
        raise KiwiError("no valid coordinates")
    if max(abs(coords[0] - rx["lat"]), abs(coords[1] - rx["lon"])) > 0.05:
        raise KiwiError("coordinates disagree with the public directory")
    return {"lat": coords[0], "lon": coords[1], "gps_fixes_min": fixes, "users": users, "users_max": users_max}


_BADP = {"1": "password required or no open channel", "5": "multiple connections from this address not allowed",
         "6": "database update in progress"}


async def _sound(rx: dict, commands: list[str], allow_private: bool):
    """Open /SND, send `commands` once the receiver is ready and yield (sample_rate, SND body). Close it with aclosing()."""
    ip = await resolve(rx["host"], rx["port"], allow_private)
    scheme = "wss" if rx["url"].startswith("https:") else "ws"
    uri = f"{scheme}://{rx['host']}:{rx['port']}/{next(_ids) & 0xFFFFFFFF}/SND"
    lat, lon, rate, last_ka = rx["lat"], rx["lon"], None, 0.0
    stage = "opening the websocket"
    try:
        async with connect(uri, host=ip, port=rx["port"], compression=None, max_size=2**20, open_timeout=10,
                           close_timeout=2, ping_interval=None, proxy=None, user_agent_header=USER_AGENT) as ws:
            stage = "waiting for the receiver after login"
            await ws.send("SET auth t=kiwi p=")
            while True:
                m = await asyncio.wait_for(ws.recv(), 20)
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
                            for cmd in ("SET squelch=0 max=0", f"SET ident_user={IDENT}", *commands,
                                        "SET agc=1 hang=0 thresh=-100 slope=6 decay=1000 manGain=50",
                                        "SET compression=0", "SET keepalive"):
                                await ws.send(cmd)
                elif tag == b"SND" and rate and len(body) > 7:
                    if time.time() - last_ka > 1:
                        await ws.send("SET keepalive")
                        last_ka = time.time()
                    yield rate, body
    except (OSError, ConnectionClosed, WebSocketException, TimeoutError) as e:
        raise KiwiError(f"connection failed ({type(e).__name__} while {stage}, {scheme}://{rx['host']}:{rx['port']} at {ip})") from None


def _rssi(body: bytes) -> float:
    return 0.1 * struct.unpack_from(">H", body, 5)[0] - 127


async def capture_iq(rx: dict, center_khz: float, half_bw_hz: int, seconds: float, max_age_s: int,
                     allow_private: bool = False) -> IQCapture:
    """Record `seconds` of GPS-stamped IQ. The caller applies the overall timeout; cancellation closes the socket."""
    started, rate = time.time(), 12000.0
    gps, lens, seqs, chunks, smeter, got = [], [], [], [], [], 0
    mod = f"SET mod=iq low_cut={-half_bw_hz} high_cut={half_bw_hz} freq={center_khz:.3f}"
    async with aclosing(_sound(rx, [mod], allow_private)) as stream:
        async for rate, body in stream:
            flags, seq = struct.unpack_from("<BI", body)
            if not flags & 0x08 or len(body) <= 17:  # mono block queued before the switch to IQ mode
                continue
            got += 1
            if got <= 3:  # left over from the previous user / unsettled filter
                continue
            age, _, sec, ns = struct.unpack_from("<BBII", body, 7)
            if not gps and age > max_age_s:
                raise KiwiError("no recent GPS timestamps")
            d = np.frombuffer(body, ">i2", (len(body) - 17) // 2, 17).astype(np.float32)
            n = len(d) // 2
            gps.append((sec + ns * 1e-9, age))
            lens.append(n)
            seqs.append(seq)
            chunks.append(d[0:2 * n:2] + 1j * d[1:2 * n:2])
            smeter.append(_rssi(body))
            if sum(lens) >= seconds * rate:
                break
    if np.median(np.array(gps)[:, 1]) > max_age_s:
        raise KiwiError("no recent GPS timestamps")
    return IQCapture(rx["id"], rx["lat"], rx["lon"], center_khz, rate, np.array(gps), np.array(lens), np.array(seqs),
                     np.concatenate(chunks).astype(np.complex64), float(np.median(smeter)), started)


# mode -> (low cut, high cut, tuning offset [Hz])
PASSBAND = {"usb": (300, 2700, 0), "lsb": (-2700, -300, 0), "am": (-4500, 4500, 0), "nbfm": (-6000, 6000, 0), "cw": (300, 700, -500)}


async def stream_audio(rx: dict, freq_khz: float, mode: str, allow_private: bool = False):
    """Yield (sample_rate, int16 samples, RSSI in dBm) until the receiver ends the connection (raises KiwiError)."""
    lo, hi, off = PASSBAND[mode]
    seen = 0
    async with aclosing(_sound(rx, [f"SET mod={mode} low_cut={lo} high_cut={hi} freq={freq_khz + off / 1000:.3f}"], allow_private)) as stream:
        async for rate, body in stream:
            if struct.unpack_from("<B", body)[0] & 0x18:  # stereo or compressed block queued before our settings took effect
                continue
            seen += 1
            if seen > 3:
                yield rate, np.frombuffer(body, ">i2", (len(body) - 7) // 2, 7).astype("<i2"), _rssi(body)
