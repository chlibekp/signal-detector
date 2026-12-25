"""Heuristic HF propagation model.

This is a rough climatological model (Chapman-layer E, solar-zenith-driven F2, Breit-Tuve virtual heights),
NOT a VOACAP replacement. It serves two purposes: predict group delays for a set of plausible reflection heights,
and down-weight positions from which reception would be implausible. It never hard-excludes a position.
"""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass

import numpy as np

from .geodesy import C_KM_S, R_KM, midpoint

FEAS_FLOOR = 0.1  # the model is too crude to rule anything out entirely


@dataclass(frozen=True)
class Hypothesis:
    layer: str          # "E", "F" or "-" (ground wave only)
    height_km: float
    ground_scale: float  # multiplies the nominal ground-wave range
    weight: float


def hypotheses(freq_khz: float) -> list[Hypothesis]:
    if freq_khz < 150:  # VLF/LF: treated as ground wave
        return [Hypothesis("-", 0, 3, 1)]
    out = [Hypothesis(layer, h, g, w / 2)
           for layer, h, w in (("E", 110, .2), ("F", 250, .25), ("F", 320, .35), ("F", 400, .2)) for g in (0.7, 1.6)]
    if freq_khz < 3000:
        out.append(Hypothesis("-", 0, 3, 0.3))
    return out


def ground_range_km(freq_khz: float) -> float:
    """Typical ground-wave range for a moderately strong transmitter over mixed terrain."""
    f = np.log10([10, 100, 500, 1000, 2000, 5000, 10000, 30000])
    r = [3000, 1500, 500, 300, 200, 120, 70, 40]
    return float(np.interp(np.log10(max(freq_khz, 10)), f, r))


def cos_zenith(lat, lon, when: dt.datetime):
    n = when.timetuple().tm_yday
    decl = np.radians(-23.44) * np.cos(2 * np.pi * (n + 10) / 365.25)
    hour = when.hour + when.minute / 60
    ha = np.radians(15 * (hour - 12) + np.asarray(lon))
    la = np.radians(lat)
    return np.sin(la) * np.sin(decl) + np.cos(la) * np.cos(decl) * np.cos(ha)


def hop_count(d_km, height_km):
    theta = np.arccos(R_KM / (R_KM + height_km))
    dmax = 0.85 * 2 * R_KM * theta  # needs a few degrees of elevation
    return np.maximum(1, np.ceil(d_km / dmax))


def sky_leg(d_km, height_km, hops):
    """Slant length of one leg and sec(incidence angle) at the layer."""
    half = d_km / hops / (2 * R_KM)
    s = np.sqrt(R_KM**2 + (R_KM + height_km) ** 2 - 2 * R_KM * (R_KM + height_km) * np.cos(half))
    sin_phi = np.clip(R_KM * np.sin(half) / s, 0, 0.9999)
    return s, 1 / np.sqrt(1 - sin_phi**2)


def sky_path_km(d_km, height_km, hops):
    return 2 * hops * sky_leg(d_km, height_km, hops)[0]


def _sigmoid(x):
    return 1 / (1 + np.exp(-np.clip(x, -40, 40)))


def path_model(d_km, lat_tx, lon_tx, lat_rx, lon_rx, freq_khz: float, when: dt.datetime, ssn: float, hyp: Hypothesis):
    """Returns (delay_s, sigma_s, feasibility, is_sky) for one receiver and many transmitter positions."""
    d_km = np.asarray(d_km, float)
    g_range = ground_range_km(freq_khz) * hyp.ground_scale
    g_delay = d_km / C_KM_S
    g_sigma = 15e-6 + 2e-8 * d_km
    if hyp.layer == "-":
        return g_delay, g_sigma, FEAS_FLOOR + (1 - FEAS_FLOOR) * _sigmoid((g_range - d_km) / (0.1 * g_range)), np.zeros(d_km.shape, bool)

    hops = hop_count(d_km, hyp.height_km)
    leg, sec = sky_leg(d_km, hyp.height_km, hops)
    s_delay = 2 * hops * leg / C_KM_S
    s_sigma = 100e-6 * np.sqrt(hops)  # tilts, travelling disturbances, mode ambiguity

    cz = cos_zenith(*midpoint(lat_tx, lon_tx, lat_rx, lon_rx), when)
    day = np.clip(cz, 0, 1)
    if hyp.layer == "E":
        fo = np.maximum(0.5, 0.9 * ((180 + 1.44 * ssn) * day) ** 0.25)
    else:
        night_fo, day_fo = 3 + 0.015 * ssn, 6 + 0.04 * ssn
        fo = night_fo + (day_fo - night_fo) * np.sqrt(np.clip((cz + 0.1) / 1.1, 0, 1))
    f = freq_khz / 1000
    open_ = _sigmoid(np.log(fo * sec / f) / 0.2)
    absorption = hops * 677.2 * sec * (1 + 0.0037 * ssn) * np.where(cz > 0, day, 0) ** 1.3 / ((f + 1.2) ** 1.98 + 10.2)
    feas = FEAS_FLOOR + (1 - FEAS_FLOOR) * open_ * _sigmoid((60 - absorption) / 10)

    ground = d_km < g_range
    return (np.where(ground, g_delay, s_delay), np.where(ground, g_sigma, s_sigma), np.where(ground, 1.0, feas), ~ground)
