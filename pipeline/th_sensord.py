"""th-sensord daemon runner (ZERO AI imports).

Owns ESP32 floor/env readings, age baseline + brain watchdog, P1 safety shutoff,
and inner PID dimmer loop. Publishes telemetry/env & status over MQTT.
"""
import json
import logging
import math
from pathlib import Path
import time
from typing import Callable, Optional, Sequence

import cohort as cohort_mod
from th_sensord_core import (
    SensorDaemonConfig,
    SensorDaemonController,
    age_baseline_setpoint,
    validate_ds18b20_probes,
)


class SensorDaemon:
    """Isolated safety-critical sensor & PID daemon with brain watchdog."""

    def __init__(
        self,
        publish_fn: Callable[[str, dict], None],
        *,
        cfg: Optional[SensorDaemonConfig] = None,
        brain_watchdog_s: float = 90.0,
        trim_limit_c: float = 2.0,
    ):
        self.publish = publish_fn
        self.controller = SensorDaemonController(cfg or SensorDaemonConfig(fallback_duty_pct=0.0))
        self.brain_watchdog_s = float(brain_watchdog_s)
        self.trim_limit_c = float(trim_limit_c)
        self.brain_trim_c = 0.0
        self.last_brain_ts: Optional[float] = None

    def on_brain_trim(self, trim_c: float, *, now: float):
        """Compatibility no-op: camera/audio/brain never adjust thermal setpoints."""
        return None

    def receive_trim(self, data, *, now: float):
        """Compatibility no-op: thermal setpoint is strictly age/sensor-only."""
        return None

    def active_trim(self, now: float) -> float:
        return 0.0

    def process_sample(self, sample, *, now, day: Optional[int], dt_s=2.0, cohort_info: Optional[dict] = None):
        if type(now) not in (int, float) or not math.isfinite(float(now)):
            raise ValueError("now must be a finite number")
        if not isinstance(sample, dict):
            sample = {}
        ts = sample.get('ts')
        if (sample.get('available') is not True or type(ts) not in (float, int)
                or not math.isfinite(float(ts))
                or not now - 10 <= ts <= now):
            sample = {}
        raw_floor = sample.get('floor_c')
        floor = raw_floor if isinstance(raw_floor, dict) else {}
        return self.process_cycle([floor.get(z) for z in 'ABCD'], day=day, now=now,
            sample_ts=sample.get('ts'), dt_s=dt_s, fan_on=sample.get('fan_on'),
            p0_ksd301_tripped=bool(sample.get('p0_tripped', False)),
            ambient_temp_c=sample.get('ambient_temp_c'), humidity_pct=sample.get('humidity_pct'),
            nh3_rel_ppm=sample.get('nh3_rel_ppm'), cohort_info=cohort_info)

    def _valid_ambient_c(self, value) -> Optional[float]:
        if value is None or isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        val = float(value)
        if not math.isfinite(val) or not (-40.0 <= val <= 85.0):
            return None
        return val

    def process_cycle(
        self,
        readings: Sequence[Optional[float]],
        *,
        day: Optional[int],
        now: float,
        dt_s: float = 2.0,
        ambient_temp_c: Optional[float] = None,
        humidity_pct: Optional[float] = None,
        nh3_rel_ppm: Optional[float] = None,
        sample_ts: Optional[float] = None,
        fan_on: Optional[bool] = None,
        p0_ksd301_tripped: bool = False,
        cohort_info: Optional[dict] = None,
    ) -> dict:
        applied_trim = 0.0
        safe_readings = list(readings)[:4] if isinstance(readings, (list, tuple)) else []
        while len(safe_readings) < 4:
            safe_readings.append(None)

        valid_day = type(day) is int and 1 <= day <= 14
        baseline_c = age_baseline_setpoint(day) if valid_day else None
        active_sp = baseline_c

        probe_state = validate_ds18b20_probes(safe_readings)
        plausible = probe_state["plausible"]
        valid_ambient = self._valid_ambient_c(ambient_temp_c)
        dht22_fault = valid_ambient is None
        ambient_inhibit = (
            valid_ambient is not None
            and baseline_c is not None
            and valid_ambient >= (baseline_c - 0.5)
        )
        floor_incomplete = len(plausible) < 4

        inhibit_reasons = []
        if not valid_day:
            inhibit_reasons.append("cohort_age_unavailable")
        if p0_ksd301_tripped:
            inhibit_reasons.append("p0_tripped")
        if floor_incomplete:
            inhibit_reasons.append("floor_probes_incomplete")
        if dht22_fault:
            inhibit_reasons.append("dht22_fault")
        if ambient_inhibit:
            inhibit_reasons.append("ambient_cooling_limit")

        cfg = self.controller.cfg
        if inhibit_reasons:
            # Always preserve P1 over-temperature latch even when other inputs are missing/inhibited.
            if any(t >= cfg.p1_shutoff_c for t in plausible):
                self.controller.p1_tripped = True
            elif (not p0_ksd301_tripped and len(plausible) == 4
                  and all(t <= cfg.p1_resume_c for t in plausible)):
                self.controller.p1_tripped = False
            if self.controller.p1_tripped and "p1_tripped" not in inhibit_reasons:
                inhibit_reasons.append("p1_tripped")
            self.controller.duty = 0.0
            self.controller.integral = 0.0
            self.controller.prev_pv = None
            self.controller.cold_since = None
            out = {
                "duty_pct": 0.0,
                "heater_allowed": False,
                "p1_tripped": self.controller.p1_tripped,
                "p0_tripped": bool(p0_ksd301_tripped),
                "probe_fault": probe_state["all_failed"],
                "under_temp_alert": False,
                "pv_c": probe_state["pv_c"],
                "outliers": probe_state["outliers"],
            }
        else:
            out = self.controller.step(
                safe_readings,
                active_sp,
                now,
                dt_s=dt_s,
                p0_ksd301_tripped=p0_ksd301_tripped,
            )
            if out["p1_tripped"]:
                inhibit_reasons.append("p1_tripped")

        env_payload = {
            "v": 1,
            "ts": sample_ts if sample_ts is not None else now,
            "day": int(day) if valid_day else None,
            "cohort_status": (cohort_info or {}).get("status") if cohort_info is not None else ("manual" if valid_day else "unavailable"),
            "baseline_c": baseline_c,
            "trim_c": round(applied_trim, 3),
            "setpoint_c": round(active_sp, 3) if active_sp is not None else None,
            "pv_c": out["pv_c"],
            "floor_c": {z: safe_readings[i] for i, z in enumerate("ABCD")},
            "ambient_temp_c": valid_ambient,
            "humidity_pct": humidity_pct,
            "nh3_rel_ppm": nh3_rel_ppm,
            "fan_on": fan_on,
            "observation_only": True,
            "duty_pct": out["duty_pct"],
            "heater_allowed": out["heater_allowed"],
            "heater_inhibited": bool(inhibit_reasons),
            "inhibit_reasons": inhibit_reasons,
            "dht22_fault": dht22_fault,
            "ambient_cooling_limit": ambient_inhibit,
            "floor_nodes_valid": len(plausible),
            "p1_tripped": out["p1_tripped"],
            "p0_tripped": out["p0_tripped"],
            "probe_fault": out["probe_fault"],
            "under_temp_alert": out["under_temp_alert"],
        }
        self.publish("thermohuddle/telemetry/env", env_payload)
        if out["p0_tripped"] or out["p1_tripped"] or out["probe_fault"] or out["under_temp_alert"] or dht22_fault or floor_incomplete:
            self.publish("thermohuddle/status", {"ts": env_payload["ts"], **out, "dht22_fault": dht22_fault, "floor_nodes_valid": len(plausible), "inhibit_reasons": inhibit_reasons})
        return env_payload


def main() -> int:
    import argparse
    import paho.mqtt.client as mqtt  # type: ignore
    from esp32_sensor_bridge import ESP32SerialReader

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--day", type=int, default=None, help="Manual day override (1..14) when not using --state-dir")
    parser.add_argument("--state-dir", type=Path, default=None, help="State dir containing cohort.json for automatic day tracking")
    parser.add_argument("--mqtt-host", default="localhost")
    parser.add_argument("--mqtt-port", type=int, default=1883)
    parser.add_argument("--serial-port", default=None)
    parser.add_argument("--interval", type=float, default=2.0)
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    client = mqtt.Client()
    daemon = SensorDaemon(lambda topic, payload: client.publish(topic, json.dumps(payload)))

    client.connect_async(args.mqtt_host, args.mqtt_port, 30)
    client.loop_start()
    esp32 = ESP32SerialReader(port=args.serial_port)
    try:
        while True:
            now = time.time()
            sample = esp32.latest(now=now) or {}
            cohort_info = None
            if args.state_dir is not None:
                cohort_info = cohort_mod.evaluate_cohort(args.state_dir, persist_high_water=True)
                active_day = cohort_info["day"] if cohort_info["eligible_for_target"] else None
            else:
                active_day = args.day
            daemon.process_sample(sample, now=now, day=active_day, dt_s=args.interval, cohort_info=cohort_info)
            time.sleep(max(0.5, args.interval))
    except KeyboardInterrupt:
        pass
    finally:
        esp32.close()
        client.loop_stop()
        client.disconnect()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
