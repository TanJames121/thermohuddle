"""th-sensord daemon runner (ZERO AI imports).

Owns ESP32 floor/env readings, age baseline + brain watchdog, P1 safety shutoff,
and inner PID dimmer loop. Publishes telemetry/env & status over MQTT.
"""
import json
import logging
import time
from typing import Callable, Optional, Sequence

from th_sensord_core import SensorDaemonConfig, SensorDaemonController, age_baseline_setpoint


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
        """Accept bounded trim from th-brain; clamp strictly within +-trim_limit_c."""
        if isinstance(trim_c, (int, float)) and not isinstance(trim_c, bool):
            val = float(trim_c)
            if -self.trim_limit_c <= val <= self.trim_limit_c:
                self.brain_trim_c = val
                self.last_brain_ts = float(now)

    def receive_trim(self, data, *, now: float):
        if not isinstance(data, dict):
            return
        ts = data.get("ts")
        trim = data.get("trim_c")
        if isinstance(ts, bool) or not isinstance(ts, (int, float)):
            return
        if not isinstance(trim, (int, float)) or not now - self.brain_watchdog_s < ts <= now:
            return
        if self.last_brain_ts is None or ts > self.last_brain_ts:
            self.on_brain_trim(trim, now=ts)

    def active_trim(self, now: float) -> float:
        if self.last_brain_ts is None or not 0 <= now - self.last_brain_ts < self.brain_watchdog_s:
            return 0.0
        return self.brain_trim_c

    def process_sample(self, sample, *, now, day, dt_s=2.0):
        ts = sample.get('ts')
        if (sample.get('available') is not True or type(ts) not in (float, int)
                or not now - 10 <= ts <= now):
            sample = {}
        floor = sample.get('floor_c') or {}
        return self.process_cycle([floor.get(z) for z in 'ABCD'], day=day, now=now,
            sample_ts=sample.get('ts'), dt_s=dt_s, fan_on=sample.get('fan_on'),
            p0_ksd301_tripped=sample.get('p0_tripped', False),
            ambient_temp_c=sample.get('ambient_temp_c'), humidity_pct=sample.get('humidity_pct'),
            nh3_rel_ppm=sample.get('nh3_rel_ppm'))

    def process_cycle(
        self,
        readings: Sequence[Optional[float]],
        *,
        day: int,
        now: float,
        dt_s: float = 2.0,
        ambient_temp_c: Optional[float] = None,
        humidity_pct: Optional[float] = None,
        nh3_rel_ppm: Optional[float] = None,
        sample_ts: Optional[float] = None,
        fan_on: Optional[bool] = None,
        p0_ksd301_tripped: bool = False,
    ) -> dict:
        baseline_c = age_baseline_setpoint(day)
        applied_trim = self.active_trim(now)
        active_sp = baseline_c + applied_trim
        out = self.controller.step(
            readings,
            active_sp,
            now,
            dt_s=dt_s,
            p0_ksd301_tripped=p0_ksd301_tripped,
        )
        env_payload = {
            "v": 1,
            "ts": sample_ts if sample_ts is not None else now,
            "day": int(day),
            "baseline_c": baseline_c,
            "trim_c": round(applied_trim, 3),
            "setpoint_c": round(active_sp, 3),
            "pv_c": out["pv_c"],
            "floor_c": {z: readings[i] for i, z in enumerate("ABCD") if i < len(readings)},
            "ambient_temp_c": ambient_temp_c,
            "humidity_pct": humidity_pct,
            "nh3_rel_ppm": nh3_rel_ppm,
            "fan_on": fan_on,
            "observation_only": True,
            "duty_pct": out["duty_pct"],
            "heater_allowed": out["heater_allowed"],
            "p1_tripped": out["p1_tripped"],
            "p0_tripped": out["p0_tripped"],
            "probe_fault": out["probe_fault"],
            "under_temp_alert": out["under_temp_alert"],
        }
        self.publish("thermohuddle/telemetry/env", env_payload)
        if out["p0_tripped"] or out["p1_tripped"] or out["probe_fault"] or out["under_temp_alert"]:
            self.publish("thermohuddle/status", {"ts": env_payload["ts"], **out})
        return env_payload


def main() -> int:
    import argparse
    import paho.mqtt.client as mqtt  # type: ignore
    from esp32_sensor_bridge import ESP32SerialReader

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--day", type=int, default=1)
    parser.add_argument("--mqtt-host", default="localhost")
    parser.add_argument("--mqtt-port", type=int, default=1883)
    parser.add_argument("--serial-port", default=None)
    parser.add_argument("--interval", type=float, default=2.0)
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    client = mqtt.Client()
    daemon = SensorDaemon(lambda topic, payload: client.publish(topic, json.dumps(payload)))

    def on_message(_client, _userdata, msg):
        if not msg.retain and msg.topic == "thermohuddle/control/setpoint":
            try:
                data = json.loads(msg.payload.decode("utf-8", errors="ignore"))
                daemon.receive_trim(data, now=time.time())
            except Exception:
                pass

    client.on_message = on_message
    def on_connect(connected, _userdata, _flags, rc, *_):
        if rc == 0:
            connected.subscribe("thermohuddle/control/setpoint")

    client.on_connect = on_connect
    client.connect_async(args.mqtt_host, args.mqtt_port, 30)
    client.loop_start()
    esp32 = ESP32SerialReader(port=args.serial_port)
    try:
        while True:
            now = time.time()
            sample = esp32.latest(now=now) or {}
            daemon.process_sample(sample, now=now, day=args.day, dt_s=args.interval)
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
