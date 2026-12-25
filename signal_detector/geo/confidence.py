"""Classification of a TDoA solution. Deliberately conservative; the score is a heuristic, not a calibrated probability."""
from __future__ import annotations

from ..config import GeoSettings
from .solver import Solution

HIGH, PROBABLE, APPROXIMATE, INSUFFICIENT = "HIGH_CONFIDENCE", "PROBABLE", "APPROXIMATE", "INSUFFICIENT_DATA"


def rssi_consistency(rssi: list[float | None], dist_km: list[float]) -> float | None:
    """Rank correlation between level and proximity: +1 supports the position, -1 contradicts it."""
    pts = [(r, -d) for r, d in zip(rssi, dist_km) if r is not None]
    if len(pts) < 4:
        return None
    s = n = 0
    for i in range(len(pts)):
        for j in range(i):
            a, b = pts[i][0] - pts[j][0], pts[i][1] - pts[j][1]
            s += (a * b > 0) - (a * b < 0)
            n += 1
    return round(s / n, 2)


def classify(sol: Solution, n_rx: int, mean_similarity: float, rssi_cons: float | None, ambiguous: bool,
             continuity: float | None, cfg: GeoSettings) -> tuple[str, float, bool, list[str]]:
    """Returns (status, confidence 0-100, point_reliable, reasons)."""
    reasons: list[str] = []
    sky = sol.sky_receivers > 0
    red = sol.chi2 / sol.dof if sol.dof > 0 else None
    mass = sol.candidates[0].mass

    q_n = {3: 0.6 if sky else 0.75, 4: 0.8, 5: 0.9}.get(n_rx, 1.0)
    q_fit = 0.85 if red is None else 1.0 if red < 2 else 0.6 if red < 4 else 0.25
    score = 100 * q_n * q_fit * mass / (1 + sol.radius_km / 500) * (0.5 + 0.5 * mean_similarity)
    if sky:
        score *= 0.9
        reasons.append("Sky-wave propagation is likely: arrival times include ionospheric delays that are only modelled")
    if rssi_cons is not None:
        score *= 1 + 0.05 * rssi_cons
        if rssi_cons < -0.3:
            reasons.append("Signal strengths do not support this position (weak evidence only)")
    if ambiguous:
        score *= 0.85
        reasons.append("Some arrival times were ambiguous (multipath or periodic signal)")
    if continuity is None:
        reasons.append("Not verified that the sampled signal is the one in the event recording (no comparable recording)")
    elif continuity < 0.35:
        score *= 0.6
        reasons.append("The sampled signal differs from the event recording; it may be another transmission")
    score = round(min(score, 75 if sky else 95), 0)

    if red is not None and red > 6:
        reasons.insert(0, "Measured delays do not fit a single transmitter position")
        return INSUFFICIENT, 0, False, reasons
    if sol.radius_km > cfg.max_uncertainty_km:
        if len(sol.candidates) > 1 and mass < 0.85:
            reasons.insert(0, f"{len(sol.candidates)} separate regions remain possible")
        reasons.insert(0, f"Uncertainty of {sol.radius_km:.0f} km exceeds the limit of {cfg.max_uncertainty_km:.0f} km")
        return INSUFFICIENT, 0, False, reasons

    mismatch = continuity is not None and continuity < 0.35
    status = APPROXIMATE
    if n_rx == 3:
        reasons.append("Only 3 receivers: the solution has no redundancy and cannot be cross-checked")
        if not sky and sol.radius_km <= 100 and mass >= 0.85 and score >= 50 and not mismatch:
            status = PROBABLE
    elif not mismatch and mass >= 0.85 and red is not None and red < 4 and not ambiguous:
        # Sky-wave results are never "high": the ionospheric delay is modelled, not measured.
        if not sky and sol.radius_km <= 100 and score >= 70 and red < 2 and continuity is not None:
            status = HIGH
        elif sol.radius_km <= 300 and score >= 45:
            status = PROBABLE
    return status, score, sol.radius_km <= 300 and mass >= 0.7, reasons
