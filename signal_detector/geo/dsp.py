"""Time alignment, cross-correlation and signal matching of GPS-stamped IQ captures."""
from __future__ import annotations

import wave
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from ..kiwi.client import WEEK_S, IQCapture

FS = 12000.0
SEG = 8192               # ~0.68 s: short enough that small Doppler/clock offsets do not break coherence
IONO_MARGIN_S = 3e-3     # extra delay a sky-wave path can add over the straight baseline
MIN_SIGMA_S = 15e-6
MIN_OVERLAP_S = 8.0


class SignalError(Exception):
    pass


# mode -> (offset of passband centre from the dial frequency [Hz], occupied bandwidth [Hz])
MODE_BAND = {"usb": (1500, 2700), "lsb": (-1500, 2700), "am": (0, 9000), "cw": (0, 800), "iq": (0, 8000), "nbfm": (0, 9000)}


def mode_band(mode: str, bandwidth_hz: float | None) -> tuple[float, float]:
    off, bw = MODE_BAND.get(mode, (0, 8000))
    if bandwidth_hz:
        bw = float(np.clip(bandwidth_hz, 100, 9500))
    return off, bw


@dataclass
class Station:
    cap: IQCapture
    t0: float          # GPS time of first sample
    dt: float          # true sample interval, from GPS
    timing_rms_s: float


def fit_time(cap: IQCapture) -> Station:
    """Fit sample index -> GPS time. A lost block or timestamp jump makes the capture unusable."""
    t = cap.gps[:, 0].copy()
    t[1:] += WEEK_S * np.cumsum(np.diff(t) < -WEEK_S / 2)
    idx = np.concatenate([[0], np.cumsum(cap.block_len)[:-1]]).astype(float)
    if len(t) < 10:
        raise SignalError("too few timestamped blocks")
    if np.any(np.diff(cap.seq) != 1):
        raise SignalError("dropped audio blocks")
    tm, im = t.mean(), idx.mean()
    dt = float(((t - tm) * (idx - im)).sum() / ((idx - im) ** 2).sum())
    if not 0.98 < dt * cap.sample_rate < 1.02:
        raise SignalError("GPS timestamps are not consistent with the sample rate")
    res = (t - tm) - dt * (idx - im)
    if np.abs(res).max() > 50e-6:
        raise SignalError(f"unstable GPS timestamps ({np.abs(res).max() * 1e6:.0f} us)")
    return Station(cap, float(tm - dt * im), dt, float(res.std()))


def _resample(st: Station, t_start: float, n: int) -> np.ndarray:
    """Windowed-sinc interpolation onto the common GPS time grid."""
    pos = (t_start - st.t0 + np.arange(n) / FS) / st.dt
    i0 = np.floor(pos).astype(int)
    frac = pos - i0
    out = np.zeros(n, np.complex64)
    x, half = st.cap.iq, 8
    for k in range(-half + 1, half + 1):
        u = k - frac
        w = np.sinc(u) * np.cos(np.pi * u / (2 * half)) ** 2
        out += x[np.clip(i0 + k, 0, len(x) - 1)] * w
    return out


def common_grid(stations: list[Station]) -> list[np.ndarray]:
    ref = stations[0].t0
    for s in stations:  # GPS week rollover between receivers
        s.t0 += WEEK_S * round((ref - s.t0) / WEEK_S)
    a = max(s.t0 for s in stations) + 0.01
    b = min(s.t0 + s.dt * len(s.cap.iq) for s in stations) - 0.01
    n = int((b - a) * FS)
    if n < MIN_OVERLAP_S * FS:
        raise SignalError("recordings do not overlap long enough in GPS time")
    return [_resample(s, a, n) for s in stations]


def drop_non_overlapping(stations: list[Station]) -> tuple[list[Station], list[Station]]:
    """Keep the receivers whose recordings coincide with the median start."""
    med = float(np.median([s.t0 for s in stations]))
    dur = float(np.median([s.dt * len(s.cap.iq) for s in stations]))
    ok = [s for s in stations if abs((s.t0 - med + WEEK_S / 2) % WEEK_S - WEEK_S / 2) < dur / 3]
    return ok, [s for s in stations if s not in ok]


def _segments(x: np.ndarray) -> np.ndarray:
    n = (len(x) - SEG) // (SEG // 2) + 1
    idx = np.arange(n)[:, None] * (SEG // 2) + np.arange(SEG)
    return np.fft.fft(x[idx] * np.hanning(SEG), axis=1)


@dataclass
class Prepared:
    spec: np.ndarray       # segments x bins
    psd: np.ndarray
    snr_db: float
    features: np.ndarray
    x: np.ndarray


def prepare(x: np.ndarray, bw_hz: float) -> Prepared:
    f = np.fft.fftfreq(SEG, 1 / FS)
    spec = _segments(x)
    band = np.abs(f) <= bw_hz / 2
    psd_all = np.mean(np.abs(spec) ** 2, 0)
    guard = (np.abs(f) > bw_hz / 2) & (np.abs(f) < min(bw_hz / 2 * 1.6, 4900))
    # noise floor: quiet part of guard band and passband
    floor = np.percentile(psd_all[band | guard], 10) + 1e-12
    snr = 10 * np.log10(max(psd_all[band].mean() / floor - 1, 1e-3))
    spec = np.where(band, spec, 0)
    y = np.fft.ifft(np.where(np.abs(np.fft.fftfreq(len(x), 1 / FS)) <= bw_hz / 2, np.fft.fft(x), 0))
    env = np.abs(y)
    p = psd_all[band] / psd_all[band].sum()
    # modulation characteristics: envelope variation, occupied-bandwidth fraction, spectral flatness
    feats = np.array([min(env.std() / (env.mean() + 1e-12), 2) / 2,
                      np.exp(-(p * np.log(p + 1e-15)).sum()) / len(p),
                      np.exp(np.log(p + 1e-15).mean()) * len(p)])
    return Prepared(spec, psd_all, float(snr), feats, y.astype(np.complex64))


@dataclass
class PairResult:
    i: int
    j: int
    tau_s: float
    sigma_s: float
    z: float
    similarity: float
    parts: dict
    ambiguous: bool
    usable: bool
    note: str


def _pearson(a, b) -> float:
    a, b = a - a.mean(), b - b.mean()
    d = np.sqrt((a * a).sum() * (b * b).sum())
    return float((a * b).sum() / d) if d > 0 else 0.0


def correlate(a: Prepared, b: Prepared, i: int, j: int, baseline_s: float, min_similarity: float) -> PairResult:
    """Delay tau = t_i - t_j from segment-wise, partially whitened cross-correlation (averaged non-coherently)."""
    cross = a.spec * np.conj(b.spec)
    # PHAT-beta: whitening sharpens the peak and stops a strong carrier from hiding the timing information
    cross = cross / (np.abs(cross) + 1e-9) ** 0.8
    up = 4
    pad = np.zeros((cross.shape[0], SEG * up), np.complex64)
    pad[:, :SEG // 2], pad[:, -SEG // 2:] = cross[:, :SEG // 2], cross[:, SEG // 2:]
    r = np.abs(np.fft.ifft(pad, axis=1)) ** 2
    fs = FS * up
    w = int((baseline_s + IONO_MARGIN_S) * fs)
    lags = np.arange(-w, w + 1)
    avg = r.mean(0)
    win = avg[lags]
    # noise statistics from delays that are physically impossible for this pair
    outside = avg[np.r_[w + 200:w + 200 + int(.12 * fs), -(w + 200 + int(.12 * fs)):-(w + 200)]]
    med = np.median(outside)
    mad = 1.4826 * np.median(np.abs(outside - med)) + 1e-12
    k = int(np.argmax(win))
    z = float((win[k] - med) / mad)

    # -3 dB width and strongest separate peak
    thr = med + (win[k] - med) / 2
    lo, hi = k, k
    while lo > 0 and win[lo] > thr:
        lo -= 1
    while hi < len(win) - 1 and win[hi] > thr:
        hi += 1
    width = (hi - lo) / fs
    excl = max(int(1.5 * (hi - lo)), int(3e-4 * fs))
    rest = win.copy()
    rest[max(0, k - excl):k + excl + 1] = med
    k2 = int(np.argmax(rest))
    second = float((rest[k2] - med) / (win[k] - med + 1e-12))

    d = 0.0
    if 0 < k < len(win) - 1:
        c = win[k - 1] - 2 * win[k] + win[k + 1]
        d = 0.5 * (win[k - 1] - win[k + 1]) / c if c < 0 else 0.0
    tau = (lags[k] + d) / fs

    seg_tau = lags[np.argmax(r[:, lags], axis=1)] / fs
    near = np.abs(seg_tau - tau) < max(3e-4, width)
    inlier = float(near.mean())
    sigma = width / 2.355 / np.sqrt(max(z, 1))
    if near.sum() >= 4:
        sigma = max(sigma, 1.4826 * np.median(np.abs(seg_tau[near] - np.median(seg_tau[near]))) / np.sqrt(near.sum() / 2))
    sigma = float(max(sigma, MIN_SIGMA_S))
    ambiguous = second > 0.75
    if ambiguous:  # two arrival times fit equally well: widen until both are covered
        sigma = float(max(sigma, abs(lags[k] - lags[k2]) / fs / 2))

    # similarity evidence beyond the correlation peak
    f = np.abs(np.fft.fftfreq(SEG, 1 / FS))
    band = np.any(a.spec != 0, axis=0) & np.any(b.spec != 0, axis=0) & (f < FS / 2)
    order = np.argsort(np.fft.fftfreq(SEG, 1 / FS)[band])
    la, lb = (np.log(p.psd[band][order] + 1e-9) for p in (a, b))
    m = max(len(la) // 64, 1)
    smooth = lambda v: v[:len(v) // m * m].reshape(-1, m).mean(1)
    spectral = max(0.0, _pearson(smooth(la), smooth(lb)))
    fa, fb = _fingerprint(a), _fingerprint(b)
    fingerprint = max(0.0, _pearson(fa.ravel(), fb.ravel()))
    modulation = float(max(0.0, 1 - 2 * np.abs(a.features - b.features).mean()))
    corr = float(np.clip((z - 6) / 14, 0, 1) * np.clip(inlier * 2, 0.3, 1))
    sim = 0.6 * corr + 0.15 * fingerprint + 0.1 * spectral + 0.15 * modulation

    note = ""
    if z < 6 or corr == 0:
        note, sim = "no common signal found", min(sim, 0.3)
    elif width > 1.5e-3:
        note = "signal has too little bandwidth for timing"
    elif k < 3 or k > len(win) - 4:
        note = "delay at the edge of the physically possible range"
    elif sim < min_similarity:
        note = "similarity below the configured minimum"
    elif ambiguous:
        note = "ambiguous arrival time (multipath or periodic signal)"
    usable = note == "" or (ambiguous and note.startswith("ambiguous"))
    return PairResult(i, j, float(tau), sigma, z, float(np.clip(sim, 0, 1)),
                      {"correlation": round(corr, 3), "fingerprint": round(fingerprint, 3), "spectral": round(spectral, 3),
                       "modulation": round(modulation, 3), "second_peak": round(second, 3)}, bool(ambiguous), usable, note)


def _fingerprint(p: Prepared, bands: int = 16) -> np.ndarray:
    """Audio-fingerprint style matrix: sign-free time derivative of log energy per sub-band.
    The recordings are already on a common clock, and delays are far below one segment."""
    f = np.fft.fftfreq(SEG, 1 / FS)
    use = np.where(np.any(p.spec != 0, axis=0))[0]
    use = use[np.argsort(f[use])]
    e = np.stack([np.log((np.abs(p.spec[:, c]) ** 2).mean(1) + 1e-9) for c in np.array_split(use, bands)], 1)
    return np.diff(e, axis=0)


def solve_delays(n: int, pairs: list[PairResult]) -> tuple[list[int], np.ndarray, np.ndarray, list[PairResult], list[PairResult]]:
    """Weighted least squares from pair delays to per-station delays, dropping pairs that violate closure.

    For one transmitter tau_ab + tau_bc = tau_ac; a mismatch means at least one pair matched something else.
    Returns (stations, delay, sigma, used pairs, dropped pairs)."""
    use, dropped = [p for p in pairs if p.usable], []
    while True:
        adj = {i: set() for i in range(n)}
        for p in use:
            adj[p.i].add(p.j)
            adj[p.j].add(p.i)
        best: set[int] = set()
        for s in range(n):
            seen, todo = {s}, [s]
            while todo:
                for q in adj[todo.pop()] - seen:
                    seen.add(q)
                    todo.append(q)
            if len(seen) > len(best):
                best = seen
        idx = sorted(best)
        cur = [p for p in use if p.i in best and p.j in best]
        if len(idx) < 2:
            return [], np.zeros(0), np.zeros(0), [], dropped + use
        A = np.zeros((len(cur), len(idx)))
        for r_, p in enumerate(cur):
            A[r_, idx.index(p.i)], A[r_, idx.index(p.j)] = 1, -1
        w = np.array([1 / p.sigma_s for p in cur])
        y = np.array([p.tau_s for p in cur])
        tau = np.linalg.pinv(A * w[:, None]) @ (y * w)
        res = y - A @ tau
        # closure of real sky-wave paths is not perfect: each pair may lock on a slightly different mode mix
        norm = np.abs(res) / np.array([max(p.sigma_s * 4, 150e-6) for p in cur])
        worst = int(np.argmax(norm))
        if norm[worst] <= 1:
            cov = np.linalg.pinv((A * w[:, None]).T @ (A * w[:, None]))
            sigma = np.sqrt(np.diag(cov) + (res**2).mean())
            return idx, tau, np.maximum(sigma, MIN_SIGMA_S), cur, dropped + [p for p in use if p not in cur]
        dropped.append(cur[worst])
        cur[worst].note = "inconsistent with the other pairs (closure error)"
        use.remove(cur[worst])


def compare_with_recording(path: Path, x: np.ndarray, mode: str) -> float | None:
    """Spectral similarity (0-1) between the event's audio recording and a later IQ capture, or None if not comparable.
    They are not simultaneous, so this can only show that the transmission is of the same kind."""
    try:
        with wave.open(str(path), "rb") as w:
            if w.getsampwidth() != 2 or w.getnframes() < w.getframerate() * 2:
                return None
            fs = w.getframerate()
            a = np.frombuffer(w.readframes(min(w.getnframes(), fs * 120)), "<i2").astype(float)[::w.getnchannels()]
    except (wave.Error, OSError, EOFError):
        return None

    def psd(v, rate):
        n = int(rate / 50)
        s = v[:len(v) // n * n].reshape(-1, n) * np.hanning(n)
        return np.fft.fftfreq(n, 1 / rate), np.mean(np.abs(np.fft.fft(s, axis=1)) ** 2, 0)

    grid = np.arange(300, 2700, 50.0)
    fa, pa = psd(a, fs)
    if mode in ("usb", "lsb"):
        off = MODE_BAND[mode][0]
        fb, pb = psd(x, FS)
        target = (grid if mode == "usb" else -grid) - off
    elif mode == "am":
        fb, pb = psd(np.abs(x) - np.abs(x).mean(), FS)
        target = grid
    else:
        return None
    ga = np.interp(grid, np.sort(fa), pa[np.argsort(fa)])
    gb = np.interp(target, np.sort(fb), pb[np.argsort(fb)])
    if ga.max() <= 0 or gb.max() <= 0:
        return None
    return max(0.0, _pearson(np.log(ga + ga.max() * 1e-5), np.log(gb + gb.max() * 1e-5)))
