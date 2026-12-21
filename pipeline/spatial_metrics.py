"""Spatial point-pattern dispersion metrics for ThermoHuddle (100 x 80 cm floor).

Implements Nearest-Neighbor Distance (NND), Clark-Evans Aggregation Index (R),
Ripley's K / L(r), and 4x4 Shannon Occupancy Evenness (H') in true physical cm.
"""
import math
from typing import Iterable, Optional, Sequence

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


def classify_spatial_state(
    points_cm: Iterable[Sequence[float]],
    *,
    clumping_r_max: float = 0.75,
    dispersion_r_min: float = 1.15,
    width_cm: float = FLOOR_WIDTH_CM,
    depth_cm: float = FLOOR_DEPTH_CM,
) -> dict:
    """Classify mapped physical-cm points into clumped/dispersed/normal using Clark-Evans R.

    Shared exact contract with the calibration dashboard:
    - Requires 3 <= n <= 12 mapped points (otherwise unavailable).
    - clumped iff R < clumping_r_max
    - dispersed iff R > dispersion_r_min
    - normal otherwise
    """
    pts = _as_points(points_cm)
    n = len(pts)
    if n < 3 or n > 12:
        return {
            "available": False,
            "n": n,
            "clark_evans_r": None,
            "clumped": None,
            "dispersed": None,
            "state": None,
        }
    r_val = round(clark_evans_r(pts, width_cm=width_cm, depth_cm=depth_cm), 4)
    clumped = bool(r_val < float(clumping_r_max))
    dispersed = bool(r_val > float(dispersion_r_min))
    state = "clumped" if clumped else ("dispersed" if dispersed else "normal")
    return {
        "available": True,
        "n": n,
        "clark_evans_r": r_val,
        "clumped": clumped,
        "dispersed": dispersed,
        "state": state,
    }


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


def chick_diameter_cm(day: int) -> float:
    """Estimated chick body diameter (cm) ramping 5.5 cm Day 1 -> 12.0 cm Day 14."""
    clamped = max(1, min(14, int(day)))
    return round(5.5 + (12.0 - 5.5) * ((clamped - 1) / 13.0), 3)


def classify_resource_zone_bias(
    points: Iterable[Sequence[float]],
    resource_zones: Sequence[Sequence[float]] = (),
    *,
    bias_threshold: float = 0.40,
) -> dict:
    """Detect feeding/drinking clustering bias near feeder/drinker zones.

    Each zone entry is (name, x_cm, z_cm, radius_cm).
    """
    pts = _as_points(points)
    if len(pts) == 0 or not resource_zones:
        return {
            "resource_fraction": 0.0,
            "by_zone": {},
            "feeding_bias_detected": False,
            "outside_points": pts,
        }
    by_zone = {}
    in_any = np.zeros(len(pts), dtype=bool)
    for zone in resource_zones:
        name, zx, zz, radius = str(zone[0]), float(zone[1]), float(zone[2]), float(zone[3])
        d = np.hypot(pts[:, 0] - zx, pts[:, 1] - zz)
        mask = d <= radius
        by_zone[name] = int(mask.sum())
        in_any |= mask
    frac = float(in_any.mean())
    return {
        "resource_fraction": round(frac, 4),
        "by_zone": by_zone,
        "feeding_bias_detected": bool(frac >= bias_threshold),
        "outside_points": pts[~in_any],
    }


def compute_comfort_score(
    metrics: dict,
    *,
    day: int = 1,
    audio_class: str = "QUIET",
    feeding_bias: bool = False,
) -> dict:
    """Compute a 0-100 behavioral Comfort Score and operational comfort band."""
    count = int(metrics.get("count", 0))
    if count < 2:
        return {
            "comfort_score": 50.0,
            "comfort_band": "INSUFFICIENT",
            "dispersion_subscore": 50.0,
            "spacing_subscore": 50.0,
            "symmetry_subscore": 50.0,
            "acoustic_subscore": 50.0,
        }

    evenness = float(metrics.get("shannon_evenness", 0.0))
    max_cell = float(metrics.get("max_cell_fraction", 0.0))
    r_val = float(metrics.get("clark_evans_r", 1.0))
    centroid = float(metrics.get("centroid_offset_cm", 0.0))
    center_occ = float(metrics.get("center_occupancy", 0.25))

    dispersion_sub = max(0.0, min(100.0, evenness * 100.0))
    # R < 0.75 indicates clustering; R in [0.9, 2.15] reflects random-to-uniform spacing
    spacing_sub = 100.0 if 0.90 <= r_val <= 2.15 else max(0.0, min(100.0, 100.0 - abs(r_val - 0.90) * 110.0))
    symmetry_sub = max(0.0, min(100.0, 100.0 - (centroid / 35.0) * 100.0))
    acoustic_sub = 30.0 if audio_class == "DISTRESS_CHIRPING" else (95.0 if audio_class in ("QUIET", "CALM_CHIRPING") else 75.0)

    raw_score = 0.35 * dispersion_sub + 0.30 * spacing_sub + 0.20 * symmetry_sub + 0.15 * acoustic_sub
    if max_cell > 0.45 and not feeding_bias:
        raw_score = min(raw_score, 35.0)
        band = "CROWDING_RISK"
    elif feeding_bias:
        band = "FEEDING_ACTIVITY"
    elif centroid > 18.0 and evenness < 0.75:
        band = "DRAFT_STRESS"
    elif r_val < 0.75:
        band = "COLD_STRESS"
    elif r_val > 1.35 and center_occ < 0.15:
        band = "HEAT_STRESS"
    elif raw_score >= 65.0:
        band = "THERMAL_COMFORT"
    else:
        band = "COLD_STRESS"

    return {
        "comfort_score": round(max(0.0, min(100.0, raw_score)), 2),
        "comfort_band": band,
        "dispersion_subscore": round(dispersion_sub, 2),
        "spacing_subscore": round(spacing_sub, 2),
        "symmetry_subscore": round(symmetry_sub, 2),
        "acoustic_subscore": round(acoustic_sub, 2),
    }


def compute_all_metrics(
    points: Iterable[Sequence[float]],
    width_cm: float = FLOOR_WIDTH_CM,
    depth_cm: float = FLOOR_DEPTH_CM,
    radii_cm: Optional[Sequence[float]] = (10.0, 20.0, 30.0),
    *,
    day: int = 1,
    resource_zones: Sequence[Sequence[float]] = (),
    audio_class: str = "QUIET",
) -> dict:
    """Compute the full Thesis spatial dispersion feature dictionary."""
    pts = _as_points(points)
    diam = chick_diameter_cm(day)
    if radii_cm is None:
        radii_use = (round(1.8 * diam, 2), round(3.5 * diam, 2), round(5.5 * diam, 2))
    else:
        radii_use = radii_cm
    nnd = nnd_stats(pts)
    centroid_cm = float(np.hypot(*pts.mean(axis=0))) if len(pts) else 0.0
    center_occ = float((np.hypot(pts[:, 0], pts[:, 1]) < 22.0).mean()) if len(pts) else 0.0
    bias = classify_resource_zone_bias(pts, resource_zones)
    metrics = {
        "count": int(len(pts)),
        "day": int(day),
        "chick_diameter_cm": diam,
        "nnd_mean_cm": nnd["mean_cm"],
        "nnd_normalized": round(nnd["mean_cm"] / diam, 4) if diam > 0 else 0.0,
        "nnd_median_cm": nnd["median_cm"],
        "nnd_cov": nnd["cov"],
        "clark_evans_r": clark_evans_r(pts, width_cm=width_cm, depth_cm=depth_cm),
        "ripleys": ripleys_k_and_l(pts, radii_cm=radii_use, width_cm=width_cm, depth_cm=depth_cm),
        "shannon_evenness": shannon_entropy_grid(pts, width_cm=width_cm, depth_cm=depth_cm),
        "max_cell_fraction": max_cell_fraction(pts, width_cm=width_cm, depth_cm=depth_cm),
        "centroid_offset_cm": centroid_cm,
        "center_occupancy": round(center_occ, 4),
        "resource_fraction": bias["resource_fraction"],
        "feeding_bias_detected": bias["feeding_bias_detected"],
    }
    comfort = compute_comfort_score(metrics, day=day, audio_class=audio_class, feeding_bias=bias["feeding_bias_detected"])
    metrics.update(comfort)
    return metrics
