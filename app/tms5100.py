"""TMS5100 (Speak & Spell) LPC speech, for arbitrary text.

The TMS5100 could only play LPC-10 frames that TI had already encoded from a
real voice; it has no text front end. So arbitrary text goes:

    another engine's speech  ->  LPC analysis quantised to the TMS5100's own
    coefficient ROM (25 ms frames)  ->  a bit-level model of the chip's
    synthesiser (chirp/LFSR excitation, 8-step interpolation, 10-stage integer
    lattice, 8-bit analog clipping)  ->  8 kHz WAV

Chip tables and the synthesiser arithmetic follow MAME's tms5110 device
(src/devices/sound/tms5110.cpp, tms5110r.hxx; BSD-3-Clause, Frank Palazzolo,
Couriersud, Jonathan Gevaryahu): the T0280B/0281A (TMS5100, 1979 Speak & Spell)
coefficient set, verified against decapped silicon there. The encoder follows
BlueWizard / python_wizard (MIT): Leroux-Gueguen reflection coefficients on
pre-emphasised, Hamming-windowed frames, nearest-entry quantisation.
"""
import io
import wave

import numpy as np

FS = 8000               # chip sample rate (640 kHz ROM clock / 80)
FRAME = 200             # 25 ms frame
SUB = FRAME // 8        # 8 interpolation periods per frame

# --- T0280B_0281A_coeff (MAME tms5110r.hxx) ---------------------------------
ENERGY = [0, 0, 1, 1, 2, 3, 5, 7, 10, 15, 21, 30, 43, 61, 86, 0]   # idx 15 = stop
PITCH = [0, 41, 43, 45, 47, 49, 51, 53, 55, 58, 60, 63, 66, 70, 73, 76,
         79, 83, 87, 90, 94, 99, 103, 107, 112, 118, 123, 129, 134, 140, 147, 153]
K = [
    [-501, -497, -493, -488, -480, -471, -460, -446, -427, -405, -378, -344, -305, -259, -206, -148,
     -86, -21, 45, 110, 171, 227, 277, 320, 357, 388, 413, 434, 451, 464, 474, 498],
    [-349, -328, -305, -280, -252, -223, -192, -158, -124, -88, -51, -14, 23, 60, 97, 133,
     167, 199, 230, 259, 286, 310, 333, 354, 372, 389, 404, 417, 429, 439, 449, 506],
    [-397, -365, -327, -282, -229, -170, -104, -36, 35, 104, 169, 228, 281, 326, 364, 396],
    [-369, -334, -293, -245, -191, -131, -67, -1, 64, 128, 188, 243, 291, 332, 367, 397],
    [-319, -286, -250, -211, -168, -122, -74, -25, 24, 73, 121, 167, 210, 249, 285, 318],
    [-290, -252, -209, -163, -114, -62, -9, 44, 97, 147, 194, 238, 278, 313, 344, 371],
    [-291, -256, -216, -174, -128, -80, -31, 19, 69, 117, 163, 206, 246, 283, 316, 345],
    [-218, -133, -38, 59, 152, 235, 305, 361],
    [-226, -157, -82, -3, 76, 151, 220, 280],
    [-179, -122, -61, 1, 62, 123, 179, 231],
]
CHIRP = [0x00, 0x2a, 0xd4, 0x32, 0xb2, 0x12, 0x25, 0x14, 0x02, 0xe1, 0xc5, 0x02, 0x5f, 0x5a, 0x05, 0x0f,
         0x26, 0xfc, 0xa5, 0xa5, 0xd6, 0xdd, 0xdc, 0xfc, 0x25, 0x2b, 0x22, 0x21, 0x0f, 0xff, 0xf8, 0xee,
         0xed, 0xef, 0xf7, 0xf6, 0xfa, 0x00, 0x03, 0x02, 0x01, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00,
         0x00, 0x00, 0x00, 0x00]
CHIRP = [c - 256 if c > 127 else c for c in CHIRP]
INTERP_SHIFT = [0, 3, 3, 3, 2, 2, 1, 1]          # indexed by IP

# Mean-square of each excitation, used to turn a residual RMS into an energy
# the chip will reproduce at the same loudness.
_UNVOICED_EXC_RMS = 64.0


def _voiced_exc_rms(period: int) -> float:
    c = np.array(CHIRP[:min(period, 52)], dtype=float)
    return float(np.sqrt(np.sum(c ** 2) / period))


# --- encoder ----------------------------------------------------------------
def _resample(x: np.ndarray, sr: int, to: int = FS) -> np.ndarray:
    if sr == to:
        return x
    # windowed-sinc low-pass at 0.9 * new Nyquist, then linear interpolation
    cut = 0.45 * to / sr
    n = np.arange(-64, 65)
    h = 2 * cut * np.sinc(2 * cut * n) * np.hamming(len(n))
    y = np.convolve(x, h / h.sum(), mode="same")
    t = np.arange(0, len(x) / sr, 1 / to)
    return np.interp(t, np.arange(len(x)) / sr, y)


def _reflection(r):
    """Leroux-Gueguen (as BlueWizard): autocorrelation -> k1..k10, residual."""
    k = [0.0] * 11
    b = [0.0] * 11
    d = [0.0] * 12
    k[1] = -r[1] / r[0]
    d[1] = r[1]
    d[2] = r[0] + k[1] * r[1]
    for i in range(2, 11):
        y = r[i]
        b[1] = y
        for j in range(1, i):
            b[j + 1] = d[j] + k[j] * y
            y = y + k[j] * d[j]
            d[j] = b[j]
        k[i] = -y / d[i]
        d[i + 1] = d[i] + k[i] * y
        d[i] = b[i]
    return k[1:], max(d[11], 0.0)


def _nearest(table, v):
    return int(np.argmin(np.abs(np.asarray(table) - v)))


def _pitch(seg: np.ndarray):
    """-> (period in samples, normalised autocorrelation peak)."""
    seg = seg - seg.mean()
    lo, hi = PITCH[1] - 2, PITCH[-1] + 2
    e0 = float(np.dot(seg, seg))
    if e0 <= 0:
        return 0, 0.0
    best, bl = 0.0, 0
    ac = np.array([np.dot(seg[:-lag], seg[lag:]) /
                   np.sqrt(np.dot(seg[:-lag], seg[:-lag]) * np.dot(seg[lag:], seg[lag:]) + 1e-9)
                   for lag in range(lo, hi + 1)])
    bl = int(np.argmax(ac))
    best = float(ac[bl])
    period = lo + bl
    # prefer a sub-multiple when it is nearly as strong (octave errors)
    for m in (2, 3):
        sub = int(round(period / m))
        if sub >= lo and ac[sub - lo] > 0.85 * best:
            period, best = sub, float(ac[sub - lo])
    return period, best


PRE_EMPH = 0.9373
VOICED_MIN = 0.45
GATE = 0.012


def encode(x: np.ndarray, sr: int, pitch_shift: float = 1.0):
    """Speech samples -> list of TMS5100 frames (energy_idx, pitch_idx, k_idx list)."""
    x = _resample(x.astype(float), sr)
    x = x / (np.max(np.abs(x)) + 1e-9)
    pre = np.append(x[0], x[1:] - PRE_EMPH * x[:-1])
    # low-passed copy for pitch tracking
    lp = np.convolve(x, np.ones(8) / 8, mode="same")
    win = np.hamming(2 * FRAME)
    frames, raw = [], []
    for start in range(0, len(x), FRAME):
        centre = start + FRAME // 2
        a, b = max(0, centre - FRAME), min(len(x), centre + FRAME)
        seg = np.zeros(2 * FRAME)
        seg[:b - a] = pre[a:b]
        sw = seg * win
        r = [float(np.dot(sw[:len(sw) - i], sw[i:])) for i in range(11)]
        if r[0] < 1e-6:
            raw.append(None)
            continue
        ks, resid = _reflection(r)
        rms = np.sqrt(resid / np.sum(win ** 2))
        lps = np.zeros(2 * FRAME)
        lps[:b - a] = lp[a:b]
        period, strength = _pitch(lps)
        voiced = strength > VOICED_MIN and ks[0] < 0.3
        raw.append((rms, ks, period if voiced else 0))
    # energy: excitation-compensated residual RMS, scaled so the loudest frame
    # lands on the top usable energy index
    amps = []
    for fr in raw:
        if fr is None:
            amps.append(0.0)
            continue
        rms, _ks, period = fr
        p = PITCH[_nearest(PITCH[1:], period / pitch_shift) + 1] if period else 0
        amps.append(rms / (_voiced_exc_rms(p) if p else _UNVOICED_EXC_RMS))
    peak = max(amps) or 1.0
    gate = peak * GATE
    for fr, amp in zip(raw, amps):
        if fr is None or amp < gate:
            frames.append((0, 0, None))
            continue
        _rms, ks, period = fr
        e = _nearest(ENERGY[:15], amp / peak * ENERGY[14])
        if e == 0:
            frames.append((0, 0, None))
            continue
        p = _nearest(PITCH[1:], period / pitch_shift) + 1 if period else 0
        nk = 10 if p else 4
        kidx = [_nearest(K[i], ks[i] * 512) for i in range(nk)]
        frames.append((e, p, kidx))
    return frames


# --- synthesiser (MAME tms5110.cpp arithmetic) -------------------------------
def _mm(a: int, b: int) -> int:
    while a > 511:
        a -= 1024
    while a < -512:
        a += 1024
    while b > 16383:
        b -= 32768
    while b < -16384:
        b += 32768
    return (a * b) >> 9


def _clip_analog(s: int) -> int:
    if s > 2047:
        s = 2047
    elif s < -2048:
        s = -2048
    s &= ~0xF
    return (s << 4) | ((s & 0x7F0) >> 3) | ((s & 0x400) >> 10)


def synthesize(frames) -> np.ndarray:
    cur_e, cur_p, cur_k = 0, 0, [0] * 10
    prev_energy = 0
    u, xs = [0] * 11, [0] * 10
    rng = 0x1FFF
    pitch_count = 0
    old_unvoiced, old_silence = True, True
    out = []
    for e_idx, p_idx, kidx in list(frames) + [(0, 0, None)] * 2:
        silence = e_idx == 0
        unvoiced = p_idx == 0
        tgt_e = ENERGY[e_idx]
        tgt_p = PITCH[p_idx]
        tgt_k = [0] * 10
        if not silence and kidx:
            for i, ki in enumerate(kidx):
                tgt_k[i] = K[i][ki]
        inhibit = ((not old_unvoiced and unvoiced) or (old_unvoiced and not unvoiced)
                   or (old_silence and not silence))
        pitch_zero = inhibit
        for ip in (1, 2, 3, 4, 5, 6, 7, 0):
            inh = inhibit and ip != 0
            sh = INTERP_SHIFT[ip]
            if not inh:
                cur_e += (tgt_e - cur_e) >> sh
                cur_p += (tgt_p - cur_p) >> sh
                for i in range(10):
                    cur_k[i] += (tgt_k[i] - cur_k[i]) >> sh
            for _ in range(SUB):
                if old_unvoiced:
                    exc = -64 if rng & 1 else 0x40
                else:
                    exc = CHIRP[51] if pitch_count >= 51 else CHIRP[pitch_count]
                for _i in range(20):
                    bit = ((rng >> 12) ^ (rng >> 3) ^ (rng >> 2) ^ rng) & 1
                    rng = ((rng << 1) | bit) & 0x1FFF
                u[10] = _mm(prev_energy, exc << 6)
                for i in range(9, -1, -1):
                    u[i] = u[i + 1] - _mm(cur_k[i], xs[i])
                for i in range(9, 0, -1):
                    xs[i] = xs[i - 1] + _mm(cur_k[i - 1], u[i - 1])
                xs[0] = u[0]
                prev_energy = cur_e
                s = u[0]
                while s > 16383:
                    s -= 32768
                while s < -16384:
                    s += 32768
                out.append(_clip_analog(s))
                pitch_count += 1
                if pitch_count >= cur_p or pitch_zero:
                    pitch_count = 0
                pitch_count &= 0x1FF
            if ip == 1:
                pitch_zero = False
        old_unvoiced, old_silence = unvoiced, silence
    return np.asarray(out, dtype=np.int16)


def wav_to_tms5100(wav_bytes: bytes, pitch_shift: float = 1.0) -> bytes:
    """Re-render any mono/stereo PCM WAV through the TMS5100. -> 8 kHz WAV bytes."""
    w = wave.open(io.BytesIO(wav_bytes))
    sr, n, ch, sw = w.getframerate(), w.getnframes(), w.getnchannels(), w.getsampwidth()
    raw = w.readframes(n)
    if sw == 1:
        x = (np.frombuffer(raw, dtype=np.uint8).astype(float) - 128) * 256
    elif sw == 2:
        x = np.frombuffer(raw, dtype="<i2").astype(float)
    else:
        raise ValueError(f"unsupported sample width {sw}")
    if ch > 1:
        x = x.reshape(-1, ch).mean(axis=1)
    pcm = synthesize(encode(x, sr, pitch_shift))
    buf = io.BytesIO()
    with wave.open(buf, "wb") as o:
        o.setnchannels(1)
        o.setsampwidth(2)
        o.setframerate(FS)
        o.writeframes(pcm.tobytes())
    return buf.getvalue()
