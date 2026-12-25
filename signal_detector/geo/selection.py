"""Choosing which receivers to ask."""
from __future__ import annotations

import time

from ..config import GeoSettings
from .geodesy import bearing_deg, distance_km


def exclusion(rx: dict, freq_khz: float, cfg: GeoSettings, now: float) -> str | None:
    if not rx["available"]:
        return "offline"
    if rx["url"].startswith("https:"):
        return "HTTPS receivers are not supported for sampling"
    if rx["ext_api"] is None or rx["ext_api"] <= 0:
        return "operator does not allow non-browser clients"
    if not rx["tdoa_capable"]:
        return "TDoA or GPS timestamps disabled by the operator"
    if (rx["gps_fixes_min"] or 0) < cfg.min_gps_fixes_per_min:
        return "insufficient GPS quality"
    if rx["freq_offset_khz"]:
        return "uses a frequency converter"
    if not rx["freq_min_khz"] + 5 <= freq_khz <= rx["freq_max_khz"] - 5:
        return "frequency not covered"
    if rx["last_contact"] and now - rx["last_contact"] < cfg.receiver_cooldown_s:
        return "contacted recently (cooldown)"
    return None


def select(receivers: list[dict], freq_khz: float, origin: tuple[float, float] | None, origin_id: str | None,
           cfg: GeoSettings, count: int, exclude: set[str] = frozenset(), chosen: list[dict] = ()) -> list[dict]:
    """Greedy pick balancing distance from the detection, spacing, azimuth spread and receiver quality."""
    now = time.time()
    pool = []
    for r in receivers:
        if r["id"] in exclude or exclusion(r, freq_khz, cfg, now):
            continue
        d = float(distance_km(*origin, r["lat"], r["lon"])) if origin else 0.0
        if d <= cfg.max_receiver_distance_km:
            free = (r["users_max"] or 0) > (r["users"] or 0)
            q = (0.5 * min((r["gps_fixes_min"] or 0) / 20, 1) + 0.5 * min(max((r["snr"] or 10) - 10, 0) / 30, 1)
                 + (0.4 if free else 0) - 0.8 * d / cfg.max_receiver_distance_km + (3 if r["id"] == origin_id else 0))
            pool.append((r, q))
    picked: list[dict] = []
    have = list(chosen)
    while pool and len(picked) < count:
        def gain(item):
            r, q = item
            if not have:
                return q
            sep = min(float(distance_km(r["lat"], r["lon"], h["lat"], h["lon"])) for h in have)
            if sep < cfg.min_receiver_separation_km:
                return -1e9
            g = q + 1.2 * min(sep / 600, 1)
            if len(have) >= 2:
                clat, clon = origin or (sum(h["lat"] for h in have) / len(have), sum(h["lon"] for h in have) / len(have))
                b = bearing_deg(clat, clon, r["lat"], r["lon"])
                gap = min(abs((b - bearing_deg(clat, clon, h["lat"], h["lon"]) + 180) % 360 - 180)
                          for h in have if h["id"] != origin_id) if any(h["id"] != origin_id for h in have) else 180
                g += min(gap / 90, 1)
            return g
        best = max(pool, key=gain)
        if gain(best) < -1e8:
            break
        picked.append(best[0])
        have.append(best[0])
        pool.remove(best)
    return picked


def manual_plan(receivers: list[dict], freq_khz: float, center_khz: float, bw_hz: float) -> dict | None:
    """Pre-filled link to the KiwiSDR TDoA extension. Its documented URL parameters are used; `submit:` is deliberately
    left out so that a person reviews and starts the run."""
    rs = receivers[:6]
    if len(rs) < 2:
        return None
    lat, lon = sum(r["lat"] for r in rs) / len(rs), sum(r["lon"] for r in rs) / len(rs)
    ids = []
    for i, r in enumerate(rs):
        ident = "".join(c for c in (r["tdoa_id"] or "") if c.isalnum()) or f"RX{i + 1}"
        ids.append(f"url:{ident}:{r['host']}:{r['port']}")
    url = (f"{rs[0]['url']}/?f={center_khz:.2f}iqz8&pbw={max(bw_hz, 300):.0f}"
           f"&ext=tdoa,lat:{lat:.2f},lon:{lon:.2f},z:4,{','.join(ids)}")
    return {"url": url, "frequency_khz": freq_khz, "center_khz": round(center_khz, 3), "bandwidth_hz": bw_hz,
            "receivers": [{"id": r["id"], "name": r["name"], "url": r["url"], "lat": r["lat"], "lon": r["lon"]} for r in rs],
            "steps": ["Open the link. The KiwiSDR TDoA extension loads with these receivers filled in.",
                      "Check that the signal is audible and centred in the passband; remove receivers that show an error.",
                      "Zoom the extension's map to the region of interest and press Submit.",
                      "Judge the heat map, not only the marked point, then enter position and uncertainty here."]}
