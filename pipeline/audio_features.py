"""Pure-NumPy 16 kHz log-mel feature extraction for ThermoHuddle chick distress audio.

Single source of truth shared between Colab training and Raspberry Pi 5 inference.
"""
import math
from typing import List

import numpy as np


FEATURE_SPEC = {
    "sample_rate": 16000,
    "window_samples": 16000,
    "n_fft": 512,
    "win_length": 400,
    "hop_length": 160,
    "n_mels": 64,
    "fmin": 200.0,
    "fmax": 8000.0,
    "log": "10log10(mel+1e-10)",
    "norm": "per_clip_mean_sub",
    "frames": 98,
}

_MEL_FB_CACHE = None
_HANN_WIN_CACHE = None


def _hz_to_mel(hz: np.ndarray) -> np.ndarray:
    return 2595.0 * np.log10(1.0 + hz / 700.0)


def _mel_to_hz(mel: np.ndarray) -> np.ndarray:
    return 700.0 * (10.0 ** (mel / 2595.0) - 1.0)


def _mel_fb() -> np.ndarray:
    """Return cached vectorized HTK triangular mel filterbank of shape (64, 257)."""
    global _MEL_FB_CACHE
    if _MEL_FB_CACHE is not None:
        return _MEL_FB_CACHE

    sr = float(FEATURE_SPEC["sample_rate"])
    n_fft = int(FEATURE_SPEC["n_fft"])
    n_mels = int(FEATURE_SPEC["n_mels"])
    fmin = float(FEATURE_SPEC["fmin"])
    fmax = float(FEATURE_SPEC["fmax"])

    fft_freqs = np.linspace(0.0, sr / 2.0, n_fft // 2 + 1, dtype=np.float64)
    low_mel = float(_hz_to_mel(np.array(fmin, dtype=np.float64)))
    high_mel = float(_hz_to_mel(np.array(min(fmax, sr / 2.0), dtype=np.float64)))
    mel_pts = np.linspace(low_mel, high_mel, n_mels + 2, dtype=np.float64)
    hz_pts = _mel_to_hz(mel_pts)

    left = hz_pts[:-2, None]
    center = hz_pts[1:-1, None]
    right = hz_pts[2:, None]

    lower = (fft_freqs[None, :] - left) / np.maximum(center - left, 1e-12)
    upper = (right - fft_freqs[None, :]) / np.maximum(right - center, 1e-12)
    fb = np.maximum(0.0, np.minimum(lower, upper)).astype(np.float32)
    _MEL_FB_CACHE = np.ascontiguousarray(fb, dtype=np.float32)
    return _MEL_FB_CACHE


def _hann_win() -> np.ndarray:
    global _HANN_WIN_CACHE
    if _HANN_WIN_CACHE is None:
        win_len = int(FEATURE_SPEC["win_length"])
        _HANN_WIN_CACHE = np.hanning(win_len + 1)[:-1].astype(np.float32)
    return _HANN_WIN_CACHE


def logmel_16k(samples) -> np.ndarray:
    """Compute (64, 98) float32 log-mel spectrogram for a 1 s 16 kHz mono clip."""
    wav = np.asarray(samples, dtype=np.float32).reshape(-1)
    if wav.size == 0:
        wav = np.zeros(int(FEATURE_SPEC["window_samples"]), dtype=np.float32)
    else:
        wav = np.where(np.isfinite(wav), wav, np.float32(0.0))

    n_win = int(FEATURE_SPEC["window_samples"])
    if wav.size >= n_win:
        wav = wav[-n_win:]
    else:
        wav = np.pad(wav, (0, n_win - wav.size), mode="constant")

    win_len = int(FEATURE_SPEC["win_length"])
    hop_len = int(FEATURE_SPEC["hop_length"])
    n_fft = int(FEATURE_SPEC["n_fft"])
    n_frames = 1 + (n_win - win_len) // hop_len  # 98

    idx = np.arange(win_len, dtype=np.int64)[None, :] + (
        np.arange(n_frames, dtype=np.int64) * hop_len
    )[:, None]
    frames = wav[idx] * _hann_win()[None, :]

    spec = np.fft.rfft(frames, n=n_fft, axis=1)
    power = (spec.real ** 2 + spec.imag ** 2).astype(np.float32)
    mel = power @ _mel_fb().T
    log_mel = 10.0 * np.log10(mel + np.float32(1e-10))
    log_mel = log_mel - np.mean(log_mel, dtype=np.float64)
    return np.ascontiguousarray(log_mel.T, dtype=np.float32)


def split_windows(samples, sr: int = 16000) -> List[np.ndarray]:
    """Split 1-D PCM into non-overlapping full 1 s windows, newest last."""
    if isinstance(sr, bool) or not isinstance(sr, (int, np.integer)) or sr <= 0:
        raise ValueError("sr must be a positive integer")
    arr = np.asarray(samples, dtype=np.float32).reshape(-1)
    win_len = int(sr)
    n_windows = arr.size // win_len
    if n_windows <= 0:
        return []
    offset = arr.size - n_windows * win_len
    return [
        np.ascontiguousarray(arr[offset + i * win_len : offset + (i + 1) * win_len], dtype=np.float32)
        for i in range(n_windows)
    ]
