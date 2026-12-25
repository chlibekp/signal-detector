import datetime as dt

import numpy as np
import pytest

from signal_detector.config import GeoSettings
from signal_detector.geo import propagation as prop
from signal_detector.geo.confidence import APPROXIMATE, HIGH, INSUFFICIENT, PROBABLE, classify
from signal_detector.geo.geodesy import C_KM_S, country_at, distance_km, round_coord
from signal_detector.geo.solver import solve_reception, solve_tdoa

NOON = dt.datetime(2026, 3, 20, 12, tzinfo=dt.timezone.utc)
RX = np.array([[50.08, 14.44], [53.55, 10.0], [48.21, 16.37], [52.23, 21.01], [47.37, 8.54], [55.68, 12.57]])
TX = (51.2, 12.3)


def delays(tx, rx, height=None):
    d = distance_km(tx[0], tx[1], rx[:, 0], rx[:, 1])
    return (d if height is None else prop.sky_path_km(d, height, 1)) / C_KM_S


def test_geodesy():
    assert float(distance_km(50.0755, 14.4378, 52.52, 13.405)) == pytest.approx(280.5, abs=1)  # Prague-Berlin
    assert float(distance_km(0, 0, 0, 90)) == pytest.approx(10018.75, abs=1)
    assert float(distance_km(10, 20, 10, 20)) == 0
    assert country_at(50.08, 14.44) == "Czechia" and country_at(45, -30) is None
    assert round_coord(50.07554, 120) == 50.1 and round_coord(50.07554, 500) == 50


def test_ground_wave_recovers_position():
    s = solve_tdoa(RX[:, 0], RX[:, 1], delays(TX, RX), np.full(6, 2e-5), 300, NOON, 100)
    assert float(distance_km(s.lat, s.lon, *TX)) < 15 and s.radius_km < 40 and s.sky_receivers == 0


@pytest.mark.parametrize("height", [240, 290, 350])
def test_sky_wave_truth_inside_uncertainty(height):
    s = solve_tdoa(RX[:, 0], RX[:, 1], delays(TX, RX, height), np.full(6, 5e-5), 7000, NOON, 100)
    err = float(distance_km(s.lat, s.lon, *TX))
    assert err < s.radius_km * 1.5 and s.radius_km > 15


def test_uncertainty_calibration():
    """90 % radii must hold the truth most of the time, for random transmitters and layer heights."""
    rng, hits = np.random.default_rng(3), 0
    for _ in range(12):
        tx = (rng.uniform(47, 55), rng.uniform(8, 20))
        t = delays(tx, RX, rng.uniform(230, 380)) + rng.normal(0, 8e-5, 6)
        s = solve_tdoa(RX[:, 0], RX[:, 1], t, np.full(6, 3e-5), 6000, NOON, 100)
        hits += float(distance_km(s.lat, s.lon, *tx)) <= s.radius_km
    assert hits >= 9


def test_poor_geometry_is_not_precise():
    """Transmitter 6000 km away from a compact cluster: only a direction is observable."""
    s = solve_tdoa(RX[:4, 0], RX[:4, 1], delays((15, 75), RX[:4], 300), np.full(4, 8e-5), 12000, NOON, 100)
    status, conf, reliable, _ = classify(s, 4, 0.9, None, False, 0.9, GeoSettings())
    assert s.radius_km > 300 and not reliable and status in (APPROXIMATE, INSUFFICIENT)


def test_no_compact_solution_at_the_antipode():
    """Delays also focus opposite the transmitter; that must never be reported."""
    rng = np.random.default_rng(11)
    for h in (250, 340):
        t = delays(TX, RX[:4], h) + rng.normal(0, 1e-4, 4)
        s = solve_tdoa(RX[:4, 0], RX[:4, 1], t, np.full(4, 4e-5), 4600, NOON, 100)
        assert float(distance_km(s.lat, s.lon, *TX)) < 3000


def test_inconsistent_delays_are_rejected():
    t = delays(TX, RX)
    t[1] += 1.5e-3
    t[3] -= 1.5e-3
    s = solve_tdoa(RX[:, 0], RX[:, 1], t, np.full(6, 2e-5), 300, NOON, 100)
    assert classify(s, 6, 0.9, None, False, 0.9, GeoSettings())[0] == INSUFFICIENT


def test_classification_caps():
    s = solve_tdoa(RX[:3, 0], RX[:3, 1], delays(TX, RX[:3]), np.full(3, 2e-5), 300, NOON, 100)
    assert classify(s, 3, 0.95, None, False, 0.9, GeoSettings())[0] in (PROBABLE, APPROXIMATE, INSUFFICIENT)
    s = solve_tdoa(RX[:, 0], RX[:, 1], delays(TX, RX), np.full(6, 2e-5), 300, NOON, 100)
    assert classify(s, 6, 0.95, None, False, 0.9, GeoSettings())[0] == HIGH
    assert classify(s, 6, 0.95, None, False, 0.1, GeoSettings())[0] == APPROXIMATE   # not the recorded signal
    assert classify(s, 6, 0.95, None, False, None, GeoSettings())[0] == PROBABLE     # unverified


def test_reception_only_is_broad():
    s = solve_reception(RX[:4, 0], RX[:4, 1], [-70, -75, -80, -82], 7000, NOON, 100)
    assert s.radius_km > 300
