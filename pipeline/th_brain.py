"""Supervisory finite state machine (th-brain) for ThermoHuddle.

Implements:
- 30-second observation windows and 4-of-5 window agreement.
- Cross-modal confidence gate: C = sum(w_m * s_m) / sum(w_m) >= 0.60 over valid
  modalities A <= {thermal, vision, audio} with dynamic re-normalization.
- Bounded +-2.0 C setpoint trim (10-min dwell, 1.0 C/h rate limit, fan blanking).
- Deterministic >45% max-cell crowding rule (alert only, never turns on fan).
- Draft detection (alert only, trim step = 0.0).
- P0-P4 priority arbitration with auditable control_event records.
"""
from collections import Counter, deque
from dataclasses import dataclass
from typing import Dict, Optional


DEFAULT_WEIGHTS = {"thermal": 0.45, "vision": 0.35, "audio": 0.20}
VALID_CANDIDATES = ("COMFY", "COLD", "HOT", "DRAFT")
TRIM_STEP = {"COMFY": 0.0, "COLD": 0.5, "HOT": -0.5, "DRAFT": 0.0}


def compute_cross_modal_confidence(
    supports: Dict[str, float],
    valid_modalities: set,
    weights: Optional[Dict[str, float]] = None,
) -> dict:
    """Compute C = sum(w * s) / sum(w) over valid modalities A with re-normalization."""
    w_map = dict(weights or DEFAULT_WEIGHTS)
    active = [m for m in ("thermal", "vision", "audio") if m in valid_modalities and w_map.get(m, 0.0) > 0]
    if not active:
        return {"confidence": 0.0, "weights": {}, "active_modalities": []}
    w_sum = sum(w_map[m] for m in active)
    norm_weights = {m: w_map[m] / w_sum for m in active}
    conf = sum(norm_weights[m] * max(0.0, min(1.0, float(supports.get(m, 0.0)))) for m in active)
    return {
        "confidence": float(conf),
        "weights": norm_weights,
        "active_modalities": active,
    }


@dataclass
class BrainConfig:
    window_s: float = 30.0
    agree_required: int = 4
    history_len: int = 5
    min_confidence: float = 0.60
    trim_limit_c: float = 2.0
    dwell_s: float = 600.0
    rate_limit_c_per_h: float = 1.0
    fan_blank_s: float = 600.0
    camera_decay_s: float = 1800.0
    crowding_cell_frac: float = 0.45
    nh3_warn_ppm: float = 25.0


class SupervisoryBrain:
    """Deterministic rule-based outer supervisory loop (P0-P4)."""

    def __init__(self, cfg: Optional[BrainConfig] = None):
        self.cfg = cfg or BrainConfig()
        self.history = deque(maxlen=self.cfg.history_len)
        self.trim_c = 0.0
        self.last_trim_ts: Optional[float] = None
        self.rate_window = []  # list of (ts, delta_c)
        self.fan_blank_until = 0.0
        self.cam_lost_ts: Optional[float] = None
        self.trim_at_cam_loss = 0.0
        self.crowding_active = False

    def note_fan_active(self, now: float):
        self.fan_blank_until = max(self.fan_blank_until, now + self.cfg.fan_blank_s)

    def acknowledge_crowding(self):
        self.crowding_active = False

    def evaluate_window(
        self,
        *,
        now: float,
        baseline_c: float,
        candidate_state: str,
        supports: Dict[str, float],
        direction_votes: Dict[str, int],
        valid_modalities: set,
        max_cell_frac: float,
        nh3_ppm: Optional[float] = None,
        p0_tripped: bool = False,
        p1_tripped: bool = False,
        feeding_bias_detected: bool = False,
        ambient_temp_c: Optional[float] = None,
        comfort_score: Optional[float] = None,
        audio_class: str = "QUIET",
        brooding_day: int = 1,
    ) -> dict:
        """Evaluate one 30-second window and return an auditable control_event."""
        cfg = self.cfg
        rule = "P4_SCHEDULE"
        uncertain = False
        fan_request = False
        alerts = []

        if feeding_bias_detected:
            alerts.append("FEEDING_ACTIVITY")

        # Deterministic >45% crowding rule (suppressed if normal feeding/drinking unless >65% pile-up)
        if max_cell_frac > cfg.crowding_cell_frac:
            if not (feeding_bias_detected and max_cell_frac <= 0.65):
                self.crowding_active = True
                alerts.append("CROWDING_RISK")

        if candidate_state == "DRAFT":
            alerts.append("DRAFT_SUSPECTED")

        # Tropical location check: brooder cannot cool below ambient room air at 0% lamp duty
        if (ambient_temp_c is not None and candidate_state == "HOT"
                and ambient_temp_c >= (baseline_c + self.trim_c - 0.5)):
            fan_request = True
            self.note_fan_active(now)
            alerts.append("AMBIENT_COOLING_LIMITED")

        # P2 ammonia hazard response (separate from crowding; crowding does NOT trigger fan)
        if nh3_ppm is None:
            alerts.append("NH3_UNAVAILABLE")
        elif nh3_ppm >= cfg.nh3_warn_ppm:
            fan_request = True
            self.note_fan_active(now)
            alerts.append("NH3_ELEVATED")

        # Cross-modal confidence gate
        gate = compute_cross_modal_confidence(supports, valid_modalities)
        vision_valid = "vision" in valid_modalities
        if not vision_valid:
            if self.cam_lost_ts is None:
                self.cam_lost_ts = now
                self.trim_at_cam_loss = self.trim_c
            dt = max(0.0, now - self.cam_lost_ts)
            if dt >= cfg.camera_decay_s:
                self.trim_c = 0.0
            else:
                self.trim_c = self.trim_at_cam_loss * (1.0 - dt / cfg.camera_decay_s)
            uncertain = True
            rule = "CAMERA_LOST_DECAY"
        else:
            self.cam_lost_ts = None

        step_c = TRIM_STEP.get(candidate_state, 0.0)
        desired_dir = 1 if step_c > 0 else (-1 if step_c < 0 else 0)
        agreeing_modalities = sum(
            1 for m in gate["active_modalities"]
            if desired_dir != 0 and direction_votes.get(m, 0) == desired_dir
        )

        # Record window vote if vision is valid and state is known
        confirmed_state = None
        if vision_valid and candidate_state in VALID_CANDIDATES:
            self.history.append(candidate_state)
            if len(self.history) == cfg.history_len:
                winner, count = Counter(self.history).most_common(1)[0]
                if count >= cfg.agree_required:
                    confirmed_state = winner

        # Apply bounded trim only if all safety gates pass
        if (vision_valid and confirmed_state == candidate_state and desired_dir != 0
                and not p0_tripped and not p1_tripped):
            if feeding_bias_detected and confirmed_state == "COLD":
                uncertain = True
                rule = "FEEDING_DRINKING_BIAS_SUPPRESSED"
            else:
                fan_blanked = (now < self.fan_blank_until) and (confirmed_state in ("COLD", "DRAFT"))
                if fan_blanked:
                    uncertain = True
                    rule = "FAN_BLANKED"
                elif gate["confidence"] < cfg.min_confidence or agreeing_modalities < 2:
                    uncertain = True
                    rule = "GATE_UNCERTAIN"
                else:
                    if self.last_trim_ts is None or (now - self.last_trim_ts) >= cfg.dwell_s:
                        self.rate_window = [(t, d) for (t, d) in self.rate_window if t > now - 3600.0]
                        proposed = max(-cfg.trim_limit_c, min(cfg.trim_limit_c, self.trim_c + TRIM_STEP[candidate_state]))
                        delta = proposed - self.trim_c
                        trailing = sum(abs(d) for _, d in self.rate_window)
                        if abs(delta) > 1e-9 and (trailing + abs(delta)) <= cfg.rate_limit_c_per_h + 1e-9:
                            self.trim_c = proposed
                            self.last_trim_ts = now
                            self.rate_window.append((now, delta))
                            rule = "P3_BOUNDED_TRIM"
                        elif abs(delta) > 1e-9:
                            rule = "RATE_LIMITED"
                    else:
                        rule = "DWELL_ACTIVE"

        if candidate_state == "DRAFT" or p0_tripped or p1_tripped:
            self.trim_c = self.trim_at_cam_loss = 0.0
        if p0_tripped or p1_tripped or not vision_valid:
            self.history.clear()
        # P0-P4 priority arbitration
        heater_allowed = True
        if p0_tripped:
            rule = "P0_KSD301_INTERLOCK"
            heater_allowed = False
            alerts.append("P0_HARDWARE_CUTOFF")
        elif p1_tripped:
            rule = "P1_SOFTWARE_OVERTEMP"
            heater_allowed = False
            fan_request = True
            alerts.append("P1_OVERTEMP_SHUTOFF")
        elif fan_request:
            rule = "P2_AMMONIA_VENT"

        if max_cell_frac > cfg.crowding_cell_frac and fan_request:
            alerts.append("FAN_INHIBITED_CROWDING")
            fan_request = False
            if not (p0_tripped or p1_tripped):
                rule = "FAN_INHIBITED_CROWDING"
        return {
            "ts": now,
            "baseline_c": baseline_c,
            "nh3_ppm": nh3_ppm,
            "trim_c": round(self.trim_c, 4),
            "target_setpoint_c": round(baseline_c + self.trim_c, 4),
            "confirmed_state": confirmed_state,
            "confidence": round(gate["confidence"], 4),
            "weights": gate["weights"],
            "uncertain": uncertain,
            "crowding_active": self.crowding_active,
            "feeding_bias_detected": bool(feeding_bias_detected),
            "comfort_score": comfort_score,
            "audio_class": audio_class,
            "brooding_day": int(brooding_day),
            "fan_request": fan_request,
            "heater_allowed": heater_allowed,
            "rule": rule,
            "alerts": alerts,
        }
