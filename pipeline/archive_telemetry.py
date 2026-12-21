"""Standalone optional read-only MQTT sensor telemetry logger for ThermoHuddle archiving.

Subscribes ONLY to `thermohuddle/telemetry/env` and `thermohuddle/status` and appends
bounded JSONL records to `<capture_dir>/sensors.jsonl` (with rotation). Never publishes,
never imports control/AI code, and never alters `th-sensord` or `th-brain`.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import time
from typing import Any, Dict, Optional

ALLOWED_TOPICS = ("thermohuddle/telemetry/env", "thermohuddle/status")


class SensorTelemetryLogger:
    """Append-only rotating JSONL writer for read-only sensor telemetry."""

    def __init__(
        self,
        folder: Path,
        *,
        cycle: Optional[int] = None,
        max_bytes: int = 64 * 1024 * 1024,
        backups: int = 50,
    ) -> None:
        if cycle not in (None, 1, 2, 3, 4):
            raise ValueError("cycle must be None or 1..4")
        if max_bytes < 256 or backups < 1:
            raise ValueError("invalid rotation settings")
        self.folder = Path(folder).expanduser()
        self.folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.path = self.folder / "sensors.jsonl"
        self.cycle = cycle
        self.max_bytes = int(max_bytes)
        self.backups = int(backups)

    def write_payload(
        self,
        topic: str,
        payload: Dict[str, Any],
        *,
        received_ts: Optional[float] = None,
    ) -> Optional[Dict[str, Any]]:
        if topic not in ALLOWED_TOPICS or not isinstance(payload, dict):
            return None
        ts = payload.get("ts")
        if not isinstance(ts, (int, float)) or isinstance(ts, bool):
            ts = received_ts if received_ts is not None else time.time()
        record = {
            "schema_version": 2,
            "stream": "sensors",
            "cycle": self.cycle,
            "topic": topic,
            "utc": datetime.fromtimestamp(float(ts), timezone.utc).isoformat(),
            "sensors": payload,
        }
        blob = (json.dumps(record, allow_nan=False, separators=(",", ":")) + "\n").encode("utf-8")
        if len(blob) > self.max_bytes:
            raise ValueError("sensor record exceeds max_bytes")
        if self.path.exists() and self.path.stat().st_size + len(blob) > self.max_bytes:
            for i in range(self.backups, 0, -1):
                src = Path(f"{self.path}.{i - 1}") if i > 1 else self.path
                if src.exists():
                    src.replace(f"{self.path}.{i}")
        flags = os.O_CREAT | os.O_WRONLY | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
        with os.fdopen(os.open(self.path, flags, 0o600), "ab") as f:
            f.write(blob)
        return record


def main(argv=None) -> int:
    import paho.mqtt.client as mqtt  # type: ignore

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--capture-dir", type=Path, required=True, help="Cycle capture dir (e.g. ~/th-cal/cycle1)")
    parser.add_argument("--cycle", type=int, choices=(1, 2, 3, 4), required=True)
    parser.add_argument("--mqtt-host", default="127.0.0.1")
    parser.add_argument("--mqtt-port", type=int, default=1883)
    parser.add_argument("--max-mb", type=float, default=64.0)
    parser.add_argument("--backups", type=int, default=50)
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    writer = SensorTelemetryLogger(
        args.capture_dir,
        cycle=args.cycle,
        max_bytes=int(args.max_mb * 1024 * 1024),
        backups=args.backups,
    )

    def on_connect(client, _userdata, _flags, rc):
        if rc == 0:
            for topic in ALLOWED_TOPICS:
                client.subscribe(topic)
            logging.info("Subscribed read-only to %s", ", ".join(ALLOWED_TOPICS))
        else:
            logging.warning("MQTT connect returned rc=%s", rc)

    def on_message(_client, _userdata, msg):
        try:
            payload = json.loads(msg.payload.decode("utf-8"))
            writer.write_payload(msg.topic, payload)
        except Exception:
            logging.exception("Skipping malformed sensor telemetry message on %s", msg.topic)

    client = mqtt.Client()
    client.on_connect = on_connect
    client.on_message = on_message
    client.connect_async(args.mqtt_host, args.mqtt_port, 30)
    client.loop_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
