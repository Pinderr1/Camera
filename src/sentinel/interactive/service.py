"""InteractiveService: the Interactive Guardian inside a running Sentinel. Standard library only.

It turns what Sentinel already produces into what the owner's phone needs:
- brain questions (`brain.question`), alerts (`notification`), assessment changes
  (`brain.incident`), coverage changes (`health`) and watch matches (`event`)
  become outbox items, and pushes when push is on;
- the phone's conversation goes to `GuardianChat` (and to `GuardianAI` first when
  `interactive.ai` is on);
- temporary watches, owner-confirmed weekly visit preferences and owner-confirmed
  notes ("your brother visits regularly": conversation context, never trust) are
  kept here;
- proactive messages: a coverage notification, and repeated unusual activity in
  one area (as often as the personality allows), become Guardian messages in the
  conversation. Templates only, no AI call and no extra push.

Threads: bus callbacks only enqueue (never block a camera thread; overflow is
counted). One worker writes the outbox and sends pushes. If the phone is gone,
push fails or the worker dies, monitoring and alerts carry on unchanged."""

from __future__ import annotations

import logging
import queue
import secrets
import threading
import time
from datetime import datetime
from typing import Any

from .conversation import GuardianChat
from .devices import AppDevices
from .outbox import AppOutbox
from .push import PushSender
from .settings import InteractiveSettings

log = logging.getLogger("sentinel.interactive")
WATCH_EVENT_TYPES = {"activity", "zone_entry", "zone_approach", "dwell"}
# Unusual assessments in one area within a day before the Guardian mentions it (None: never).
REPEATED_UNUSUAL = {"quiet_security": None, "standard_guardian": 3, "companion_guardian": 2}
MAX_NOTES = 50


def _now() -> int:
    return int(time.time() * 1000)


class InteractiveService:
    def __init__(self, runtime: Any, settings: InteractiveSettings, *, push_send=None, ai_provider=None) -> None:
        self.runtime = runtime
        self.settings = settings
        self._stopping = threading.Event()
        self._intake_lock = threading.Lock()
        store = runtime.store
        self.devices = AppDevices(store, code_minutes=settings.pairing_code_minutes, max_devices=settings.max_devices)
        self.outbox = AppOutbox(store, keep_days=settings.outbox_days)
        self.push = PushSender(settings.push, send=push_send, store=store, clear_token=self.devices.clear_push_token,
                               allowed=lambda: not self._stopping.is_set() and runtime.settings.get("notifications_enabled", True),
                               stopping=self._stopping)
        self.chat = GuardianChat(self)
        self.ai = None
        if settings.ai.get("provider", "none") != "none":
            from .ai import AISettings, GuardianAI

            self.ai = GuardianAI(self, AISettings.from_dict(settings.ai), provider=ai_provider)
        self._unusual_told: set[tuple[str, str]] = set()  # (zone, day) already mentioned
        self._queue: queue.Queue = queue.Queue(maxsize=2000)
        self._unsubscribe = None
        self._thread: threading.Thread | None = None
        self._last_tick_ms = 0
        self._last_purge_ms = 0
        self._deferred: dict[str, dict[str, Any]] = {}  # question id -> question waiting for quiet hours to end
        self._classification: dict[str, str] = {}  # incident -> last classification sent to phones
        self._coverage_state = ""
        self._watch_hits: set[tuple[str, str]] = set()
        self.dropped = self.errors = 0
        self.last_error = ""
        self._last_problem_ms = 0

    # ---- lifecycle --------------------------------------------------------------------

    def start(self) -> None:
        if self._stopping.is_set() or self.alive:
            return
        self._unsubscribe = self.runtime.bus.subscribe(self._on_bus)
        self._thread = threading.Thread(target=self._run, name="sentinel-interactive", daemon=True)
        self._thread.start()

    @property
    def alive(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def stop(self, wait: bool = True) -> None:
        with self._intake_lock:
            if not self._stopping.is_set():
                self._stopping.set()
                if self._unsubscribe:
                    self._unsubscribe()
                    self._unsubscribe = None
                self._drain()
                try:
                    self._queue.put_nowait(None)
                except queue.Full:
                    pass
        if wait and self._thread is not None:
            self._thread.join(12)  # the fixed push transport has a 10-second timeout

    def _drain(self) -> None:
        while True:
            try:
                self._queue.get_nowait()
            except queue.Empty:
                return
            self._queue.task_done()

    def _on_bus(self, topic: str, payload: dict[str, Any]) -> None:
        with self._intake_lock:
            if self._stopping.is_set():
                return
            if topic in ("brain.question", "notification", "brain.incident", "health", "event", "brain.owner_response"):
                try:
                    self._queue.put_nowait((topic, payload))
                except queue.Full:
                    self.dropped += 1
                    self._last_problem_ms = _now()

    def flush(self, timeout: float = 5.0) -> bool:
        deadline = time.monotonic() + timeout
        with self._queue.all_tasks_done:
            while self._queue.unfinished_tasks:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._queue.all_tasks_done.wait(remaining)
        return True

    def _run(self) -> None:
        while not self._stopping.is_set():
            try:
                item = self._queue.get(timeout=0.25)
            except queue.Empty:
                if not self._stopping.is_set() and _now() - self._last_tick_ms >= 30_000:
                    self._contained("tick", self._tick)
                continue
            try:
                if item is None or self._stopping.is_set():
                    continue
                self._contained(item[0], lambda: self._handle(*item))
                if _now() - self._last_tick_ms >= 30_000:
                    self._contained("tick", self._tick)
            finally:
                self._queue.task_done()
        self._drain()

    def _contained(self, what: str, work) -> None:
        try:
            work()
        except Exception as error:  # the app never affects monitoring
            self.errors += 1
            self.last_error = str(error)[:200]
            self._last_problem_ms = _now()
            log.exception("interactive guardian failed on %s", what)

    # ---- what phones are told ---------------------------------------------------------------

    def preferences(self) -> dict[str, Any]:
        brain = self.runtime.brain
        return brain.preferences.as_dict() if brain is not None else {}

    def _deliver(self, kind: str, payload: dict[str, Any], dedupe_key: str, push_kind: str | None = None) -> dict[str, Any] | None:
        if self._stopping.is_set():
            return None
        notify = bool(push_kind and self.runtime.settings.get("notifications_enabled", True))
        item, created = self.outbox.append(kind, payload | {"notify": notify}, dedupe_key)
        if created and push_kind:
            self.push.push(self.devices.push_targets(), push_kind, item)
        return item

    def _handle(self, topic: str, payload: dict[str, Any]) -> None:
        if self._stopping.is_set():
            return
        if topic == "brain.question":
            # Quiet hours: delivered when they end. Camera clocks may run a few seconds ahead of the hub's,
            # so only a real delay (more than a minute) holds a question back.
            if payload.get("deliver_after_ms", 0) > _now() + 60_000:
                self._deferred[payload["question_id"]] = payload
                return
            self._question(payload)
        elif topic == "notification":
            if payload.get("kind") in ("incident", "escalation") and payload.get("incident_id"):
                body = {"incident_id": payload["incident_id"], "severity": payload["severity"], "title": payload["title"],
                        "text": payload["message"], "kind": payload["kind"], "ms": payload["timestamp_ms"],
                        "actions": ["expected", "false_alarm", "not_sure", "investigate", "show_cameras"]}
                self._deliver("alert", body, f"alert:{payload['incident_id']}:{payload['severity']}:{payload['kind']}",
                              "alert" if payload.get("delivery_enabled", True) else None)
            elif payload.get("kind") == "system":  # coverage lost / restored: people must know (boundary 10)
                item = self._deliver("system", {"title": payload["title"], "text": payload["message"], "severity": payload["severity"],
                                                "ms": payload["timestamp_ms"]}, f"system:{payload['timestamp_ms']}:{payload['title']}",
                                     "alert" if payload.get("delivery_enabled", True) else None)
                # Also said in the conversation (every personality), so "why?" and "what did I miss?" have something to follow.
                if item is not None:
                    self._say(f"{payload['title']}. {payload['message']}".strip(), "coverage", f"system:{item['seq']}")
        elif topic == "brain.incident":
            previous = self._classification.get(payload["incident_id"])
            if previous != payload["classification"] or payload.get("incident_status") == "closed":
                self._classification[payload["incident_id"]] = payload["classification"]
                while len(self._classification) > 2000:
                    self._classification.pop(next(iter(self._classification)))
                self._deliver("incident", {key: payload.get(key) for key in ("incident_id", "classification", "summary", "recommended_action",
                                                                               "recommended_text", "reasons", "question_id", "incident_status")},
                              f"incident:{payload['incident_id']}:{payload['classification']}:{payload.get('incident_status')}")
                if payload["classification"] == "unusual":
                    self._repeated_unusual(payload)
        elif topic == "health":
            if payload.get("state") != self._coverage_state:
                self._coverage_state = payload.get("state", "")
                self._deliver("coverage", {key: payload.get(key) for key in ("state", "monitoring", "unverified", "total")}, "")
        elif topic == "event":
            self._match_watches(payload)
        elif topic == "brain.owner_response":
            self._deliver("answered", {"question_id": payload["question_id"], "incident_id": payload["incident_id"], "reply_id": payload["reply_id"]},
                          f"answered:{payload['question_id']}:{payload.get('ms')}")

    # ---- proactive messages (templates from recorded data; no AI call, no extra push) ------------------------

    def _say(self, text: str, topic: str, dedupe_key: str) -> dict[str, Any] | None:
        brain = self.runtime.brain
        if brain is None or not text or self._stopping.is_set():
            return None
        now = _now()
        message = brain.memory.add_message({"message_id": f"m_{now}_p_{secrets.token_hex(3)}", "incident_id": "", "created_ms": now,
                                            "role": "guardian", "kind": "proactive", "topic": topic, "text": text, "source": "local"}, owner_text=False)
        self._deliver("chat", {"message_ids": [message["message_id"]], "proactive": topic}, dedupe_key)
        return message

    def _repeated_unusual(self, assessment: dict[str, Any]) -> None:
        """Several unusual visits to one area within a day are worth one mention (information only), as
        often as the personality allows: Quiet Security never, Standard from the third, Companion from the second."""
        threshold = REPEATED_UNUSUAL.get(self.preferences().get("personality", "standard_guardian"))
        brain = self.runtime.brain
        if threshold is None or brain is None:
            return
        since = assessment["assessed_ms"] - 86_400_000
        recent = [row for row in brain.memory.list_assessments(since_ms=since, classification="unusual", limit=200)]
        day = datetime.fromtimestamp(assessment["assessed_ms"] / 1000).strftime("%Y-%m-%d")
        for zone_id in assessment.get("zones", [])[:3]:
            count = len({row["incident_id"] for row in recent if zone_id in row.get("zones", [])})
            if count < threshold or (zone_id, day) in self._unusual_told:
                continue
            self._unusual_told.add((zone_id, day))
            name = self.runtime.zones.get(zone_id, {}).get("name", zone_id)
            self._say(f"{count} times since yesterday at this time there was activity at {name} at hours when that is rarely seen there. "
                      f"That is information, not a concern by itself. Ask me \"what happened at the {name.lower()}?\" for the details.",
                      "repeated_unusual", f"unusual:{zone_id}:{day}")

    def _question(self, question: dict[str, Any]) -> None:
        self._deliver("question", {"question_id": question["question_id"], "incident_id": question["incident_id"], "text": question["text"],
                                   "quick_replies": question["quick_replies"] + [{"id": "show_cameras", "label": "Show cameras"}],
                                   "expires_ms": question["expires_ms"]}, f"question:{question['question_id']}", "question")

    def _tick(self) -> None:
        if self._stopping.is_set():
            return
        now = _now()
        self._last_tick_ms = now
        for question_id, question in list(self._deferred.items()):
            if question.get("deliver_after_ms", 0) <= now + 60_000:
                self._deferred.pop(question_id)
                self._question(question)
        self._materialize_standing(now)
        if self._stopping.is_set():
            return
        self.push.poll_receipts(now)
        if now - self._last_purge_ms >= 3_600_000:
            self._last_purge_ms = now
            self.outbox.purge(now)

    # ---- watches: temporary "let me know if ..." requests ----------------------------------------------

    def add_watch(self, zone_ids: list[str], categories: list[str], until_ms: int, actor: str, text: str) -> dict[str, Any]:
        now = _now()
        watch = {"watch_id": f"watch_{secrets.token_hex(4)}", "created_ms": now, "created_by": actor, "zone_ids": zone_ids,
                 "categories": categories, "until_ms": min(until_ms, now + int(self.settings.watch_max_hours * 3_600_000)),
                 "zone_names": [self.runtime.zones.get(z, {}).get("name", z) for z in zone_ids]}
        self.runtime.store.put_brain_record(watch["watch_id"], "app_watch", "", now, watch)
        self.runtime.store.audit(actor, "app_watch_added", {"watch_id": watch["watch_id"], "zones": zone_ids, "until_ms": watch["until_ms"]})
        return watch

    def watches(self, include_past: bool = False) -> list[dict[str, Any]]:
        now = _now()
        rows = self.runtime.store.list_brain_records("app_watch", limit=200)
        return [row | {"active": row["until_ms"] >= now} for row in rows if include_past or row["until_ms"] >= now]

    def cancel_watch(self, watch_id: str, actor: str) -> None:
        if self.runtime.store.get_brain_record(watch_id) is None:
            raise KeyError(watch_id)
        self.runtime.store.delete_brain_records("app_watch", record_id=watch_id)
        self.runtime.store.audit(actor, "app_watch_cancelled", {"watch_id": watch_id})

    def _match_watches(self, event: dict[str, Any]) -> None:
        if event.get("event_type") not in WATCH_EVENT_TYPES or not event.get("zone_id") or not event.get("label"):
            return
        for watch in self.watches():
            if event["zone_id"] not in watch["zone_ids"] or event["label"] not in watch["categories"]:
                continue
            key = (watch["watch_id"], event.get("site_track_id") or event["event_id"])
            if key in self._watch_hits:
                continue  # once per subject per watch
            self._watch_hits.add(key)
            zone = self.runtime.zones.get(event["zone_id"], {}).get("name", event["zone_id"])
            text = f"{event['label'].capitalize()} seen in {zone} at {datetime.fromtimestamp(event['timestamp_ms'] / 1000):%H:%M} (you asked me to let you know)."
            self._deliver("watch", {"watch_id": watch["watch_id"], "incident_id": event.get("incident_id", ""), "text": text,
                                    "camera_id": event.get("camera_id", ""), "zone_id": event["zone_id"]},
                          f"watch:{key[0]}:{key[1]}", "watch")

    # ---- weekly visit preferences (owner-confirmed, long-term) ---------------------------------------------

    def add_standing_visit(self, params: dict[str, Any], actor: str) -> dict[str, Any]:
        brain = self.runtime.brain
        now = _now()
        standing = {"standing_id": f"standing_{secrets.token_hex(4)}", "created_ms": now, "confirmed_by": actor,
                    "weekdays": sorted(int(day) for day in params["weekdays"]), "start": params["start"], "end": params["end"],
                    "people": params.get("people"), "categories": params.get("categories") or ["person"], "last_day": "",
                    "note": brain.memory.seal(params.get("note", "")) if brain is not None else {"enc": "none", "text": ""}}
        self.runtime.store.put_brain_record(standing["standing_id"], "app_standing", "", now, standing)
        self.runtime.store.audit(actor, "app_standing_visit_saved", {"standing_id": standing["standing_id"], "weekdays": standing["weekdays"]})
        self._materialize_standing(now)
        return self._public_standing(standing)

    def _public_standing(self, standing: dict[str, Any]) -> dict[str, Any]:
        brain = self.runtime.brain
        note = brain.memory.open(standing.get("note")) if brain is not None else ""
        return {key: standing[key] for key in ("standing_id", "created_ms", "weekdays", "start", "end", "people", "categories")} | {"note": note}

    def standing_visits(self) -> list[dict[str, Any]]:
        return [self._public_standing(row) for row in self.runtime.store.list_brain_records("app_standing", limit=100)]

    def delete_standing_visit(self, standing_id: str, actor: str) -> None:
        if self.runtime.store.get_brain_record(standing_id) is None:
            raise KeyError(standing_id)
        self.runtime.store.delete_brain_records("app_standing", record_id=standing_id)
        self.runtime.store.audit(actor, "app_standing_visit_deleted", {"standing_id": standing_id})

    def _materialize_standing(self, now_ms: int) -> None:
        """Each matching day, a saved weekly preference becomes that day's temporary expected
        visit in the brain (the same advisory context as a declared visit)."""
        brain = self.runtime.brain
        if brain is None or self._stopping.is_set():
            return
        today = datetime.fromtimestamp(now_ms / 1000)
        for standing in self.runtime.store.list_brain_records("app_standing", limit=100):
            if self._stopping.is_set():
                return
            day = today.strftime("%Y-%m-%d")
            if today.weekday() not in standing["weekdays"] or standing.get("last_day") == day:
                continue
            start_h, start_m = (int(part) for part in standing["start"].split(":"))
            end_h, end_m = (int(part) for part in standing["end"].split(":"))
            start = today.replace(hour=start_h, minute=start_m, second=0, microsecond=0)
            end = today.replace(hour=end_h, minute=end_m, second=0, microsecond=0)
            if end.timestamp() * 1000 < now_ms:
                continue
            try:
                brain.declare_visit({"start_ms": int(start.timestamp() * 1000), "end_ms": int(end.timestamp() * 1000), "people": standing.get("people"),
                                     "categories": standing["categories"], "zone_ids": [], "note": "weekly preference"}, "app:standing")
            except ValueError as error:
                log.warning("weekly visit preference not applied today: %s", error)
                continue
            standing["last_day"] = day
            if not self._stopping.is_set():
                self.runtime.store.put_brain_record(standing["standing_id"], "app_standing", "", standing["created_ms"], standing)

    # ---- owner-confirmed notes (conversation context only) -------------------------------------------------

    def add_note(self, params: dict[str, Any], actor: str) -> dict[str, Any]:
        """Stored only after the owner's confirmation (GuardianChat.confirm). A note is context for
        later conversations; it never identifies, enrolls or trusts anyone and never changes alerts."""
        brain = self.runtime.brain
        text = " ".join(str(params.get("text", "")).split())[:200]
        if not text or brain is None:
            raise ValueError("nothing to remember")
        if len(self.runtime.store.list_brain_records("app_note", limit=MAX_NOTES + 1)) >= MAX_NOTES:
            raise ValueError(f"at most {MAX_NOTES} notes; delete some under Settings → Memory")
        now = _now()
        note = {"note_id": f"note_{secrets.token_hex(4)}", "created_ms": now, "confirmed_by": actor, "text": brain.memory.seal(text)}
        self.runtime.store.put_brain_record(note["note_id"], "app_note", "", now, note)
        self.runtime.store.audit(actor, "app_note_saved", {"note_id": note["note_id"]})
        return {"note_id": note["note_id"], "created_ms": now, "text": text}

    def notes(self) -> list[dict[str, Any]]:
        brain = self.runtime.brain
        rows = self.runtime.store.list_brain_records("app_note", limit=MAX_NOTES)
        return [{"note_id": row["note_id"], "created_ms": row["created_ms"], "text": brain.memory.open(row.get("text")) if brain else ""} for row in rows]

    def delete_note(self, note_id: str, actor: str) -> None:
        if self.runtime.store.get_brain_record(note_id) is None or not note_id.startswith("note_"):
            raise KeyError(note_id)
        self.runtime.store.delete_brain_records("app_note", record_id=note_id)
        self.runtime.store.audit(actor, "app_note_deleted", {"note_id": note_id})

    # ---- memory review (what Sentinel keeps, by kind) ------------------------------------------------------

    def memory_overview(self) -> dict[str, Any]:
        brain = self.runtime.brain
        members = []
        try:
            members = [{"member_id": m["member_id"], "display_name": m["display_name"], "enrolled_ms": m.get("enrolled_ms")}
                       for m in self.runtime.identity_gallery.members()]
        except Exception as error:
            log.warning("household members not listed: %s", error)
        return {
            "temporary_instructions": {"expected_visits": brain.expected_visits() if brain else [], "watches": self.watches()},
            "owner_confirmed_preferences": {"weekly_visits": self.standing_visits(), "notes": self.notes(), "interaction": self.preferences()},
            "verified_identity": {"household_members": members,
                                  "note": "Household members are added only by enrollment with their consent; a chat reply never adds anyone."},
            "learned_routines": brain.routine_view() if brain else {},
            "owner_feedback": [{k: v for k, v in item.items() if k != "note"} for item in (brain.memory.list_feedback(limit=50) if brain else [])],
            "uncertain": {"note": "Unusual observations and unverified recognition are shown on each incident and are never treated as facts."},
            "retention_days": dict(brain.settings.retention_days) if brain else {},
        }

    def status(self) -> dict[str, Any]:
        return {"enabled": True, "devices": len(self.devices.list()), "outbox_head": self.outbox.seq, "push": {"provider": self.push.provider,
                "content": self.push.content, "sent": self.push.sent, "accepted": self.push.sent, "submitted": self.push.submitted,
                "provider_received": self.push.provider_received, "pending_receipts": len(self.push._pending),
                "delivery": "unconfirmed", "failed": self.push.failed, "last_error": self.push.last_error}, "dropped": self.dropped, "errors": self.errors,
                "brain": self.runtime.brain is not None, "ai": self.ai.status() if self.ai else {"configured_provider": "none", "mode": "local"}}

    def health_report(self) -> tuple[str, str]:
        if not self.alive and not self._stopping.is_set():
            return "degraded", "the phone feed worker stopped; camera monitoring is unaffected"
        if self.push.last_error and _now() - self.push.last_problem_ms < 600_000:
            return "degraded", self.push.last_error
        if self._last_problem_ms and _now() - self._last_problem_ms < 600_000:
            return "degraded", "phone feed processing failed or overflowed; camera monitoring is unaffected"
        return "ok", ""


class InteractiveController:
    """One process-owned phone service. Routes read this holder; configuration
    changes and shutdown own its lifecycle even when no phone is making requests."""

    def __init__(self, runtime: Any) -> None:
        self.runtime = runtime
        self.instance: InteractiveService | None = None
        self.settings: InteractiveSettings | None = None
        self._lock = threading.RLock()
        self._closed = False
        self._push_send = self._ai_provider = None

    def get(self) -> InteractiveService | None:
        with self._lock:
            return self.instance

    def suspend(self) -> None:
        with self._lock:
            if self.instance is not None:
                self.instance.stop()
                self.instance = None

    def configure(self, *, push_send=None, ai_provider=None) -> None:
        with self._lock:
            if self._closed:
                return
            changed = False
            for name, value in (("_push_send", push_send), ("_ai_provider", ai_provider)):
                if value is not None and value is not getattr(self, name):
                    setattr(self, name, value)
                    changed = True
            settings = InteractiveSettings.from_dict(self.runtime.config.get("interactive"))
            wanted = settings.enabled and self.runtime.brain is not None
            if self.instance is not None and (changed or not wanted or self.settings != settings):
                self.suspend()
            self.settings = settings
            if wanted and self.instance is None:
                self.instance = InteractiveService(self.runtime, settings, push_send=self._push_send, ai_provider=self._ai_provider)
                self.instance.start()

    def stop(self) -> None:
        with self._lock:
            self._closed = True
            self.suspend()
