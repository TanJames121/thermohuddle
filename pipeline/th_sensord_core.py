"""Safety-critical inner thermal loop (th-sensord core) with ZERO AI imports.

Handles:
- 4-probe DS18B20 validation (rejects 85 C default, -127 C disconnect, CRC/None,
  non-finite, and >5 C median outliers while still monitoring outliers for P1).
- Age-based floor temperature schedule (34 C Day 1 -> 29 C Day 14).
- P1 software hard limits (>=38 C shutoff, <=36 C resume on all plausible probes).
- Cold-side under-temperature alert (PV < active_sp - 2.0 C for >=10 min).
- All-probes-failed fallback fixed duty + probe-fault alert.
- Inner PID dimmer loop with conditional anti-windup and slew rate limiting.
"""
from dataclasses import dataclass
import math
import statistics
from typing import Optional, Sequence


def validate_ds18b20_probes(
    readings: Sequence[Optional[float]],
    *,
    outlier_delta_c: float = 5.0,
) -> dict:
    """Validate 4x DS18B20 readings and compute median PV.

    Outliers (> outlier_delta_c from median) are excluded from `pv_c` and
    logged in `outliers`, but remain in `plausible` so P1 over-temp safety
    still monitors every plausible probe.
    """
    plausible = []
    rejected = []
    for idx, raw in enumerate(readings):
        if raw is None or isinstance(raw, bool) or not isinstance(raw, (int, float)):
            rejected.append((idx, "missing_or_type"))
            continue
        val = float(raw)
        if not math.isfinite(val):
            rejected.append((idx, "non_finite"))
            continue
        if abs(val - 85.0) < 1e-6:
            rejected.append((idx, "power_on_default_85c"))
            continue
        if val <= -126.5:
            rejected.append((idx, "disconnected_minus127c"))
            continue
        if not (-40.0 < val < 85.0):
            rejected.append((idx, "out_of_range"))
            continue
        plausible.append((idx, val))

    if not plausible:
        return {
            "pv_c": None,
            "valid_count": 0,
            "plausible": [],
            "outliers": [],
            "rejected": rejected,
            "all_failed": True,
        }

    med = statistics.median(v for _, v in plausible)
    inliers = []
    outliers = []
    for idx, val in plausible:
        if abs(val - med) > outlier_delta_c:
            outliers.append((idx, val))
        else:
            inliers.append((idx, val))

    pv = statistics.median(v for _, v in inliers) if inliers else med
    return {
        "pv_c": float(pv),
        "valid_count": len(inliers),
        "plausible": [v for _, v in plausible],
        "outliers": outliers,
        "rejected": rejected,
        "all_failed": False,
    }


def age_baseline_setpoint(
    day: int,
    *,
    day1_c: float = 34.0,
    day14_c: float = 29.0,
    total_days: int = 14,
) -> float:
    """Linear age-based floor temperature schedule ramping 34 C -> 29 C over 14 days."""
    clamped = max(1, min(total_days, int(day)))
    frac = (clamped - 1) / max(1, total_days - 1)
    return round(day1_c + (day14_c - day1_c) * frac, 3)


@dataclass
class SensorDaemonConfig:
    p1_shutoff_c: float = 38.0
    p1_resume_c: float = 36.0
    cold_alert_delta_c: float = 2.0
    cold_alert_dwell_s: float = 600.0
    fallback_duty_pct: float = 25.0
    kp: float = 0.6
    ki: float = 0.01
    kd: float = 0.0
    duty_min: float = 0.0
    duty_max: float = 100.0
    slew_per_s: float = 100.0 / 1200.0


class SensorDaemonController:
    """Deterministic P1 safety + inner PID loop (zero AI dependencies)."""

    def __init__(self, cfg: Optional[SensorDaemonConfig] = None):
        self.cfg = cfg or SensorDaemonConfig()
        self.p1_tripped = False
        self.cold_since: Optional[float] = None
        self.integral = 0.0
        self.prev_pv: Optional[float] = None
        self.duty = 0.0

    def step(
        self,
        readings: Sequence[Optional[float]],
        active_setpoint_c: float,
        now: float,
        *,
        dt_s: float = 2.0,
        p0_ksd301_tripped: bool = False,
    ) -> dict:
        cfg = self.cfg
        dt = max(1e-3, float(dt_s))
        probe_state = validate_ds18b20_probes(readings)

        # A simultaneous P0 must not conceal a P1 trip. A missing hot
        # probe isn't evidence of cooling: require all four for release.
        plausible = probe_state["plausible"]
        if any(t >= cfg.p1_shutoff_c for t in plausible):
            self.p1_tripped = True
        elif (not p0_ksd301_tripped and len(plausible) == 4
              and all(t <= cfg.p1_resume_c for t in plausible)):
            self.p1_tripped = False
        if p0_ksd301_tripped or self.p1_tripped or probe_state["all_failed"]:
            self.integral = 0.0
            self.prev_pv = None
        if p0_ksd301_tripped:
            self.duty = 0.0
            self.cold_since = None
            return {
                "duty_pct": 0.0,
                "heater_allowed": False,
                "p1_tripped": self.p1_tripped,
                "p0_tripped": True,
                "probe_fault": probe_state["all_failed"],
                "under_temp_alert": False,
                "pv_c": probe_state["pv_c"],
                "outliers": probe_state["outliers"],
            }

        if probe_state["all_failed"]:
            self.duty = 0.0 if self.p1_tripped else float(cfg.fallback_duty_pct)
            self.cold_since = None
            return {
                "duty_pct": self.duty,
                "heater_allowed": self.duty > 0,
                "p1_tripped": self.p1_tripped,
                "p0_tripped": False,
                "probe_fault": True,
                "under_temp_alert": False,
                "pv_c": None,
                "outliers": [],
            }

        pv = probe_state["pv_c"]

        if self.p1_tripped:
            self.duty = 0.0
            self.prev_pv = pv
            self.cold_since = None
            return {
                "duty_pct": 0.0,
                "heater_allowed": False,
                "p1_tripped": True,
                "p0_tripped": False,
                "probe_fault": False,
                "under_temp_alert": False,
                "pv_c": pv,
                "outliers": probe_state["outliers"],
            }

        # Cold-side under-temperature alert (flags failed lamp or tripped KSD301)
        under_temp_alert = False
        if pv < (active_setpoint_c - cfg.cold_alert_delta_c):
            if self.cold_since is None:
                self.cold_since = now
            elif (now - self.cold_since) >= cfg.cold_alert_dwell_s:
                under_temp_alert = True
        else:
            self.cold_since = None

        # Inner PID with conditional integration anti-windup
        err = active_setpoint_c - pv
        d = 0.0 if self.prev_pv is None else -(pv - self.prev_pv) / dt
        self.prev_pv = pv
        u_pre = cfg.kp * err + self.integral + cfg.kd * d
        if not ((u_pre >= cfg.duty_max and err > 0) or (u_pre <= cfg.duty_min and err < 0)):
            self.integral = max(-50.0, min(50.0, self.integral + err * cfg.ki * dt))
        u = cfg.kp * err + self.integral + cfg.kd * d
        target = max(cfg.duty_min, min(cfg.duty_max, u))
        max_step = cfg.slew_per_s * dt
        self.duty += max(-max_step, min(max_step, target - self.duty))

        return {
            "duty_pct": round(self.duty, 3),
            "heater_allowed": True,
            "p1_tripped": False,
            "p0_tripped": False,
            "probe_fault": False,
            "under_temp_alert": under_temp_alert,
            "pv_c": pv,
            "outliers": probe_state["outliers"],
        }
