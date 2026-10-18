"""BrainService: the Sentinel Brain inside a running Sentinel. Standard library only.

It listens to the event bus (events, incidents, notifications, drone inspections)
and to the engine's finished visits, keeps the memory layers, assesses incidents,
asks the owner questions, and takes owner replies, expected visits and feedback.

Threads and locks. Bus callbacks run on camera threads while the runtime lock is
held, so they only put work on a bounded queue (overflow is counted and reported,
never waits). One worker thread does the reasoning and storage under the brain
lock and never takes the runtime lock. Owner actions (API threads) take the brain
lock and may then take the runtime lock (`runtime.resolve`). The order is always
brain -> runtime, and the runtime never waits for the brain (stop() under the
runtime lock does not join the worker).

What it never does: change alerts, rules or the site config; command a drone or any
device; contact anyone; enroll anyone or grant trust. Assessments are advisory."""

from __future__ import annotations

import itertools
import logging
import queue
import threading
import time
from dataclasses import fields
from typing import Any

from .contracts import CLASSIFICATIONS, RECOMMENDED_ACTIONS, TOPICS, observation_from_event, observations_from_inspection
from .expectations import CATEGORIES, ExpectedVisit, parse_declaration, validate_visit
from .identity_fusion import fuse_identity
from .memory import LAYERS, BrainMemory, ShortTermMemory
from .preferences import Preferences, validate_preferences
from .presence import PresenceError, PresenceRegistry
from .questions import QUICK_REPLIES, TRUST_EXPLANATION, acknowledgement, interpret_reply, new_question, should_ask
from .reasoning import assess, assess_activity
from .routine import RoutineMemory, local_day
from .settings import BrainSettings

log = logging.getLogger("sentinel.brain")
DAY_MS = 86_400_000
OUTCOMES = ("expected_activity", "false_alarm", "real_concern", "unclear")  # runtime.resolve outcomes
FEEDBACK_LABELS = OUTCOMES + ("not_expected", "wrong_classification")
QUESTION_REPLY_VISIT_MS = 2 * 3_600_000  # "yes, expected" covers the people in view for the next two hours


def _now() -> int:
    return int(time.time() * 1000)


class BrainService:
    def __init__(self, runtime: Any, settings: BrainSettings) -> None:
        self.runtime = runtime
        self.settings = settings
        self.memory = BrainMemory(runtime.store, settings)
        # A stopping worker never writes again: a newer brain may already own the memory (restart).
        self.memory.gate = lambda: not (self._stopping.is_set() and threading.current_thread() is self._thread)
        self.short = ShortTermMemory(settings)
        self.routine = RoutineMemory(settings, self.memory.load_routine())
        self.preferences = Preferences.from_dict(self.memory.load_preferences())
        secrets = runtime.secrets
        self.presence = PresenceRegistry(secrets.get, secrets.set, secrets.delete, self.memory.load_devices())
        self.expected = [ExpectedVisit(**{key: row[key] for key in (f.name for f in fields(ExpectedVisit)) if key in row})
                         for row in self.memory.list_expected()]
        self.feedback = self.memory.list_feedback(since_ms=_now() - 400 * DAY_MS)
        self._lock = threading.RLock()
        self._queue: queue.Queue = queue.Queue(maxsize=settings.queue_size)
        self._ids = itertools.count(1)
        self._alerts: dict[str, dict[str, Any]] = {}
        self._withdrawn: set[str] = set()  # household members whose consent was withdrawn
        self._scrub_pending: set[str] = set()  # withdrawn members whose stored assessments could not be scrubbed yet
        self._unsubscribe = None
        self._thread: threading.Thread | None = None
        self._stopping = threading.Event()
        self._last_minute_ms = 0
        self._last_save_ms = 0
        self._last_purge_ms = 0
        self.processed = 0
        self.dropped = 0
        self.discarded = 0  # queued work dropped by stop() before it started
        self.suppressed = 0  # publications refused because the brain was stopping
        self.errors = 0
        self.last_error = ""
        self._last_problem_ms = 0  # wall clock of the last error or overflow; the health component recovers 10 minutes later

    # ---- lifecycle ----------------------------------------------------------------------

    def start(self) -> None:
        if not self.routine.baselines:
            self._bootstrap_routine()
        self._unsubscribe = self.runtime.bus.subscribe(self._on_bus)
        self._thread = threading.Thread(target=self._run, name="sentinel-brain", daemon=True)
        self._thread.start()

    def stop(self, wait: bool = True) -> None:
        """Stop for good. Queued work that has not started is discarded: every event is in the
        event store, and the brain is advisory, so nothing an alert depends on is lost. An item
        already being handled may finish, but from the moment of stop the worker neither writes
        memory nor publishes, so a newer brain (restart) never races a stale one. The worker
        exits within a fraction of a second after its current item, even with a full queue.
        `wait=True` joins it and then saves the routine once more."""
        if self._unsubscribe:
            self._unsubscribe()
            self._unsubscribe = None
        self._stopping.set()
        self.discarded += self._drain()
        try:
            self._queue.put_nowait(None)  # wakes the worker now; it also checks _stopping on its own
        except queue.Full:
            pass
        if wait and self._thread is not None:
            self._thread.join(5)
            with self._lock:
                self._save_routine(_now(), force=True)

    def _drain(self) -> int:
        drained = 0
        while True:
            try:
                item = self._queue.get_nowait()
            except queue.Empty:
                return drained
            self._queue.task_done()
            drained += item is not None

    @property
    def alive(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def _bootstrap_routine(self) -> None:
        """First start: learn from the activity log already kept (visits table), oldest first.
        Days with no recorded activity are not known to have been monitored, so quiet
        hours look a little more common than they are (cautious: fewer "rare" results)."""
        try:
            visits = self.runtime.store.list_visits(since_ms=_now() - 90 * DAY_MS)
        except Exception as error:
            log.warning("routine bootstrap skipped: %s", error)
            return
        self.routine.learn(sorted(visits, key=lambda visit: visit["start_ms"]))
        if visits:
            self._save_routine(_now(), force=True)

    # ---- intake (never blocks the caller) -----------------------------------------------------

    def _on_bus(self, topic: str, payload: dict[str, Any]) -> None:
        if topic in ("event", "incident", "notification", "drone_inspection"):
            self._enqueue((topic, payload))

    def _enqueue(self, item: tuple[str, Any]) -> None:
        if self._stopping.is_set():
            return
        try:
            self._queue.put_nowait(item)
        except queue.Full:
            self.dropped += 1  # reported through health_report(); detection never waits for the brain
            self._last_problem_ms = _now()

    def activity(self, visits: list[dict[str, Any]], now_ms: int, monitoring: bool) -> None:
        """From runtime.housekeeping (runtime lock held): finished visits, and a minute tick."""
        if visits or now_ms - self._last_minute_ms >= 60_000:
            self._last_minute_ms = now_ms
            self._enqueue(("activity", {"visits": list(visits), "now_ms": now_ms, "monitoring": monitoring}))

    def flush(self, timeout: float = 5.0) -> bool:
        """Wait until queued work is done (tests, replay, API reads that follow a write)."""
        deadline = time.monotonic() + timeout
        with self._queue.all_tasks_done:
            while self._queue.unfinished_tasks:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._queue.all_tasks_done.wait(remaining)
        return True

    def health_report(self) -> tuple[str, str]:
        """(state, detail) for the `brain` health component; read by housekeeping. Degraded for
        10 minutes after the last processing error or queue overflow."""
        if not self._last_problem_ms or _now() - self._last_problem_ms > 600_000:
            return "ok", ""
        if self.errors and self.last_error:
            return "degraded", f"brain processing failed {self.errors} times (last: {self.last_error[:120]}); detection and alerts are unaffected"
        return "degraded", f"brain queue overflowed ({self.dropped} messages skipped); detection and alerts are unaffected"

    def _run(self) -> None:
        try:
            self._reconcile_withdrawals()
        except Exception as error:  # contained like any other brain work
            log.warning("withdrawn-member check skipped: %s", error)
        while not self._stopping.is_set():
            try:
                item = self._queue.get(timeout=0.25)
            except queue.Empty:
                continue
            try:
                if item is None or self._stopping.is_set():
                    continue
                with self._lock:
                    if self._stopping.is_set():  # stopped while waiting for the lock
                        continue
                    self._handle(*item)
                self.processed += 1
            except Exception as error:  # contained: the brain must never take down Sentinel
                self.errors += 1
                self.last_error = str(error)
                self._last_problem_ms = _now()
                log.exception("brain failed on %s", item[0] if item else "?")
            finally:
                self._queue.task_done()
        self.discarded += self._drain()  # anything left behind, so flush() never waits on a stopped worker

    # ---- worker ---------------------------------------------------------------------------------

    def _publish(self, key: str, payload: dict[str, Any]) -> None:
        if self._stopping.is_set():  # a stopped brain is silent; its replacement speaks for the site
            self.suppressed += 1
            return
        self.runtime.bus.publish(TOPICS[key], payload)

    def _zone_types(self) -> dict[str, str]:
        return {zone_id: zone.get("type", "") for zone_id, zone in self.runtime.zones.items()}

    def _handle(self, topic: str, payload: Any) -> None:
        if topic == "event":
            observation = observation_from_event(payload, self._zone_types())
            if observation is None:
                return
            self.short.add(observation)
            if observation.incident_id:
                self.short.add_incident_event(observation.incident_id, payload)
            published = observation.as_dict()
            context = assess_activity(published, zones=self.runtime.zones, routine=self.routine, expected=self.expected)
            if context is not None:
                published["assessment"] = context
            self._publish("observation", published)
        elif topic == "incident":
            entry = self.short.incident(payload["incident_id"])
            entry["incident"] = payload
            self._record_review(payload)
            self._assess(payload["incident_id"])
        elif topic == "notification":
            incident_id = payload.get("incident_id")
            if incident_id and payload.get("kind") in ("incident", "escalation"):
                self._alerts[incident_id] = {"notified": True, "severity": payload["severity"], "kind": payload["kind"], "ms": payload["timestamp_ms"]}
                while len(self._alerts) > 1000:
                    self._alerts.pop(next(iter(self._alerts)))
                self._assess(incident_id)
        elif topic == "drone_inspection":
            incident_id = payload.get("incident_id")
            observations = observations_from_inspection(payload)
            for observation in observations:
                self.short.add(observation)
                self._publish("observation", observation.as_dict())
            if incident_id:
                self.short.incident(incident_id)["inspection"] = {
                    "request_id": payload.get("request_id"), "status": payload.get("status"), "objects": [o.as_dict() for o in observations],
                    "text": (payload.get("observations") or {}).get("text", ""),
                    "note": "Drone video is evidence on this incident only; it is never linked to people seen by the fixed cameras."}
                self._assess(incident_id)
        elif topic == "activity":
            if self._scrub_pending:
                for member_id in sorted(self._scrub_pending):
                    self._scrub(member_id)
            self._on_activity(payload)

    def _on_activity(self, payload: dict[str, Any]) -> None:
        now_ms = payload["now_ms"]
        if payload["monitoring"]:
            self.routine.mark_monitored(now_ms)
        self.routine.learn(payload["visits"])
        self._save_routine(now_ms)
        self.short.prune(now_ms)
        for question in self.memory.list_questions(since_ms=now_ms - 2 * DAY_MS, limit=200):
            if question["status"] == "open" and now_ms > question["expires_ms"]:
                question["status"] = "expired"
                self.memory.save_question(question)
        if now_ms - self._last_purge_ms >= 3_600_000:
            self._last_purge_ms = now_ms
            purged = self.memory.purge(now_ms)
            if purged:
                log.info("brain retention purge: %s", purged)
            self.expected = [visit for visit in self.expected if visit.end_ms >= now_ms - 7 * DAY_MS]

    def _save_routine(self, now_ms: int, force: bool = False) -> None:
        if self.routine.dirty and (force or now_ms - self._last_save_ms >= 600_000):
            if self.memory.save_routine(self.routine.to_dict(), now_ms):
                self.routine.dirty = False
                self._last_save_ms = now_ms

    def _identities(self, events: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
        recognition_on = bool(getattr(self.runtime.identity, "settings", None) and self.runtime.identity.settings.enabled)
        presence = self.presence.current(_now(), self.settings.presence_max_age_s)
        result = {}
        for event in events:
            site = event.get("site_track_id")
            if not site or event.get("label") != "person" or site in result:
                continue
            subject = self.short.subjects.get(site, {})
            face = subject.get("identity") or next((e["details"]["identity"] for e in reversed(events)
                                                    if e.get("site_track_id") == site and "identity" in e.get("details", {})), None)
            if face and face.get("member_id") and not self._enrolled(face["member_id"]):
                face = {"status": "unverified", "member_id": "", "reason": "member_removed"}  # consent withdrawn: never identify them again
            if face is None and recognition_on:
                face = {"status": "unverified", "reason": "not_checked"}
            result[site] = fuse_identity(face if recognition_on else None, presence, subject_first_ms=subject.get("first_ms"))
        return result

    def _enrolled(self, member_id: str) -> bool:
        """Only members still in the consented gallery count. The gallery file is the source of
        truth, so a withdrawal holds after a restart even if an old event still names them."""
        if member_id in self._withdrawn:
            return False
        try:
            self.runtime.identity_gallery.get(member_id)
        except Exception:  # removed, or the gallery cannot be read: identify nobody
            return False
        return True

    def _assess(self, incident_id: str, force: bool = False) -> dict[str, Any] | None:
        entry = self.short.incidents.get(incident_id)
        incident = (entry or {}).get("incident") or self.runtime.store.get_incident(incident_id)
        if incident is None:
            return None
        entry = self.short.incident(incident_id)
        entry["incident"] = incident
        if not entry["events"]:
            entry["events"] = list(reversed(self.runtime.store.list_events(incident_id=incident_id, limit=500)))
        events = entry["events"]
        alert = self._alerts.get(incident_id)
        key = (len(events), incident["severity"], incident["status"], incident.get("resolution", ""), str(alert),
               len(self.expected), str(entry.get("inspection"))[:200])
        if key == entry["key"] and not force:
            return None
        entry["key"] = key
        previous = self.memory.get_assessment(incident_id) or {}
        # Who was in view and when, kept for the incident's life: the correlator forgets subjects
        # later, and a reassessment must not forget that people were here together.
        seen = entry.setdefault("presence", {})
        live = self.runtime.subject_presence(sorted({event["site_track_id"] for event in events if event.get("site_track_id")}))
        for site, (first, last) in live.items():
            known = seen.get(site)
            seen[site] = (min(first, known[0]), max(last, known[1])) if known else (first, last)
        assessment = assess(incident, events, zones=self.runtime.zones, routine=self.routine, expected=self.expected,
                            identities=self._identities(events), feedback=self.feedback, arm_mode=self.runtime.settings.get("arm_mode", ""),
                            alert=alert, presence=seen)
        assessment |= {"opened_ms": incident["opened_ms"], "revision": previous.get("revision", 0) + 1,
                       "question_id": previous.get("question_id", ""), "owner_correction": previous.get("owner_correction"),
                       "inspection": entry.get("inspection")}
        if not assessment["alert"]["notified"] and previous.get("alert", {}).get("notified"):
            assessment["alert"] = previous["alert"]
        self._maybe_ask(assessment)
        self.memory.save_assessment(assessment, incident["opened_ms"])
        self._publish("incident", assessment)
        if assessment["recommended_action"] != previous.get("recommended_action") and assessment["recommended_action"] != "log_only":
            self._publish("action_recommended", {key: assessment[key] for key in ("incident_id", "classification", "recommended_action",
                                                                                  "recommended_text", "reasons", "summary")})
        if incident["status"] == "closed":
            self.short.incidents.pop(incident_id, None)
        return assessment

    def _maybe_ask(self, assessment: dict[str, Any]) -> None:
        if assessment["question_id"]:
            question = self.memory.get_question(assessment["question_id"])
            if question and question["status"] == "open" and assessment["recommended_action"] != "review_now":
                assessment["recommended_action"], assessment["recommended_text"] = "ask_owner", RECOMMENDED_ACTIONS["ask_owner"]
            return
        asked_today = len([q for q in self.memory.list_questions(since_ms=assessment["assessed_ms"] - DAY_MS, limit=100)])
        ask, _ = should_ask(assessment, self.preferences, asked_today, bool(assessment["question_id"]))
        if not ask:
            return
        question = new_question(f"q_{assessment['incident_id']}", assessment,  # at most one question per incident
                                {zone_id: zone.get("name", zone_id) for zone_id, zone in self.runtime.zones.items()}, self.preferences)
        self.memory.save_question(question)
        self.memory.add_message({"message_id": f"m_{question['created_ms']}_{next(self._ids)}", "incident_id": question["incident_id"],
                                 "created_ms": question["created_ms"], "role": "guardian", "kind": "question", "text": question["text"],
                                 "question_id": question["question_id"]}, owner_text=False)
        assessment["question_id"] = question["question_id"]
        if assessment["recommended_action"] != "review_now":  # an urgent review is never softened into a question
            assessment["recommended_action"], assessment["recommended_text"] = "ask_owner", RECOMMENDED_ACTIONS["ask_owner"]
        self._publish("question", question)

    def _record_review(self, incident: dict[str, Any]) -> None:
        """An outcome set in the dashboard (or by a reply) becomes feedback memory once."""
        outcome = incident.get("resolution")
        if not outcome or any(item["incident_id"] == incident["incident_id"] and item["label"] == outcome for item in self.feedback[-200:]):
            return
        self._add_feedback(incident, outcome, incident.get("resolved_by") or "operator", source="incident_review")

    def _add_feedback(self, incident: dict[str, Any], label: str, actor: str, *, source: str, note: str = "",
                      corrected: str | None = None, now_ms: int | None = None) -> dict[str, Any]:
        events = self.short.incidents.get(incident["incident_id"], {}).get("events") or []
        item = {"feedback_id": f"fb_{now_ms or _now()}_{next(self._ids)}", "incident_id": incident["incident_id"], "label": label,
                "created_ms": now_ms or _now(), "by": actor, "source": source, "zone_ids": list(incident.get("zones", [])),
                "rule_ids": sorted({e.get("rule_id") for e in events if e.get("rule_id")}), "hour": local_day(incident["opened_ms"])[2],
                "categories": list(incident.get("labels", [])), "corrected_classification": corrected, "note": note}
        self.memory.add_feedback(item)
        self.feedback.append(item)
        del self.feedback[:-5000]
        self._publish("feedback", {key: value for key, value in item.items() if key != "note"})
        self._memory_updated("feedback", f"owner feedback '{label}' recorded", incident["incident_id"])
        return item

    def _memory_updated(self, layer: str, change: str, ref_id: str = "") -> None:
        update = {"update_id": f"mu_{_now()}_{next(self._ids)}", "created_ms": _now(), "layer": layer, "change": change, "ref_id": ref_id}
        self.memory.add_memory_update(update)
        self._publish("memory_updated", update)

    def _incident(self, incident_id: str) -> dict[str, Any]:
        entry = self.short.incidents.get(incident_id)
        incident = (entry or {}).get("incident") or self.runtime.store.get_incident(incident_id)
        if incident is None:
            raise KeyError(incident_id)
        return incident

    def _message(self, role: str, kind: str, text: str, incident_id: str = "", **extra: Any) -> dict[str, Any]:
        message = {"message_id": f"m_{_now()}_{next(self._ids)}", "incident_id": incident_id, "created_ms": _now(), "role": role,
                   "kind": kind, "text": text} | extra
        return self.memory.add_message(message, owner_text=role == "owner", keep_text=self.preferences.remember_conversations)

    # ---- owner actions (API) ----------------------------------------------------------------------

    def answer(self, question_id: str, actor: str, *, reply_id: str | None = None, text: str = "") -> dict[str, Any]:
        self.flush(2)  # outside the lock: the worker needs it to finish
        with self._lock:
            return self._answer(question_id, actor, reply_id=reply_id, text=text)

    def _answer(self, question_id: str, actor: str, *, reply_id: str | None = None, text: str = "") -> dict[str, Any]:
        question = self.memory.get_question(question_id)
        if question is None:
            raise KeyError(question_id)
        if question["status"] != "open":
            raise ValueError(f"this question is {question['status']}")
        if reply_id is not None and reply_id not in {reply["id"] for reply in QUICK_REPLIES[question["kind"]]}:
            raise ValueError("unknown quick reply")
        reading = interpret_reply(text) if text else {"reply_id": reply_id, "trust_request": False}
        if reply_id is not None:
            reading["reply_id"] = reply_id
        incident_id = question["incident_id"]
        label = next((reply["label"] for reply in QUICK_REPLIES[question["kind"]] if reply["id"] == reading["reply_id"]), "")
        self._message("owner", "response", text or label, incident_id, question_id=question_id, reply_id=reading["reply_id"])
        self._publish("owner_response", {"question_id": question_id, "incident_id": incident_id, "reply_id": reading["reply_id"],
                                         "trust_request": reading["trust_request"], "by": actor, "ms": _now()})
        changes = []
        if reading["reply_id"] is not None:
            changes = self._apply_reply(question, reading["reply_id"], actor)
            question["status"] = "answered"
            question["answer"] = {"reply_id": reading["reply_id"], "by": actor, "ms": _now(), "trust_request": reading["trust_request"]}
            self.memory.save_question(question)
        reply = acknowledgement(reading["reply_id"], reading["trust_request"])
        self._message("guardian", "acknowledgement", reply, incident_id, question_id=question_id)
        self._assess(incident_id, force=True)
        return {"question": question, "understood": reading["reply_id"] is not None, "reply_id": reading["reply_id"],
                "acknowledgement": reply, "changes": changes, "trust_request": reading["trust_request"],
                "household_members_changed": False}

    def _apply_reply(self, question: dict[str, Any], reply_id: str, actor: str) -> list[str]:
        incident = self._incident(question["incident_id"])
        changes = []
        if reply_id == "expected":
            about = question["about"]
            now = _now()
            # From now, for the people already in view; the answered incident itself is linked by id.
            visit = ExpectedVisit(visit_id=f"ev_{now}_{next(self._ids)}", created_ms=now, created_by=actor, start_ms=now,
                                  end_ms=now + QUESTION_REPLY_VISIT_MS, people=None,
                                  categories=[c for c in about["categories"] if c in CATEGORIES] or ["person"], zone_ids=list(about["zones"]),
                                  subject_ids=list(about["site_track_ids"]), incident_id=incident["incident_id"], source="question_reply")
            self.expected.append(visit)
            self.memory.save_expected(visit.as_dict())
            self._memory_updated("expected_visits", "this visit (the people already in view) marked expected for two hours", incident["incident_id"])
            changes.append("visit_marked_expected")
            self._resolve(incident, "expected_activity", actor)
            changes.append("incident_outcome_expected_activity")
        elif reply_id == "not_expected":
            self._add_feedback(incident, "not_expected", actor, source="question_reply")
            changes.append("feedback_not_expected")
        else:
            self._add_feedback(incident, "unclear", actor, source="question_reply")
            changes.append("feedback_unclear")
        return changes

    def _resolve(self, incident: dict[str, Any], outcome: str, actor: str) -> None:
        """The incident outcome goes through the runtime (audited, persisted). Its bus update
        becomes feedback memory in the worker; it is recorded here too so it is there at once."""
        try:
            updated = self.runtime.resolve(incident["incident_id"], actor, outcome)
        except KeyError:  # purged by retention: the feedback still counts
            updated = incident | {"resolution": outcome, "resolved_by": actor}
        self.short.incident(incident["incident_id"])["incident"] = updated
        self._record_review(updated)

    def owner_message(self, text: str, actor: str, *, incident_id: str = "") -> dict[str, Any]:
        """Free text from the owner. Phase 1 understands answers to an open question and
        expected-visit declarations (returned as a proposal to confirm); nothing else acts."""
        text = text.strip()[:1000]
        if not text:
            raise ValueError("message is empty")
        self.flush(2)
        with self._lock:
            if incident_id:
                self._incident(incident_id)
                open_question = next((q for q in self.memory.list_questions(incident_id=incident_id) if q["status"] == "open"), None)
                if open_question is not None:
                    return {"kind": "answer"} | self._answer(open_question["question_id"], actor, text=text)
            self._message("owner", "message", text, incident_id)
            reading = interpret_reply(text)
            proposal = parse_declaration(text, _now())
            if proposal is not None:
                reply = proposal["text"] + " Confirm to save it."
                if reading["trust_request"]:
                    reply += " " + TRUST_EXPLANATION
                kind = "expected_visit_proposal"
            elif reading["trust_request"]:
                reply, kind = TRUST_EXPLANATION, "explanation"
            else:
                reply, kind = ("I can record visits to expect (for example \"two friends are coming over tonight\") and answers to my questions. "
                               "For anything else, use the Guide or the dashboard."), "not_understood"
            self._message("guardian", kind, reply, incident_id)
            return {"kind": kind, "reply": reply, "proposal": proposal, "household_members_changed": False}

    def declare_visit(self, body: dict[str, Any], actor: str) -> dict[str, Any]:
        now = _now()
        visit = ExpectedVisit(visit_id=f"ev_{now}_{next(self._ids)}", created_ms=now, created_by=actor, start_ms=int(body["start_ms"]),
                              end_ms=int(body["end_ms"]), people=body.get("people"), categories=list(body.get("categories") or ["person"]),
                              zone_ids=list(body.get("zone_ids") or []), note=str(body.get("note", ""))[:300], source="owner_declaration")
        validate_visit(visit, now, self.settings.expected_visit_max_hours, set(self.runtime.zones))
        with self._lock:
            self.expected.append(visit)
            self.memory.save_expected(visit.as_dict())
            self._memory_updated("expected_visits", "expected visit declared", visit.visit_id)
            self._message("guardian", "acknowledgement", "Understood. I'll take this expected visit into account until "
                          + time.strftime("%H:%M on %a", time.localtime(visit.end_ms / 1000)) + ".", visit_id=visit.visit_id)
            for incident_id in [i for i, entry in self.short.incidents.items() if (entry.get("incident") or {}).get("status") == "open"]:
                self._assess(incident_id, force=True)
        return visit.as_dict()

    def cancel_visit(self, visit_id: str, actor: str) -> dict[str, Any]:
        with self._lock:
            visit = next((v for v in self.expected if v.visit_id == visit_id), None)
            if visit is None:
                raise KeyError(visit_id)
            visit.cancelled_ms = _now()
            self.memory.save_expected(visit.as_dict())
            self._memory_updated("expected_visits", f"expected visit cancelled by {actor}", visit_id)
            for incident_id in [i for i, entry in self.short.incidents.items() if (entry.get("incident") or {}).get("status") == "open"]:
                self._assess(incident_id, force=True)
            return visit.as_dict()

    def expected_visits(self, include_past: bool = False) -> list[dict[str, Any]]:
        now = _now()
        with self._lock:
            notes = {row["visit_id"]: row.get("note", "") for row in self.memory.list_expected()}
            return [visit.as_dict() | {"note": notes.get(visit.visit_id, ""), "active": visit.active(now)} for visit in self.expected
                    if include_past or (visit.cancelled_ms is None and visit.end_ms >= now)]

    def add_feedback(self, incident_id: str, label: str, actor: str, *, corrected_classification: str | None = None, note: str = "") -> dict[str, Any]:
        if label not in FEEDBACK_LABELS:
            raise ValueError(f"label must be one of {list(FEEDBACK_LABELS)}")
        if label == "wrong_classification" and corrected_classification not in CLASSIFICATIONS:
            raise ValueError(f"corrected_classification must be one of {list(CLASSIFICATIONS)}")
        self.flush(2)
        with self._lock:
            incident = self._incident(incident_id)
            if label in OUTCOMES:
                self._resolve(incident, label, actor)
                item = next(item for item in reversed(self.feedback) if item["incident_id"] == incident_id and item["label"] == label)
            else:
                item = self._add_feedback(incident, label, actor, source="feedback", note=note[:500], corrected=corrected_classification)
            if label == "wrong_classification":
                assessment = self.memory.get_assessment(incident_id)
                if assessment is not None:  # kept beside the original: the reasoning is not rewritten after the fact
                    assessment["owner_correction"] = {"classification": corrected_classification, "by": actor, "ms": _now()}
                    self.memory.save_assessment(assessment, assessment.get("opened_ms", assessment["assessed_ms"]))
                    self._memory_updated("assessments", f"owner corrected the classification to '{corrected_classification}'", incident_id)
            self._assess(incident_id, force=True)
            return {key: value for key, value in item.items() if key != "note"}

    # ---- memory views -----------------------------------------------------------------------------

    def status(self) -> dict[str, Any]:
        state, detail = self.health_report()
        return {"enabled": True, "state": state, "detail": detail, "processed": self.processed, "dropped": self.dropped, "errors": self.errors,
                "queue": self._queue.qsize(), "routine_baselines": len(self.routine.baselines),
                "days_observed": {k: round(v, 1) for k, v in self.routine.monitored["days"].items()},
                "open_incidents_in_memory": len(self.short.incidents), "recent_observations": len(self.short.observations),
                "paired_devices": len(self.presence.devices), "preferences": self.preferences.as_dict(),
                "topics": TOPICS, "layers": list(LAYERS),
                "advisory_note": "Assessments explain incidents; alerts are still decided by the alert policy."}

    def recall(self, incident_id: str) -> dict[str, Any]:
        """Everything remembered about one incident: the incident, its events, the brain's
        assessment, the conversation about it, feedback, and expected visits involved."""
        self.flush(2)
        with self._lock:
            incident = self._incident(incident_id)
            return {"incident": incident,
                    "events": list(reversed(self.runtime.store.list_events(incident_id=incident_id, limit=500))),
                    "assessment": self.memory.get_assessment(incident_id),
                    "questions": self.memory.list_questions(incident_id=incident_id),
                    "conversation": self.memory.list_messages(incident_id=incident_id),
                    "feedback": [{k: v for k, v in item.items() if k != "note"} for item in self.memory.list_feedback(incident_id=incident_id)],
                    "expected_visits": [v.as_dict() for v in self.expected if v.incident_id == incident_id]}

    def context(self, incident_id: str) -> dict[str, Any]:
        """A compact, self-contained context for a future conversational agent (Phase 2).
        Text sent to an external model must still go through the Guide's privacy filter."""
        memory = self.recall(incident_id)
        assessment = memory["assessment"] or {}
        return {
            "incident": {key: memory["incident"].get(key) for key in ("incident_id", "title", "severity", "status", "opened_ms", "updated_ms",
                                                                       "zones", "labels", "resolution")},
            "assessment": {key: assessment.get(key) for key in ("classification", "summary", "reasons", "recommended_action", "context",
                                                                 "confidence", "alert", "owner_correction")},
            "observed": [item["text"] for item in assessment.get("observed", [])],
            "conversation": [{"role": m["role"], "kind": m["kind"], "text": m["text"], "ms": m["created_ms"]} for m in memory["conversation"][-20:]],
            "open_question": next((q for q in memory["questions"] if q["status"] == "open"), None),
            "expected_visits_now": self.expected_visits(),
            "preferences": {key: self.preferences.as_dict()[key] for key in ("personality", "language", "interaction_style")},
            "guardrails": [
                "Describe what was observed; never intent or identity.",
                "A reply can mark a visit as expected; it never enrolls anyone or grants lasting trust.",
                "Never claim the property is protected or that a person is safe.",
                "Sentinel never contacts police or emergency services on its own.",
                "Drone inspections are only requested; a person approves them.",
            ],
        }

    def conversation(self, incident_id: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        return self.memory.list_messages(incident_id=incident_id, limit=limit)

    def questions(self, status: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        self.flush(2)
        rows = self.memory.list_questions(limit=limit)
        return [row for row in rows if status is None or row["status"] == status]

    def assessments(self, **filters: Any) -> list[dict[str, Any]]:
        self.flush(2)
        return self.memory.list_assessments(**filters)

    def routine_view(self) -> dict[str, Any]:
        with self._lock:
            names = {zone_id: zone.get("name", zone_id) for zone_id, zone in self.runtime.zones.items()}
            return {"baselines": self.routine.summary(names), "days_observed": {k: round(v, 1) for k, v in self.routine.monitored["days"].items()},
                    "half_life_days": self.settings.routine_half_life_days, "min_days": self.settings.routine_min_days,
                    "note": "Aggregates by zone, category and hour only; no individual is tracked or profiled. Unusual is not a threat."}

    def update_preferences(self, changes: dict[str, Any], actor: str) -> dict[str, Any]:
        validate_preferences(changes)
        with self._lock:
            self.preferences = Preferences.from_dict(self.preferences.as_dict() | changes)
            stored = {key: value for key, value in self.preferences.as_dict().items() if key in {f.name for f in fields(Preferences)}}
            self.memory.save_preferences(stored, _now())
            self.runtime.store.audit(actor, "brain_preferences_changed", changes)
            self._memory_updated("preferences", "preferences changed: " + ", ".join(sorted(changes)))
            return self.preferences.as_dict()

    def pair_device(self, label: str, member_id: str, actor: str) -> dict[str, Any]:
        if member_id:
            self.runtime.identity_gallery.get(member_id)  # KeyError unless a consented member exists
        with self._lock:
            device, secret = self.presence.pair(label, member_id, actor, _now())
            self.memory.save_device(device)
            self.runtime.store.audit(actor, "brain_device_paired", {"device_id": device["device_id"], "member_id": member_id})
            return device | {"secret": secret, "secret_note": "Shown once. The phone signs presence reports with it; it is never shown again."}

    def revoke_device(self, device_id: str, actor: str) -> dict[str, Any]:
        with self._lock:
            device = self.presence.revoke(device_id)
            self.memory.delete_device(device_id)
            self.runtime.store.audit(actor, "brain_device_revoked", {"device_id": device_id})
            return device

    def devices(self) -> list[dict[str, Any]]:
        now = _now()
        with self._lock:
            reports = {row["device_id"]: row for row in self.presence.current(now, self.settings.presence_max_age_s)}
            return [device | {"presence": reports.get(device["device_id"])} for device in self.presence.devices.values()]

    def presence_report(self, device_id: str, sent_ms: int, state: str, signature: str) -> dict[str, Any]:
        with self._lock:
            return self.presence.report(device_id, sent_ms, state, signature, _now())

    def forget_member(self, member_id: str) -> dict[str, Any]:
        """Consent withdrawn (identity/): the member's phones stop counting as their evidence
        and their id is removed from stored assessments."""
        self.flush(2)  # outside the lock: queued events naming the member are processed first, then scrubbed
        with self._lock:
            self._withdrawn.add(member_id)
            devices = self.presence.forget_member(member_id)
            for device_id in devices:
                self.memory.save_device(self.presence.devices[device_id])
            removed = {"status": "unverified", "member_id": "", "display_name": "", "reason": "member_removed"}
            for subject in self.short.subjects.values():
                if (subject.get("identity") or {}).get("member_id") == member_id:
                    subject["identity"] = dict(removed)
            for observation in list(self.short.observations):
                if (observation.details.get("identity") or {}).get("member_id") == member_id:
                    observation.details["identity"] = dict(removed)
            for entry in self.short.incidents.values():  # cached copies of events (the store scrubs its own)
                for event in entry["events"]:
                    if (event.get("details", {}).get("identity") or {}).get("member_id") == member_id:
                        event["details"]["identity"] = dict(removed)
                entry["key"] = None  # reassessed with the scrubbed evidence on the next update
            scrubbed = self._scrub(member_id)
            result = {"devices_unlinked": len(devices), "assessments_scrubbed": scrubbed}
            if scrubbed is None:
                result["scrub_pending"] = "stored assessments could not be updated yet; Sentinel retries every minute and at the next start"
            return result

    def _scrub(self, member_id: str) -> int | None:
        """Scrub every stored assessment naming the member (all or none). On a database error
        the member stays pending and is retried on the minute tick and at the next start."""
        try:
            scrubbed = self.memory.scrub_member(member_id)
        except Exception as error:
            self._scrub_pending.add(member_id)
            self.errors += 1
            self.last_error = f"consent-withdrawal scrub failed: {error}"
            self._last_problem_ms = _now()
            log.error("brain could not scrub withdrawn member from stored assessments: %s", error)
            return None
        self._scrub_pending.discard(member_id)
        return scrubbed

    def _reconcile_withdrawals(self) -> None:
        """At start: stored assessments may still name a member who left the gallery while the
        brain was off or before a failed scrub (crash, `sentinel.identity remove`). Scrub them.
        Skipped when the gallery cannot be read, so nobody is scrubbed by mistake."""
        gallery = self.runtime.identity_gallery
        gallery.refresh()
        if gallery.error:
            return
        enrolled = {member["member_id"] for member in gallery.members()}
        with self._lock:
            for member_id in sorted(self.memory.referenced_members() - enrolled):
                self._withdrawn.add(member_id)
                self._scrub(member_id)

    def forget(self, layer: str, actor: str) -> dict[str, Any]:
        if layer not in LAYERS + ("all",):
            raise ValueError(f"layer must be one of {list(LAYERS) + ['all']}")
        self.flush(2)
        with self._lock:
            deleted: dict[str, Any] = {}
            if layer in ("short_term", "all"):
                self.short.clear()
                deleted["short_term"] = "cleared"
            if layer != "short_term":
                deleted |= self.memory.forget(layer)
            if layer in ("routine", "all"):
                self.routine = RoutineMemory(self.settings)
            if layer in ("feedback", "all"):
                self.feedback = []
            if layer in ("expected_visits", "all"):
                self.expected = []
            self.runtime.store.audit(actor, "brain_memory_deleted", {"layer": layer, "deleted": deleted})
            self._memory_updated(layer, f"memory layer '{layer}' deleted by the owner")
            return deleted

    def export_assessments(self) -> list[dict[str, Any]]:
        self.flush(10)
        return self.memory.list_assessments(limit=1000)
