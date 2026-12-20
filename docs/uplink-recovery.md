# Section 5 — local uplink recovery

Run from the repository root with a writable scratch TMPDIR:

```sh
env -i PATH=/usr/bin:/bin TMPDIR="$TMPDIR" python3 -IB -m unittest discover -s tests -p test_uplink_recovery.py -v
```

The test uses synthetic messages, a temporary SQLite WAL file and an injected HTTP callable. Building a real opener fails the test. It does not start Paho, Mosquitto or systemd.

Paho callbacks previously failed SQLite thread affinity checks and silently dropped messages. The outbox now serializes connection access and transactions, releasing the database lock during HTTP. A separate sender lock prevents overlapping batches in one instance. Only selected IDs are acknowledged on 2xx. Each interval attempts up to 50 rows per table. A lost acknowledgment can cause retries of accepted records; this is not exactly-once delivery.

| MQTT topic | Outbox / REST table | Pending after timeout and reopen | Pending after simulated 201 |
|---|---|---:|---:|
| `thermohuddle/telemetry/env` | `telemetry_raw` | 1 | 0 |
| `thermohuddle/inference/window` | `behavior_windows` | 1 | 0 |
| `thermohuddle/events` | `control_events` | 1 | 0 |
| `thermohuddle/model_accuracy` | `model_accuracy` | 1 | 0 |

The unit no longer waits for network-online or requires the cloud environment file. Missing cloud settings leave the daemon queue-only. A local broker is still needed for ingestion; subscriptions renew on successful reconnect. The tests do not establish producer availability, delivery during broker downtime, deployed schema compatibility or cloud acceptance.
