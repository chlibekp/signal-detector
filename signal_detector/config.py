"""Deployment config (environment) and runtime-editable geolocation settings (stored in the DB)."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


def _flag(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes", "on")


@dataclass
class AppConfig:
    data_dir: Path = field(default_factory=lambda: Path(os.environ.get("DATA_DIR", "data")))
    # http(s) URL or local file path; format is the kiwisdr_com.js list derived from kiwisdr.com/public
    directory_url: str = field(default_factory=lambda: os.environ.get(
        "KIWI_DIRECTORY_URL", "http://rx.linkfanel.net/kiwisdr_com.js"))
    directory_refresh_s: int = field(default_factory=lambda: max(300, int(os.environ.get("KIWI_DIRECTORY_REFRESH_S", "900"))))
    public_base_url: str = field(default_factory=lambda: os.environ.get("PUBLIC_BASE_URL", "http://127.0.0.1:8000").rstrip("/"))
    discord_webhook_url: str = field(default_factory=lambda: os.environ.get("DISCORD_WEBHOOK_URL", ""))
    api_token: str = field(default_factory=lambda: os.environ.get("API_TOKEN", ""))
    tile_url: str = field(default_factory=lambda: os.environ.get("MAP_TILE_URL", "https://tile.openstreetmap.org/{z}/{x}/{y}.png"))
    tile_attribution: str = field(default_factory=lambda: os.environ.get(
        "MAP_TILE_ATTRIBUTION", '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors'))
    # Receiver hosts come from a public list, so private/loopback targets are refused unless this is set (simulator, LAN Kiwi).
    allow_private_receivers: bool = field(default_factory=lambda: _flag("ALLOW_PRIVATE_RECEIVERS"))
    # Shown as a banner on every page and in Discord messages. Set by the simulator.
    simulation: bool = field(default_factory=lambda: _flag("SIMULATION"))


class GeoSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    auto_geolocation: bool = Field(True, description="Start a geolocation for every new event")
    min_receivers: int = Field(3, ge=3, le=8, description="Minimum matched receivers for a TDoA solution")
    preferred_receivers: int = Field(6, ge=3, le=8, description="Receivers to sample per calculation")
    max_receiver_distance_km: float = Field(3000, ge=200, le=20000, description="Maximum distance from the detecting receiver")
    min_receiver_separation_km: float = Field(150, ge=10, le=2000, description="Minimum spacing between chosen receivers")
    min_gps_fixes_per_min: int = Field(1, ge=1, le=60, description="Minimum GPS quality (position fixes per minute)")
    max_gps_solution_age_s: int = Field(60, ge=5, le=250, description="Reject IQ whose last GPS solution is older than this")
    min_signal_similarity: float = Field(0.45, ge=0, le=1, description="Minimum pairwise similarity (0-1)")
    max_uncertainty_km: float = Field(1000, ge=10, le=5000, description="Above this radius no location is reported")
    max_processing_time_s: int = Field(240, ge=30, le=1800, description="Hard limit for one geolocation")
    tdoa_timeout_s: int = Field(75, ge=15, le=300, description="Time limit for one round of IQ collection")
    sample_seconds: int = Field(30, ge=10, le=60, description="IQ duration per receiver")
    max_event_age_s: int = Field(300, ge=30, le=3600, description="Do not auto-sample for events older than this")
    receiver_cooldown_s: int = Field(300, ge=0, le=86400, description="Minimum time between connections to one receiver")
    rssi_analysis: bool = Field(True, description="Use RSSI as supporting evidence")
    assumed_ssn: int = Field(100, ge=0, le=300, description="Sunspot number for the propagation heuristic")
    discord_mode: Literal["update", "second_message"] = Field("update", description="How the geolocation report reaches Discord")

    @model_validator(mode="after")
    def _counts(self):
        if self.preferred_receivers < self.min_receivers:
            raise ValueError("preferred_receivers must be >= min_receivers")
        return self


class DetectorSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    threshold: float = Field(6, ge=2, le=50, description="Deviation from the learned normal state that counts as an anomaly. Lower is more sensitive")
    confirm_s: int = Field(3, ge=1, le=30, description="The deviation must last this long")
    warmup_s: int = Field(60, ge=20, le=900, description="Time to learn the normal state after connecting")
    preroll_s: int = Field(10, ge=0, le=60, description="Audio kept from before the detection")
    hang_s: int = Field(8, ge=2, le=120, description="Keep recording this long after the anomaly ends")
    max_recording_s: int = Field(300, ge=20, le=3600, description="After this the new state is accepted as normal")
    min_event_gap_s: int = Field(60, ge=0, le=86400, description="Minimum time between two events of one watch")
    max_watches: int = Field(4, ge=1, le=20, description="Watches running at the same time")
    receivers_per_watch: int = Field(3, ge=1, le=5, description="Receivers each watch listens to at once, so that it survives one failing")
