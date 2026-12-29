import json
import time
import wave

import numpy as np
import pytest

from signal_detector.config import DetectorSettings
from signal_detector.monitor.detector import Detector
from tests.test_app import TX, Harness, stations
from tools.simulate import FS, SimNetwork, speech_like

RNG = np.random.default_rng(0)
SPEECH = (speech_like(5) * np.exp(2j * np.pi * 1500 * np.arange(64 * FS) / FS)).real


def noise(seconds, level=-110.0):
    return RNG.normal(size=seconds * FS) * 2000, np.full(seconds, level)


def speech(seconds, level=-90.0):
    return np.resize(SPEECH, seconds * FS) * 5000, np.full(seconds, level)


def buzzer(seconds, level=-85.0):
    t = np.arange(seconds * FS) / FS
    tone = sum(np.sign(np.sin(2 * np.pi * f * t)) for f in (310, 620)) * (t % 2.2 < 1.2)
    return tone * 3000 + RNG.normal(size=len(t)) * 300, np.where(np.arange(seconds) % 2 == 0, level, level - 4)


def run(*parts, det=None, **cfg):
    det = det or Detector(DetectorSettings(**cfg), FS)
    out, t = [], 0
    for x, lv in parts:
        for i, level in enumerate(lv):
            for c in det.feed(x[i * FS:(i + 1) * FS].astype("<i2"), level + RNG.normal() * 0.8):
                out.append((t, c))
            t += 1
    return out


def test_no_false_alarm_on_noise_and_fading():
    n = 1800
    x, lv = noise(n)
    assert run((x, lv + 2 * np.sin(np.arange(n) / 90))) == []


def test_no_false_alarm_on_rhythmic_station():
    assert run(buzzer(900)) == []


def test_signal_start_and_end():
    r = run(noise(120), speech(40), noise(60))
    assert [c.type for _, c in r] == ["start", "end"] and r[0][1].kind == "signal_start" and "20 dB" not in r[1][1].description
    assert 120 <= r[0][0] <= 128 and 160 <= r[1][0] <= 175


def test_voice_on_a_buzzer_channel_and_loss():
    r = run(buzzer(180), speech(30, -86), buzzer(60), noise(30))
    assert [c.kind for _, c in r if c.type == "start"] == ["pattern_change", "signal_lost"]


def test_long_anomaly_becomes_normal():
    r = run(noise(90), speech(200), max_recording_s=60)
    assert [c.type for _, c in r] == ["start", "end"] and "maximum" in r[1][1].description


@pytest.mark.parametrize("glitch", [1, 2])
def test_short_glitch_is_ignored(glitch):
    x, lv = noise(120)
    lv[100:100 + glitch] += 8
    assert run((x, lv)) == []


def wait_for(f, seconds=30):
    end = time.time() + seconds
    while time.time() < end:
        if r := f():
            return r
        time.sleep(0.05)
    raise AssertionError("timed out")


def test_watch_end_to_end(tmp_path):
    net = SimNetwork(TX, stations())
    net.on, net.audio_speed = False, 15
    with Harness(tmp_path, net) as h:
        c, origin = h.client, f"127.0.0.1:{net.receivers[0].port}"
        s = c.get("/api/settings/detector").json()["values"]
        assert c.put("/api/settings/detector", json={**s, "warmup_s": 20, "hang_s": 3, "min_event_gap_s": 0}).status_code == 200
        w = c.post("/api/watches", json={"receiver_id": origin, "frequency_khz": 300}).json()
        assert c.post("/api/watches", json={"receiver_id": origin, "frequency_khz": 400}).status_code == 409
        state = lambda: c.get("/api/watches").json()[0]["status"]["state"]
        wait_for(lambda: state() == "listening")
        assert c.get("/api/events").json() == [] and c.get("/api/monitors").json()
        net.on = True
        e = wait_for(lambda: c.get("/api/events").json())[0]
        # known, with audio on disk, while the signal is still on the air
        assert e["recording_state"] == "recording" and e["kind"] == "signal_start"
        assert c.get(f"/api/events/{e['id']}/recording").status_code == 409
        rec = next((tmp_path / "data/recordings").glob("*.wav"))
        with wave.open(str(rec)) as f:
            assert f.getnframes() >= 10 * FS
        g = h.wait(e["id"])
        assert g["method"] == "TDOA" and g["lat"] is not None and origin in g["receiver_ids"]
        net.on = False
        wait_for(lambda: c.get(f"/api/events/{e['id']}").json()["recording_state"] == "saved")
        assert c.get(f"/api/events/{e['id']}/recording").content[:4] == b"RIFF"
        # the final Discord update keeps the geolocation report
        last = wait_for(lambda: [x for x in h.discord_calls if x[0] == "PATCH" and "ongoing" not in json.dumps(x[2])])[-1]
        assert len(last[2]["embeds"]) == 2
        assert c.patch(f"/api/watches/{w['id']}", json={"enabled": False}).json()["status"]["state"] == "stopped"
        wait_for(lambda: not h.app.state.monitor.active_receivers())
        assert c.delete(f"/api/watches/{w['id']}").status_code == 204


def test_stopping_a_watch_saves_the_recording(tmp_path):
    net = SimNetwork(TX, stations())
    net.on, net.audio_speed = False, 15
    with Harness(tmp_path, net, auto_geolocation=False) as h:
        c = h.client
        s = c.get("/api/settings/detector").json()["values"]
        c.put("/api/settings/detector", json={**s, "warmup_s": 20})
        w = c.post("/api/watches", json={"receiver_id": f"127.0.0.1:{net.receivers[0].port}", "frequency_khz": 300}).json()
        wait_for(lambda: c.get("/api/watches").json()[0]["status"]["state"] == "listening")
        net.on = True
        wait_for(lambda: c.get("/api/events").json())
        c.delete(f"/api/watches/{w['id']}")
        assert wait_for(lambda: c.get("/api/events").json()[0]["recording_state"] == "saved")


def test_watch_respects_operator(tmp_path):
    rx = stations(2)
    rx[0].status = {"ext_api": "0"}
    with Harness(tmp_path, SimNetwork(TX, rx)) as h:
        ids = [f"127.0.0.1:{r.port}" for r in rx]
        assert h.client.post("/api/watches", json={"receiver_id": ids[0], "frequency_khz": 300}).status_code == 422
        rx[1].status = {"users": "7"}  # one channel left: leave it to others
        h.client.post("/api/watches", json={"receiver_id": ids[1], "frequency_khz": 300})
        s = wait_for(lambda: (x := h.client.get("/api/watches").json()[0]["status"])["state"] == "retrying" and x)
        assert "not enough free channels" in s["detail"].lower() and h.net.connections == []


def test_old_database_is_migrated(tmp_path):
    import sqlite3
    from signal_detector.db import Database
    c = sqlite3.connect(tmp_path / "x.db")
    c.execute("CREATE TABLE events (id INTEGER PRIMARY KEY, detected_at REAL, recording_path TEXT)")
    c.execute("INSERT INTO events VALUES (1, 5, 'a.wav')")
    c.commit()
    c.close()
    assert Database(tmp_path / "x.db").event(1)["recording_state"] == "saved"


def test_listen_and_locate(tmp_path):
    net = SimNetwork(TX, stations())
    net.on, net.audio_speed = False, 15
    with Harness(tmp_path, net, auto_geolocation=False) as h:
        c = h.client
        s = c.get("/api/settings/detector").json()["values"]
        c.put("/api/settings/detector", json={**s, "warmup_s": 20})
        w = c.post("/api/watches", json={"receiver_id": f"127.0.0.1:{net.receivers[0].port}", "frequency_khz": 300}).json()
        wait_for(lambda: c.get("/api/watches").json()[0]["status"]["state"] == "listening")
        net.on = True
        wait_for(lambda: c.get("/api/events").json())
        with c.websocket_connect(f"/ws/listen/{w['id']}") as sock:
            assert float(sock.receive_text()) > 0
            assert sock.receive_bytes()
        found = c.post(f"/api/watches/{w['id']}/locate").json()
        e = c.get(f"/api/events/{found['event_id']}").json()
        assert e["kind"] == "manual" and e["has_recording"] and e["geolocations"]
        c.delete(f"/api/watches/{w['id']}")
        assert c.post(f"/api/watches/{w['id']}/locate").status_code == 404


def test_watch_survives_a_dead_receiver_and_records_once(tmp_path):
    net = SimNetwork(TX, stations())
    net.on, net.audio_speed = False, 15
    net.receivers[0].status = {"offline": "yes"}   # live status only: the directory still lists it
    with Harness(tmp_path, net, auto_geolocation=False) as h:
        c = h.client
        h.app.state.db.replace_directory([{**r, "available": 1} for r in h.app.state.db.receivers()])
        s = c.get("/api/settings/detector").json()["values"]
        c.put("/api/settings/detector", json={**s, "warmup_s": 20, "hang_s": 3})
        c.post("/api/watches", json={"receiver_id": f"127.0.0.1:{net.receivers[0].port}", "frequency_khz": 300})
        listening = lambda: [r for r in c.get("/api/watches").json()[0]["status"]["receivers"] if r["state"] == "listening"]
        wait_for(lambda: len(listening()) == 3)
        assert len({r["receiver_id"] for r in listening()}) == 3
        net.on = True
        wait_for(lambda: c.get("/api/events").json())
        time.sleep(1)
        assert len(c.get("/api/events").json()) == 1
        # losing the recording receiver: its recording is kept and another one carries on
        first = c.get("/api/events").json()[0]
        lost = [r.port for r in net.receivers].index(int(first["receiver_id"].rsplit(":", 1)[1]))
        c.portal.call(net.servers[lost].close)
        events = wait_for(lambda: len(e := c.get("/api/events").json()) == 2 and e)
        assert events[0]["receiver_id"] != first["receiver_id"] and events[0]["recording_state"] == "recording"
        assert events[1]["recording_state"] == "saved"
