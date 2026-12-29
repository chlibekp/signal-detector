# Signal Detector

Listens to chosen frequencies on public KiwiSDR receivers, records anomalies, and estimates where an HF/MF/LF transmission comes from, using GPS-synchronised IQ from several public KiwiSDR receivers,
and shows the estimate with its uncertainty on a map.

## Run

```bash
pip install -r requirements.txt
python -m signal_detector
```

Open http://127.0.0.1:8000. To see the workflow without touching real receivers:

```bash
python -m tools.simulate
```

(`--watch` runs the detector on a signal that comes and goes, `--ground` for a ground-wave case, `--far` for a case where no location can be given.) Every page and Discord message
of a simulation is labelled as such.

Tests: `pip install -r requirements-dev.txt && python -m pytest`

## Detector

Nothing is monitored until you add a watch (frequency, mode, receiver) on `/monitor`. A watch learns the normal state for
60 s, then compares level (S-meter) and audio spectrum of the last few seconds with the past 10 minutes. It reports:

| Type | Meaning |
|---|---|
| New signal | The level rose |
| Signal disappeared | The level fell. Not geolocated, since there is nothing left to sample |
| Signal changed | Similar level but a different spectrum, such as speech on a channel that normally buzzes |

It reports *that* something changed. It does not identify stations, transcribe speech or decode modes.

- Recording starts with 10 s of audio from before the detection and is written to disk continuously, so a crash leaves a
  playable file. Geolocation starts while the recording is still running.
- An anomaly lasting longer than 5 minutes becomes the new normal state. An anomaly that starts within 60 s of the
  previous event of the same watch is not recorded.
- Each watch listens on 3 receivers at once (`receivers_per_watch` on `/settings`): the chosen one and the nearest
  suitable ones within 1500 km. A receiver that fails is replaced within seconds and is not retried for 1, 5, 15, then 60
  minutes. An anomaly heard by several is recorded once; if the recording receiver drops, another carries on in a new
  event. Any one receiver can trigger an event, so local interference at a backup also does.
- One connection per receiver, 4 watches at a time. A watch never takes a receiver's last free channel. Please use receivers whose operators welcome long listening.
- Thresholds are on `/settings`.

## Connecting another detector

```bash
curl -F frequency_khz=4625 -F mode=usb -F receiver_id=host.example:8073 -F recording=@event.wav http://127.0.0.1:8000/api/events
```

- `receiver_id` is `host:port` as in the public directory. Optional: `detected_at` (Unix time), `bandwidth_hz`, `station`,
  `kind`, `description`, `score`.
- The WAV is stored before the request returns. Geolocation runs in the background and cannot delay or lose a recording.
- Send the event **while the signal is still on the air**: synchronised IQ can only be collected live.
- `PUT /api/monitors` `{"receiver_id", "frequency_khz", "mode", "label"}` at least every 3 minutes shows a monitored
  frequency on the overview. Full API reference: `/docs`.

## Configuration (environment)

| Variable | Default | |
|---|---|---|
| `HOST`, `PORT` | `127.0.0.1`, `8000` | |
| `API_TOKEN` | none | Required as `Authorization: Bearer` for all writes. Set it before exposing the service. |
| `PUBLIC_BASE_URL` | `http://127.0.0.1:8000` | Used in Discord links |
| `DISCORD_WEBHOOK_URL` | none | Enables notifications |
| `DATA_DIR` | `data` | Database, recordings, IQ files |
| `KIWI_DIRECTORY_URL` | rx.linkfanel.net mirror of kiwisdr.com/public | URL or file |
| `KIWI_DIRECTORY_REFRESH_S` | `900` | At least 300 |
| `MAP_TILE_URL`, `MAP_TILE_ATTRIBUTION` | OpenStreetMap | Empty URL: built-in outlines only |
| `ALLOW_PRIVATE_RECEIVERS` | off | Allow receivers on private addresses (own LAN) |

Geolocation settings (receiver counts, distances, GPS quality, similarity, timeouts, RSSI, Discord mode) are on `/settings`.

## How it works

1. **Select** receivers that cover the frequency, spaced around the detecting receiver (default: up to 6).
2. **Check** each `/status` page: GPS fixes, coordinates, free channels, operator limits.
3. **Collect** 30 s of IQ at once. Files are stored in the `kiwirecorder --kiwi-wav` format, readable by the Octave TDoA tools.
4. **Match.** Delays come from partially whitened cross-correlation; similarity also uses a spectral fingerprint, the
   spectrum and modulation features. Signals that merely sound alike do not correlate and are rejected.
   Delays must close around each receiver triangle.
5. **Solve** by computing a likelihood for every position on Earth, combined over ground wave and several reflection
   heights. Estimate, 90 % radius and alternative regions are read from that map.
6. **Classify, store, broadcast, notify.** Every calculation is kept.

| Result | Meaning |
|---|---|
| High confidence | Ground wave only, at least 4 receivers, ±100 km or better, signal matches the recording |
| Probable | ±300 km or better with one clear region. Best possible rating for sky wave |
| Approximate | A single estimate within the configured maximum uncertainty. No point is drawn if only the area is meaningful |
| Insufficient data | No coordinates are given. Remaining regions are shown as possibilities |

The method is always stated: `TDOA`, `TDOA_MANUAL` (typed in by a person), `RSSI` and `PROPAGATION` (broad heuristic
regions, never coordinates), or `UNAVAILABLE`.

## KiwiSDR access

- GPS-stamped IQ is available on the normal sound WebSocket in `iq` mode, as used by the KiwiSDR project's own
  `kiwirecorder`. It works only where the operator permits it.
- The client uses kiwirecorder's connection type, so it counts against the operator's limit for automated clients.
  Receivers with `ext_api=0`, TDoA or GPS timestamps disabled, a password, or no free channel are never sampled.
- One calculation runs at a time, with one geolocation connection per receiver at a time and a 5 minute
  cooldown. The only exception: if too few receivers heard the signal, those that did are sampled once more together with
  replacements.
- The TDoA extension's hosted solver (`tdoa.kiwisdr.com`) has no documented API and is gated by a token, so it is **not**
  automated. If automatic geolocation gives no location, the event page offers a pre-filled link to the extension and a
  form for the result.

## Limits

- The system has been tested with simulated receivers only, **not yet with live ones**. The simulator uses the same
  ionosphere geometry as the solver, so its accuracy figures say nothing about real sky-wave accuracy. Check it against
  known stations before relying on it.
- The propagation model is a rough climatology with an assumed sunspot number, not VOACAP or live ionosonde data.
- The confidence figure is a heuristic score, not a calibrated probability.
- Transmitters outside the ring of receivers usually yield a direction at best, so no location is reported.
- Pure carriers and very narrow signals contain too little timing information.
- Several synchronised transmitters with the same programme violate the single-source assumption.

Bundled: Leaflet (BSD-2), Natural Earth outlines via world-atlas (public domain data).
