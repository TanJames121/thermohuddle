"""Four-stage offline ablation replay harness & Cohen's kappa (Thesis Section 3.6).

Replays identical held-out events at equal decision deadlines across:
- Stage A: 4 floor probes + age-based schedule + inner PID only
- Stage B: Stage A + simple camera counts near lamp vs walls
- Stage C: Stage B + spatial dispersion metrics (NND, Ripley's K/L, Clark-Evans R, 4x4 H')
- Stage D: Stage C + audio modality (full cross-modal supervisory fusion)
"""
from collections import Counter
from typing import Dict, Iterable, List, Sequence

import numpy as np

import spatial_metrics
import th_brain


VALID_STATES = ("COMFY", "COLD", "HOT", "DRAFT", "CROWDING")


def cohens_kappa(labels_a: Sequence[str], labels_b: Sequence[str]) -> dict:
    """Compute Cohen's kappa between two independent blind observers."""
    if len(labels_a) != len(labels_b):
        raise ValueError("observer label sequences must have equal length")
    n = len(labels_a)
    if n == 0:
        return {"kappa": 0.0, "p_o": 0.0, "p_e": 0.0, "n": 0, "meets_threshold": False}
    classes = sorted(set(labels_a) | set(labels_b))
    p_o = sum(1 for a, b in zip(labels_a, labels_b) if a == b) / n
    ca = Counter(labels_a)
    cb = Counter(labels_b)
    p_e = sum((ca[c] / n) * (cb[c] / n) for c in classes)
    kappa = 1.0 if p_e >= 1.0 - 1e-12 else (p_o - p_e) / (1.0 - p_e)
    return {
        "kappa": round(float(kappa), 4),
        "p_o": round(float(p_o), 4),
        "p_e": round(float(p_e), 4),
        "n": n,
        "meets_threshold": bool(kappa >= 0.80),
    }


def _macro_f1(y_true: Sequence[str], y_pred: Sequence[str]) -> float:
    classes = sorted(set(y_true))
    if not classes:
        return 0.0
    f1s = []
    for c in classes:
        tp = sum(1 for yt, yp in zip(y_true, y_pred) if yt == c and yp == c)
        fp = sum(1 for yt, yp in zip(y_true, y_pred) if yt != c and yp == c)
        fn = sum(1 for yt, yp in zip(y_true, y_pred) if yt == c and yp != c)
        denom = 2 * tp + fp + fn
        f1s.append((2 * tp / denom) if denom > 0 else 0.0)
    return round(float(sum(f1s) / len(f1s)), 4)


def _classify_stage_b(pts: np.ndarray, floor_pv: float, baseline_c: float) -> tuple[str, float]:
    """Simple camera counts near lamp (r < 20 cm) vs walls (|x| > 35 or |z| > 28)."""
    if len(pts) < 3:
        return ("COLD" if floor_pv < baseline_c - 1.5 else "HOT" if floor_pv > baseline_c + 1.5 else "COMFY"), 0.45
    r = np.hypot(pts[:, 0], pts[:, 1])
    lamp_frac = float((r < 20.0).mean())
    wall_frac = float(((np.abs(pts[:, 0]) > 35.0) | (np.abs(pts[:, 1]) > 28.0)).mean())
    if lamp_frac >= 0.70:
        return "COLD", 0.65
    if wall_frac >= 0.70:
        return "HOT", 0.65
    return "COMFY", 0.70


def _classify_stage_c(metrics: dict, floor_pv: float, baseline_c: float) -> tuple[str, float, float]:
    """Spatial dispersion metrics (NND, Clark-Evans R, Ripley's L-r, 4x4 Shannon H')."""
    if metrics["max_cell_fraction"] > 0.45:
        return "CROWDING", 0.90, 0.90
    if metrics["centroid_offset_cm"] > 18.0 and metrics["shannon_evenness"] < 0.75:
        return "DRAFT", 0.75, 0.75
    if metrics["clark_evans_r"] < 0.75 and metrics["ripleys"][10.0]["L_minus_r"] > 2.0:
        return "COLD", 0.85, 0.85
    if metrics["clark_evans_r"] > 1.15 and metrics["shannon_evenness"] >= 0.75 and metrics["centroid_offset_cm"] < 15.0:
        # Check if spread to perimeter (hot) vs even (comfy)
        return ("HOT" if floor_pv >= baseline_c + 1.0 else "COMFY"), 0.80, 0.80
    if metrics["shannon_evenness"] >= 0.75:
        return "COMFY", 0.80, 0.80
    return "COMFY", 0.50, 0.50


def _summarize_stage(name: str, preds: List[str], truths: List[str], trim_dirs: List[int],
                     uncertain_count: int, total_hours: float) -> dict:
    missed = 0
    false_alerts = 0
    wrong_dir_trims = 0
    for pred, truth, tdir in zip(preds, truths, trim_dirs):
        if truth != "COMFY" and pred == "COMFY":
            missed += 1
        if truth == "COMFY" and pred != "COMFY":
            false_alerts += 1
        expected_dir = 1 if truth == "COLD" else (-1 if truth == "HOT" else 0)
        if tdir != 0 and tdir != expected_dir:
            wrong_dir_trims += 1
    correct = sum(1 for p, t in zip(preds, truths) if p == t)
    n = len(truths)
    return {
        "stage": name,
        "events": n,
        "accuracy": round(correct / n, 4) if n else 0.0,
        "macro_f1": _macro_f1(truths, preds),
        "missed_events": missed,
        "false_alerts": false_alerts,
        "false_alerts_per_hour": round(false_alerts / max(1e-6, total_hours), 3),
        "wrong_direction_trims": wrong_dir_trims,
        "uncertain_decisions": uncertain_count,
    }


def run_ablation_replay(events: Sequence[dict]) -> Dict[str, dict]:
    """Replay identical held-out events across Stages A, B, C, and D."""
    if not events:
        return {s: _summarize_stage(s, [], [], [], 0, 0.0) for s in ("A", "B", "C", "D")}

    ts_list = [float(e["ts"]) for e in events]
    total_hours = max(1 / 3600.0, (max(ts_list) - min(ts_list)) / 3600.0)
    truths = [str(e["ground_truth"]) for e in events]

    # Stage A: 4 floor probes + PID only (no camera, no audio)
    preds_a, dirs_a = [], []
    for e in events:
        pv = float(np.median(e["probe_temps"]))
        sp = float(e["baseline_c"])
        if pv < sp - 1.5:
            preds_a.append("COLD")
        elif pv > sp + 1.5:
            preds_a.append("HOT")
        else:
            preds_a.append("COMFY")
        dirs_a.append(0)

    # Stage B: Stage A + simple camera counts near lamp vs walls
    preds_b, dirs_b, unc_b = [], [], 0
    for e in events:
        pv = float(np.median(e["probe_temps"]))
        sp = float(e["baseline_c"])
        pts = np.asarray(e.get("points_cm", []), dtype=float)
        if pts.size == 0:
            pts = np.empty((0, 2), dtype=float)
        pred_b, conf_b = _classify_stage_b(pts, pv, sp)
        preds_b.append(pred_b)
        if conf_b < 0.60:
            unc_b += 1
            dirs_b.append(0)
        else:
            dirs_b.append(1 if pred_b == "COLD" else (-1 if pred_b == "HOT" else 0))

    # Stage C: Stage B + spatial dispersion metrics (no audio)
    preds_c, dirs_c, unc_c = [], [], 0
    brain_c = th_brain.SupervisoryBrain()
    for e in events:
        pv = float(np.median(e["probe_temps"]))
        sp = float(e["baseline_c"])
        pts = e.get("points_cm", [])
        m = spatial_metrics.compute_all_metrics(pts)
        cand, v_supp, _ = _classify_stage_c(m, pv, sp)
        t_supp = min(1.0, abs(pv - sp) / 2.0) if cand in ("COLD", "HOT") else 0.8
        t_dir = 1 if pv < sp - 0.5 else (-1 if pv > sp + 0.5 else 0)
        v_dir = 1 if cand == "COLD" else (-1 if cand == "HOT" else 0)
        prev_trim = brain_c.trim_c
        ev = brain_c.evaluate_window(
            now=float(e["ts"]),
            baseline_c=sp,
            candidate_state="COMFY" if cand == "CROWDING" else cand,
            supports={"thermal": t_supp, "vision": v_supp},
            direction_votes={"thermal": t_dir, "vision": v_dir},
            valid_modalities={"thermal", "vision"},
            max_cell_frac=m["max_cell_fraction"],
            nh3_ppm=float(e.get("nh3_ppm", 0.0)),
        )
        preds_c.append("CROWDING" if m["max_cell_fraction"] > 0.45 else cand)
        if ev["uncertain"]:
            unc_c += 1
        delta = ev["trim_c"] - prev_trim
        dirs_c.append(1 if delta > 1e-6 else (-1 if delta < -1e-6 else 0))

    # Stage D: Stage C + audio modality (full cross-modal supervisory fusion)
    preds_d, dirs_d, unc_d = [], [], 0
    brain_d = th_brain.SupervisoryBrain()
    for e in events:
        pv = float(np.median(e["probe_temps"]))
        sp = float(e["baseline_c"])
        pts = e.get("points_cm", [])
        m = spatial_metrics.compute_all_metrics(pts)
        cand, v_supp, _ = _classify_stage_c(m, pv, sp)
        t_supp = min(1.0, abs(pv - sp) / 2.0) if cand in ("COLD", "HOT") else 0.8
        t_dir = 1 if pv < sp - 0.5 else (-1 if pv > sp + 0.5 else 0)
        v_dir = 1 if cand == "COLD" else (-1 if cand == "HOT" else 0)
        valid = {"thermal", "vision"}
        supports = {"thermal": t_supp, "vision": v_supp}
        votes = {"thermal": t_dir, "vision": v_dir}
        if e.get("audio_valid", False):
            valid.add("audio")
            supports["audio"] = float(e.get("audio_support", 0.0))
            votes["audio"] = int(e.get("audio_vote", 0))
        prev_trim = brain_d.trim_c
        ev = brain_d.evaluate_window(
            now=float(e["ts"]),
            baseline_c=sp,
            candidate_state="COMFY" if cand == "CROWDING" else cand,
            supports=supports,
            direction_votes=votes,
            valid_modalities=valid,
            max_cell_frac=m["max_cell_fraction"],
            nh3_ppm=float(e.get("nh3_ppm", 0.0)),
        )
        preds_d.append("CROWDING" if m["max_cell_fraction"] > 0.45 else cand)
        if ev["uncertain"]:
            unc_d += 1
        delta = ev["trim_c"] - prev_trim
        dirs_d.append(1 if delta > 1e-6 else (-1 if delta < -1e-6 else 0))

    return {
        "A": _summarize_stage("A", preds_a, truths, dirs_a, 0, total_hours),
        "B": _summarize_stage("B", preds_b, truths, dirs_b, unc_b, total_hours),
        "C": _summarize_stage("C", preds_c, truths, dirs_c, unc_c, total_hours),
        "D": _summarize_stage("D", preds_d, truths, dirs_d, unc_d, total_hours),
    }
