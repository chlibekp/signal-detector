"""Discord webhook messages: one per event, then the geolocation report as an update or a second message."""
from __future__ import annotations

import datetime as dt
import logging

import httpx

from .config import AppConfig

log = logging.getLogger(__name__)
COLORS = {"HIGH_CONFIDENCE": 0xE5484D, "PROBABLE": 0xE5484D, "APPROXIMATE": 0xF5A524, "INSUFFICIENT_DATA": 0x7D8590}
LABELS = {"HIGH_CONFIDENCE": "High-confidence estimate", "PROBABLE": "Probable location", "APPROXIMATE": "Approximate location",
          "INSUFFICIENT_DATA": "Location could not be determined"}
METHODS = {"TDOA": "TDoA", "TDOA_MANUAL": "TDoA (manual, KiwiSDR extension)", "RSSI": "RSSI heuristic (no TDoA)",
           "PROPAGATION": "Propagation heuristic (no TDoA)", "UNAVAILABLE": "None"}

KINDS = {"signal_start": "New signal", "signal_lost": "Signal disappeared", "pattern_change": "Signal changed", "anomaly": "Anomaly"}


def _clean(s: str | None, n: int = 200) -> str:
    for ch in "\\*_~`|>[]":
        s = (s or "").replace(ch, "\\" + ch)
    return s[:n]


def _field(name, value, inline=True):
    return {"name": name, "value": str(value), "inline": inline}


def event_embed(cfg: AppConfig, e: dict) -> dict:
    when = dt.datetime.fromtimestamp(e["detected_at"], dt.timezone.utc)
    kind = KINDS.get(e["kind"], _clean(e["kind"], 60))
    duration = "ongoing" if e["recording_state"] == "recording" else f"{e['ended_at'] - e['detected_at']:.0f} s" if e["ended_at"] else "n/a"
    return {
        "title": ("[SIMULATION] " if cfg.simulation else "") + f"Signal event #{e['id']}: {e['frequency_khz']:g} kHz",
        "url": f"{cfg.public_base_url}/events/{e['id']}", "color": 0x3B82F6, "description": _clean(e["description"], 500),
        "fields": [_field("Station", _clean(e["station"]) or "Unknown transmitter"), _field("Mode", e["mode"].upper()),
                   _field("Detected", when.strftime("%Y-%m-%d %H:%M:%S UTC")), _field("Receiver", _clean(e["receiver_id"]) or "n/a"),
                   _field("Type", kind), _field("Duration", duration)]}


def geo_embed(cfg: AppConfig, e: dict, g: dict) -> dict:
    link = f"{cfg.public_base_url}/events/{e['id']}"
    title = ("[SIMULATION] " if cfg.simulation else "") + f"Geolocation, event #{e['id']}: {LABELS[g['status']]}"
    fields = [_field("Method", METHODS[g["method"]])]
    if g["lat"] is not None:
        lat, lon = g["lat"], g["lon"]
        desc = "Estimate from arrival times, **not a confirmed transmitter position**."
        if not g["point_reliable"]:
            desc += " Only the area is meaningful, not its centre."
        zoom = 9 if g["uncertainty_km"] < 30 else 7 if g["uncertainty_km"] < 150 else 5
        fields += [_field("Estimated area", _clean(g["location_name"]) or "unnamed", False),
                   _field("Centre of area", f"{lat:g}, {lon:g}"), _field("Uncertainty", f"±{g['uncertainty_km']:.0f} km"),
                   _field("Confidence", "not rated" if g["confidence"] is None else f"{g['confidence']:.0f}%"),
                   _field("Participating receivers", g["receiver_count"] or "entered manually"),
                   _field("Map", f"[OpenStreetMap](https://www.openstreetmap.org/?mlat={lat}&mlon={lon}#map={zoom}/{lat}/{lon})")]
    else:
        desc = "The transmitter location could not be determined."
    notes = [_clean(r, 250) for r in (g["reasons"] or [])[:4]]
    if notes:
        fields.append(_field("Notes", "\n".join(f"- {n}" for n in notes)[:1000], False))
    fields.append(_field("Report", f"[Open event dashboard]({link})", False))
    return {"title": title, "url": link, "color": COLORS[g["status"]], "description": desc, "fields": fields}


class Discord:
    def __init__(self, cfg: AppConfig, transport: httpx.AsyncBaseTransport | None = None):
        self.cfg, self.transport = cfg, transport

    async def _call(self, method: str, path: str, embeds: list[dict]) -> dict | None:
        if not self.cfg.discord_webhook_url:
            return None
        try:
            async with httpx.AsyncClient(timeout=15, transport=self.transport) as c:
                r = await c.request(method, self.cfg.discord_webhook_url.rstrip("/") + path,
                                    json={"embeds": embeds, "allowed_mentions": {"parse": []}})
                r.raise_for_status()
                return r.json() if r.content else {}
        except (httpx.HTTPError, ValueError) as e:
            # never log the exception text: it contains the webhook URL, which is a secret
            log.warning("Discord notification failed (%s)", type(e).__name__)
            return None

    async def send_event(self, e: dict) -> str | None:
        r = await self._call("POST", "?wait=true", [event_embed(self.cfg, e)])
        return r.get("id") if r else None

    async def update_event(self, e: dict, g: dict | None) -> None:
        """Refresh the event message, keeping a geolocation report that is already part of it."""
        if e["discord_message_id"]:
            await self._call("PATCH", f"/messages/{e['discord_message_id']}",
                             [event_embed(self.cfg, e)] + ([geo_embed(self.cfg, e, g)] if g else []))

    async def send_geolocation(self, e: dict, g: dict, mode: str) -> None:
        if mode == "update" and e["discord_message_id"]:
            await self._call("PATCH", f"/messages/{e['discord_message_id']}", [event_embed(self.cfg, e), geo_embed(self.cfg, e, g)])
        else:
            await self._call("POST", "?wait=true", [geo_embed(self.cfg, e, g)])
