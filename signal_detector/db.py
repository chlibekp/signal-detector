"""SQLite storage. All access happens on the event-loop thread; statements are short."""
from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path
from typing import Any

from .config import DetectorSettings, GeoSettings

SCHEMA = """
CREATE TABLE IF NOT EXISTS receivers (
  id TEXT PRIMARY KEY, name TEXT, url TEXT, host TEXT, port INTEGER,
  lat REAL, lon REAL, country TEXT, location TEXT,
  gps_sync INTEGER, gps_fixes_min INTEGER, gps_good INTEGER,
  tdoa_capable INTEGER, tdoa_channels INTEGER, tdoa_id TEXT, ext_api INTEGER,
  freq_min_khz REAL, freq_max_khz REAL, freq_offset_khz REAL,
  users INTEGER, users_max INTEGER, snr REAL, antenna TEXT,
  available INTEGER, updated_at REAL,
  last_successful_measurement REAL, last_contact REAL
);
CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY AUTOINCREMENT, detected_at REAL NOT NULL, created_at REAL NOT NULL,
  frequency_khz REAL NOT NULL, mode TEXT NOT NULL, bandwidth_hz REAL,
  receiver_id TEXT, station TEXT, kind TEXT, description TEXT, score REAL,
  recording_path TEXT, discord_message_id TEXT,
  ended_at REAL, recording_state TEXT, watch_id INTEGER
);
CREATE INDEX IF NOT EXISTS events_time ON events(detected_at);
CREATE TABLE IF NOT EXISTS geolocations (
  id INTEGER PRIMARY KEY AUTOINCREMENT, event_id INTEGER NOT NULL REFERENCES events(id),
  created_at REAL NOT NULL, finished_at REAL, detected_at REAL, frequency_khz REAL,
  calculation_status TEXT NOT NULL, stage_detail TEXT, status TEXT, method TEXT, algorithm TEXT,
  lat REAL, lon REAL, uncertainty_km REAL, confidence REAL, point_reliable INTEGER, location_name TEXT,
  receiver_count INTEGER, receiver_ids TEXT, gps_verified INTEGER,
  tdoa TEXT, rssi TEXT, propagation TEXT, candidates TEXT, heatmap TEXT,
  receivers TEXT, reasons TEXT, manual_plan TEXT
);
CREATE INDEX IF NOT EXISTS geo_event ON geolocations(event_id);
CREATE TABLE IF NOT EXISTS monitors (
  receiver_id TEXT, frequency_khz REAL, mode TEXT, label TEXT, updated_at REAL,
  PRIMARY KEY (receiver_id, frequency_khz)
);
CREATE TABLE IF NOT EXISTS watches (
  id INTEGER PRIMARY KEY AUTOINCREMENT, receiver_id TEXT NOT NULL UNIQUE, frequency_khz REAL NOT NULL,
  mode TEXT NOT NULL, label TEXT, enabled INTEGER NOT NULL DEFAULT 1, created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT);
"""

GEO_JSON = ("receiver_ids", "tdoa", "rssi", "propagation", "candidates", "heatmap", "receivers", "reasons", "manual_plan")
MONITOR_TTL_S = 180


class Database:
    def __init__(self, path: Path | str):
        self.c = sqlite3.connect(str(path), check_same_thread=False)
        self.c.row_factory = sqlite3.Row
        self.c.execute("PRAGMA journal_mode=WAL")
        self.c.execute("PRAGMA foreign_keys=ON")
        self.c.executescript(SCHEMA)
        have = {r["name"] for r in self.c.execute("PRAGMA table_info(events)")}
        for col, type_ in (("ended_at", "REAL"), ("recording_state", "TEXT"), ("watch_id", "INTEGER")):
            if col not in have:  # database from before the detector existed
                self.c.execute(f"ALTER TABLE events ADD COLUMN {col} {type_}")
        self.c.execute("UPDATE events SET recording_state='saved' WHERE recording_path IS NOT NULL AND recording_state IS NULL")
        self.c.commit()

    def close(self) -> None:
        self.c.close()

    def _all(self, sql: str, args=()) -> list[dict]:
        return [dict(r) for r in self.c.execute(sql, args)]

    def _one(self, sql: str, args=()) -> dict | None:
        r = self.c.execute(sql, args).fetchone()
        return dict(r) if r else None

    def _update(self, table: str, id_: Any, fields: dict) -> None:
        if fields:
            with self.c:
                self.c.execute(f"UPDATE {table} SET {', '.join(f'{k}=?' for k in fields)} WHERE id=?", (*fields.values(), id_))

    # receivers
    def replace_directory(self, rows: list[dict]) -> None:
        """Upsert the current listing; receivers no longer listed are kept but marked unavailable."""
        with self.c:
            self.c.execute("UPDATE receivers SET available=0")
            for r in rows:
                cols = list(r)
                self.c.execute(
                    f"INSERT INTO receivers ({','.join(cols)}) VALUES ({','.join('?' * len(cols))}) "
                    f"ON CONFLICT(id) DO UPDATE SET {','.join(f'{k}=excluded.{k}' for k in cols if k != 'id')}",
                    tuple(r.values()))

    def receivers(self) -> list[dict]:
        return self._all("SELECT * FROM receivers")

    def receiver(self, id_: str) -> dict | None:
        return self._one("SELECT * FROM receivers WHERE id=?", (id_,))

    def update_receiver(self, id_: str, **fields) -> None:
        self._update("receivers", id_, fields)

    # events
    def add_event(self, **f) -> dict:
        f["created_at"] = time.time()
        with self.c:
            cur = self.c.execute(f"INSERT INTO events ({','.join(f)}) VALUES ({','.join('?' * len(f))})", tuple(f.values()))
        return self.event(cur.lastrowid)

    def event(self, id_: int) -> dict | None:
        return self._one("SELECT * FROM events WHERE id=?", (id_,))

    def events(self, limit: int = 200, since: float = 0) -> list[dict]:
        return self._all("SELECT * FROM events WHERE detected_at>=? ORDER BY detected_at DESC, id DESC LIMIT ?", (since, limit))

    def update_event(self, id_: int, **fields) -> None:
        self._update("events", id_, fields)

    # geolocations: one row per calculation, never overwritten by a later calculation
    def add_geolocation(self, event: dict, **fields) -> dict:
        f = {"event_id": event["id"], "created_at": time.time(), "detected_at": event["detected_at"],
             "frequency_khz": event["frequency_khz"], "calculation_status": "queued", **self._enc(fields)}
        with self.c:
            cur = self.c.execute(f"INSERT INTO geolocations ({','.join(f)}) VALUES ({','.join('?' * len(f))})", tuple(f.values()))
        return self.geolocation(cur.lastrowid)

    @staticmethod
    def _enc(fields: dict) -> dict:
        return {k: json.dumps(v) if k in GEO_JSON and v is not None else v for k, v in fields.items()}

    @staticmethod
    def _dec(row: dict | None) -> dict | None:
        if row:
            for k in GEO_JSON:
                if row.get(k) is not None:
                    row[k] = json.loads(row[k])
        return row

    def update_geolocation(self, id_: int, **fields) -> dict:
        self._update("geolocations", id_, self._enc(fields))
        return self.geolocation(id_)

    def geolocation(self, id_: int) -> dict | None:
        return self._dec(self._one("SELECT * FROM geolocations WHERE id=?", (id_,)))

    def geolocations(self, event_id: int | None = None, limit: int = 200) -> list[dict]:
        where, args = ("WHERE event_id=?", (event_id, limit)) if event_id is not None else ("", (limit,))
        return [self._dec(r) for r in self._all(f"SELECT * FROM geolocations {where} ORDER BY id DESC LIMIT ?", args)]

    def fail_interrupted(self) -> None:
        with self.c:
            # recordings are written with a valid header throughout, so a cut-off file is still playable
            self.c.execute("UPDATE events SET recording_state='saved', ended_at=COALESCE(ended_at, detected_at) WHERE recording_state='recording'")
            self.c.execute(
                "UPDATE geolocations SET calculation_status='failed', status='INSUFFICIENT_DATA', method='UNAVAILABLE', "
                "finished_at=?, reasons=? WHERE calculation_status NOT IN ('complete','failed')",
                (time.time(), json.dumps(["Interrupted by a service restart"])))

    # watches
    def watches(self) -> list[dict]:
        return self._all("SELECT * FROM watches ORDER BY id")

    def watch(self, id_: int) -> dict | None:
        return self._one("SELECT * FROM watches WHERE id=?", (id_,))

    def add_watch(self, receiver_id: str, frequency_khz: float, mode: str, label: str | None) -> dict:
        with self.c:
            cur = self.c.execute("INSERT INTO watches (receiver_id, frequency_khz, mode, label, created_at) VALUES (?,?,?,?,?)",
                                 (receiver_id, frequency_khz, mode, label, time.time()))
        return self.watch(cur.lastrowid)

    def set_watch(self, id_: int, enabled: bool) -> None:
        self._update("watches", id_, {"enabled": int(enabled)})

    def delete_watch(self, id_: int) -> None:
        with self.c:
            self.c.execute("DELETE FROM watches WHERE id=?", (id_,))

    # monitors
    def heartbeat(self, receiver_id: str, frequency_khz: float, mode: str, label: str | None) -> None:
        with self.c:
            self.c.execute("INSERT OR REPLACE INTO monitors VALUES (?,?,?,?,?)", (receiver_id, frequency_khz, mode, label, time.time()))

    def monitors(self) -> list[dict]:
        return self._all("SELECT * FROM monitors WHERE updated_at>? ORDER BY frequency_khz", (time.time() - MONITOR_TTL_S,))

    # settings
    def geo_settings(self) -> GeoSettings:
        r = self._one("SELECT value FROM settings WHERE key='geo'")
        return GeoSettings(**json.loads(r["value"])) if r else GeoSettings()

    def save_geo_settings(self, s: GeoSettings) -> None:
        self._save_settings("geo", s)

    def detector_settings(self) -> DetectorSettings:
        r = self._one("SELECT value FROM settings WHERE key='detector'")
        return DetectorSettings(**json.loads(r["value"])) if r else DetectorSettings()

    def save_detector_settings(self, s: DetectorSettings) -> None:
        self._save_settings("detector", s)

    def _save_settings(self, key: str, s) -> None:
        with self.c:
            self.c.execute("INSERT OR REPLACE INTO settings VALUES (?,?)", (key, s.model_dump_json()))
