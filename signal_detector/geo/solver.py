"""Bayesian grid solver.

Instead of intersecting hyperbolas to one point, every position on Earth gets a likelihood, marginalised over a set of
propagation hypotheses. The result is a probability map; estimate, uncertainty and alternatives are read off that map,
so an ill-posed geometry shows up as a large or split region rather than as a falsely precise point.
"""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field

import numpy as np

from .geodesy import distance_km
from .propagation import hypotheses, path_model

LEVELS = (1.0, 0.25, 0.0625, 0.015625)  # cell size in degrees
MAX_CELLS = 250_000
KM_PER_DEG = 111.2
# Mild prior: distant transmitters are less likely to be heard at all receivers. Without it, delays also focus at the antipode
# and produce compact but absurd solutions. (Exponent of 1 / (1 + (mean distance / 1500 km)^2).)
AUDIBILITY = 1.0


@dataclass
class Candidate:
    lat: float
    lon: float
    radius_km: float
    mass: float


@dataclass
class Solution:
    lat: float
    lon: float
    radius_km: float              # holds 90 % of ALL probability mass around (lat, lon)
    candidates: list[Candidate]   # separate 90 % regions, strongest first
    cells: list[list[float]]      # [lat, lon, size_deg, p], thinned for display
    chi2: float = 0.0
    dof: int = 0
    residuals_us: list[float] = field(default_factory=list)
    sky_receivers: int = 0
    best_hypothesis: str = ""


def _coarse() -> tuple[np.ndarray, np.ndarray]:
    la, lo = np.meshgrid(np.arange(-89.5, 90), np.arange(-179.5, 180), indexing="ij")
    return la.ravel(), lo.ravel()


def _subdivide(lat, lon, size, new):
    k = round(size / new)
    o = (np.arange(k) - (k - 1) / 2) * new
    oy, ox = np.meshgrid(o, o, indexing="ij")
    return (lat[:, None] + oy.ravel()).ravel(), (lon[:, None] + ox.ravel()).ravel()


def _refine(loglik, keep: float) -> tuple[np.ndarray, np.ndarray, np.ndarray, float]:
    lat, lon = _coarse()
    size = LEVELS[0]
    ll = loglik(lat, lon, size)
    for new in LEVELS[1:]:
        m = ll > ll.max() - keep
        if m.sum() * round(size / new) ** 2 > MAX_CELLS:
            break
        lat, lon = _subdivide(lat[m], lon[m], size, new)
        size = new
        ll = np.concatenate([loglik(a, b, size) for a, b in
                             zip(np.array_split(lat, len(lat) // 50_000 + 1), np.array_split(lon, len(lat) // 50_000 + 1))])
    return lat, lon, ll, size


def _wquantile(d, p, q):
    o = np.argsort(d)
    c = np.cumsum(p[o])
    return float(d[o][min(np.searchsorted(c, q * c[-1]), len(d) - 1)])


def _aggregate(lat, lon, p, size, factor):
    s = size * factor
    key = np.stack([np.floor((lat + 90) / s), np.floor((lon + 180) / s)], 1).astype(int)
    u, inv = np.unique(key, axis=0, return_inverse=True)
    return u, np.bincount(inv.ravel(), p), inv.ravel(), s


def summarise(lat, lon, logp, size, max_cells: int = 1500) -> Solution:
    p = np.exp(logp - logp.max()) * np.cos(np.radians(lat))
    p /= p.sum()
    o = np.argsort(-p)
    inside = o[:np.searchsorted(np.cumsum(p[o]), 0.9) + 1]
    la, lo, q = lat[inside], lon[inside], p[inside]

    factor = 1
    while True:
        keys, mass, inv, s = _aggregate(la, lo, q, size, factor)
        if len(keys) <= max_cells:
            break
        factor *= 2
    # connected regions on the display grid (8-neighbourhood, wrapping at the date line)
    index = {tuple(k): i for i, k in enumerate(keys)}
    label, n_lon, regions = -np.ones(len(keys), int), round(360 / s), 0
    for start in range(len(keys)):
        if label[start] >= 0:
            continue
        label[start], todo = regions, [start]
        while todo:
            y, x = keys[todo.pop()]
            for dy in (-1, 0, 1):
                for dx in (-1, 0, 1):
                    j = index.get((y + dy, (x + dx) % n_lon))
                    if j is not None and label[j] < 0:
                        label[j] = regions
                        todo.append(j)
        regions += 1

    cands = []
    for r in range(regions):
        m = label[inv] == r
        a, b, w = la[m], lo[m], q[m]
        x, y, z = (np.average(v, weights=w) for v in (np.cos(np.radians(a)) * np.cos(np.radians(b)),
                                                      np.cos(np.radians(a)) * np.sin(np.radians(b)), np.sin(np.radians(a))))
        clat, clon = np.degrees(np.arctan2(z, np.hypot(x, y))), np.degrees(np.arctan2(y, x))
        # the mean of a crescent lies outside it; fall back to its most probable cell
        if distance_km(clat, clon, a, b).min() > size * KM_PER_DEG:
            clat, clon = a[np.argmax(w)], b[np.argmax(w)]
        rad = max(_wquantile(distance_km(clat, clon, a, b), w, 0.9), size * KM_PER_DEG / 2)
        cands.append(Candidate(float(clat), float(clon), rad, float(w.sum() / 0.9)))
    cands.sort(key=lambda c: -c.mass)
    total = sum(c.mass for c in cands)
    for c in cands:
        c.mass /= total
    best = cands[0]
    radius = max(_wquantile(distance_km(best.lat, best.lon, lat, lon), p, 0.9), size * KM_PER_DEG / 2)
    cells = [[round(float((k[0] + .5) * s - 90), 4), round(float((k[1] + .5) * s - 180), 4), s, float(m)] for k, m in zip(keys, mass)]
    return Solution(best.lat, best.lon, radius, cands[:8], cells)


def solve_tdoa(rx_lat, rx_lon, tau, sigma, freq_khz: float, when: dt.datetime, ssn: float) -> Solution:
    rx_lat, rx_lon, tau, sigma = (np.asarray(v, float) for v in (rx_lat, rx_lon, tau, sigma))
    hyps = hypotheses(freq_khz)
    n = len(tau)

    def terms(lat, lon, hyp, inflate):
        d = distance_km(lat[:, None], lon[:, None], rx_lat, rx_lon)
        delay, sp, feas, sky = path_model(d, lat[:, None], lon[:, None], rx_lat, rx_lon, freq_khz, when, ssn, hyp)
        var = sigma**2 + sp**2 + inflate**2
        e = tau - delay
        t0 = (e / var).sum(1, keepdims=True) / (1 / var).sum(1, keepdims=True)
        prior = -AUDIBILITY * np.log1p((d.mean(1) / 1500) ** 2)
        return e - t0, var, feas, sky, prior

    def loglik(lat, lon, size):
        inflate = 0.5 * size * KM_PER_DEG / 299_792.458
        parts = []
        for h in hyps:
            e, var, feas, _, prior = terms(lat, lon, h, inflate)
            # emission time t0 is profiled out with a flat prior
            parts.append(np.log(h.weight) - 0.5 * (e**2 / var).sum(1) - 0.5 * np.log(var).sum(1)
                         - 0.5 * np.log((1 / var).sum(1)) + np.log(feas).sum(1) + prior)
        return np.logaddexp.reduce(parts, axis=0)

    lat, lon, ll, size = _refine(loglik, keep=12)
    sol = summarise(lat, lon, ll, size)

    # goodness of fit at the best-fitting cell
    k = np.array([np.argmax(ll)])
    fits = []
    for h in hyps:
        e, var, feas, sky, _ = terms(lat[k], lon[k], h, 0)
        fits.append((float((e**2 / var).sum() - 2 * np.log(feas).sum()), float((e**2 / var).sum()), e[0], int(sky.sum()), h))
    _, chi2, e, sky, h = min(fits, key=lambda f: f[0])
    sol.chi2, sol.dof = chi2, n - 3
    sol.residuals_us = [round(float(v) * 1e6, 1) for v in e]
    sol.sky_receivers = sky
    sol.best_hypothesis = "ground wave only" if sky == 0 else f"{h.layer}-layer reflection near {h.height_km:.0f} km"
    return sol


def solve_reception(rx_lat, rx_lon, rssi, freq_khz: float, when: dt.datetime, ssn: float) -> Solution:
    """Very coarse region from reception alone. With `rssi`, relative levels are added using a generic path-loss law with
    12 dB scatter (unknown antennas, fading). Never precise enough to be a transmitter location."""
    rx_lat, rx_lon = np.asarray(rx_lat, float), np.asarray(rx_lon, float)
    hyps = [h for h in hypotheses(freq_khz) if h.ground_scale > 1]

    def loglik(lat, lon, _):
        d = distance_km(lat[:, None], lon[:, None], rx_lat, rx_lon)
        feas = sum(h.weight * path_model(d, lat[:, None], lon[:, None], rx_lat, rx_lon, freq_khz, when, ssn, h)[2] for h in hyps)
        ll = np.log(feas / sum(h.weight for h in hyps)).sum(1)
        if rssi is not None:
            e = np.asarray(rssi, float) + 30 * np.log10(np.maximum(d, 50))
            ll = ll - 0.5 * ((e - e.mean(1, keepdims=True)) ** 2).sum(1) / 12**2
        return ll

    lat, lon = _coarse()
    return summarise(lat, lon, loglik(lat, lon, 1.0), 1.0)
