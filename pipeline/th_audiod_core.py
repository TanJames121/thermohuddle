"""16 kHz MFCC + fan-masked vocalization analysis (th-audiod core).

Pure NumPy + stdlib implementation (no torch/librosa required).
"""
import math
from typing import Dict, Optional

import numpy as np


TARGET_SR = 16000
AUDIO_CLASSES = ("QUIET", "CALM_CHIRPING", "DISTRESS_CHIRPING", "AMBIENT_NOISE", "FAN_MASKED")


def _hz_to_mel(hz: float) -> float:
    return 2595.0 * math.log10(1.0 + hz / 700.0)


def _mel_to_hz(mel: float) -> float:
    return 700.0 * (10.0 ** (mel / 2595.0) - 1.0)


def _mel_filterbank(n_mels: int, n_fft: int, sr: int, fmin: float, fmax: float) -> np.ndarray:
    low_mel = _hz_to_mel(fmin)
    high_mel = _hz_to_mel(min(fmax, sr / 2.0))
    mel_pts = np.linspace(low_mel, high_mel, n_mels + 2)
    hz_pts = np.array([_mel_to_hz(float(m)) for m in mel_pts], dtype=float)
    bins = np.floor((n_fft + 1) * hz_pts / sr).astype(int)
    fbank = np.zeros((n_mels, n_fft // 2 + 1), dtype=float)
    for m in range(1, n_mels + 1):
        left, center, right = int(bins[m - 1]), int(bins[m]), int(bins[m + 1])
        if center > left:
            for k in range(left, center):
                fbank[m - 1, k] = (k - left) / (center - left)
        if right > center:
            for k in range(center, right):
                fbank[m - 1, k] = (right - k) / (right - center)
    return fbank


def _dct_type2_matrix(n_mfcc: int, n_mels: int) -> np.ndarray:
    n = np.arange(n_mels, dtype=float)[None, :]
    k = np.arange(n_mfcc, dtype=float)[:, None]
    mat = np.cos(math.pi * k * (2.0 * n + 1.0) / (2.0 * n_mels))
    mat[0, :] *= math.sqrt(1.0 / n_mels)
    if n_mfcc > 1:
        mat[1:, :] *= math.sqrt(2.0 / n_mels)
    return mat


def _prepare_16k(samples, sample_rate: int) -> np.ndarray:
    if isinstance(sample_rate, bool) or not isinstance(sample_rate, (int, np.integer)) or sample_rate <= 0:
        raise ValueError("sample_rate must be a positive integer")
    arr = np.asarray(samples, dtype=float)
    if arr.ndim != 1 or arr.size == 0 or not np.isfinite(arr).all():
        raise ValueError("samples must be a nonempty finite 1-D array")
    if len(arr) < int(0.5 * sample_rate):
        raise ValueError("need at least 0.5 seconds of audio")
    if int(sample_rate) != TARGET_SR:
        n_out = max(1, int(round(len(arr) * TARGET_SR / float(sample_rate))))
        x_old = np.linspace(0.0, 1.0, len(arr), endpoint=False)
        x_new = np.linspace(0.0, 1.0, n_out, endpoint=False)
        arr = np.interp(x_new, x_old, arr)
    return np.ascontiguousarray(arr, dtype=float)


def extract_mfcc_16k(
    samples,
    sample_rate: int = TARGET_SR,
    *,
    n_mfcc: int = 13,
    n_mels: int = 26,
    fmin: float = 300.0,
    fmax: float = 8000.0,
) -> Dict[str, list]:
    """Extract 13 MFCC mean and std vectors at 16 kHz (25 ms Hann, 10 ms hop)."""
    wav = _prepare_16k(samples, sample_rate)
    emph = np.append(wav[0], wav[1:] - 0.97 * wav[:-1])
    win_len = 400  # 25 ms @ 16 kHz
    hop_len = 160  # 10 ms @ 16 kHz
    n_fft = 512
    if len(emph) < win_len:
        emph = np.pad(emph, (0, win_len - len(emph)))
    n_frames = 1 + (len(emph) - win_len) // hop_len
    window = np.hanning(win_len)
    idx = np.arange(win_len)[None, :] + (np.arange(n_frames) * hop_len)[:, None]
    frames = emph[idx] * window[None, :]
    spec = np.fft.rfft(frames, n=n_fft, axis=1)
    power = (np.abs(spec) ** 2) / n_fft
    fbank = _mel_filterbank(n_mels, n_fft, TARGET_SR, fmin, fmax)
    mel_energy = np.maximum(1e-12, power @ fbank.T)
    log_mel = np.log(mel_energy)
    dct = _dct_type2_matrix(n_mfcc, n_mels)
    mfccs = log_mel @ dct.T
    return {
        "mfcc_mean": [round(float(v), 5) for v in mfccs.mean(axis=0)],
        "mfcc_std": [round(float(v), 5) for v in mfccs.std(axis=0)],
        "frames": int(n_frames),
    }


def classify_chick_voice(
    *,
    level_db: Optional[float],
    peak_hz: Optional[float],
    distress_ratio: Optional[float],
    quiet_floor_db: float = -55.0,
    voice_ratio_min: float = 0.20,
) -> bool:
    """Shared deterministic chick vocalization vs ambient noise gate.

    Matches calibration dashboard exact formula:
    level_db > quiet_floor_db AND 1200 <= peak_hz <= 5500 AND distress_ratio >= voice_ratio_min.
    """
    if level_db is None or peak_hz is None or distress_ratio is None:
        return False
    if not all(isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)
               for v in (level_db, peak_hz, distress_ratio)):
        return False
    return bool(
        float(level_db) > float(quiet_floor_db)
        and 1200.0 <= float(peak_hz) <= 5500.0
        and float(distress_ratio) >= float(voice_ratio_min)
    )


def analyze_vocalization_window(
    samples,
    sample_rate: int = TARGET_SR,
    *,
    fan_on: bool = False,
    now: float = 0.0,
    fan_blank_until: float = 0.0,
    chicks_present: bool = True,
    quiet_floor_db: float = -55.0,
    voice_ratio_min: float = 0.20,
) -> dict:
    """Analyze a 16 kHz audio window with deterministic fan-blanking suppression."""
    if fan_on or (now < fan_blank_until):
        return {
            "audio_class": "FAN_MASKED",
            "audio_valid": False,
            "fan_blanked": True,
            "chick_voice": None,
            "distress": False,
            "distress_score": 0.0,
            "audio_vote": 0,
            "level_db": None,
            "peak_hz": None,
            "distress_ratio": None,
            "mfcc_mean": None,
            "mfcc_std": None,
        }

    wav = _prepare_16k(samples, sample_rate)
    rms = float(np.sqrt(np.mean(wav ** 2)))
    if rms <= 1e-8:
        return {
            "audio_class": "QUIET",
            "audio_valid": False,
            "fan_blanked": False,
            "chick_voice": False,
            "distress": False,
            "distress_score": 0.0,
            "audio_vote": 0,
            "level_db": -160.0,
            "peak_hz": 0.0,
            "distress_ratio": 0.0,
            "mfcc_mean": None,
            "mfcc_std": None,
        }

    level_db = 20.0 * math.log10(rms + 1e-12)
    win = np.hanning(len(wav))
    spec = np.abs(np.fft.rfft(wav * win)) ** 2
    freqs = np.fft.rfftfreq(len(wav), 1.0 / TARGET_SR)
    relevant = freqs >= 300.0
    total_rel = float(spec[relevant].sum()) if relevant.any() else 0.0
    if total_rel > 0.0:
        peak_hz = float(freqs[relevant][int(np.argmax(spec[relevant]))])
        band = (freqs >= 2000.0) & (freqs <= 5000.0)
        distress_ratio = float(spec[band].sum()) / total_rel
    else:
        peak_hz = 0.0
        distress_ratio = 0.0

    mfcc = extract_mfcc_16k(wav, TARGET_SR)
    level_factor = max(0.0, min(1.0, (level_db + 55.0) / 30.0))
    distress_score = max(0.0, min(1.0, distress_ratio * (0.4 + 0.6 * level_factor)))

    voice_detected = bool(
        chicks_present
        and classify_chick_voice(
            level_db=level_db,
            peak_hz=peak_hz,
            distress_ratio=distress_ratio,
            quiet_floor_db=quiet_floor_db,
            voice_ratio_min=voice_ratio_min,
        )
    )

    if level_db <= quiet_floor_db:
        audio_class = "QUIET"
        audio_vote = 0
        distress = False
    elif voice_detected and level_db > -45.0 and distress_ratio >= max(0.45, float(voice_ratio_min)) and 2000.0 <= peak_hz <= 5500.0:
        audio_class = "DISTRESS_CHIRPING"
        audio_vote = 1
        distress = True
    elif voice_detected:
        audio_class = "CALM_CHIRPING"
        audio_vote = 0
        distress = False
    else:
        audio_class = "AMBIENT_NOISE"
        audio_vote = 0
        distress = False

    return {
        "audio_class": audio_class,
        "audio_valid": True,
        "fan_blanked": False,
        "chick_voice": voice_detected,
        "distress": distress,
        "distress_score": round(distress_score, 4),
        "audio_vote": audio_vote,
        "level_db": round(level_db, 2),
        "peak_hz": round(peak_hz, 1),
        "distress_ratio": round(distress_ratio, 4),
        "mfcc_mean": mfcc["mfcc_mean"],
        "mfcc_std": mfcc["mfcc_std"],
    }


def combine_acoustic_evidence(
    mfcc_result: dict,
    cnn_result: Optional[dict] = None,
    *,
    chicks_present: bool = True,
) -> dict:
    """Corroborate 16 kHz MFCC/spectral distress with optional CNN classifier output."""
    if not mfcc_result or mfcc_result.get("fan_blanked"):
        return {
            "audio_class": "FAN_MASKED",
            "audio_valid": False,
            "distress": False,
            "distress_score": 0.0,
            "audio_vote": 0,
            "cnn_label": None,
        }

    audio_class = mfcc_result.get("audio_class", "QUIET")
    distress = bool(chicks_present and mfcc_result.get("distress", False))
    score = float(mfcc_result.get("distress_score", 0.0))
    cnn_label = None

    if cnn_result and cnn_result.get("available"):
        cnn_label = cnn_result.get("label")
        probs = cnn_result.get("probabilities") or {}
        unhealthy_p = float(probs.get("Unhealthy", 0.0))
        if chicks_present and cnn_label == "Unhealthy" and unhealthy_p >= 0.60 and audio_class in ("DISTRESS_CHIRPING", "CALM_CHIRPING"):
            distress = True
            audio_class = "DISTRESS_CHIRPING"
            score = max(score, unhealthy_p)

    return {
        "audio_class": audio_class,
        "audio_valid": bool(mfcc_result.get("audio_valid", False)),
        "distress": distress,
        "distress_score": round(max(0.0, min(1.0, score)), 4),
        "audio_vote": 1 if distress else int(mfcc_result.get("audio_vote", 0)),
        "cnn_label": cnn_label,
    }
