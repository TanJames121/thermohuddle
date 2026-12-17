"""SQLite WAL outbox and Supabase PostgreSQL table sync for th-uplink.

Maintains offline resilience during Wi-Fi/internet outages by queuing
telemetry_raw, behavior_windows, control_events, and model_accuracy locally
in SQLite WAL mode and flushing only on HTTP 2xx responses.
"""
import json
from pathlib import Path
import re
import sqlite3
from threading import Lock
from typing import Any, Dict
import urllib.error
import urllib.request


TABLES = ("telemetry_raw", "behavior_windows", "control_events", "model_accuracy")


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class SQLiteOutbox:
    """Offline-resilient SQLite WAL outbox for Supabase PostgreSQL sync."""

    def __init__(self, db_path: Path | str):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        # Paho enqueues on its network thread while the main loop flushes.
        self._db_lock = Lock()
        self._flush_lock = Lock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.execute("PRAGMA journal_mode=WAL;")
        self._conn.execute("PRAGMA synchronous=NORMAL;")
        for table in TABLES:
            self._conn.execute(
                f"CREATE TABLE IF NOT EXISTS {table} ("
                "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                "ts REAL NOT NULL, "
                "payload TEXT NOT NULL, "
                "synced INTEGER NOT NULL DEFAULT 0)"
            )
        self._conn.commit()

    def journal_mode(self) -> str:
        with self._db_lock:
            row = self._conn.execute("PRAGMA journal_mode;").fetchone()
            return str(row[0]).lower() if row else ""

    def _enqueue(self, table: str, ts: float, payload: Dict[str, Any]) -> int:
        if table not in TABLES:
            raise ValueError(f"unsupported table: {table}")
        body = json.dumps(payload, allow_nan=False, separators=(",", ":"))
        with self._db_lock, self._conn:
            cur = self._conn.execute(
                f"INSERT INTO {table} (ts, payload, synced) VALUES (?, ?, 0)",
                (float(ts), body),
            )
            assert cur.lastrowid is not None
            return cur.lastrowid

    def enqueue_telemetry(self, ts: float, payload: Dict[str, Any]) -> int:
        return self._enqueue("telemetry_raw", ts, payload)

    def enqueue_behavior_window(self, ts: float, payload: Dict[str, Any]) -> int:
        return self._enqueue("behavior_windows", ts, payload)

    def enqueue_control_event(self, ts: float, payload: Dict[str, Any]) -> int:
        return self._enqueue("control_events", ts, payload)

    def enqueue_model_accuracy(self, ts: float, payload: Dict[str, Any]) -> int:
        return self._enqueue("model_accuracy", ts, payload)

    def pending_counts(self) -> Dict[str, int]:
        with self._db_lock:
            counts = {}
            for table in TABLES:
                row = self._conn.execute(f"SELECT COUNT(*) FROM {table} WHERE synced = 0").fetchone()
                counts[table] = int(row[0]) if row else 0
            return counts

    def flush_table(
        self,
        table: str,
        project_ref: str,
        service_key: str,
        *,
        limit: int = 50,
        opener=None,
    ) -> dict:
        if table not in TABLES:
            raise ValueError(f"unsupported table: {table}")
        if not re.fullmatch(r"[a-z]{20}", project_ref) or not service_key or any(c.isspace() for c in service_key):
            raise ValueError("invalid Supabase credentials")

        # Serialize senders, but never hold the SQLite lock over HTTP.
        with self._flush_lock:
            return self._send_batch(table, project_ref, service_key, limit, opener)

    def _send_batch(self, table, project_ref, service_key, limit, opener):
        with self._db_lock:
            rows = self._conn.execute(
                f"SELECT id, ts, payload FROM {table} WHERE synced = 0 ORDER BY id ASC LIMIT ?",
                (int(limit),),
            ).fetchall()
        if not rows:
            return {"table": table, "sent": 0, "remaining": 0, "ok": True}

        records = []
        ids = []
        for row_id, ts, payload_text in rows:
            ids.append(int(row_id))
            rec = json.loads(payload_text)
            rec.setdefault("ts", ts)
            records.append(rec)

        url = f"https://{project_ref}.supabase.co/rest/v1/{table}"
        request = urllib.request.Request(
            url,
            data=json.dumps(records, allow_nan=False, separators=(",", ":")).encode("utf-8"),
            method="POST",
            headers={
                "Content-Type": "application/json",
                "Prefer": "return=minimal",
                "apikey": service_key,
                "Authorization": f"Bearer {service_key}",
            },
        )
        send = opener or urllib.request.build_opener(NoRedirect()).open
        try:
            with send(request, timeout=10) as resp:
                if not (200 <= resp.status < 300):
                    return {"table": table, "sent": 0, "remaining": self.pending_counts()[table], "ok": False}
        except (urllib.error.HTTPError, urllib.error.URLError, OSError, ValueError):
            return {"table": table, "sent": 0, "remaining": self.pending_counts()[table], "ok": False}

        placeholders = ",".join("?" for _ in ids)
        with self._db_lock, self._conn:
            self._conn.execute(f"UPDATE {table} SET synced = 1 WHERE id IN ({placeholders})", ids)
        return {"table": table, "sent": len(ids), "remaining": self.pending_counts()[table], "ok": True}

    def close(self):
        with self._flush_lock, self._db_lock:
            self._conn.close()
