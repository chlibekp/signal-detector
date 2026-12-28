import asyncio
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import numpy as np
import pytest
from fastapi.testclient import TestClient

from signal_detector.app import create_app
from signal_detector.config import AppConfig, GeoSettings
from signal_detector.discord import Discord
from signal_detector.geo.geodesy import distance_km
from signal_detector.kiwi.client import IQCapture, KiwiError, check_status, fetch_status, resolve
from signal_detector.kiwi.directory import parse_directory
from tools.simulate import FS, Rx, SimNetwork, speech_like

TX = (51.2, 12.3)


def stations(n=6, **kw):
    pts = [("Prague", 50.08, 14.44), ("Hamburg", 53.55, 10.0), ("Vienna", 48.21, 16.37), ("Warsaw", 52.23, 21.01),
           ("Zurich", 47.37, 8.54), ("Copenhagen", 55.68, 12.57)]
    return [Rx(*p, **kw) for p in pts[:n]]


class Harness:
    def __init__(self, tmp, net, **settings):
        self.tmp, self.net, self.discord_calls = tmp, net, []

        def webhook(req: httpx.Request):
            self.discord_calls.append((req.method, req.url.path, json.loads(req.content)))
            return httpx.Response(200, json={"id": "777"})
        self.cfg = AppConfig(data_dir=tmp / "data", directory_url=str(tmp / "dir.js"), discord_webhook_url="https://discord.test/hook",
                             api_token="", allow_private_receivers=True, public_base_url="http://dash.test", simulation=False)
        (tmp / "dir.js").write_text("var kiwisdr_com = [];")
        self.app = create_app(self.cfg, Discord(self.cfg, httpx.MockTransport(webhook)))
        self.app.state.db.save_geo_settings(GeoSettings(sample_seconds=12, tdoa_timeout_s=30, max_processing_time_s=60, **settings))

    def __enter__(self):
        self.client = TestClient(self.app).__enter__()
        self.client.portal.call(self.net.start)
        self.app.state.db.replace_directory(parse_directory(self.net.directory_js()))
        return self

    def __exit__(self, *a):
        self.client.portal.call(self.net.stop)
        self.client.__exit__(*a)

    def fire(self, freq=300, record=True, **data):
        self.net.usb_recording(self.tmp / "r.wav")
        origin = f"127.0.0.1:{self.net.receivers[0].port}"
        t = time.time()
        r = self.client.post("/api/events", data={"frequency_khz": freq, "mode": "usb", "receiver_id": origin, **data},
                             files={"recording": (self.tmp / "r.wav").open("rb")} if record else None)
        assert r.status_code == 201, r.text
        self.post_time = time.time() - t
        return r.json()

    def wait(self, event_id):
        for _ in range(600):
            g = self.client.get(f"/api/events/{event_id}").json()["geolocations"]
            if g and g[0]["calculation_status"] in ("complete", "failed"):
                time.sleep(0.2)
                return g[0]
            time.sleep(0.1)
        raise AssertionError("geolocation did not finish")


def test_ground_wave_end_to_end(tmp_path):
    with Harness(tmp_path, SimNetwork(TX, stations())) as h:
        e = h.fire()
        # the recording is available at once, regardless of geolocation
        assert h.post_time < 2
        assert h.client.get(f"/api/events/{e['id']}/recording").content[:4] == b"RIFF"
        g = h.wait(e["id"])
        print({k: v for k, v in g.items() if k != "heatmap"})
        assert g["method"] == "TDOA" and g["status"] in ("HIGH_CONFIDENCE", "PROBABLE"), g["reasons"]
        assert g["receiver_count"] == 6 and g["gps_verified"]
        assert float(distance_km(g["lat"], g["lon"], *TX)) < max(g["uncertainty_km"], 15)
        assert g["propagation"]["recording_similarity"] > 0.5
        # Discord: event first, then an update of the same message that calls it an estimate
        assert [c[0] for c in h.discord_calls] == ["POST", "PATCH"] and h.discord_calls[1][1].endswith("/messages/777")
        assert "not a confirmed" in json.dumps(h.discord_calls[1][2]) and "http://dash.test/events/1" in json.dumps(h.discord_calls[1][2])
        # recompute keeps history and reproduces the result from the stored IQ
        assert h.client.post(f"/api/events/{e['id']}/geolocate?recompute=true").status_code == 202
        g2 = h.wait(e["id"])
        assert g2["id"] != g["id"] and g2["status"] == g["status"] and g2["lat"] == g["lat"]
        assert len(h.client.get(f"/api/events/{e['id']}").json()["geolocations"]) == 2
        assert h.app.state.db.receivers()[0]["last_successful_measurement"]


def test_sky_wave_end_to_end(tmp_path):
    with Harness(tmp_path, SimNetwork(TX, stations(), sky_height_km=290, second_path=0.4)) as h:
        g = h.wait(h.fire(5000)["id"])
        print({k: v for k, v in g.items() if k != "heatmap"})
        assert g["method"] == "TDOA" and g["propagation"]["sky_wave_receivers"] > 0
        assert g["status"] != "HIGH_CONFIDENCE" and g["confidence"] <= 75
        if g["lat"] is not None:
            assert float(distance_km(g["lat"], g["lon"], *TX)) < g["uncertainty_km"] * 1.5
            assert any("Sky-wave" in r for r in g["reasons"])


def test_different_signals_are_not_matched(tmp_path):
    rx = stations()
    for r in rx[2:]:
        r.other_signal = True   # same kind of audio, other content
    rx[3].hears = rx[4].hears = rx[5].hears = False
    with Harness(tmp_path, SimNetwork(TX, rx)) as h:
        g = h.wait(h.fire()["id"])
        assert g["status"] == "INSUFFICIENT_DATA" and g["lat"] is None and g["method"] != "TDOA"
        assert set(g["receiver_ids"]) <= {f"127.0.0.1:{r.port}" for r in rx[:2]}
        assert g["manual_plan"]["url"].count("url:") >= 2 and "submit" not in g["manual_plan"]["url"]
        text = json.dumps(h.discord_calls[-1][2])
        assert "could not be determined" in text and "openstreetmap" not in text


def test_noise_only(tmp_path):
    with Harness(tmp_path, SimNetwork(TX, stations(hears=False))) as h:
        g = h.wait(h.fire()["id"])
        assert g["status"] == "INSUFFICIENT_DATA" and g["method"] == "UNAVAILABLE" and not g["candidates"] and g["lat"] is None


def test_carrier_has_no_timing(tmp_path):
    n = len(speech_like(1))
    with Harness(tmp_path, SimNetwork(TX, stations(), signal=np.exp(2j * np.pi * 400 * np.arange(n) / FS))) as h:
        g = h.wait(h.fire(record=False)["id"])
        assert g["lat"] is None, g


def test_operator_limits_are_respected(tmp_path):
    rx = stations()
    rx[0].status = {"ext_api": "0"}
    rx[1].status = {"tdoa_ch": "-1"}
    rx[2].status = {"tdoa_ch": "0"}
    rx[3].status = {"fixes_min": "0"}
    with Harness(tmp_path, SimNetwork(TX, rx)) as h:
        g = h.wait(h.fire()["id"])
        assert h.net.connections == [] and g["status"] == "INSUFFICIENT_DATA" and g["lat"] is None


def test_live_status_overrides_directory(tmp_path):
    with Harness(tmp_path, SimNetwork(TX, stations())) as h:
        h.net.receivers[5].status = {"users": "8"}
        h.net.receivers[4].status = {"auth": "password"}
        g = h.wait(h.fire()["id"])
        assert not {"Copenhagen", "Zurich"} & set(h.net.connections)
        notes = " ".join(r["note"] for r in g["receivers"])
        assert "all channels in use" in notes and "password" in notes


def test_stale_gps_rejected(tmp_path):
    rx = stations()
    rx[5].gps_age = 255
    with Harness(tmp_path, SimNetwork(TX, rx)) as h:
        g = h.wait(h.fire()["id"])
        assert f"127.0.0.1:{rx[5].port}" not in g["receiver_ids"] and g["receiver_count"] == 5


def test_old_event_is_not_sampled(tmp_path):
    with Harness(tmp_path, SimNetwork(TX, stations())) as h:
        g = h.wait(h.fire(detected_at=time.time() - 4000)["id"])
        assert g["method"] == "UNAVAILABLE" and h.net.connections == []


def test_manual_result_settings_and_auth(tmp_path):
    with Harness(tmp_path, SimNetwork(TX, stations(hears=False)), auto_geolocation=False) as h:
        e = h.fire()
        assert e["geolocation_id"] is None
        c = h.client
        c.post(f"/api/events/{e['id']}/geolocate")
        g = h.wait(e["id"])
        r = c.post(f"/api/geolocations/{g['id']}/manual-result", json={"lat": 50.123, "lon": 14.456, "uncertainty_km": 120})
        assert r.json()["method"] == "TDOA_MANUAL" and r.json()["status"] == "APPROXIMATE" and r.json()["lat"] == 50.1
        assert c.post(f"/api/geolocations/{g['id']}/manual-result", json={"lat": 50, "lon": 14}).status_code == 422
        s = c.get("/api/settings/geolocation").json()["values"]
        assert c.put("/api/settings/geolocation", json={**s, "min_receivers": 2}).status_code == 422
        assert c.put("/api/settings/geolocation", json={**s, "min_receivers": 5, "preferred_receivers": 4}).status_code == 422
        assert c.put("/api/settings/geolocation", json={**s, "min_receivers": 4}).status_code == 200
        assert c.post("/api/events", data={"frequency_khz": 100}, files={"recording": b"not a wav"}).status_code == 422
        assert c.post("/api/events", data={"frequency_khz": "nan"}).status_code == 422
        h.cfg.api_token = "secret"
        assert c.post("/api/events", data={"frequency_khz": 100}).status_code == 401
        assert c.put("/api/monitors", json={"receiver_id": "x", "frequency_khz": 100}, headers={"Authorization": "Bearer secret"}).status_code == 200
        with c.websocket_connect("/ws") as ws:
            c.put("/api/monitors", json={"receiver_id": "x", "frequency_khz": 100}, headers={"Authorization": "Bearer secret"})
            assert ws.receive_json()["type"] == "monitor"


def test_client_rules(tmp_path):
    import asyncio
    with pytest.raises(KiwiError, match="non-public"):
        asyncio.run(resolve("127.0.0.1", 8073, False))
    base = {"offline": "no", "ext_api": "4", "tdoa_ch": "4", "fixes_min": "9", "users": "0", "users_max": "8", "gps": "(50.0, 14.0)"}
    rx = {"lat": 50.0, "lon": 14.0}
    assert check_status(base, rx, 1)["lat"] == 50
    for bad in ({"ext_api": "0"}, {"tdoa_ch": "-1"}, {"fixes_min": "0"}, {"users": "8"}, {"gps": "(10.0, 14.0)"}, {"auth": "password"}):
        with pytest.raises(KiwiError):
            check_status({**base, **bad}, rx, 1)
    n = 512 * 12
    cap = IQCapture("a:1", 1, 2, 100, 12000, np.array([[604799.5 + i * .04, 3] for i in range(12)]), np.full(12, 512), np.arange(12),
                    (np.arange(n) - 5j).astype(np.complex64), -80.0)
    cap.save_wav(tmp_path / "x.wav")
    back = IQCapture.load_wav(tmp_path / "x.wav")
    assert np.array_equal(back.iq, cap.iq) and np.allclose(back.gps, cap.gps, atol=1e-8)


def test_directory_parsing():
    js = """// c
var kiwisdr_com = [
 {"url":"http://a.example:8073","name":"A","gps":"(50.1, 14.4)","fixes_min":"3","tdoa_ch":"-1","ext_api":"0","snr":"45,39","bands":"10000-30000000","offline":"no",},
 {"url":"http://b.example:8073","gps":"(0, 0)"},
 {"url":"javascript:alert(1)","gps":"(1, 2)"},
];"""
    (r,) = parse_directory(js)
    assert r["id"] == "a.example:8073" and r["country"] == "Czechia" and not r["tdoa_capable"] and r["ext_api"] == 0
    assert r["snr"] == 39 and r["freq_min_khz"] == 10


def test_second_round_replaces_deaf_receivers(tmp_path):
    from dataclasses import replace
    from tools.simulate import EUROPE
    rx = [replace(r, hears=r.name not in ("Lyon", "London", "Budapest")) for r in EUROPE]
    with Harness(tmp_path, SimNetwork(TX, rx)) as h:
        g = h.wait(h.fire()["id"])
        heard = {f"127.0.0.1:{r.port}": r.name for r in rx}
        names = {heard[i] for i in g["receiver_ids"]}
        assert g["method"] == "TDOA" and len(names) >= 4 and not names & {"Lyon", "London", "Budapest"}
        assert max(h.net.connections.count(n) for n in heard.values()) <= 2
        assert not {"Closed", "NoGPS", "Offline"} & set(h.net.connections)


def test_status_redirect_is_followed():
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/status" and self.server.target:
                self.send_response(307)
                self.send_header("Location", self.server.target)
                self.end_headers()
            else:
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"users_max=4\n")

        def log_message(self, *a):
            pass

    servers = [ThreadingHTTPServer(("127.0.0.1", 0), Handler) for _ in range(2)]
    for server in servers:
        server.target = None
        threading.Thread(target=server.serve_forever, daemon=True).start()
    first, second = (s.server_address[1] for s in servers)
    servers[0].target = f"http://127.0.0.1:{second}/status"
    rx = {"url": f"http://127.0.0.1:{first}", "host": "127.0.0.1", "port": first}
    try:
        assert asyncio.run(fetch_status(rx, allow_private=True)) == {"users_max": "4"}
        assert rx["port"] == second
        servers[1].target = f"http://127.0.0.1:{second}/status"  # a loop
        with pytest.raises(KiwiError, match="too many times"):
            asyncio.run(fetch_status(rx, allow_private=True))
    finally:
        for server in servers:
            server.shutdown()
