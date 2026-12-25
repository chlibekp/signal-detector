"""Public receiver directory (kiwisdr.com/public, via the machine-readable kiwisdr_com.js mirror)."""
from __future__ import annotations

import json
import re
import time
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from ..geo.geodesy import country_at

USER_AGENT = "signal-detector/1.0"


def parse_coords(s: str | None) -> tuple[float, float] | None:
    m = re.match(r"\s*\(?\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)\s*\)?\s*$", s or "")
    if not m:
        return None
    lat, lon = float(m[1]), float(m[2])
    if not (-90 <= lat <= 90 and -180 <= lon <= 180) or (abs(lat) < 0.01 and abs(lon) < 0.01):
        return None
    return lat, lon


def num(v, cast=int, default=None):
    try:
        return cast(v)
    except (TypeError, ValueError):
        return default


def parse_directory(text: str, now: float | None = None) -> list[dict]:
    """The file is JavaScript: `var kiwisdr_com = [ {...}, ];` with string values and trailing commas."""
    body = text[text.index("[", text.index("=")):text.rindex("]") + 1]
    entries = json.loads(re.sub(r",(\s*[\]}])", r"\1", body))
    now = now or time.time()
    out: dict[str, dict] = {}
    for e in entries:
        coords = parse_coords(e.get("gps"))
        try:
            u = urlsplit(e.get("url") or "")
            host, port = u.hostname, u.port or (443 if u.scheme == "https" else 80)
        except ValueError:
            continue
        if not coords or not host or u.scheme not in ("http", "https"):
            continue
        lo, _, hi = (e.get("bands") or "0-30000000").partition("-")
        fixes, tdoa_ch = num(e.get("fixes_min"), int, 0), num(e.get("tdoa_ch"), int, -1)
        # -1: GPS timestamps disabled by the operator; 0: no channels for TDoA
        rid = f"{host}:{port}"
        out[rid] = {
            "id": rid, "name": e.get("name") or rid, "url": f"{u.scheme}://{host}:{port}", "host": host, "port": port,
            "lat": coords[0], "lon": coords[1], "country": country_at(*coords), "location": e.get("loc") or "",
            "gps_sync": int(fixes > 0), "gps_fixes_min": fixes, "gps_good": num(e.get("gps_good"), int, 0),
            "tdoa_capable": int(tdoa_ch > 0), "tdoa_channels": tdoa_ch,
            "tdoa_id": re.sub(r"[^0-9A-Za-z\-/]", "", e.get("tdoa_id") or ""),
            "ext_api": num(e.get("ext_api")),
            "freq_min_khz": num(lo, float, 0) / 1000, "freq_max_khz": num(hi, float, 30e6) / 1000,
            "freq_offset_khz": num(e.get("freq_offset"), float, 0.0),
            "users": num(e.get("users"), int, 0), "users_max": num(e.get("users_max"), int, 0),
            "snr": num((e.get("snr") or "").split(",")[-1], float), "antenna": e.get("antenna") or "",
            "available": int(e.get("offline") != "yes" and e.get("status") not in ("offline", "inactive")),
            "updated_at": now,
        }
    return list(out.values())


async def fetch_directory(source: str) -> list[dict]:
    if source.startswith(("http://", "https://")):
        async with httpx.AsyncClient(timeout=60, follow_redirects=True, headers={"User-Agent": USER_AGENT}) as c:
            r = await c.get(source)
            r.raise_for_status()
            text = r.content.decode("utf-8", "replace")
    else:
        text = Path(source).read_text()
    return parse_directory(text)
