"""Distances, bearings and coarse offline place names."""
from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path

import numpy as np

R_KM = 6371.0088
C_KM_S = 299_792.458
_A, _F = 6378.137, 1 / 298.257223563


def distance_km(lat1, lon1, lat2, lon2):
    """WGS84 distance (Lambert's formula). Broadcasts. Spherical distances are off by up to 0.5 %,
    which is tens of microseconds at HF baselines - as large as the timing error we care about."""
    b1 = np.arctan((1 - _F) * np.tan(np.radians(np.clip(lat1, -89.999, 89.999))))
    b2 = np.arctan((1 - _F) * np.tan(np.radians(np.clip(lat2, -89.999, 89.999))))
    dl = np.radians(np.asarray(lon2) - np.asarray(lon1))
    h = np.sin((b2 - b1) / 2) ** 2 + np.cos(b1) * np.cos(b2) * np.sin(dl / 2) ** 2
    s = 2 * np.arcsin(np.sqrt(np.clip(h, 0, 1)))
    p, q = (b1 + b2) / 2, (b2 - b1) / 2
    ch, sh = np.cos(s / 2) ** 2, np.sin(s / 2) ** 2
    with np.errstate(divide="ignore", invalid="ignore"):
        x = (s - np.sin(s)) * np.sin(p) ** 2 * np.cos(q) ** 2 / ch
        y = (s + np.sin(s)) * np.cos(p) ** 2 * np.sin(q) ** 2 / sh
        d = _A * (s - _F / 2 * (x + y))
    # Lambert degenerates at zero distance and near the antipode
    return np.where((s < 1e-9) | (s > np.pi - 0.02), _A * s, d)


def bearing_deg(lat1, lon1, lat2, lon2) -> float:
    a, b, dl = np.radians(lat1), np.radians(lat2), np.radians(lon2 - lon1)
    return float(np.degrees(np.arctan2(np.sin(dl) * np.cos(b), np.cos(a) * np.sin(b) - np.sin(a) * np.cos(b) * np.cos(dl))) % 360)


def midpoint(lat1, lon1, lat2, lon2):
    a, o, b, p = map(np.radians, (lat1, lon1, lat2, lon2))
    x = np.cos(a) * np.cos(o) + np.cos(b) * np.cos(p)
    y = np.cos(a) * np.sin(o) + np.cos(b) * np.sin(p)
    z = np.sin(a) + np.sin(b)
    return np.degrees(np.arctan2(z, np.hypot(x, y))), np.degrees(np.arctan2(y, x))


def round_coord(v: float, uncertainty_km: float) -> float:
    """Do not print more digits than the uncertainty justifies."""
    return round(v, 3 if uncertainty_km < 1 else 2 if uncertainty_km < 20 else 1 if uncertainty_km < 200 else 0)


@lru_cache(1)
def _countries():
    data = json.loads((Path(__file__).parent.parent / "static/vendor/countries.json").read_text())
    out = []
    for f in data["features"]:
        g = f["geometry"]
        polys = [g["coordinates"]] if g["type"] == "Polygon" else g["coordinates"]
        for p in polys:
            ring = np.array(p[0])
            out.append((f["properties"]["name"], ring, ring.min(0), ring.max(0)))
    return out


def country_at(lat: float, lon: float) -> str | None:
    # rings that cross the date line continue past +-180
    return _country(lat, lon) or _country(lat, lon + (360 if lon < 0 else -360))


def _country(lat: float, lon: float) -> str | None:
    for name, ring, lo, hi in _countries():
        if not (lo[0] <= lon <= hi[0] and lo[1] <= lat <= hi[1]):
            continue
        x, y = ring[:-1, 0], ring[:-1, 1]
        x2, y2 = ring[1:, 0], ring[1:, 1]
        cross = (y > lat) != (y2 > lat)
        with np.errstate(divide="ignore", invalid="ignore"):
            hit = cross & (lon < (x2 - x) * (lat - y) / (y2 - y) + x)
        if hit.sum() % 2:
            return name
    return None


def describe_area(cells: list[list[float]]) -> str:
    """Name the countries carrying most of the probability mass. cells: [lat, lon, size, p]."""
    mass: dict[str, float] = {}
    for lat, lon, _, p in sorted(cells, key=lambda c: -c[3])[:300]:
        k = country_at(lat, lon) or "open water"
        mass[k] = mass.get(k, 0) + p
    total = sum(mass.values()) or 1
    names = [k for k, v in sorted(mass.items(), key=lambda kv: -kv[1]) if v / total >= 0.08]
    return " / ".join(names[:3]) + (f" (+{len(names) - 3} more)" if len(names) > 3 else "")
