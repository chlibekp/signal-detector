"""Streaming anomaly detector. Time is counted in samples, never in wall-clock time.

Each second it compares the last few seconds with a learned normal state (the usual range over the past 10 minutes):
  - level: the receiver's S-meter, because the audio itself is levelled by AGC;
  - shape: power per audio band relative to the total.
It reports that something changed and how strongly. It does not claim to know what the signal is.
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass

import numpy as np

from ..config import DetectorSettings

WINDOW = 4       # seconds averaged; also bridges the pauses of rhythmic signals
HISTORY = 600    # seconds of normal state
BANDS = 24
NFFT = 1024


@dataclass
class Change:
    type: str            # "start" or "end"
    kind: str = ""       # signal_start | signal_lost | pattern_change
    score: float = 0.0
    description: str = ""


class Detector:
    def __init__(self, cfg: DetectorSettings, rate: float, audio_max_hz: float = 2700):
        self.cfg, self.hop = cfg, int(rate)
        edges = np.geomspace(200, min(audio_max_hz, rate / 2 - 100), BANDS + 1) * NFFT / rate
        self.bins = [slice(int(a), max(int(b), int(a) + 1)) for a, b in zip(edges, edges[1:])]
        self.buf = np.zeros(0, np.int16)
        self.levels: list[float] = []
        self.reset()

    def reset(self) -> None:
        self.recent: deque = deque(maxlen=WINDOW)
        self.normal: deque = deque(maxlen=HISTORY)
        self.held: list = []         # suspicious seconds, learned only if they turn out to be harmless
        self.above = self.below = self.active_s = 0
        self.active = False
        self.score = self.level = 0.0

    @property
    def learning(self) -> bool:
        return len(self.normal) < self.cfg.warmup_s

    def feed(self, samples: np.ndarray, rssi: float) -> list[Change]:
        self.buf = np.concatenate([self.buf, samples])
        self.levels.append(rssi)
        out = []
        while len(self.buf) >= self.hop:
            x, self.buf = self.buf[:self.hop], self.buf[self.hop:]
            level, self.levels = float(np.mean(self.levels or [rssi])), []
            if c := self._second(x.astype(np.float32), level):
                out.append(c)
        return out

    def _features(self, x: np.ndarray, level: float) -> np.ndarray:
        seg = x[:len(x) // NFFT * NFFT].reshape(-1, NFFT) * np.hanning(NFFT)
        psd = (np.abs(np.fft.rfft(seg, axis=1)) ** 2).mean(0)
        p = np.array([psd[b].mean() for b in self.bins]) + 1e-3
        return np.concatenate([[level], 10 * np.log10(p / p.sum())])

    def _second(self, x: np.ndarray, level: float) -> Change | None:
        c = self.cfg
        self.recent.append(self._features(x, level))
        self.level = level
        if len(self.recent) < WINDOW:
            return None
        f = np.mean(self.recent, 0)
        if self.learning:
            self.normal.append(f)
            self.score = 0.0
            return None
        ref = np.array(self.normal)
        med = np.median(ref, 0)
        # Distance outside the usual range. A plain z-score would flag the regular pauses of a rhythmic station every cycle.
        lo, hi = np.percentile(ref, (3, 97), axis=0)
        z = (f - np.clip(f, lo, hi)) / np.maximum(1.4826 * np.median(np.abs(ref - med), 0), 1.0)
        shape = 1.5 * float(np.sqrt(np.mean(z[1:] ** 2)))
        self.score = max(abs(float(z[0])), shape)

        if self.active:
            self.active_s += 1
            self.below = self.below + 1 if self.score < c.threshold / 2 else 0
            if self.below >= c.hang_s:
                self.active, self.above = False, 0
                return Change("end", description="returned to normal")
            if self.active_s >= c.max_recording_s:
                self.reset()  # relearn: the new state is the normal one now
                return Change("end", description="maximum duration reached")
            return None

        if self.score < c.threshold:
            self.normal.extend(self.held)
            self.held, self.above = [], 0
            self.normal.append(f)
            return None
        self.above += 1
        self.held.append(f)
        if self.above < c.confirm_s:
            return None
        self.held, self.active, self.active_s, self.below = [], True, 0, 0
        diff = f[0] - med[0]
        if abs(z[0]) >= c.threshold / 2 and abs(diff) >= 3:
            kind, text = ("signal_start", "rose") if diff > 0 else ("signal_lost", "fell")
            text = f"Level {text} by {abs(diff):.0f} dB to {f[0]:.0f} dBm"
        else:
            kind, text = "pattern_change", "The sound differs from its usual spectrum at a similar level"
        return Change("start", kind, round(self.score, 1), text)
