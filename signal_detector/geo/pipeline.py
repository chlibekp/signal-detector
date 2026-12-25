"""Pure computation: captures in, geolocation result out. Runs in a worker thread; no I/O except the event recording."""
from __future__ import annotations

import datetime as dt
from itertools import combinations
from pathlib import Path

import numpy as np

from ..config import GeoSettings
from ..kiwi.client import IQCapture
from . import dsp
from .confidence import INSUFFICIENT, classify, rssi_consistency
from .geodesy import C_KM_S, describe_area, distance_km, round_coord
from .solver import Solution, solve_reception, solve_tdoa

ALGORITHM = "gcc-phat0.8 / wls-closure / bayes-grid-multihyp v1"


def _region(sol: Solution, kind: str) -> list[dict]:
    return [{"lat": round_coord(c.lat, c.radius_km), "lon": round_coord(c.lon, c.radius_km),
             "radius_km": round(c.radius_km, 1), "weight": round(c.mass, 3), "kind": kind} for c in sol.candidates]


def compute(caps: list[IQCapture], freq_khz: float, mode: str, bandwidth_hz: float | None, detected_at: float,
            recording: Path | None, cfg: GeoSettings) -> dict:
    when = dt.datetime.fromtimestamp(caps[0].started_at if caps else detected_at, dt.timezone.utc)
    _, bw = dsp.mode_band(mode, bandwidth_hz)
    detail = {c.receiver_id: {"id": c.receiver_id, "lat": c.lat, "lon": c.lon, "state": "rejected", "note": "",
                              "rssi_dbm": c.rssi_dbm} for c in caps}
    out: dict = {"status": INSUFFICIENT, "method": "UNAVAILABLE", "algorithm": ALGORITHM, "lat": None, "lon": None,
                 "uncertainty_km": None, "confidence": 0, "point_reliable": 0, "location_name": None, "candidates": [],
                 "heatmap": [], "tdoa": None, "gps_verified": 0, "receiver_ids": [], "receiver_count": 0, "reasons": [],
                 "propagation": {"assumed_ssn": cfg.assumed_ssn, "model": "heuristic climatology", "note": None}}
    reasons = out["reasons"]

    def finish():
        out["receivers"] = list(detail.values())
        out["rssi"] = [{"id": d["id"], "rssi_dbm": round(d["rssi_dbm"], 1), "snr_db": d.get("snr_db")}
                       for d in detail.values() if d["rssi_dbm"] is not None]
        return out

    stations = []
    for c in caps:
        try:
            stations.append(dsp.fit_time(c))
        except dsp.SignalError as e:
            detail[c.receiver_id]["note"] = str(e)
    if len(stations) >= 2:
        stations, off = dsp.drop_non_overlapping(stations)
        for s in off:
            detail[s.cap.receiver_id]["note"] = "recording not simultaneous with the others"
    if len(stations) < 2:
        reasons.append("Fewer than 2 usable GPS-synchronised recordings")
        return finish()
    try:
        grid = dsp.common_grid(stations)
    except dsp.SignalError as e:
        reasons.append(str(e).capitalize())
        return finish()

    prep = [dsp.prepare(x, bw) for x in grid]
    for s, p in zip(stations, prep):
        detail[s.cap.receiver_id].update(snr_db=round(p.snr_db, 1), timing_rms_us=round(s.timing_rms_s * 1e6, 2))
    pairs = []
    for i, j in combinations(range(len(stations)), 2):
        a, b = stations[i].cap, stations[j].cap
        base = float(distance_km(a.lat, a.lon, b.lat, b.lon)) / C_KM_S
        pairs.append(dsp.correlate(prep[i], prep[j], i, j, base, cfg.min_signal_similarity))
    idx, tau, sigma, used, _ = dsp.solve_delays(len(stations), pairs)
    ids = [stations[i].cap.receiver_id for i in idx]
    out["tdoa"] = [{"a": stations[p.i].cap.receiver_id, "b": stations[p.j].cap.receiver_id, "tdoa_us": round(p.tau_s * 1e6, 1),
                    "sigma_us": round(p.sigma_s * 1e6, 1), "peak_z": round(p.z, 1), "similarity": round(p.similarity, 3),
                    "evidence": p.parts, "used": p in used, "note": p.note} for p in pairs]
    for k, s in enumerate(stations):
        d = detail[s.cap.receiver_id]
        if k in idx:
            d["state"] = "matched"
        else:
            mine = [p for p in pairs if k in (p.i, p.j)]
            d["note"] = max(mine, key=lambda p: p.similarity).note or "not connected to the matched group"

    if len(idx) < cfg.min_receivers:
        reasons.append(f"The same transmission was confirmed at only {len(idx)} receiver(s); {cfg.min_receivers} are required"
                       if idx else "No two receivers captured the same transmission")
        if len(idx) >= 2:
            # Reception alone says roughly where from, nothing more. Kept apart from TDoA and never given coordinates.
            m = [stations[i].cap for i in idx]
            with_rssi = cfg.rssi_analysis and len(m) >= 3
            sol = solve_reception([c.lat for c in m], [c.lon for c in m], [c.rssi_dbm for c in m] if with_rssi else None,
                                  freq_khz, when, cfg.assumed_ssn)
            out["method"] = "RSSI" if with_rssi else "PROPAGATION"
            out["candidates"], out["heatmap"] = _region(sol, out["method"].lower()), sol.cells
            reasons.append("The shaded region is a heuristic estimate from reception, not a transmitter location")
        out.update(receiver_ids=ids, receiver_count=len(ids))
        return finish()

    caps_ = [stations[i].cap for i in idx]
    sol = solve_tdoa([c.lat for c in caps_], [c.lon for c in caps_], tau, sigma, freq_khz, when, cfg.assumed_ssn)
    dist = [float(distance_km(sol.lat, sol.lon, c.lat, c.lon)) for c in caps_]
    cons = rssi_consistency([c.rssi_dbm for c in caps_], dist) if cfg.rssi_analysis else None
    cont = None
    if recording:
        best = max(idx, key=lambda i: prep[i].snr_db)
        cont = dsp.compare_with_recording(recording, prep[best].x, mode)
    sims = [p.similarity for p in used]
    status, conf, reliable, why = classify(sol, len(idx), float(np.mean(sims)), cons, any(p.ambiguous for p in used), cont, cfg)
    reasons.extend(why)
    for c, r in zip(caps_, sol.residuals_us):
        detail[c.receiver_id].update(state="used", residual_us=r)
    out.update(
        status=status, method="TDOA", confidence=conf, receiver_ids=ids, receiver_count=len(ids), gps_verified=1,
        candidates=_region(sol, "tdoa"), heatmap=sol.cells, point_reliable=int(reliable and status != INSUFFICIENT))
    out["propagation"].update(
        note="Possible ionospheric reflection" if sol.sky_receivers else "Ground wave", best_hypothesis=sol.best_hypothesis,
        sky_wave_receivers=sol.sky_receivers, chi2=round(sol.chi2, 2), dof=sol.dof,
        rssi_consistency=cons, recording_similarity=None if cont is None else round(cont, 2))
    if status != INSUFFICIENT:
        out.update(lat=round_coord(sol.lat, sol.radius_km), lon=round_coord(sol.lon, sol.radius_km),
                   uncertainty_km=round(sol.radius_km, 1), location_name=describe_area(sol.cells))
    return finish()
