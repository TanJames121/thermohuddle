"""Isolated uplink tests: temporary SQLite, synthetic MQTT, no network."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "pipeline"))
import th_uplink_daemon as uplink  # type: ignore[import-not-found]

ROUTES = {
    "thermohuddle/telemetry/env": "telemetry_raw",
    "thermohuddle/inference/window": "behavior_windows",
    "thermohuddle/events": "control_events",
    "thermohuddle/model_accuracy": "model_accuracy",
}


def response(status):
    return nullcontext(SimpleNamespace(status=status))


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "queue.db"
        self.daemon = uplink.UplinkDaemon(self.path)
        self.addCleanup(lambda: self.daemon.close())
        guard = patch("urllib.request.build_opener", side_effect=AssertionError("network forbidden"))
        guard.start()
        self.addCleanup(guard.stop)

    def flush(self, send):
        return self.daemon.flush_all("x" * 20, "unused", opener=send)

    def test_threaded_ingestion_outage_restart_recovery(self):
        self.assertEqual(self.daemon.outbox.journal_mode(), "wal")
        expected = {table: [{"ts": 0, "seq": i}] for i, table in enumerate(ROUTES.values())}
        with ThreadPoolExecutor(1) as worker:
            for topic, table in ROUTES.items():
                future = worker.submit(self.daemon.handle_message, topic, expected[table][0])
                self.assertEqual(future.result(), table)

        def offline(request, timeout):
            raise TimeoutError()

        failed = self.flush(offline)
        for table in expected:
            self.assertEqual(failed[table], dict(table=table, sent=0, remaining=1, ok=False))
        self.daemon.close()
        self.daemon = uplink.UplinkDaemon(self.path)
        self.assertEqual(self.daemon.outbox.pending_counts(), dict.fromkeys(expected, 1))
        seen = {}

        def recovered(request, timeout):
            self.assertEqual(request.get_method(), "POST")
            table = request.selector.split("/")[-1]
            self.assertEqual(request.selector, "/rest/v1/" + table)
            self.assertNotIn(table, seen)
            seen[table] = json.loads(request.data)
            return response(201)

        result = self.flush(recovered)
        self.assertEqual(seen, expected)
        for table in expected:
            self.assertEqual(result[table], dict(table=table, sent=1, remaining=0, ok=True))
        self.flush(recovered)  # no second POST
        self.assertEqual(self.daemon.outbox.pending_counts(), dict.fromkeys(expected, 0))

    def test_reconnect_and_bad_input(self):
        client = Mock()
        self.daemon.bind_mqtt(client)
        for _ in range(2):
            client.on_connect(client, None, {}, 0)
        self.assertEqual([call.args[0] for call in client.subscribe.call_args_list], list(ROUTES) * 2)
        msg = SimpleNamespace(topic="thermohuddle/events", payload=b'{}')
        with self.assertLogs(level="WARNING") as logs:
            for raw in (b'"private"', b'{', b'{"ts":"inf"}', b'{"bad":NaN}'):
                msg.payload = raw
                client.on_message(client, None, msg)
        self.assertNotIn("private", str(logs.output))
        msg.payload = b'{"ts":0}'
        client.on_message(client, None, msg)
        self.assertEqual(self.daemon.outbox.pending_counts()["control_events"], 1)

    def test_partial_failure_and_arrival_during_send(self):
        for topic in ROUTES:
            self.daemon.handle_message(topic, {"seq": 1}, now=10)

        def mixed(request, timeout):
            self.assertEqual(json.loads(request.data), [{"seq": 1, "ts": 10}])
            if request.selector.endswith("telemetry_raw"):
                worker.submit(self.daemon.handle_message, "thermohuddle/telemetry/env",
                              {"seq": 2}, now=11).result(timeout=2)
            if request.selector.endswith("behavior_windows"):
                return response(307)
            if request.selector.endswith("control_events"):
                return response(503)
            return response(204)

        with ThreadPoolExecutor(1) as worker:
            results = self.flush(mixed)
        self.assertEqual([results[t]["sent"] for t in ROUTES.values()], [1, 0, 0, 1])
        pending = self.daemon.outbox.pending_counts()
        self.assertEqual([pending[t] for t in ROUTES.values()], [1, 1, 1, 0])
        self.flush(lambda request, timeout: response(201))
        self.assertEqual(self.daemon.outbox.pending_counts(), dict.fromkeys(ROUTES.values(), 0))

    def test_offline_unit(self):
        unit = (ROOT / "deploy/systemd/th-uplink.service").read_text()
        self.assertIn("EnvironmentFile=-%h/", unit)
        self.assertNotIn("network-online.target", unit)
