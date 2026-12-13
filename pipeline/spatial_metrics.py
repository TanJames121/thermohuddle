"""Spatial point-pattern dispersion metrics for ThermoHuddle (100 x 80 cm floor).

Implements Nearest-Neighbor Distance (NND), Clark-Evans Aggregation Index (R),
Ripley's K / L(r), and 4x4 Shannon Occupancy Evenness (H') in true physical cm.
"""
import math
from typing import Iterable, Sequence

import numpy as np


FLOOR_WIDTH_CM = 100.0
FLOOR_DEPTH_CM = 80.0


def from_normalized_square(
    points: Iterable[Sequence[float]],
    width_cm: float = FLOOR_WIDTH_CM,
    depth_cm: float = FLOOR_DEPTH_CM,
) -> np.ndarray:
    """Convert [-50, 50]^2 homography coordinates into physical cm [-W/2, W/2] x [-D/2, D/2]."""
    arr = np.asarray(list(points), dtype=float)
    if arr.size == 0:
        return np.empty((0, 2), dtype=float)
    if arr.ndim != 2 or arr.shape[1] != 2:
        raise ValueError("points must have shape (N, 2)")
    if not np.isfinite(arr).all():
        raise ValueError("points must be finite")
    out = arr.copy()
    out[:, 0] = arr[:, 0] * (width_cm / 100.0)
    out[:, 1] = arr[:, 1] * (depth_cm / 100.0)
    return out


def _as_points(points: Iterable[Sequence[float]]) -> np.ndarray:
    arr = np.asarray(list(points), dtype=float)
    if arr.size == 0:
        return np.empty((0, 2), dtype=float)
    if arr.ndim != 2 or arr.shape[1] != 2:
        raise ValueError("points must have shape (N, 2)")
    if not np.isfinite(arr).all():
        raise ValueError("points must be finite")
    return arr


def nnd_stats(points: Iterable[Sequence[float]]) -> dict:
    """Compute mean, median, and coefficient of variation of Nearest-Neighbor Distance (cm)."""
    pts = _as_points(points)
    if len(pts) < 2:
        return {"mean_cm": 0.0, "median_cm": 0.0, "cov": 0.0}
    d2 = ((pts[:, None, :] - pts[None, :, :]) ** 2).sum(axis=-1)
    np.fill_diagonal(d2, np.inf)
    d = np.sqrt(d2.min(axis=1))
    mean = float(d.mean())
    cov = float(d.std() / mean) if mean > 0 else 0.0
    return {"mean_cm": mean, "median_cm": float(np.median(d)), "cov": cov}


def clark_evans_r(
    points: Iterable[Sequence[float]],
    width_cm: float = FLOOR_WIDTH_CM,
    depth_cm: float = FLOOR_DEPTH_CM,
) -> float:
    """Clark-Evans aggregation index R = mean_NND / (0.5 * sqrt(A / n)).

    R < 1 indicates clustering, R ~ 1 randomness, R > 1 uniform dispersion.
    """
    pts = _as_points(points)
    n = len(pts)
    if n < 2:
        return 1.0
    area_cm2 = float(width_cm) * float(depth_cm)
    expected_nnd_cm = 0.5 * math.sqrt(area_cm2 / n)
    if expected_nnd_cm <= 0:
        return 1.0
    return float(nnd_stats(pts)["mean_cm"] / expected_nnd_cm)


def ripleys_k_and_l(
    points: Iterable[Sequence[float]],
    radii_cm: Sequence[float] = (10.0, 20.0, 30.0),
    width_cm: float = FLOOR_WIDTH_CM,
    depth_cm: float = FLOOR_DEPTH_CM,
) -> dict:
    """Compute isotropic-uncorrected Ripley's K(r) and L(r) = sqrt(K(r) / pi).

    Under CSR, K(r) = pi * r^2 and L(r) - r = 0; L(r) - r > 0 indicates clustering.
    """
    pts = _as_points(points)
    n = len(pts)
    area_cm2 = float(width_cm) * float(depth_cm)
    out = {}
    if n < 2:
        for r in radii_cm:
            rf = float(r)
            out[rf] = {"K": 0.0, "L": 0.0, "L_minus_r": -rf}
        return out
    d2 = ((pts[:, None, :] - pts[None, :, :]) ** 2).sum(axis=-1)
    np.fill_diagonal(d2, np.inf)
    dists = np.sqrt(d2)
    for r in radii_cm:
        rf = float(r)
        if rf <= 0 or not math.isfinite(rf):
            raise ValueError("radii must be positive finite numbers")
        pair_count = int((dists <= rf).sum())
        k_val = (area_cm2 / (n * (n - 1))) * pair_count
        l_val = math.sqrt(k_val / math.pi)
        out[rf] = {
            "K": float(k_val),
            "L": float(l_val),
            "L_minus_r": float(l_val - rf),
        }
    return out


def _grid_counts(
    pts: np.ndarray,
    grid: int = 4,
    width_cm: float = FLOOR_WIDTH_CM,
    depth_cm: float = FLOOR_DEPTH_CM,
) -> np.ndarray:
    counts = np.zeros((grid, grid), dtype=int)
    if len(pts) == 0:
        return counts
    x_norm = (pts[:, 0] + width_cm / 2.0) / width_cm
    z_norm = (pts[:, 1] + depth_cm / 2.0) / depth_cm
    ix = np.clip((x_norm * grid).astype(int), 0, grid - 1)
    iz = np.clip((z_norm * grid).astype(int), 0, grid - 1)
    np.add.at(counts, (iz, ix), 1)
    return counts


def shannon_entropy_grid(
    points: Iterable[Sequence[float]],
    grid: int = 4,
    width_cm: float = FLOOR_WIDTH_CM,
    depth_cm: float = FLOOR_DEPTH_CM,
) -> float:
    """Normalized 4x4 Shannon occupancy evenness H' in [0, 1]."""
    pts = _as_points(points)
    n = len(pts)
    if n <= 1:
        return 0.0
    counts = _grid_counts(pts, grid=grid, width_cm=width_cm, depth_cm=depth_cm)
    p = counts[counts > 0] / n
    h = -float((p * np.log(p)).sum())
    denom = math.log(min(grid * grid, n))
    if denom <= 0:
        return 0.0
    return float(max(0.0, min(1.0, h / denom)))


def max_cell_fraction(
    points: Iterable[Sequence[float]],
    grid: int = 4,
    width_cm: float = FLOOR_WIDTH_CM,
    depth_cm: float = FLOOR_DEPTH_CM,
) -> float:
    """Fraction of detected chicks in the single busiest grid cell."""
    pts = _as_points(points)
    if len(pts) == 0:
        return 0.0
    counts = _grid_counts(pts, grid=grid, width_cm=width_cm, depth_cm=depth_cm)
    return float(counts.max() / len(pts))


def compute_all_metrics(
    points: Iterable[Sequence[float]],
    width_cm: float = FLOOR_WIDTH_CM,
    depth_cm: float = FLOOR_DEPTH_CM,
    radii_cm: Sequence[float] = (10.0, 20.0, 30.0),
) -> dict:
    """Compute the full Thesis spatial dispersion feature dictionary."""
    pts = _as_points(points)
    nnd = nnd_stats(pts)
    centroid_cm = float(np.hypot(*pts.mean(axis=0))) if len(pts) else 0.0
    return {
        "count": int(len(pts)),
        "nnd_mean_cm": nnd["mean_cm"],
        "nnd_median_cm": nnd["median_cm"],
        "nnd_cov": nnd["cov"],
        "clark_evans_r": clark_evans_r(pts, width_cm=width_cm, depth_cm=depth_cm),
        "ripleys": ripleys_k_and_l(pts, radii_cm=radii_cm, width_cm=width_cm, depth_cm=depth_cm),
        "shannon_evenness": shannon_entropy_grid(pts, width_cm=width_cm, depth_cm=depth_cm),
        "max_cell_fraction": max_cell_fraction(pts, width_cm=width_cm, depth_cm=depth_cm),
        "centroid_offset_cm": centroid_cm,
    }
