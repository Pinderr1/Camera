"""Guardian conversation: the owner talks to Sentinel in the app; Sentinel answers
from what it actually recorded. Standard library only, deterministic, local.

Every answer is built from Sentinel's own data: the event store (events,
incidents, zone visits, camera outages), the Sentinel Brain (assessments,
questions, expected visits, routines, feedback) and live camera health. Each
reply lists its `sources`. Where the data cannot answer (a camera was offline,
Sentinel does not re-identify vehicles or people between visits), the reply says
so instead of guessing.

Consequential changes are structured actions validated by the backend:
- a temporary expected visit ("two friends are coming tonight") is applied at
  once with an Undo button: it only shapes advisory assessments and questions;
- a temporary watch ("let me know if anyone approaches the backyard") adds app
  notifications for a limited time; it never changes rules or alerts;
- lasting preferences ("my sister usually visits on Sundays") are proposals the
  owner confirms; they never identify or trust anyone.
Nothing said in the chat enrolls a person, grants trust, changes rules, cameras
or network settings, or commands a drone.

Context: each phone keeps a short conversational context (the incident, place,
camera and time window last talked about) so follow-ups like "why?", "show me"
or "what about yesterday?" work without repeating everything.

With `interactive.ai` on (ai.py), a language model answers instead, through
tools that reuse these handlers. The safety guard (`_guard`: confirmations,
drone, alerts-off and trust requests) always runs first and never reaches the
model, and this deterministic conversation answers whenever the model can't."""

from __future__ import annotations

import re
import secrets
import time
from datetime import datetime, timedelta
from typing import Any

from ..brain.contracts import neutral
from ..brain.expectations import parse_declaration
from ..brain.questions import TRUST_EXPLANATION, interpret_reply

CONTEXT_TTL_MS = 30 * 60_000
# Windows that end "now" reach this far ahead: camera timestamps can run ahead of the hub's clock.
CLOCK_SLACK_MS = 5 * 60_000
QUIET_TYPES = {"street", "sidewalk", "ignore"}
VISIT_EVENT_TYPES = {"activity", "zone_entry", "dwell", "zone_approach", "repeated_presence", "sequence", "multi_camera", "combination"}
CATEGORY_WORDS = {"person": r"\b(any ?one|some ?one|any ?body|some ?body|people|person|persons|visitors?|guests?|stranger|man|woman|kids?|courier|delivery)\b",
                  "vehicle": r"\b(cars?|vehicles?|trucks?|vans?|motorcycles?)\b", "animal": r"\b(animals?|dogs?|cats?|deer|bears?|wildlife|coyotes?)\b"}
WEEKDAYS = {"monday": 0, "tuesday": 1, "wednesday": 2, "thursday": 3, "friday": 4, "saturday": 5, "sunday": 6}
TRUST_WORDS = r"\b(trust|enrol|enroll|whitelist|add (them|him|her) as|household member|always allow)\b"
RELATIONS = (r"\b(my|our) (brother|sister|mother|mom|mum|father|dad|son|daughter|friend|neighbou?r|cleaner|nanny|gardener|cousin|aunt|uncle|"
             r"grandma|grandpa|grandmother|grandfather|partner|boyfriend|girlfriend|in-laws?)\b")
OFTEN = r"\b(often|regularly|a lot|all the time|usually|every (week|weekend|day)|most (days|weekends)|quite a bit)\b"
HELP = ("I can tell you what's happening now, who came by (today, last night, yesterday, the last few hours), explain an alert, "
        "show a camera, note visitors you expect (\"two friends are coming tonight\"), take feedback (\"that was a false alarm\") "
        "and let you know if someone comes to an area (\"let me know if anyone approaches the backyard\").")


def _now() -> int:
    return int(time.time() * 1000)


def _clock(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000).strftime("%H:%M")


def _when(ms: int, now_ms: int) -> str:
    moment, today = datetime.fromtimestamp(ms / 1000), datetime.fromtimestamp(now_ms / 1000).date()
    if moment.date() == today:
        return moment.strftime("%H:%M")
    if moment.date() == today - timedelta(days=1):
        return "yesterday " + moment.strftime("%H:%M")
    return moment.strftime("%a %d %b %H:%M")


def _duration(seconds: float) -> str:
    return f"{round(seconds)} s" if seconds < 90 else f"{round(seconds / 60)} min" if seconds < 5400 else f"{seconds / 3600:.1f} h"


def _words(text: str) -> str:
    return " " + re.sub(r"[^a-z0-9' ]+", " ", text.lower()) + " "


class GuardianChat:
    def __init__(self, interactive: Any) -> None:
        self.ix = interactive
        self.runtime = interactive.runtime

    # ---- context -----------------------------------------------------------------------

    def _context(self, device_id: str) -> dict[str, Any]:
        record = self.runtime.store.get_brain_record(f"ctx_{device_id}") or {}
        if _now() - record.get("updated_ms", 0) > CONTEXT_TTL_MS:
            pending = record.get("pending")  # an unanswered proposal outlives the context window, never the TTL of 1 h
            record = {"pending": pending} if pending and _now() - pending["created_ms"] < 3_600_000 else {}
        return record

    def _save_context(self, device_id: str, context: dict[str, Any]) -> None:
        if self.ix._stopping.is_set():
            return
        context["updated_ms"] = _now()
        self.runtime.store.put_brain_record(f"ctx_{device_id}", "app_context", device_id, context["updated_ms"], context)

    # ---- entry point ----------------------------------------------------------------------

    def respond(self, text: str, device: dict[str, Any]) -> dict[str, Any]:
        if self.ix._stopping.is_set():
            raise ValueError("the phone service stopped; reconnect before sending another message")
        text = str(text or "").strip()[:1000]
        if not text:
            raise ValueError("message is empty")
        actor = f"app:{device['device_id']}"
        context = self._context(device["device_id"])
        words = _words(text)
        reply = self._guard(text, words, context, actor)
        note = ""
        if reply is None and getattr(self.ix, "ai", None) is not None:
            reply, note = self.ix.ai.respond(text, words, context, actor, device["device_id"])
        if self.ix._stopping.is_set():
            raise ValueError("the phone service stopped; reconnect before sending another message")
        if reply is None:
            reply = self._dispatch(text, words, context, actor)
        reply.setdefault("source", "local")
        reply.setdefault("cards", [])
        reply.setdefault("suggestions", [])
        reply.setdefault("sources", [])
        if not reply.get("composed"):  # a model's answer is already written (and checked); templates get the personality's layout
            reply["text"] = self._style(reply)
        if note:
            reply["ai_note"] = note
            reply["text"] = f"({note})\n{reply['text']}"
        if not neutral(reply["text"]):  # boundary 1 holds for every generated sentence; a failure here is a bug, never shown
            reply = {"intent": "error", "text": "I couldn't phrase that answer properly. Please open the Activity tab for the details.",
                     "cards": [], "suggestions": [], "sources": reply["sources"], "source": "local"}
        context["last_intent"] = reply.get("last_intent") or reply["intent"]
        self._save_context(device["device_id"], context)
        return reply

    @staticmethod
    def _is_question(text: str, words: str) -> bool:
        return bool(text.rstrip().endswith("?") or re.search(r"^\s*(what|who|did|was|were|has|have|is|are|why|how|when|where|any|show|can|do|does|should)\b", words))

    def _guard(self, text: str, words: str, context: dict[str, Any], actor: str) -> dict[str, Any] | None:
        """Answered here, never by a language model: confirming or cancelling a proposal
        (only the owner's own yes stores anything), drone, alerts-off and trust requests."""
        question = self._is_question(text, words)
        pending = context.get("pending")
        if pending and not question:
            if re.search(r"\b(yes|yeah|yep|confirm|save( it)?|ok(ay)?|do it|sure|please do)\b", words):
                return self.confirm(pending["id"], context, actor)
            if re.search(r"\b(no|nope|cancel|don'?t|never ?mind|forget it)\b", words):
                context.pop("pending", None)
                return {"intent": "proposal_cancelled", "text": "Okay, I haven't saved anything."}
        if re.search(r"\b(drone|fly|launch|take ?off)\b", words):
            # Boundary 7: conversation never moves an aircraft.
            return {"intent": "drone", "text": "I can't command the drone from the chat. Sentinel can only request an inspection, and a person "
                                               "approves it on the Drone tab; the pilot or the flight controller flies it."}
        if re.search(r"\b(turn|switch|shut) (off|down)\b|\b(disable|disarm|stop) (the )?(alerts?|cameras?|monitoring|recording|sentinel)\b", words):
            return {"intent": "settings_change", "text": "I don't switch protections off from the chat. You can change the arm mode or alert "
                                                         "sensitivity in Settings, where it asks you to confirm.",
                    "suggestions": ["Open settings"]}
        standing = re.search(r"\b(remember|from now on|usually|every (mon|tues|wednes|thurs|fri|satur|sun)day|on (mon|tues|wednes|thurs|fri|satur|sun)days)\b", words) \
            and any(day in words for day in WEEKDAYS)
        if re.search(TRUST_WORDS, words) and not question and not standing and self._open_question(context) is None:
            return {"intent": "trust_request", "text": TRUST_EXPLANATION}
        return None

    def _dispatch(self, text: str, words: str, context: dict[str, Any], actor: str) -> dict[str, Any]:
        question = self._is_question(text, words)
        declaration = None if question else parse_declaration(text, _now())
        open_question = self._open_question(context)
        # "Yes, they're my friends" answers the open question; "two friends are coming tonight" is a new declaration.
        starts_like_reply = re.match(r"^\s*(yes|yeah|yep|yup|no|nope|nah|not sure|maybe|they'?re|that'?s|it'?s|it was|those are|ok|okay)\b", words)
        if open_question and not question and (starts_like_reply or declaration is None):
            reading = interpret_reply(text)
            if reading["reply_id"] is not None or reading["trust_request"]:
                return self._answer_question(open_question, text, context, actor)
        standing = re.search(r"\b(remember|from now on|usually|every (mon|tues|wednes|thurs|fri|satur|sun)day|on (mon|tues|wednes|thurs|fri|satur|sun)days)\b", words) \
            and any(day in words for day in WEEKDAYS)
        if not question and (standing or re.search(r"\b(weekdays|weekends|every day|daily)\b", words) and "remember" in words):
            return self._standing_visit(text, words, context)
        if re.search(TRUST_WORDS, words) and not question:
            return {"intent": "trust_request", "text": TRUST_EXPLANATION}
        feedback = self._feedback_label(words)
        if feedback and not question:
            return self._feedback(feedback, context, actor)
        if re.search(r"\b(let me know|tell me|notify me|alert me|warn me|ping me|message me)\b", words) and re.search(r"\b(if|when|whenever)\b", words):
            return self._watch(text, words, context, actor)
        if re.search(r"\b(show|see|look at|open|view)\b", words) and re.search(r"\b(camera|cameras|cam|live|view|feed)\b", words) \
                or re.search(r"^\s*show me\b", words):
            return self._cameras(words, context)
        if re.search(r"\b(why|reason|explain)\b", words) and (re.search(r"\b(alert|notif|notified|warn|ping|message|question|ask)\w*", words)
                                                               or context.get("incident_id") and re.search(r"^\s*(why|explain)\b", words)):
            return self._why(context)
        if re.search(r"\b(same|again|before|come back|came back|returned|that (car|vehicle|person|truck|van))\b", words) \
                and re.search(r"\b(car|vehicle|truck|van|person|people|guy|man|woman|them|it)\b", words):
            return self._same_again(words, context)
        if declaration:
            return self._declare(declaration, context, actor)
        window = self._window(words, context)
        follow_up = context.get("last_intent") == "history" and re.search(r"^\s*(and|what about|how about)\b", words)
        if window and (follow_up or re.search(r"\b(happen|happened|anyone|anybody|someone|visitor|visitors|came|come|by|unusual|activity|anything|see|saw|seen|"
                                              r"delivery|deliveries|cars?|vehicles?|people|while|sleep|summary|incidents?|alerts?)\b", words)):
            return self._history(window, words, context)
        if re.search(r"\b(happening|going on|status|right now|currently|outside now|anyone (here|there|outside)|who'?s (here|outside))\b", words) \
                or re.search(r"\bnow\b", words) and question:
            return self._status(context)
        if re.search(r"\b(tell me more|more detail|details|what was it|what happened)\b", words) and context.get("incident_id"):
            return self._incident_detail(context["incident_id"], context)
        if re.search(r"\b(help|what can you do|commands)\b", words):
            return {"intent": "help", "text": HELP, "suggestions": ["What's happening outside?", "Did anyone come by today?", "Why did you alert me?"]}
        if re.search(r"\b(thanks|thank you|cheers)\b", words):
            return {"intent": "thanks", "text": "You're welcome."}
        if re.search(r"^\s*(hi|hello|hey)\b", words):
            return self._status(context) | {"intent": "greeting"}
        return {"intent": "unknown", "text": "I can't answer that yet. " + HELP,
                "suggestions": ["What's happening outside?", "Did anyone come by today?", "What happened while I was sleeping?"]}

    # ---- style (personality changes wording and length, never safety) ---------------------------------

    def _style(self, reply: dict[str, Any]) -> str:
        personality = self.ix.preferences().get("personality", "standard_guardian")
        text, details = reply.get("text", ""), list(reply.get("details", []))
        if personality == "quiet_security":
            details = details[:3]
            reply["suggestions"] = reply.get("suggestions", [])[:2]
        elif personality == "standard_guardian":
            details = details[:8]
        else:
            details = details[:12]
            if reply.get("offer"):
                details.append(reply["offer"])
        body = text + ("\n" + "\n".join(f"• {line}" for line in details) if details else "")
        if reply.get("caveats"):
            body += "\n" + " ".join(reply["caveats"])
        return body.strip()

    # ---- data helpers ------------------------------------------------------------------------------

    def _zone(self, zone_id: str) -> dict[str, Any]:
        return self.runtime.zones.get(zone_id, {})

    def _zone_name(self, zone_id: str) -> str:
        return self._zone(zone_id).get("name", zone_id or "the property")

    def _camera_name(self, camera_id: str) -> str:
        return self.runtime.camera_configs.get(camera_id, {}).get("name", camera_id)

    def _match_places(self, words: str) -> tuple[list[str], list[str]]:
        """(zone ids, camera ids) named in the text: names, ids and simple synonyms."""
        squashed = words.replace(" ", "")
        synonyms = {"front door": "entrance", "frontdoor": "entrance", "porch": "entrance", "door": "entrance", "back yard": "yard",
                    "garden": "yard", "lawn": "yard", "fence": "perimeter", "gate": "perimeter", "driveway": "driveway"}
        zones, cameras = [], []
        for zone_id, zone in self.runtime.zones.items():
            name = str(zone.get("name", zone_id)).lower()
            if f" {name} " in words or name.replace(" ", "") in squashed or zone_id.replace("_", "") in squashed:
                zones.append(zone_id)
        for camera_id, camera in self.runtime.camera_configs.items():
            name = str(camera.get("name", camera_id)).lower()
            suffix = camera_id.replace("cam_", "")  # "cam_a" or "cam_1" would otherwise match any word with an a or a 1
            if f" {name} " in words or name.replace(" ", "") in squashed or (len(suffix) >= 3 and suffix in squashed):
                cameras.append(camera_id)
        if not zones:
            for phrase, zone_type in synonyms.items():
                if f" {phrase} " in words or phrase.replace(" ", "") in squashed:
                    zones = [zone_id for zone_id, zone in self.runtime.zones.items() if zone.get("type") == zone_type]
                    break
        return zones, cameras

    def _categories(self, words: str, default: list[str]) -> list[str]:
        found = [name for name, pattern in CATEGORY_WORDS.items() if re.search(pattern, words)]
        return found or default

    def _coverage(self) -> dict[str, Any]:
        with self.runtime._lock:
            return self.runtime.health.coverage(self.runtime.camera_status)

    @staticmethod
    def _coverage_text(coverage: dict[str, Any]) -> str:
        total, monitoring, unverified = coverage["total"], coverage["monitoring"], coverage["unverified"]
        if not total:
            return "No cameras are set up, so I can only report from drones or sensors."
        verified = monitoring - unverified
        text = f"AI monitoring verified on {verified} of {total} camera{'s' if total != 1 else ''}."
        if unverified:
            text += f" {unverified} more {'shows' if unverified == 1 else 'show'} a still picture I can't prove is live."
        if coverage["not_monitoring"]:
            text += " Not monitoring: " + ", ".join(f"{row['name']} ({row['label'].lower()})" for row in coverage["not_monitoring"]) + "."
        return text

    def _open_question(self, context: dict[str, Any]) -> dict[str, Any] | None:
        brain = self.runtime.brain
        if brain is None:
            return None
        open_questions = [q for q in brain.questions("open") if q.get("deliver_after_ms", 0) <= _now() + 60_000]  # camera clocks may run ahead
        if not open_questions:
            return None
        preferred = [q for q in open_questions if q["incident_id"] == context.get("incident_id")]
        return (preferred or open_questions)[0]

    # ---- intents -------------------------------------------------------------------------------------

    def _status(self, context: dict[str, Any]) -> dict[str, Any]:
        coverage = self._coverage()
        with self.runtime._lock:
            present = []
            for site in self.runtime.engine.site_tracks():
                if not site.active_members:
                    continue
                zones = [zone_id for zone_id, presence in site.zones.items() if presence.left_ms is None and self._zone(zone_id).get("type") not in QUIET_TYPES]
                if zones:
                    present.append((site.label, zones, sorted(site.camera_last_seen)))
            open_incidents = [incident.as_dict() for incident in self.runtime.incidents.open.values()]
        lines = []
        for label, zones, cameras in present:
            lines.append(f"{label.capitalize()} in {', '.join(self._zone_name(z) for z in zones)} ({', '.join(self._camera_name(c) for c in cameras)})")
        brain = self.runtime.brain
        sources = []
        for incident in sorted(open_incidents, key=lambda i: -i["updated_ms"])[:5]:
            assessment = brain.memory.get_assessment(incident["incident_id"]) if brain else None
            label = f" ({assessment['classification'].replace('_', ' ')})" if assessment else ""
            lines.append(f"Open incident since {_clock(incident['opened_ms'])}: {incident['title']}{label}")
            sources.append({"incident_id": incident["incident_id"]})
            context["incident_id"] = incident["incident_id"]
        questions = brain.questions("open") if brain else []
        expected = brain.expected_visits() if brain else []
        text = ("Right now: " + (f"{len(present)} {'person or vehicle' if len(present) == 1 else 'people or vehicles'} on the property."
                                 if present else "nobody is in view on the property."))
        caveats = [self._coverage_text(coverage)]
        if coverage["state"] not in ("full", "no_cameras"):
            caveats.append("Areas the cameras don't cover, or cameras that aren't monitoring, can't be reported.")
        if questions:
            lines.append(f"{len(questions)} question{'s' if len(questions) != 1 else ''} waiting for your answer")
        for visit in expected:
            if visit.get("active"):
                lines.append(f"Expecting visitors until {_clock(visit['end_ms'])}")
        return {"intent": "status", "text": text, "details": lines, "caveats": caveats, "sources": sources,
                "cards": [{"type": "coverage", "coverage": {k: coverage[k] for k in ("state", "monitoring", "unverified", "total")}}],
                "suggestions": ["Did anyone come by today?", "Show cameras"] + (["Answer the open question"] if questions else []),
                "offer": "Want me to let you know if anyone comes to the backyard tonight?"}

    def _window(self, words: str, context: dict[str, Any]) -> tuple[int, int, str] | None:
        real = datetime.now()  # calendar anchors (today, last night) come from the real time ...
        now = real + timedelta(milliseconds=CLOCK_SLACK_MS)  # ... and windows ending "now" reach a little ahead
        midnight = real.replace(hour=0, minute=0, second=0, microsecond=0)
        hours = re.search(r"\b(?:last|past) (\d{1,3}) hours?\b", words)
        if hours:
            span = int(hours.group(1))
            return int((real - timedelta(hours=span)).timestamp() * 1000), int(now.timestamp() * 1000), f"the last {span} hours"
        if re.search(r"\b(sleep|sleeping|asleep|last night|overnight|during the night)\b", words):
            # The most recent night: the owner's quiet hours when set, otherwise 22:00-07:00.
            quiet = self.ix.preferences().get("quiet_hours") or {"start": "22:00", "end": "07:00"}
            start_h, start_m = (int(part) for part in quiet["start"].split(":"))
            end_h, end_m = (int(part) for part in quiet["end"].split(":"))
            start = real.replace(hour=start_h, minute=start_m, second=0, microsecond=0)
            if start > real:
                start -= timedelta(days=1)
            end = start.replace(hour=end_h, minute=end_m) + (timedelta(days=1) if (end_h, end_m) <= (start_h, start_m) else timedelta(0))
            end = min(end, now)
            return int(start.timestamp() * 1000), int(end.timestamp() * 1000), f"last night ({start:%H:%M}–{end:%H:%M})"
        if "yesterday" in words:
            return int((midnight - timedelta(days=1)).timestamp() * 1000), int(midnight.timestamp() * 1000), "yesterday"
        if "this morning" in words:
            return int(midnight.replace(hour=5).timestamp() * 1000), int(min(now, midnight.replace(hour=12)).timestamp() * 1000), "this morning"
        if "this afternoon" in words:
            return int(midnight.replace(hour=12).timestamp() * 1000), int(min(now, midnight.replace(hour=18)).timestamp() * 1000), "this afternoon"
        if re.search(r"\b(this evening|tonight)\b", words):
            return int(midnight.replace(hour=18).timestamp() * 1000), int(now.timestamp() * 1000), "this evening"
        if re.search(r"\b(this week|last 7 days|past week|last week)\b", words):
            return int((real - timedelta(days=7)).timestamp() * 1000), int(now.timestamp() * 1000), "the last 7 days"
        if "today" in words:
            return int(midnight.timestamp() * 1000), int(now.timestamp() * 1000), "today"
        if context.get("window") and re.search(r"^\s*(and|what about|how about)\b", words):
            return tuple(context["window"])  # type: ignore[return-value]
        if re.search(r"\b(did anyone|anyone come|any ?one (come|came|stop)|visitors?|came by|come by|deliveries|anything unusual|unusual)\b", words):
            return int(midnight.timestamp() * 1000), int(now.timestamp() * 1000), "today"
        return None

    def _visits(self, since: int, until: int) -> tuple[list[dict[str, Any]], int, list[str]]:
        """Visits on the property in the window, grouped per subject, from finished zone
        visits and recent events. Returns (visits, public passers-by count, source ids)."""
        store = self.runtime.store
        subjects: dict[str, dict[str, Any]] = {}
        street_only: set[str] = set()
        for visit in store.list_visits(since_ms=since, until_ms=until, limit=5000):
            zone_type = visit.get("zone_type") or self._zone(visit["zone_id"]).get("type", "")
            if zone_type in QUIET_TYPES:
                street_only.add(visit["site_track_id"])
                continue
            entry = subjects.setdefault(visit["site_track_id"], {"site": visit["site_track_id"], "category": visit["label"], "first_ms": visit["start_ms"],
                                                                 "last_ms": visit["end_ms"], "zones": [], "incidents": set(), "longest_s": 0.0})
            entry["first_ms"], entry["last_ms"] = min(entry["first_ms"], visit["start_ms"]), max(entry["last_ms"], visit["end_ms"])
            entry["longest_s"] = max(entry["longest_s"], float(visit.get("dwell_s") or 0))
            if visit["zone_id"] not in entry["zones"]:
                entry["zones"].append(visit["zone_id"])
        sources = []
        for event in store.list_events(since_ms=since, until_ms=until, limit=1000):
            if event["event_type"] not in VISIT_EVENT_TYPES or not event.get("site_track_id") or not event.get("label"):
                continue
            zone_type = self._zone(event.get("zone_id", "")).get("type", "")
            if zone_type in QUIET_TYPES:
                street_only.add(event["site_track_id"])
                continue
            entry = subjects.setdefault(event["site_track_id"], {"site": event["site_track_id"], "category": event["label"], "first_ms": event["started_ms"],
                                                                 "last_ms": event["timestamp_ms"], "zones": [], "incidents": set(), "longest_s": 0.0})
            entry["first_ms"] = min(entry["first_ms"], event["started_ms"])
            entry["last_ms"] = max(entry["last_ms"], event["timestamp_ms"])
            if event.get("zone_id") and event["zone_id"] not in entry["zones"]:
                entry["zones"].append(event["zone_id"])
            if event.get("incident_id"):
                entry["incidents"].add(event["incident_id"])
            sources.append(event["event_id"])
        passers = len(street_only - set(subjects))
        return sorted(subjects.values(), key=lambda entry: entry["first_ms"]), passers, sources

    def _outage_lines(self, since: int, until: int) -> list[str]:
        lines = []
        for outage in self.runtime.store.list_outages(since_ms=since - 86_400_000, limit=200):
            ended = outage.get("ended_ms") or _now()
            if ended < since or outage["started_ms"] > until:
                continue
            name = self._camera_name(outage.get("camera_id", "")) if outage.get("camera_id") else "Sentinel"
            lines.append(f"{name} was not monitoring {_clock(max(outage['started_ms'], since))}–{_clock(min(ended, until))} "
                         f"({str(outage.get('kind', 'outage')).replace('_', ' ')}); activity then may have been missed.")
        return lines[:5]

    def _visit_notes(self, visit: dict[str, Any], incidents: dict[str, dict[str, Any]]) -> list[str]:
        """What stands out about one visit: routine rarity, a long stay, the brain's assessment or the incident."""
        brain = self.runtime.brain
        notes = []
        if brain is not None:
            expectation = brain.routine.expectation(visit["zones"][0], visit["category"], visit["first_ms"], self._zone_name(visit["zones"][0])) \
                if visit["zones"] else {"status": "learning"}
            if expectation["status"] == "rare":
                notes.append("rarely seen there at that time")
            if visit["longest_s"]:
                stay = brain.routine.stay_expectation(visit["zones"][0], visit["category"], visit["longest_s"], visit["first_ms"])
                if stay["status"] == "long":
                    notes.append("longer stay than usual")
        for incident_id in sorted(visit["incidents"]):
            assessment = brain.memory.get_assessment(incident_id) if brain else None
            if assessment and assessment["classification"] in ("unusual", "needs_attention", "urgent_review"):
                notes.append(assessment["classification"].replace("_", " "))
            elif incident_id in incidents:
                notes.append(f"incident: {incidents[incident_id]['title']}")
        return notes

    def activity(self, since: int, until: int, categories: list[str], zone_ids: list[str] | None = None,
                 unusual_only: bool = False) -> dict[str, Any]:
        """Visits in a window (optionally in some areas), each with what stands out about it,
        plus public passers-by and camera outages. Shared by the history answer and the AI's tools."""
        visits, passers, sources = self._visits(since, until)
        visits = [visit for visit in visits if visit["category"] in categories and (not zone_ids or set(visit["zones"]) & set(zone_ids))]
        incidents = {i["incident_id"]: i for i in self.runtime.store.list_incidents(since_ms=since, limit=200) if i["opened_ms"] <= until}
        now = _now()
        rows = []
        for visit in visits:
            notes = self._visit_notes(visit, incidents)
            if unusual_only and not notes:
                continue
            places = ", ".join(self._zone_name(z) for z in visit["zones"][:3]) or "the property"
            stay = f", about {_duration(visit['longest_s'])}" if visit["longest_s"] >= 5 else ""
            rows.append({"visit": visit, "notes": notes,
                         "line": f"{_when(visit['first_ms'], now)} {visit['category']} at {places}{stay}" + (f" ({'; '.join(notes)})" if notes else "")})
        return {"visits": visits, "rows": rows, "passers": 0 if zone_ids else passers, "event_ids": sources, "incidents": incidents,
                "outages": self._outage_lines(since, until)}

    def _history(self, window: tuple[int, int, str], words: str, context: dict[str, Any]) -> dict[str, Any]:
        since, until, label = window
        context["window"] = list(window)
        categories = self._categories(words, ["person", "vehicle"])
        unusual_only = "unusual" in words or "strange" in words or "odd" in words
        data = self.activity(since, until, categories, None, unusual_only)
        visits, passers, sources, incidents = data["visits"], data["passers"], data["event_ids"], data["incidents"]
        details = []
        for row in data["rows"]:
            details.append(row["line"])
            if row["visit"]["incidents"]:
                context["incident_id"] = sorted(row["visit"]["incidents"])[-1]
        shown = len(details)
        counts = {category: sum(1 for v in visits if v["category"] == category) for category in categories}
        if unusual_only:
            text = (f"{label.capitalize()}: {shown} visit{'s' if shown != 1 else ''} stood out." if shown else
                    f"{label.capitalize()}: nothing stood out compared with what's usual here.")
        elif visits:
            parts = [f"{count} {category} visit{'s' if count != 1 else ''}" for category, count in counts.items() if count]
            text = f"{label.capitalize()}: {', '.join(parts)} on the property."
        else:
            text = f"{label.capitalize()}: no {' or '.join(categories)} visits on the property were recorded."
        caveats = []
        if visits:
            caveats.append("Each visit is counted separately: they may be by the same or different people or vehicles.")
        if passers:
            caveats.append(f"{passers} more only passed on the street or sidewalk (counted, not followed).")
        if unusual_only and shown:
            caveats.append("Unusual is information, not a concern by itself.")
        caveats += data["outages"]
        if visits and visits[-1]["category"] == "vehicle":
            context["vehicle"] = {"zones": visits[-1]["zones"], "ms": visits[-1]["first_ms"]}
        return {"intent": "history", "text": text, "details": details[-12:], "caveats": caveats,
                "sources": [{"event_ids": sources[:50]}, {"incident_ids": sorted(incidents)[:20]}],
                "suggestions": ["Why did you alert me?", "Show cameras", "Was anything unusual yesterday?"],
                "offer": "Ask me \"why\" about any of these and I'll explain what was observed."}

    def _same_again(self, words: str, context: dict[str, Any]) -> dict[str, Any]:
        category = "vehicle" if re.search(r"\b(car|vehicle|truck|van)\b", words) or "vehicle" in context and "person" not in words else "person"
        reference = context.get("vehicle") if category == "vehicle" else None
        now = _now()
        since = now - 7 * 86_400_000
        visits, _, _ = self._visits(since, now + CLOCK_SLACK_MS)
        zones = (reference or {}).get("zones") or self._match_places(words)[0]
        relevant = [v for v in visits if v["category"] == category and (not zones or set(v["zones"]) & set(zones))]
        place = ", ".join(self._zone_name(z) for z in zones) if zones else "the property"
        times = [_when(v["first_ms"], now) for v in relevant[-8:]]
        text = ("I can't tell whether it was the same " + ("vehicle" if category == "vehicle" else "person") + ": Sentinel doesn't read licence plates "
                "or recognize vehicles or people from one visit to the next" + (" (only enrolled household members, when recognition is on)" if category == "person" else "")
                + ".")
        details = [f"{len(relevant)} {category} visit{'s' if len(relevant) != 1 else ''} at {place} in the last 7 days" + (": " + ", ".join(times) if times else ".")]
        return {"intent": "same_again", "text": text, "details": details,
                "caveats": ["Those visits may be by the same or different " + ("vehicles." if category == "vehicle" else "people.")],
                "suggestions": ["Show cameras", "Did anyone come by today?"]}

    def _latest_alert(self, context: dict[str, Any]) -> dict[str, Any] | None:
        rows = [row for row in self.runtime.store.list_audit(limit=300) if row["action"] == "notification"]
        for row in rows:
            body = row.get("body") or {}
            if body.get("incident_id") and body.get("kind", "incident") in ("incident", "escalation"):
                return body
        return None

    def _why(self, context: dict[str, Any]) -> dict[str, Any]:
        incident_id = context.get("incident_id")
        alert = self._latest_alert(context)
        if alert and (not incident_id or context.get("last_intent") not in ("history", "status", "incident")):
            incident_id = alert["incident_id"]
        if not incident_id:
            return {"intent": "why", "text": "I haven't sent you an alert recently, and we weren't talking about an incident. "
                                             "Ask about a time (\"what happened last night?\") and then ask why."}
        reply = self._incident_detail(incident_id, context, why=True)
        if alert and alert["incident_id"] == incident_id:
            reply["text"] = f"I alerted you at {_clock(alert['timestamp_ms'])} ({alert['severity']}). " + reply["text"]
        return reply

    def _incident_detail(self, incident_id: str, context: dict[str, Any], why: bool = False) -> dict[str, Any]:
        brain = self.runtime.brain
        incident = self.runtime.store.get_incident(incident_id) or (self.runtime.incidents.open.get(incident_id).as_dict()
                                                                     if incident_id in self.runtime.incidents.open else None)
        if incident is None:
            return {"intent": "incident", "text": "I no longer have that incident (it may have passed the retention period)."}
        context["incident_id"] = incident_id
        assessment = brain.memory.get_assessment(incident_id) if brain else None
        details, caveats = [], []
        if assessment:
            for item in assessment.get("observed", [])[-6:]:
                details.append(f"{_clock(item['time_ms'])} {item['text']} — {self._camera_name(item['camera_id'])}"
                               + (" (inferred link between cameras)" if item.get("basis") == "inferred" else ""))
            reasons = "; ".join(assessment.get("reasons", []))
            text = f"{incident['title']}. Assessment: {assessment['classification'].replace('_', ' ')} ({reasons})."
            for item in assessment.get("context", []):
                if item["basis"] in ("configuration", "routine", "owner_declaration", "feedback"):
                    details.append(item["text"])
            confidence = assessment.get("confidence", {})
            if confidence.get("detection") is not None:
                caveats.append(f"Detector confidence {round(confidence['detection'] * 100)}% (not yet calibrated on this property).")
            for identity in assessment.get("identities", {}).values():
                caveats += identity.get("caveats", [])[:1]
            if assessment.get("alert", {}).get("notified"):
                caveats.append("Whether to notify was decided by your alert settings; the assessment explains, it doesn't change that.")
        else:
            text = f"{incident['title']} (severity {incident['severity']})."
        evidence = []
        if incident.get("snapshot_path"):
            evidence.append({"type": "snapshot", "url": f"/api/v1/app/media/{incident['snapshot_path']}"})
        for clip in incident.get("clip_paths", [])[:3]:
            evidence.append({"type": "clip", "url": f"/api/v1/app/media/{clip}"})
        if evidence:
            details.append(f"Evidence: {len(evidence)} recording{'s' if len(evidence) != 1 else ''} (open the incident to view).")
        else:
            caveats.append("No snapshot or clip was kept for this incident.")
        if incident.get("resolution"):
            details.append(f"Your earlier answer: {incident['resolution'].replace('_', ' ')}.")
        if incident.get("cameras"):
            context["camera_id"] = incident["cameras"][0]
        return {"intent": "why" if why else "incident", "text": text, "details": details, "caveats": caveats,
                "cards": [{"type": "incident", "incident_id": incident_id, "title": incident["title"], "severity": incident["severity"],
                           "classification": (assessment or {}).get("classification"), "evidence": evidence}],
                "sources": [{"incident_id": incident_id}],
                "suggestions": ["That was expected", "False alarm", "Show cameras"]}

    def _cameras(self, words: str, context: dict[str, Any]) -> dict[str, Any]:
        zones, cameras = self._match_places(words)
        if not cameras and zones:
            cameras = sorted({self._zone(z).get("camera_id") or next((c for c, conf in self.runtime.camera_configs.items()
                                                                      if any(zone["id"] == z for zone in conf.get("zones", []))), "") for z in zones} - {""})
        if not cameras and re.search(r"\b(it|that|there)\b", words) and context.get("camera_id"):
            cameras = [context["camera_id"]]
        if not cameras:
            cameras = list(self.runtime.camera_configs)
        coverage_rows = {}
        with self.runtime._lock:
            for camera_id in cameras:
                status = self.runtime.camera_status.get(camera_id, {})
                coverage_rows[camera_id] = {"state": status.get("health", {}).get("state", "starting"), "last_frame_ms": status.get("last_frame_ms", 0)}
        cards = [{"type": "camera", "camera_id": camera_id, "name": self._camera_name(camera_id), "state": row["state"],
                  "monitoring": row["state"] == "monitoring", "snapshot": f"/api/v1/app/cameras/{camera_id}/snapshot.jpg"}
                 for camera_id, row in coverage_rows.items()]
        if len(cameras) == 1:
            context["camera_id"] = cameras[0]
        lines = [f"{card['name']}: {card['state'].replace('_', ' ')}" for card in cards]
        return {"intent": "cameras", "text": "Here " + ("is the camera." if len(cards) == 1 else f"are {len(cards)} cameras."), "details": lines,
                "cards": cards, "caveats": ["A picture from a camera that isn't monitoring may be old; the age is shown on it."]}

    # ---- actions -------------------------------------------------------------------------------------

    def _feedback_label(self, words: str) -> str | None:
        if re.search(r"\b(false alarm|false alert|nothing there|it was nothing|just the (wind|rain|shadow|cat|dog)|that was (my|our) (cat|dog))\b", words):
            return "false_alarm"
        if re.search(r"\b(that was expected|it was expected|that'?s fine|that was me|that was us|that was (my|our) )\b", words):
            return "expected_activity"
        if re.search(r"\b(real concern|that was a problem|not okay|that'?s not ok)\b", words):
            return "real_concern"
        return None

    def _feedback(self, label: str, context: dict[str, Any], actor: str) -> dict[str, Any]:
        incident_id = context.get("incident_id") or (self._latest_alert(context) or {}).get("incident_id")
        if not incident_id or self.runtime.brain is None:
            return {"intent": "feedback", "text": "Which incident do you mean? Ask \"what happened today?\" first, then tell me about it."}
        try:
            self.runtime.brain.add_feedback(incident_id, label, actor)
        except KeyError:
            return {"intent": "feedback", "text": "I no longer have that incident."}
        context["incident_id"] = incident_id
        text = {"false_alarm": "Noted as a false alarm. I'll take it into account when I describe similar activity; your rules and alerts stay as they are.",
                "expected_activity": "Noted as expected. Your rules and alerts stay as they are.",
                "real_concern": "Noted as a real concern; the recordings are kept longer. Sentinel doesn't contact anyone else on its own."}[label]
        if label == "real_concern":
            try:
                self.runtime.protect(incident_id, actor, True)
            except KeyError:
                pass
        return {"intent": "feedback", "text": text, "sources": [{"incident_id": incident_id}],
                "suggestions": ["Change my alert sensitivity"] if label == "false_alarm" else []}

    def _answer_question(self, question: dict[str, Any], text: str, context: dict[str, Any], actor: str) -> dict[str, Any]:
        result = self.runtime.brain.answer(question["question_id"], actor, text=text)
        context["incident_id"] = question["incident_id"]
        reply = {"intent": "answer", "text": result["acknowledgement"], "sources": [{"question_id": question["question_id"], "incident_id": question["incident_id"]}],
                 "cards": [] if result["understood"] else [{"type": "question", "question": question}],
                 "household_members_changed": False}
        offer = self.learning_offer(text) if result["reply_id"] == "expected" else None
        if offer:  # "that's my brother, he visits quite often": offer to remember it, as context only
            proposal = self.propose_note(offer, context)
            reply["text"] += f" Should I remember that {offer[0].lower() + offer[1:]}?"
            reply["cards"].append({"type": "proposal", "proposal": proposal})
            reply["suggestions"] = ["Yes", "No"]
        return reply

    @staticmethod
    def learning_offer(text: str) -> str | None:
        """'my brother ... quite often' -> 'Your brother visits regularly' (a note to offer, never trust)."""
        lowered = _words(text)
        relation, often = re.search(RELATIONS, lowered), re.search(OFTEN, lowered)
        if not relation or not often:
            return None
        return f"Your {relation.group(2)} visits regularly"

    def propose_note(self, note: str, context: dict[str, Any]) -> dict[str, Any]:
        """A note to remember is a proposal: nothing is stored until the owner says yes (or taps Save)."""
        proposal = {"id": f"prop_{secrets.token_hex(4)}", "kind": "note", "created_ms": _now(), "params": {"text": note[:200]}}
        context["pending"] = proposal
        return proposal

    def _declare(self, proposal: dict[str, Any], context: dict[str, Any], actor: str) -> dict[str, Any]:
        """Temporary expected visits apply at once (Undo offered): they only shape advisory
        assessments and questions, never alerts, and never cover restricted areas."""
        try:
            visit = self.runtime.brain.declare_visit({key: proposal[key] for key in ("start_ms", "end_ms", "people", "categories", "zone_ids")}, actor)
        except ValueError as error:
            return {"intent": "expected_visit", "text": f"I couldn't note that: {error}."}
        count = f"{proposal['people']} visitor{'s' if proposal['people'] != 1 else ''}" if proposal.get("people") else "visitors"
        text = f"Got it. I'll expect {count} {proposal['when']}."
        if proposal.get("people"):
            text += " If more people arrive than that, I'll ask you."
        return {"intent": "expected_visit", "text": text,
                "caveats": ["This doesn't change your alerts or trust anyone; restricted areas are not included."],
                "cards": [{"type": "expected_visit", "visit": visit, "undo": f"/api/v1/app/expected-visits/{visit['visit_id']}"}],
                "sources": [{"visit_id": visit["visit_id"]}]}

    def _watch(self, text: str, words: str, context: dict[str, Any], actor: str) -> dict[str, Any]:
        zones, cameras = self._match_places(words)
        if not zones and cameras:
            zones = [zone["id"] for camera_id in cameras for zone in self.runtime.camera_configs[camera_id].get("zones", [])
                     if zone.get("type") not in QUIET_TYPES]
        if not zones:
            names = sorted({zone.get("name", zone_id) for zone_id, zone in self.runtime.zones.items() if zone.get("type") not in QUIET_TYPES})
            return {"intent": "watch", "text": "Which area do you mean? For example: " + ", ".join(names[:6]) + ".",
                    "suggestions": [f"Let me know if anyone comes to the {name.lower()}" for name in names[:3]]}
        if any(self._zone(z).get("type") in QUIET_TYPES for z in zones):
            zones = [z for z in zones if self._zone(z).get("type") not in QUIET_TYPES]
            if not zones:
                return {"intent": "watch", "text": "I don't follow people on the street or sidewalk. Pick an area on the property."}
        hours = re.search(r"\bfor (?:the next )?(\d{1,2}) hours?\b", words)
        now = datetime.now()
        if hours:
            until = now + timedelta(hours=int(hours.group(1)))
        elif re.search(r"\b(tonight|this evening|overnight)\b", words) or now.hour >= 17:
            until = (now + timedelta(days=1)).replace(hour=7, minute=0, second=0, microsecond=0)
        else:
            until = now.replace(hour=23, minute=59, second=0, microsecond=0)
        until = min(until, now + timedelta(hours=self.ix.settings.watch_max_hours))
        categories = self._categories(words, ["person"])
        watch = self.ix.add_watch(zones, categories, int(until.timestamp() * 1000), actor, text)
        place = ", ".join(self._zone_name(z) for z in zones)
        return {"intent": "watch", "text": f"Okay. Until {until:%H:%M}{' tomorrow' if until.date() > now.date() else ''} I'll let you know in the app "
                                           f"when a {' or '.join(categories)} is seen in {place}.",
                "caveats": ["This is a temporary app notification, not a security rule; your alerts are unchanged. "
                            "For a lasting rule, add one on the Rules screen (it is tested before it is turned on)."],
                "cards": [{"type": "watch", "watch": watch, "cancel": f"/api/v1/app/watches/{watch['watch_id']}"}]}

    def _standing_visit(self, text: str, words: str, context: dict[str, Any]) -> dict[str, Any]:
        days = sorted({index for name, index in WEEKDAYS.items() if name in words})
        if "weekdays" in words:
            days = [0, 1, 2, 3, 4]
        elif "weekends" in words:
            days = [5, 6]
        elif re.search(r"\b(every day|daily)\b", words):
            days = list(range(7))
        if not days:
            return {"intent": "standing_visit", "text": "Which days? For example: \"my sister usually visits on Sundays\"."}
        at = re.search(r"\b(?:at|around|about) (\d{1,2})(?::(\d{2}))? ?(am|pm)?\b", words)
        if at:
            hour = int(at.group(1)) % 12 + (12 if at.group(3) == "pm" or (not at.group(3) and int(at.group(1)) < 8) else 0)
            start, end = f"{max(0, hour - 2):02d}:00", f"{min(23, hour + 3):02d}:00"
        else:
            start, end = "10:00", "20:00"
        people = 1 if re.search(r"\b(my|our) (sister|brother|mother|mom|mum|father|dad|friend|son|daughter|cleaner|nanny|gardener)\b", words) else None
        proposal = {"id": f"prop_{secrets.token_hex(4)}", "kind": "standing_visit", "created_ms": _now(),
                    "params": {"weekdays": days, "start": start, "end": end, "people": people, "categories": ["person"], "note": text[:200]}}
        context["pending"] = proposal
        day_names = ", ".join(name.capitalize() for name, index in WEEKDAYS.items() if index in days)
        return {"intent": "standing_visit",
                "text": f"I can use that as expected-visit context: {('1 visitor' if people == 1 else 'visitors')} on {day_names}, {start}–{end}. "
                        "Should I save that preference?",
                "caveats": ["It only tells me when visits are usual. I won't recognize the person, trust anyone, or change your alerts. "
                            "You can review or delete it under Settings → Memory."],
                "cards": [{"type": "proposal", "proposal": proposal}], "suggestions": ["Yes, save it", "No"]}

    def confirm(self, proposal_id: str, context: dict[str, Any], actor: str) -> dict[str, Any]:
        pending = context.get("pending")
        if not pending or pending["id"] != proposal_id:
            raise KeyError(proposal_id)
        context.pop("pending", None)
        if pending["kind"] == "standing_visit":
            standing = self.ix.add_standing_visit(pending["params"], actor)
            return {"intent": "proposal_confirmed", "text": "Saved. I'll treat visits at those times as usual context (never as trust).",
                    "cards": [{"type": "standing_visit", "standing": standing}]}
        if pending["kind"] == "note":
            note = self.ix.add_note(pending["params"], actor)
            return {"intent": "proposal_confirmed", "text": "Saved. I'll keep that in mind when we talk; it doesn't change your alerts or trust anyone. "
                                                            "You can delete it under Settings → Memory.",
                    "cards": [{"type": "note", "note": note}]}
        raise KeyError(proposal_id)
