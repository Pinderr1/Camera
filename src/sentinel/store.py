from __future__ import annotations

import json
import logging
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Callable

from .models import SEVERITY_RANK, Incident, SecurityEvent

log = logging.getLogger("sentinel.store")

SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    event_id TEXT PRIMARY KEY,
    timestamp_ms INTEGER NOT NULL,
    started_ms INTEGER NOT NULL,
    event_type TEXT NOT NULL,
    severity TEXT NOT NULL,
    severity_rank INTEGER NOT NULL,
    camera_id TEXT NOT NULL,
    zone_id TEXT,
    site_track_id TEXT,
    incident_id TEXT,
    confidence REAL,
    summary TEXT,
    body TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS events_time ON events (timestamp_ms);
CREATE INDEX IF NOT EXISTS events_incident ON events (incident_id);
CREATE TABLE IF NOT EXISTS incidents (
    incident_id TEXT PRIMARY KEY,
    opened_ms INTEGER NOT NULL,
    updated_ms INTEGER NOT NULL,
    status TEXT NOT NULL,
    severity TEXT NOT NULL,
    body TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS incidents_time ON incidents (opened_ms);
CREATE TABLE IF NOT EXISTS audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp_ms INTEGER NOT NULL,
    actor TEXT NOT NULL,
    action TEXT NOT NULL,
    body TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS outages (
    outage_id TEXT PRIMARY KEY,
    scope TEXT NOT NULL,
    camera_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    started_ms INTEGER NOT NULL,
    ended_ms INTEGER,
    body TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS outages_time ON outages (started_ms);
CREATE TABLE IF NOT EXISTS visits (
    visit_id TEXT PRIMARY KEY,
    site_track_id TEXT NOT NULL,
    label TEXT NOT NULL,
    kind TEXT,
    camera_id TEXT NOT NULL,
    zone_id TEXT NOT NULL,
    zone_type TEXT NOT NULL,
    start_ms INTEGER NOT NULL,
    end_ms INTEGER NOT NULL,
    dwell_s REAL NOT NULL,
    arrived INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS visits_time ON visits (start_ms);
CREATE TABLE IF NOT EXISTS trips (
    trip_id TEXT PRIMARY KEY,
    label TEXT NOT NULL,
    first_seen_ms INTEGER NOT NULL,
    last_seen_ms INTEGER NOT NULL,
    body TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS trips_time ON trips (first_seen_ms);
CREATE TABLE IF NOT EXISTS missed_reports (
    report_id TEXT PRIMARY KEY,
    created_ms INTEGER NOT NULL,
    occurred_ms INTEGER NOT NULL,
    camera_id TEXT NOT NULL,
    body TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS evidence (
    path TEXT PRIMARY KEY,
    sha256 TEXT NOT NULL,
    bytes INTEGER NOT NULL,
    recorded_ms INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS drone_inspections (
    request_id TEXT PRIMARY KEY,
    drone_id TEXT NOT NULL,
    incident_id TEXT,
    created_ms INTEGER NOT NULL,
    status TEXT NOT NULL,
    body TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS drone_inspections_incident ON drone_inspections (incident_id);
CREATE TABLE IF NOT EXISTS drone_flights (
    flight_id TEXT PRIMARY KEY,
    drone_id TEXT NOT NULL,
    started_ms INTEGER NOT NULL,
    ended_ms INTEGER,
    body TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS drone_maintenance (
    record_id TEXT PRIMARY KEY,
    drone_id TEXT NOT NULL,
    recorded_ms INTEGER NOT NULL,
    kind TEXT NOT NULL,
    body TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS drone_companions (
    companion_id TEXT PRIMARY KEY,
    drone_id TEXT NOT NULL,
    body TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS accessory_records (
    record_id TEXT PRIMARY KEY,
    accessory_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    recorded_ms INTEGER NOT NULL,
    body TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS ag_records (
    record_id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    recorded_ms INTEGER NOT NULL,
    body TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS burn_operations (
    operation_id TEXT PRIMARY KEY,
    field_id TEXT NOT NULL,
    status TEXT NOT NULL,
    created_ms INTEGER NOT NULL,
    body TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS burn_observations (
    observation_id TEXT PRIMARY KEY,
    operation_id TEXT NOT NULL,
    recorded_ms INTEGER NOT NULL,
    kind TEXT NOT NULL,
    severity TEXT NOT NULL,
    body TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS burn_observations_operation ON burn_observations (operation_id, recorded_ms);
CREATE TABLE IF NOT EXISTS brain_records (
    record_id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    ref_id TEXT NOT NULL,
    created_ms INTEGER NOT NULL,
    body TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS brain_records_kind ON brain_records (kind, created_ms);
CREATE INDEX IF NOT EXISTS brain_records_ref ON brain_records (kind, ref_id);
"""
VISIT_COLUMNS = ("visit_id", "site_track_id", "label", "kind", "camera_id", "zone_id", "zone_type", "start_ms", "end_ms", "dwell_s", "arrived")
# Incidents whose media and rows outlive normal retention (until `protected_media` days).
PROTECTED = "(status = 'open' OR json_extract(body, '$.protected') = 1 OR json_extract(body, '$.resolution') = 'real_concern')"


class EventStore:
    """Local SQLite history of events, incidents, outages, and operator actions.
    Media files live on disk next to it; rows only hold relative paths.

    Writes never raise: a full disk or a damaged file must not take down camera
    processing. Failures are counted (`write_failures`, `last_error`) so the
    health monitor can report the database as degraded."""

    def __init__(self, path: str | Path, timeout: float = 5.0) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self.write_failures = 0
        self.last_error = ""
        self.last_write_ok = True
        self._db = sqlite3.connect(self.path, check_same_thread=False, timeout=timeout)
        self._db.row_factory = sqlite3.Row
        try:
            with self._lock:
                self._db.executescript(SCHEMA)
                self._db.execute("PRAGMA journal_mode=WAL")
                # WAL + NORMAL stays consistent after a crash and only risks the last
                # commit on power loss; FULL fsyncs every event (tens of ms on Windows).
                self._db.execute("PRAGMA synchronous=NORMAL")
        except sqlite3.Error:
            self._db.close()  # release the file so a damaged database can be moved aside
            raise

    def close(self) -> None:
        with self._lock:
            self._db.close()

    def quick_check(self) -> str:
        with self._lock:
            return str(self._db.execute("PRAGMA quick_check").fetchone()[0])

    def backup_to(self, target: Path) -> None:
        """Consistent online copy (SQLite backup API), safe while cameras write."""
        destination = sqlite3.connect(target)
        try:
            with self._lock:
                self._db.backup(destination)
        finally:
            destination.close()

    def merge_rows(self, rows: dict[str, list[dict[str, Any]]]) -> dict[str, int]:
        """Add rows salvaged from a damaged copy. Existing rows win (INSERT OR
        IGNORE), so nothing restored from a backup is overwritten. Returns the
        number of rows that were new, per table."""
        merged: dict[str, int] = {}
        with self._lock, self._db:
            known = {row[0] for row in self._db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
            for table, records in rows.items():
                if table not in known or not records:
                    continue
                columns = [row[1] for row in self._db.execute(f'PRAGMA table_info("{table}")')]
                count = 0
                for record in records:
                    keys = [key for key in record if key in columns]
                    cursor = self._db.execute(
                        f'INSERT OR IGNORE INTO "{table}" ({",".join(keys)}) VALUES ({",".join("?" * len(keys))})', [record[key] for key in keys]
                    )
                    count += cursor.rowcount
                merged[table] = count
        return merged

    def _write(self, sql: str, params: tuple) -> bool:
        try:
            with self._lock, self._db:
                self._db.execute(sql, params)
        except sqlite3.Error as error:
            self.write_failures += 1
            self.last_write_ok = False
            if self.last_error != str(error):
                log.error("database write failed: %s", error)
            self.last_error = str(error)
            return False
        self.last_write_ok = True
        return True

    def add_event(self, event: SecurityEvent) -> None:
        self._write(
            "INSERT OR REPLACE INTO events VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                event.event_id,
                event.timestamp_ms,
                event.started_ms,
                event.event_type,
                event.severity,
                SEVERITY_RANK[event.severity],
                event.camera_id,
                event.zone_id,
                event.site_track_id,
                event.incident_id,
                event.confidence,
                event.summary,
                json.dumps(event.as_dict()),
            ),
        )

    def update_event_media(self, event_id: str, *, snapshot_path: str = "", clip_path: str = "") -> None:
        with self._lock:
            row = self._db.execute("SELECT body FROM events WHERE event_id = ?", (event_id,)).fetchone()
        if row is None:
            return
        body = json.loads(row["body"])
        if snapshot_path:
            body["snapshot_path"] = snapshot_path
        if clip_path:
            body["clip_path"] = clip_path
        self._write("UPDATE events SET body = ? WHERE event_id = ?", (json.dumps(body), event_id))

    def scrub_identity(self, member_id: str) -> int:
        """A household member withdrew consent: remove their id and name from stored
        events (the events themselves stay, as an unverified person). Returns the count."""
        needle = f'"member_id": "{member_id}"'
        with self._lock:
            rows = self._db.execute("SELECT event_id, summary, body FROM events WHERE body LIKE ?", (f"%{needle}%",)).fetchall()
        changed = 0
        for row in rows:
            body = json.loads(row["body"])
            identity = body.get("details", {}).get("identity")
            if not isinstance(identity, dict) or identity.get("member_id") != member_id:
                continue
            name = identity.get("display_name") or ""
            body["details"]["identity"] = {"status": "unverified", "member_id": "", "display_name": "", "reason": "member_removed"}
            summary = row["summary"].replace(f" ({name})", "") if name else row["summary"]
            body["summary"] = summary
            if self._write("UPDATE events SET body = ?, summary = ? WHERE event_id = ?", (json.dumps(body), summary, row["event_id"])):
                changed += 1
        return changed

    def upsert_incident(self, incident: Incident) -> None:
        self._write(
            "INSERT OR REPLACE INTO incidents VALUES (?,?,?,?,?,?)",
            (
                incident.incident_id,
                incident.opened_ms,
                incident.updated_ms,
                incident.status,
                incident.severity,
                json.dumps(incident.as_dict()),
            ),
        )

    def upsert_outage(self, outage: dict[str, Any]) -> None:
        self._write(
            "INSERT OR REPLACE INTO outages VALUES (?,?,?,?,?,?,?)",
            (outage["outage_id"], outage["scope"], outage["camera_id"], outage["kind"], outage["started_ms"], outage["ended_ms"], json.dumps(outage)),
        )

    def list_outages(self, *, since_ms: int | None = None, camera_id: str | None = None, limit: int = 200) -> list[dict[str, Any]]:
        clauses, params = [], []
        if since_ms is not None:
            clauses.append("(ended_ms IS NULL OR ended_ms >= ?)")
            params.append(since_ms)
        if camera_id:
            clauses.append("camera_id = ?")
            params.append(camera_id)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(max(1, min(limit, 1000)))
        with self._lock:
            rows = self._db.execute(f"SELECT body FROM outages {where} ORDER BY started_ms DESC LIMIT ?", params).fetchall()
        return [json.loads(row["body"]) for row in rows]

    def list_events(
        self,
        *,
        since_ms: int | None = None,
        until_ms: int | None = None,
        camera_id: str | None = None,
        min_severity: str | None = None,
        incident_id: str | None = None,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        clauses, params = [], []
        if since_ms is not None:
            clauses.append("timestamp_ms >= ?")
            params.append(since_ms)
        if until_ms is not None:
            clauses.append("timestamp_ms <= ?")
            params.append(until_ms)
        if camera_id:
            clauses.append("camera_id = ?")
            params.append(camera_id)
        if min_severity:
            clauses.append("severity_rank >= ?")
            params.append(SEVERITY_RANK.get(min_severity, 0))
        if incident_id:
            clauses.append("incident_id = ?")
            params.append(incident_id)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(max(1, min(limit, 1000)))
        with self._lock:
            rows = self._db.execute(
                f"SELECT body FROM events {where} ORDER BY timestamp_ms DESC LIMIT ?", params
            ).fetchall()
        return [json.loads(row["body"]) for row in rows]

    def list_incidents(self, *, status: str | None = None, since_ms: int | None = None, limit: int = 100) -> list[dict[str, Any]]:
        clauses, params = [], []
        if status:
            clauses.append("status = ?")
            params.append(status)
        if since_ms is not None:
            clauses.append("updated_ms >= ?")
            params.append(since_ms)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(max(1, min(limit, 500)))
        with self._lock:
            rows = self._db.execute(
                f"SELECT body FROM incidents {where} ORDER BY opened_ms DESC LIMIT ?", params
            ).fetchall()
        return [json.loads(row["body"]) for row in rows]

    def get_incident(self, incident_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._db.execute("SELECT body FROM incidents WHERE incident_id = ?", (incident_id,)).fetchone()
        return json.loads(row["body"]) if row else None

    def audit(self, actor: str, action: str, body: dict[str, Any]) -> None:
        self._write(
            "INSERT INTO audit (timestamp_ms, actor, action, body) VALUES (?,?,?,?)",
            (int(time.time() * 1000), actor, action, json.dumps(body)),
        )

    def list_audit(self, limit: int = 100) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._db.execute(
                "SELECT timestamp_ms, actor, action, body FROM audit ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        return [
            {"timestamp_ms": row["timestamp_ms"], "actor": row["actor"], "action": row["action"], "body": json.loads(row["body"])}
            for row in rows
        ]

    # ---- activity statistics (no images, no positions, no identities) --------

    def add_activity(self, visits: list[dict[str, Any]], trips: list[dict[str, Any]]) -> None:
        for visit in visits:
            self._write(f"INSERT OR REPLACE INTO visits VALUES ({','.join('?' * len(VISIT_COLUMNS))})",
                        tuple(int(visit[key]) if key == "arrived" else visit[key] for key in VISIT_COLUMNS))
        for trip in trips:
            self._write("INSERT OR REPLACE INTO trips VALUES (?,?,?,?,?)",
                        (trip["trip_id"], trip["label"], trip["first_seen_ms"], trip["last_seen_ms"], json.dumps(trip)))

    def list_visits(self, *, since_ms: int | None = None, until_ms: int | None = None, label: str | None = None, limit: int = 100_000) -> list[dict[str, Any]]:
        clauses, params = ["1=1"], []
        if since_ms is not None:
            clauses.append("start_ms >= ?")
            params.append(since_ms)
        if until_ms is not None:
            clauses.append("start_ms < ?")
            params.append(until_ms)
        if label:
            clauses.append("label = ?")
            params.append(label)
        with self._lock:
            rows = self._db.execute(f"SELECT * FROM visits WHERE {' AND '.join(clauses)} ORDER BY start_ms LIMIT ?", params + [limit]).fetchall()
        return [dict(row) | {"arrived": bool(row["arrived"])} for row in rows]

    def list_trips(self, *, since_ms: int | None = None, until_ms: int | None = None, limit: int = 50_000) -> list[dict[str, Any]]:
        clauses, params = ["1=1"], []
        if since_ms is not None:
            clauses.append("first_seen_ms >= ?")
            params.append(since_ms)
        if until_ms is not None:
            clauses.append("first_seen_ms < ?")
            params.append(until_ms)
        with self._lock:
            rows = self._db.execute(f"SELECT body FROM trips WHERE {' AND '.join(clauses)} ORDER BY first_seen_ms LIMIT ?", params + [limit]).fetchall()
        return [json.loads(row["body"]) for row in rows]

    def purge_activity(self, before_ms: int) -> int:
        try:
            with self._lock, self._db:
                removed = self._db.execute("DELETE FROM visits WHERE start_ms < ?", (before_ms,)).rowcount
                removed += self._db.execute("DELETE FROM trips WHERE first_seen_ms < ?", (before_ms,)).rowcount
            return removed
        except sqlite3.Error as error:
            log.error("activity purge failed: %s", error)
            return 0

    # ---- investigation ---------------------------------------------------------

    def search_incidents(
        self,
        *,
        since_ms: int | None = None,
        until_ms: int | None = None,
        camera_id: str | None = None,
        zone_id: str | None = None,
        label: str | None = None,
        min_severity: str | None = None,
        outcome: str | None = None,
        rule_id: str | None = None,
        text: str | None = None,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        clauses, params = ["1=1"], []
        if since_ms is not None:
            clauses.append("updated_ms >= ?")
            params.append(since_ms)
        if until_ms is not None:
            clauses.append("opened_ms <= ?")
            params.append(until_ms)
        for key, value in (("cameras", camera_id), ("zones", zone_id), ("labels", label)):
            if value:
                clauses.append(f"EXISTS (SELECT 1 FROM json_each(body, '$.{key}') WHERE value = ?)")
                params.append(value)
        if min_severity:
            clauses.append("CASE severity WHEN 'info' THEN 0 WHEN 'low' THEN 1 WHEN 'medium' THEN 2 ELSE 3 END >= ?")
            params.append(SEVERITY_RANK.get(min_severity, 0))
        if outcome == "unreviewed":
            clauses.append("COALESCE(json_extract(body, '$.resolution'), '') = ''")
        elif outcome:
            clauses.append("json_extract(body, '$.resolution') = ?")
            params.append(outcome)
        if rule_id:
            clauses.append("incident_id IN (SELECT incident_id FROM events WHERE json_extract(body, '$.rule_id') = ?)")
            params.append(rule_id)
        if text:
            clauses.append("(json_extract(body, '$.title') LIKE ? OR incident_id IN (SELECT incident_id FROM events WHERE summary LIKE ?))")
            params += [f"%{text}%", f"%{text}%"]
        params.append(max(1, min(limit, 1000)))
        with self._lock:
            rows = self._db.execute(f"SELECT body FROM incidents WHERE {' AND '.join(clauses)} ORDER BY opened_ms DESC LIMIT ?", params).fetchall()
        return [json.loads(row["body"]) for row in rows]

    def rule_events(self, since_ms: int) -> list[dict[str, Any]]:
        """Rule matches (rule id, incident, camera, severity) since a time, for reports."""
        with self._lock:
            rows = self._db.execute(
                "SELECT json_extract(body, '$.rule_id') AS rule_id, incident_id, camera_id, severity FROM events "
                "WHERE timestamp_ms >= ? AND json_extract(body, '$.rule_id') != ''", (since_ms,),
            ).fetchall()
        return [dict(row) for row in rows]

    def add_missed_report(self, report: dict[str, Any]) -> None:
        self._write("INSERT OR REPLACE INTO missed_reports VALUES (?,?,?,?,?)",
                    (report["report_id"], report["created_ms"], report["occurred_ms"], report["camera_id"], json.dumps(report)))

    def list_missed_reports(self, *, since_ms: int | None = None, limit: int = 500) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._db.execute("SELECT body FROM missed_reports WHERE occurred_ms >= ? ORDER BY occurred_ms DESC LIMIT ?",
                                    (since_ms or 0, limit)).fetchall()
        return [json.loads(row["body"]) for row in rows]

    def record_evidence(self, path: str, sha256: str, size: int) -> None:
        """First hash wins: evidence is fingerprinted when it is finalised, and a
        later different hash means the file changed afterwards."""
        self._write("INSERT OR IGNORE INTO evidence VALUES (?,?,?,?)", (path, sha256, size, int(time.time() * 1000)))

    def evidence_hashes(self, paths: list[str]) -> dict[str, dict[str, Any]]:
        if not paths:
            return {}
        with self._lock:
            rows = self._db.execute(f"SELECT * FROM evidence WHERE path IN ({','.join('?' * len(paths))})", paths).fetchall()
        return {row["path"]: dict(row) for row in rows}

    def protected_media(self) -> set[str]:
        """Media of incidents that are still open, marked protected, or resolved
        as a real concern. Retention and disk-space purges skip these files."""
        keep: set[str] = set()
        with self._lock:
            for row in self._db.execute(f"SELECT body FROM incidents WHERE {PROTECTED}"):
                incident = json.loads(row["body"])
                keep.update(incident.get("clip_paths", []))
                if incident.get("snapshot_path"):
                    keep.add(incident["snapshot_path"])
            for row in self._db.execute(
                f"SELECT body FROM events WHERE incident_id IN (SELECT incident_id FROM incidents WHERE {PROTECTED})"
            ):
                event = json.loads(row["body"])
                keep.update(path for path in (event.get("snapshot_path"), event.get("clip_path")) if path)
            for row in self._db.execute(
                f"SELECT body FROM drone_inspections WHERE incident_id IN (SELECT incident_id FROM incidents WHERE {PROTECTED})"
            ):
                keep.update(json.loads(row["body"]).get("evidence_paths", []))
        return keep

    # ---- drone records -------------------------------------------------------
    # Inspections follow incident retention. Flight and maintenance logs are
    # aircraft records (no images, no people) and are kept.

    def upsert_drone_inspection(self, inspection: dict[str, Any]) -> bool:
        return self._write(
            "INSERT OR REPLACE INTO drone_inspections VALUES (?,?,?,?,?,?)",
            (inspection["request_id"], inspection.get("drone_id", ""), inspection.get("incident_id") or None, int(inspection["created_ms"]),
             inspection["status"], json.dumps(inspection)),
        )

    def list_drone_inspections(self, *, drone_id: str | None = None, incident_id: str | None = None,
                               statuses: tuple[str, ...] | None = None, limit: int = 100) -> list[dict[str, Any]]:
        clauses, params = [], []
        for column, value in (("drone_id", drone_id), ("incident_id", incident_id)):
            if value is not None:
                clauses.append(f"{column} = ?")
                params.append(value)
        if statuses:
            clauses.append(f"status IN ({','.join('?' * len(statuses))})")
            params.extend(statuses)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._lock:
            rows = self._db.execute(f"SELECT body FROM drone_inspections {where} ORDER BY created_ms DESC LIMIT ?", (*params, limit)).fetchall()
        return [json.loads(row["body"]) for row in rows]

    def upsert_drone_flight(self, flight: dict[str, Any]) -> bool:
        return self._write("INSERT OR REPLACE INTO drone_flights VALUES (?,?,?,?,?)",
                    (flight["flight_id"], flight["drone_id"], int(flight["started_ms"]), flight.get("ended_ms"), json.dumps(flight)))

    def list_drone_flights(self, *, drone_id: str | None = None, open_only: bool = False, limit: int = 100) -> list[dict[str, Any]]:
        clauses, params = [], []
        if drone_id is not None:
            clauses.append("drone_id = ?")
            params.append(drone_id)
        if open_only:
            clauses.append("ended_ms IS NULL")
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._lock:
            rows = self._db.execute(f"SELECT body FROM drone_flights {where} ORDER BY started_ms DESC LIMIT ?", (*params, limit)).fetchall()
        return [json.loads(row["body"]) for row in rows]

    def add_drone_maintenance(self, record: dict[str, Any]) -> bool:
        return self._write("INSERT OR REPLACE INTO drone_maintenance VALUES (?,?,?,?,?)",
                    (record["record_id"], record["drone_id"], int(record["recorded_ms"]), record["kind"], json.dumps(record)))

    def list_drone_maintenance(self, *, drone_id: str | None = None, kind: str | None = None, limit: int = 200) -> list[dict[str, Any]]:
        clauses, params = [], []
        for column, value in (("drone_id", drone_id), ("kind", kind)):
            if value is not None:
                clauses.append(f"{column} = ?")
                params.append(value)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._lock:
            rows = self._db.execute(f"SELECT body FROM drone_maintenance {where} ORDER BY recorded_ms DESC LIMIT ?", (*params, limit)).fetchall()
        return [json.loads(row["body"]) for row in rows]

    def save_drone_companion(self, companion: dict[str, Any]) -> None:
        self._write("INSERT OR REPLACE INTO drone_companions VALUES (?,?,?)", (companion["companion_id"], companion["drone_id"], json.dumps(companion)))

    def list_drone_companions(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._db.execute("SELECT body FROM drone_companions").fetchall()
        return [json.loads(row["body"]) for row in rows]

    # ---- agricultural records ----------------------------------------------------
    # Accessory, qualification, authorization and burn-operation records are
    # operational records (no images, no people beyond crew names and roles) and
    # are kept like flight logs; they are not subject to event retention.

    def add_accessory_record(self, record: dict[str, Any]) -> None:
        self._write("INSERT OR REPLACE INTO accessory_records VALUES (?,?,?,?,?)",
                    (record["record_id"], record["accessory_id"], record["kind"], int(record["recorded_ms"]), json.dumps(record)))

    def list_accessory_records(self, *, accessory_id: str | None = None, kind: str | None = None, limit: int = 200) -> list[dict[str, Any]]:
        return self._select("accessory_records", "recorded_ms", (("accessory_id", accessory_id), ("kind", kind)), limit)

    def add_ag_record(self, record: dict[str, Any]) -> None:
        self._write("INSERT OR REPLACE INTO ag_records VALUES (?,?,?,?)",
                    (record["record_id"], record["kind"], int(record["recorded_ms"]), json.dumps(record)))

    def list_ag_records(self, *, kind: str | None = None, limit: int = 500) -> list[dict[str, Any]]:
        return self._select("ag_records", "recorded_ms", (("kind", kind),), limit)

    def upsert_burn_operation(self, operation: dict[str, Any]) -> None:
        self._write("INSERT OR REPLACE INTO burn_operations VALUES (?,?,?,?,?)",
                    (operation["operation_id"], operation["field_id"], operation["status"], int(operation["created_ms"]), json.dumps(operation)))

    def list_burn_operations(self, *, field_id: str | None = None, status: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        return self._select("burn_operations", "created_ms", (("field_id", field_id), ("status", status)), limit)

    def add_burn_observation(self, observation: dict[str, Any]) -> None:
        self._write("INSERT OR REPLACE INTO burn_observations VALUES (?,?,?,?,?,?)",
                    (observation["observation_id"], observation["operation_id"], int(observation["recorded_ms"]), observation["kind"],
                     observation.get("severity", "info"), json.dumps(observation)))

    def list_burn_observations(self, operation_id: str, *, kind: str | None = None, limit: int = 5000) -> list[dict[str, Any]]:
        """Oldest first: an operation's log reads in order."""
        rows = self._select("burn_observations", "recorded_ms", (("operation_id", operation_id), ("kind", kind)), limit)
        return list(reversed(rows))

    # ---- Sentinel Brain memory (brain/) ------------------------------------------------
    # One table for every brain memory layer (assessments, questions, messages,
    # expected visits, feedback, routine baselines, preferences, paired devices), so
    # backups, salvage and recovery cover it like the rest of the history.

    def put_brain_record(self, record_id: str, kind: str, ref_id: str, created_ms: int, body: dict[str, Any]) -> bool:
        return self._write("INSERT OR REPLACE INTO brain_records VALUES (?,?,?,?,?)",
                           (record_id, kind, ref_id or "", int(created_ms), json.dumps(body)))

    def get_brain_record(self, record_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._db.execute("SELECT body FROM brain_records WHERE record_id = ?", (record_id,)).fetchone()
        return json.loads(row["body"]) if row else None

    def update_brain_record(self, record_id: str, kind: str, changes: dict[str, Any], *,
                            expected: dict[str, Any] | None = None) -> dict[str, Any] | None:
        """Patch an existing record atomically, including across processes. Never insert:
        a request holding an old device record must not undo a concurrent revocation.
        Storage errors propagate to control-plane callers rather than claiming success."""
        with self._lock, self._db:
            self._db.execute("BEGIN IMMEDIATE")
            row = self._db.execute("SELECT body FROM brain_records WHERE record_id = ? AND kind = ?", (record_id, kind)).fetchone()
            if row is None:
                return None
            body = json.loads(row["body"])
            if any(body.get(key) != value for key, value in (expected or {}).items()):
                return None
            body.update(changes)
            self._db.execute("UPDATE brain_records SET body = ? WHERE record_id = ? AND kind = ?",
                             (json.dumps(body), record_id, kind))
        return body

    def list_brain_records(self, kind: str, *, ref_id: str | None = None, since_ms: int | None = None,
                           until_ms: int | None = None, limit: int = 200) -> list[dict[str, Any]]:
        """Newest first."""
        clauses, params = ["kind = ?"], [kind]
        for clause, value in (("ref_id = ?", ref_id), ("created_ms >= ?", since_ms), ("created_ms <= ?", until_ms)):
            if value is not None:
                clauses.append(clause)
                params.append(value)
        with self._lock:
            rows = self._db.execute(f"SELECT body FROM brain_records WHERE {' AND '.join(clauses)} ORDER BY created_ms DESC LIMIT ?",
                                    (*params, max(1, min(limit, 5000)))).fetchall()
        return [json.loads(row["body"]) for row in rows]

    def rewrite_brain_records(self, kind: str, contains: str, transform: Callable[[dict[str, Any]], dict[str, Any] | None]) -> int:
        """Rewrite every record of `kind` whose body contains `contains` (no page limit), in one
        transaction: all matching records change or none do. `transform` returns the new body,
        or None to leave a record as it is. Raises sqlite3.Error so a caller that must finish
        (consent withdrawal) can report the failure instead of claiming success."""
        try:
            with self._lock, self._db:
                rows = self._db.execute("SELECT record_id, body FROM brain_records WHERE kind = ? AND instr(body, ?) > 0",
                                        (kind, contains)).fetchall()
                changed = 0
                for row in rows:
                    body = transform(json.loads(row["body"]))
                    if body is not None:
                        self._db.execute("UPDATE brain_records SET body = ? WHERE record_id = ?", (json.dumps(body), row["record_id"]))
                        changed += 1
                return changed
        except sqlite3.Error as error:
            self.write_failures += 1
            self.last_write_ok = False
            self.last_error = str(error)
            log.error("brain memory rewrite failed: %s", error)
            raise

    def brain_records_containing(self, kind: str, contains: str) -> list[dict[str, Any]]:
        """Every record of `kind` whose body contains `contains`, without a page limit."""
        with self._lock:
            rows = self._db.execute("SELECT body FROM brain_records WHERE kind = ? AND instr(body, ?) > 0", (kind, contains)).fetchall()
        return [json.loads(row["body"]) for row in rows]

    def delete_brain_records(self, kind: str, *, record_id: str | None = None, before_ms: int | None = None,
                             strict: bool = False) -> int:
        clauses, params = ["kind = ?"], [kind]
        if record_id is not None:
            clauses.append("record_id = ?")
            params.append(record_id)
        if before_ms is not None:
            clauses.append("created_ms < ?")
            params.append(before_ms)
        try:
            with self._lock, self._db:
                return self._db.execute(f"DELETE FROM brain_records WHERE {' AND '.join(clauses)}", params).rowcount
        except sqlite3.Error as error:
            log.error("brain memory delete failed: %s", error)
            if strict:
                raise
            return 0

    def _select(self, table: str, order: str, filters: tuple[tuple[str, Any], ...], limit: int) -> list[dict[str, Any]]:
        clauses, params = [], []
        for column, value in filters:
            if value is not None:
                clauses.append(f"{column} = ?")
                params.append(value)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._lock:
            rows = self._db.execute(f"SELECT body FROM {table} {where} ORDER BY {order} DESC LIMIT ?", (*params, limit)).fetchall()
        return [json.loads(row["body"]) for row in rows]

    def purge(
        self,
        *,
        events_before_ms: int,
        media_before_ms: int,
        media_root: Path,
        protected_before_ms: int | None = None,
    ) -> dict[str, int]:
        """Apply retention: drop old rows, then delete media older than the media
        cutoff even when the rows referencing it are still retained. Protected
        incidents (see `protected_media`) keep their rows and media until
        `protected_before_ms`."""
        protected_before_ms = events_before_ms if protected_before_ms is None else protected_before_ms
        protected = self.protected_media()
        try:
            with self._lock, self._db:
                events = self._db.execute(
                    "DELETE FROM events WHERE timestamp_ms < ? AND (timestamp_ms < ? OR incident_id IS NULL OR incident_id NOT IN "
                    f"(SELECT incident_id FROM incidents WHERE {PROTECTED}))",
                    (events_before_ms, protected_before_ms),
                ).rowcount
                incidents = self._db.execute(
                    f"DELETE FROM incidents WHERE status = 'closed' AND updated_ms < ? AND (updated_ms < ? OR NOT {PROTECTED})",
                    (events_before_ms, protected_before_ms),
                ).rowcount
                self._db.execute("DELETE FROM audit WHERE timestamp_ms < ?", (events_before_ms,))
                self._db.execute(
                    "DELETE FROM drone_inspections WHERE created_ms < ? AND status NOT IN ('pending_approval', 'approved', 'in_progress') AND "
                    f"(created_ms < ? OR incident_id IS NULL OR incident_id NOT IN (SELECT incident_id FROM incidents WHERE {PROTECTED}))",
                    (events_before_ms, protected_before_ms),
                )
                self._db.execute("DELETE FROM outages WHERE ended_ms IS NOT NULL AND ended_ms < ?", (events_before_ms,))
        except sqlite3.Error as error:
            log.error("retention purge of rows failed: %s", error)
            events = incidents = 0
        media = 0
        if media_root.exists():
            cutoff_s, protected_cutoff_s = media_before_ms / 1000, protected_before_ms / 1000
            for path in media_root.rglob("*"):
                if not path.is_file():
                    continue
                modified = path.stat().st_mtime
                if modified >= cutoff_s:
                    continue
                if modified >= protected_cutoff_s and path.relative_to(media_root).as_posix() in protected:
                    continue
                path.unlink(missing_ok=True)
                media += 1
        evidence = self._purge_evidence(media_root, media_before_ms, protected_before_ms, protected)
        return {"events": events, "incidents": incidents, "media_files": media, "evidence": evidence}

    def _purge_evidence(self, media_root: Path, media_before_ms: int, protected_before_ms: int, protected: set[str]) -> int:
        """Fingerprints follow their media: a row's path records camera, date,
        time and incident, so it must not outlive the retention promise. Rows go
        when their file is gone (retention or the disk-space guard) or older than
        the media cutoff, except while their incident is protected. Nothing is
        decided from missing files when the media folder itself is missing."""
        root_present = media_root.exists()
        try:
            with self._lock:
                rows = self._db.execute("SELECT path, recorded_ms FROM evidence").fetchall()
            stale = [
                row["path"] for row in rows
                if (row["recorded_ms"] < media_before_ms and (row["path"] not in protected or row["recorded_ms"] < protected_before_ms))
                or (root_present and not (media_root / row["path"]).is_file())
            ]
            removed = 0
            with self._lock, self._db:
                for start in range(0, len(stale), 500):
                    chunk = stale[start:start + 500]
                    removed += self._db.execute(f"DELETE FROM evidence WHERE path IN ({','.join('?' * len(chunk))})", chunk).rowcount
            return removed
        except sqlite3.Error as error:
            log.error("retention purge of evidence fingerprints failed: %s", error)
            return 0
