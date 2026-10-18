"""Brain memory layers. Standard library only.

- **Short-term** (`ShortTermMemory`, in process, bounded): recent observations, open
  incidents with their events, and the latest identity status of subjects in view.
- **Long-term event memory**: the existing event store (events, incidents, clips) plus
  the brain's assessment of each incident, searchable.
- **Routine memory**: learned baselines (routine.py), one record.
- **Identity memory**: the consented, encrypted face gallery (identity/gallery.py) and
  paired household phones (presence.py); the brain keeps only member ids, never names.
- **Feedback memory**: owner answers, outcomes and corrections, with the zones, rules
  and hour they concern (no images, positions or identities).
- **Conversation**: guardian questions and owner messages, linked to incidents.

Everything lives in the `brain_records` table of the existing database, so backups,
salvage and retention cover it. Text the owner writes is encrypted at rest when
`brain.encrypt_text` is on (DPAPI on Windows; elsewhere the platform protection of
credentials.py applies, which is none beyond file permissions)."""

from __future__ import annotations

import base64
import json
from collections import OrderedDict, deque
from typing import Any, Callable

from ..credentials import protect_bytes, unprotect_bytes
from .contracts import Observation
from .settings import BrainSettings

DAY_MS = 86_400_000
LAYERS = ("short_term", "assessments", "conversation", "feedback", "routine", "expected_visits")
LAYER_KINDS = {"assessments": ("assessment",), "conversation": ("question", "message"), "feedback": ("feedback",),
               "routine": ("routine",), "expected_visits": ("expected_visit",)}


class ShortTermMemory:
    def __init__(self, settings: BrainSettings) -> None:
        self.settings = settings
        self.observations: deque[Observation] = deque(maxlen=settings.short_term_max)
        self.incidents: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self.subjects: OrderedDict[str, dict[str, Any]] = OrderedDict()  # site track -> {first_ms, last_ms, identity}

    def add(self, observation: Observation) -> None:
        self.observations.append(observation)
        if observation.subject_id and observation.policy.identity_linkable:
            subject = self.subjects.setdefault(observation.subject_id, {"first_ms": observation.timestamp_ms, "identity": None})
            subject["last_ms"] = observation.timestamp_ms
            self.subjects.move_to_end(observation.subject_id)
            if "identity" in observation.details:
                subject["identity"] = observation.details["identity"]
            while len(self.subjects) > self.settings.short_term_max:
                self.subjects.popitem(last=False)

    def incident(self, incident_id: str) -> dict[str, Any]:
        entry = self.incidents.get(incident_id)
        if entry is None:
            entry = self.incidents[incident_id] = {"incident": None, "events": [], "key": None, "inspection": None}
            while len(self.incidents) > 500:  # open incidents are few; closed ones are dropped once assessed
                self.incidents.popitem(last=False)
        return entry

    def add_incident_event(self, incident_id: str, event: dict[str, Any]) -> None:
        events = self.incident(incident_id)["events"]
        if len(events) < 500:
            events.append(event)

    def recent(self, since_ms: int) -> list[Observation]:
        return [observation for observation in self.observations if observation.timestamp_ms >= since_ms]

    def prune(self, now_ms: int) -> None:
        cutoff = now_ms - int(self.settings.short_term_minutes * 60_000)
        while self.observations and self.observations[0].timestamp_ms < cutoff:
            self.observations.popleft()
        for site_id in [site for site, subject in self.subjects.items() if subject.get("last_ms", 0) < cutoff]:
            del self.subjects[site_id]

    def clear(self) -> None:
        self.observations.clear()
        self.incidents.clear()
        self.subjects.clear()


class BrainMemory:
    def __init__(self, store: Any, settings: BrainSettings, *, protect: Callable[[bytes], bytes] = protect_bytes,
                 unprotect: Callable[[bytes], bytes] = unprotect_bytes) -> None:
        self.store = store
        self.settings = settings
        self._protect, self._unprotect = protect, unprotect
        self.gate: Callable[[], bool] = lambda: True  # False refuses writes (a stopping brain worker; BrainService sets it)

    # ---- owner text at rest --------------------------------------------------------

    def seal(self, text: str) -> dict[str, str]:
        if not text:
            return {"enc": "none", "text": ""}
        if not self.settings.encrypt_text:
            return {"enc": "none", "text": text}
        return {"enc": "protected", "data": base64.b64encode(self._protect(text.encode("utf-8"))).decode("ascii")}

    def open(self, sealed: dict[str, str] | None) -> str:
        if not sealed:
            return ""
        if sealed.get("enc") != "protected":
            return sealed.get("text", "")
        try:
            return self._unprotect(base64.b64decode(sealed["data"])).decode("utf-8")
        except Exception:  # restored on another account (DPAPI is per user): say so, never crash a view
            return "[text not readable on this account]"

    # ---- generic ---------------------------------------------------------------------

    def _put(self, record_id: str, kind: str, ref_id: str, created_ms: int, body: dict[str, Any]) -> bool:
        if not self.gate():
            return False
        return self.store.put_brain_record(record_id, kind, ref_id, created_ms, body)

    # ---- assessments --------------------------------------------------------------------

    def save_assessment(self, assessment: dict[str, Any], opened_ms: int) -> None:
        self._put(f"assess_{assessment['incident_id']}", "assessment", assessment["incident_id"], opened_ms, assessment)

    def get_assessment(self, incident_id: str) -> dict[str, Any] | None:
        return self.store.get_brain_record(f"assess_{incident_id}")

    def list_assessments(self, *, since_ms: int | None = None, until_ms: int | None = None, classification: str | None = None,
                         zone_id: str | None = None, text: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        rows = self.store.list_brain_records("assessment", since_ms=since_ms, until_ms=until_ms, limit=5000)
        result = []
        for row in rows:
            if classification and row["classification"] != classification:
                continue
            if zone_id and zone_id not in row.get("zones", []):
                continue
            if text and text.lower() not in (row["summary"] + " " + " ".join(item["text"] for item in row.get("observed", []))).lower():
                continue
            result.append(row)
            if len(result) >= limit:
                break
        return result

    # ---- conversation ------------------------------------------------------------------------

    def save_question(self, question: dict[str, Any]) -> None:
        self._put(question["question_id"], "question", question["incident_id"], question["created_ms"], question)

    def get_question(self, question_id: str) -> dict[str, Any] | None:
        record = self.store.get_brain_record(question_id)
        return record if record and record.get("kind") == "visit_expected" else None

    def list_questions(self, *, incident_id: str | None = None, since_ms: int | None = None, limit: int = 100) -> list[dict[str, Any]]:
        return self.store.list_brain_records("question", ref_id=incident_id, since_ms=since_ms, limit=limit)

    def add_message(self, message: dict[str, Any], *, owner_text: bool, keep_text: bool = True) -> dict[str, Any]:
        stored = dict(message)
        text = stored.pop("text", "")
        stored["text"] = self.seal(text if keep_text else "") if owner_text else {"enc": "none", "text": text}
        if owner_text and not keep_text:
            stored["text_not_kept"] = True
        self._put(message["message_id"], "message", message.get("incident_id", ""), message["created_ms"], stored)
        return message

    def list_messages(self, *, incident_id: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        rows = self.store.list_brain_records("message", ref_id=incident_id, limit=limit)
        return [row | {"text": self.open(row.get("text"))} for row in reversed(rows)]  # oldest first: a conversation reads in order

    # ---- expected visits, feedback, memory updates -----------------------------------------------

    def save_expected(self, visit: dict[str, Any]) -> None:
        stored = dict(visit)
        stored["note"] = self.seal(visit.get("note", ""))
        self._put(visit["visit_id"], "expected_visit", visit.get("incident_id", ""), visit["created_ms"], stored)

    def list_expected(self, limit: int = 500) -> list[dict[str, Any]]:
        return [row | {"note": self.open(row.get("note")) if isinstance(row.get("note"), dict) else row.get("note", "")}
                for row in self.store.list_brain_records("expected_visit", limit=limit)]

    def add_feedback(self, item: dict[str, Any]) -> None:
        stored = dict(item)
        stored["note"] = self.seal(item.get("note", ""))
        self._put(item["feedback_id"], "feedback", item.get("incident_id", ""), item["created_ms"], stored)

    def list_feedback(self, *, incident_id: str | None = None, since_ms: int | None = None, limit: int = 5000) -> list[dict[str, Any]]:
        return [row | {"note": self.open(row.get("note")) if isinstance(row.get("note"), dict) else ""}
                for row in self.store.list_brain_records("feedback", ref_id=incident_id, since_ms=since_ms, limit=limit)]

    def add_memory_update(self, update: dict[str, Any]) -> None:
        self._put(update["update_id"], "memory_update", update.get("ref_id", ""), update["created_ms"], update)

    def list_memory_updates(self, limit: int = 100) -> list[dict[str, Any]]:
        return self.store.list_brain_records("memory_update", limit=limit)

    # ---- single records: routine, preferences, devices ------------------------------------------------

    def load_routine(self) -> dict[str, Any] | None:
        return self.store.get_brain_record("routine")

    def save_routine(self, data: dict[str, Any], now_ms: int) -> bool:
        return self._put("routine", "routine", "", now_ms, data)

    def load_preferences(self) -> dict[str, Any] | None:
        return self.store.get_brain_record("preferences")

    def save_preferences(self, data: dict[str, Any], now_ms: int) -> None:
        self._put("preferences", "preferences", "", now_ms, data)

    def load_devices(self) -> list[dict[str, Any]]:
        return self.store.list_brain_records("device", limit=200)

    def save_device(self, device: dict[str, Any]) -> None:
        self._put(device["device_id"], "device", device.get("member_id", ""), device["paired_ms"], device)

    def delete_device(self, device_id: str) -> None:
        self.store.delete_brain_records("device", record_id=device_id)

    # ---- retention and deletion ---------------------------------------------------------------------

    def purge(self, now_ms: int) -> dict[str, int]:
        if not self.gate():
            return {}
        purged = {}
        for kind, days in self.settings.retention_days.items():
            purged[kind] = self.store.delete_brain_records(kind, before_ms=now_ms - int(days * DAY_MS))
        return {kind: count for kind, count in purged.items() if count}

    def forget(self, layer: str) -> dict[str, int]:
        """Delete one long-term layer (or all of them with "all"). Identity memory is
        deleted through consent withdrawal (identity/), which also scrubs it from here."""
        layers = LAYER_KINDS if layer == "all" else {layer: LAYER_KINDS[layer]}
        return {name: sum(self.store.delete_brain_records(kind) for kind in kinds) for name, kinds in layers.items()}

    def scrub_member(self, member_id: str) -> int:
        """Consent withdrawn: remove the member id from every stored assessment (no page
        limit, one transaction). Raises sqlite3.Error if the database refuses the change."""
        return scrub_member_records(self.store, member_id)

    def referenced_members(self) -> set[str]:
        """Member ids still named by stored assessments (startup check after a restart)."""
        return {identity["member_id"] for row in self.store.brain_records_containing("assessment", '"member_id": "')
                for identity in row.get("identities", {}).values() if isinstance(identity, dict) and identity.get("member_id")}


WITHDRAWN_IDENTITY = {"status": "unverified", "member_id": "", "confidence": 0.0, "evidence": [],
                      "caveats": ["Consent was withdrawn; earlier recognition was removed."], "routine_used": False, "grants": "none"}


def scrub_member_records(store: Any, member_id: str) -> int:
    """Rewrite every stored brain assessment naming `member_id`. Also used by the
    `sentinel.identity remove` command, which runs without the brain."""

    def scrub(row: dict[str, Any]) -> dict[str, Any] | None:
        identities = row.get("identities") or {}
        scrubbed = [index for index, identity in enumerate(identities.values())
                    if isinstance(identity, dict) and identity.get("member_id") == member_id]
        if not scrubbed:
            return None
        for index, site in enumerate(list(identities)):
            if index in scrubbed:
                # Not just the id: a "household_member" status alone would still single the person out.
                identities[site] = dict(WITHDRAWN_IDENTITY)
        # The identity context lines were written in the same order as the identities.
        lines = [entry for entry in row.get("context", []) if isinstance(entry, dict) and entry.get("basis") == "identity"]
        for index in scrubbed:
            if index < len(lines):
                lines[index].update(status="unverified", text="Whether a person is a household member is not known.", confidence=0.0,
                                    caveats=list(WITHDRAWN_IDENTITY["caveats"]))
        return row

    return store.rewrite_brain_records("assessment", f'"member_id": {json.dumps(member_id)}', scrub)
