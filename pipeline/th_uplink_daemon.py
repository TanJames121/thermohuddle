"""th-uplink daemon runner wrapping SQLiteOutbox for offline-resilient Supabase sync."""
import json
import logging
import os
from pathlib import Path
import time
from typing import Optional

from th_uplink_outbox import SQLiteOutbox, TABLES


TOPIC_TO_TABLE = {
    "thermohuddle/telemetry/env": "telemetry_raw",
    "thermohuddle/inference/window": "behavior_windows",
    "thermohuddle/events": "control_events",
    "thermohuddle/model_accuracy": "model_accuracy",
}


class UplinkDaemon:
    """Queues MQTT payloads into SQLite WAL and flushes to Supabase when online."""

    def __init__(self, db_path: Path | str):
        self.outbox = SQLiteOutbox(db_path)

    def handle_message(self, topic: str, payload: dict, *, now: Optional[float] = None) -> Optional[str]:
        table = TOPIC_TO_TABLE.get(topic)
        if table is None:
            return None
        ts = float(payload.get("ts") or (now if now is not None else time.time()))
        if table == "telemetry_raw":
            self.outbox.enqueue_telemetry(ts, payload)
        elif table == "behavior_windows":
            self.outbox.enqueue_behavior_window(ts, payload)
        elif table == "control_events":
            self.outbox.enqueue_control_event(ts, payload)
        elif table == "model_accuracy":
            self.outbox.enqueue_model_accuracy(ts, payload)
        return table

    def flush_all(self, project_ref: str, service_key: str, *, opener=None) -> dict:
        results = {}
        for table in TABLES:
            results[table] = self.outbox.flush_table(table, project_ref, service_key, opener=opener)
        return results

    def close(self):
        self.outbox.close()


def main() -> int:
    import argparse
    import paho.mqtt.client as mqtt  # type: ignore

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=Path.home() / ".local/share/thermohuddle/outbox.db")
    parser.add_argument("--mqtt-host", default="localhost")
    parser.add_argument("--mqtt-port", type=int, default=1883)
    parser.add_argument("--flush-interval", type=float, default=15.0)
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    daemon = UplinkDaemon(args.db)
    client = mqtt.Client()

    def on_message(_client, _userdata, msg):
        try:
            payload = json.loads(msg.payload.decode("utf-8", errors="ignore"))
            if isinstance(payload, dict):
                daemon.handle_message(msg.topic, payload)
        except Exception:
            pass

    client.on_message = on_message
    client.connect(args.mqtt_host, args.mqtt_port, 30)
    for topic in TOPIC_TO_TABLE:
        client.subscribe(topic)
    client.loop_start()

    project_ref = os.environ.get("SUPABASE_PROJECT_REF", "")
    service_key = os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "")
    try:
        while True:
            time.sleep(max(2.0, args.flush_interval))
            if project_ref and service_key:
                daemon.flush_all(project_ref, service_key)
    except KeyboardInterrupt:
        pass
    finally:
        client.loop_stop()
        client.disconnect()
        daemon.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
