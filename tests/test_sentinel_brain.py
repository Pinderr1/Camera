"""Sentinel Brain (src/sentinel/brain/): routine learning, identity evidence fusion,
memory persistence and retrieval, contextual reasoning, owner questions and replies,
the Phase 2 API contracts, and the authorization safeguards."""

from __future__ import annotations

import ast
import json
import sqlite3
import tempfile
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path

from sentinel.brain.contracts import (
    RECOMMENDED_ACTIONS,
    SOURCE_POLICIES,
    TOPICS,
    neutral,
    observation_from_event,
    observations_from_inspection,
)
from sentinel.brain.expectations import ExpectedVisit, parse_declaration, validate_visit
from sentinel.brain.identity_fusion import fuse_identity
from sentinel.brain.memory import BrainMemory, ShortTermMemory
from sentinel.brain.preferences import Preferences, validate_preferences
from sentinel.brain.presence import PresenceError, PresenceRegistry, sign
from sentinel.brain.questions import interpret_reply, should_ask
from sentinel.brain.reasoning import assess, assess_activity
from sentinel.brain.routine import RoutineMemory
from sentinel.brain.settings import BrainSettings, validate_brain
from sentinel.config import validate_config
from sentinel.identity.gallery import CONSENT_STATEMENT_VERSION
from sentinel.notify import CallbackNotifier
from sentinel.models import SecurityEvent
from sentinel.runtime import SentinelRuntime
from sentinel.store import EventStore
from sentinel.tracker import IoUTracker, TrackerConfig
from sentinel_helpers import make_config, person

SRC = Path(__file__).resolve().parents[1] / "src" / "sentinel" / "brain"
DAY_MS = 86_400_000
MONDAY = datetime(2026, 10, 12)  # a Monday
ZONES = {"porch": {"id": "porch", "name": "Porch", "type": "entrance"}, "shed": {"id": "shed", "name": "Shed", "type": "restricted"},
         "yard": {"id": "yard", "name": "Yard", "type": "yard"}}


def at(day: int, hour: int, minute: int = 0) -> int:
    """Local ms on MONDAY + day at hour:minute (naive local time, as rules use)."""
    return int((MONDAY + timedelta(days=day, hours=hour, minutes=minute)).timestamp() * 1000)


def visit(ms: int, zone="porch", label="person", dwell=30.0, zone_type="entrance"):
    return {"visit_id": f"v{ms}", "site_track_id": "site_x", "label": label, "kind": "", "camera_id": "cam_b", "zone_id": zone,
            "zone_type": zone_type, "start_ms": ms, "end_ms": ms + int(dwell * 1000), "dwell_s": dwell, "arrived": 1}


def trained_routine(days=14, hour=15, settings=None) -> RoutineMemory:
    """Weekday porch visits every afternoon; every day monitored (also weekends)."""
    routine = RoutineMemory(settings or BrainSettings(enabled=True))
    for day in range(days):
        routine.mark_monitored(at(day, 9))
        if datetime.fromtimestamp(at(day, 9) / 1000).weekday() < 5:
            routine.learn_visit(visit(at(day, hour)))
    return routine


def incident(events, *, opened_ms, zones, labels=("person",), severity="medium", status="open"):
    return {"incident_id": "inc_1", "opened_ms": opened_ms, "updated_ms": events[-1]["timestamp_ms"] if events else opened_ms,
            "severity": severity, "status": status, "zones": list(zones), "labels": list(labels), "site_track_ids": ["site_1"],
            "notified_severity": "", "resolution": ""}


def event(ms, event_type="zone_entry", zone="porch", severity="medium", rule_id="r1", site="site_1", label="person", details=None):
    return {"event_id": f"e{ms}{event_type}", "event_type": event_type, "severity": severity, "camera_id": "cam_b", "timestamp_ms": ms,
            "started_ms": ms, "confidence": 0.82, "summary": f"Person entered {ZONES[zone]['name']}", "label": label, "zone_id": zone,
            "rule_id": rule_id, "track_ids": ["t1"], "site_track_id": site, "reason_codes": [], "details": details or {}, "incident_id": "inc_1"}


# ---------------------------------------------------------------------------- routine


class RoutineTests(unittest.TestCase):
    def test_learning_until_enough_days_then_common_and_rare(self):
        early = trained_routine(days=3)
        self.assertEqual(early.expectation("porch", "person", at(3, 15))["status"], "learning")
        routine = trained_routine(days=21)
        self.assertEqual(routine.expectation("porch", "person", at(21, 15))["status"], "common")
        self.assertEqual(routine.expectation("porch", "person", at(21, 3))["status"], "rare")
        # hour +- 1 counts as "around this hour"
        self.assertEqual(routine.expectation("porch", "person", at(21, 16))["status"], "common")

    def test_weekends_are_separate(self):
        routine = trained_routine(days=42)
        saturday = at(40, 15)  # 2026-11-07 is a Saturday
        self.assertGreaterEqual(datetime.fromtimestamp(saturday / 1000).weekday(), 5)
        self.assertEqual(routine.expectation("porch", "person", saturday)["status"], "rare")

    def test_adapts_to_changed_routine_without_retraining(self):
        settings = BrainSettings(enabled=True, routine_half_life_days=7)
        routine = RoutineMemory(settings)
        for day in range(60):
            routine.mark_monitored(at(day, 6))
            hour = 8 if day < 30 else 18  # the household changed its schedule
            routine.learn_visit(visit(at(day, hour)))
        self.assertEqual(routine.expectation("porch", "person", at(60, 18))["status"], "common")
        self.assertEqual(routine.expectation("porch", "person", at(60, 8))["status"], "rare")

    def test_long_stay_compared_with_earlier_stays(self):
        routine = RoutineMemory(BrainSettings(enabled=True))
        for day in range(20):
            routine.learn_visit(visit(at(day, 15), dwell=20))
        self.assertEqual(routine.stay_expectation("porch", "person", 25, at(20, 15))["status"], "usual")
        self.assertEqual(routine.stay_expectation("porch", "person", 900, at(20, 15))["status"], "long")

    def test_aggregates_only_and_bounded(self):
        routine = RoutineMemory(BrainSettings(enabled=True, routine_max_keys=10))
        for index in range(30):
            routine.learn_visit(visit(at(0, 12), zone=f"zone_{index}"))
        self.assertLessEqual(len(routine.baselines), 10)
        stored = json.dumps(routine.to_dict())
        self.assertNotIn("site_x", stored)  # no subject ids: passers-by are counted, never profiled
        self.assertNotIn("cam_b", stored)


# ---------------------------------------------------------------------------- identity


class IdentityFusionTests(unittest.TestCase):
    known = {"status": "known", "member_id": "mem_1", "reason": "consistent_matches"}

    def test_face_and_phone_agree(self):
        result = fuse_identity(self.known, [{"device_id": "d", "member_id": "mem_1", "state": "home", "fresh": True, "changed_ms": 0}])
        self.assertEqual((result["status"], result["confidence"]), ("household_member", 0.9))
        self.assertEqual(result["grants"], "none")

    def test_face_only_is_weaker_and_names_missing_liveness(self):
        result = fuse_identity(self.known, [])
        self.assertEqual((result["status"], result["confidence"]), ("household_member", 0.7))
        self.assertTrue(any("liveness" in caveat for caveat in result["caveats"]))

    def test_phone_away_contradicts_face(self):
        result = fuse_identity(self.known, [{"device_id": "d", "member_id": "mem_1", "state": "away", "fresh": True, "changed_ms": 0}])
        self.assertEqual(result["status"], "possible_household_member")
        self.assertLess(result["confidence"], 0.7)

    def test_phone_alone_does_not_identify_a_person(self):
        home_all_day = [{"device_id": "d", "member_id": "mem_1", "state": "home", "fresh": True, "changed_ms": at(0, 8)}]
        self.assertEqual(fuse_identity(None, home_all_day, subject_first_ms=at(0, 17))["status"], "unverified")
        arrived = [{"device_id": "d", "member_id": "mem_1", "state": "home", "fresh": True, "changed_ms": at(0, 17) - 30_000}]
        result = fuse_identity(None, arrived, subject_first_ms=at(0, 17))
        self.assertEqual(result["status"], "possible_household_member")
        self.assertLess(result["confidence"], 0.5)
        stale = [dict(arrived[0], fresh=False)]
        self.assertEqual(fuse_identity(None, stale, subject_first_ms=at(0, 17))["status"], "unverified")

    def test_unknown_face_stays_not_recognized_with_a_phone_home(self):
        result = fuse_identity({"status": "unknown", "reason": "no_enrolled_member_matched"},
                               [{"device_id": "d", "member_id": "mem_1", "state": "home", "fresh": True, "changed_ms": 0}])
        self.assertEqual(result["status"], "not_recognized")
        self.assertFalse(result["routine_used"])


class PresenceTests(unittest.TestCase):
    def setUp(self):
        self.secrets = {}
        self.registry = PresenceRegistry(self.secrets.get, self.secrets.__setitem__, lambda name: self.secrets.pop(name, None))
        self.device, self.secret = self.registry.pair("Phone", "mem_1", "owner", 1000)

    def test_signed_fresh_reports_only(self):
        now = int(time.time() * 1000)
        device_id = self.device["device_id"]
        self.registry.report(device_id, now, "home", sign(self.secret, device_id, now, "home"), now)
        with self.assertRaises(PresenceError):  # replay
            self.registry.report(device_id, now, "home", sign(self.secret, device_id, now, "home"), now)
        with self.assertRaises(PresenceError):  # wrong secret
            self.registry.report(device_id, now + 1, "home", sign("guess", device_id, now + 1, "home"), now)
        with self.assertRaises(PresenceError):  # tampered state
            self.registry.report(device_id, now + 2, "away", sign(self.secret, device_id, now + 2, "home"), now)
        with self.assertRaises(PresenceError):  # stale
            old = now - 10 * 60_000
            self.registry.report(device_id, old, "away", sign(self.secret, device_id, old, "away"), now)
        self.assertEqual(self.registry.current(now, 600)[0]["state"], "home")

    def test_revoke_deletes_secret_and_presence(self):
        self.assertNotIn(self.secret, json.dumps(self.device))
        self.registry.revoke(self.device["device_id"])
        self.assertEqual(self.secrets, {})
        self.assertEqual(self.registry.current(0, 600), [])


# ---------------------------------------------------------------------------- expected visits


class ExpectationTests(unittest.TestCase):
    def test_parse_owner_declaration(self):
        now = at(0, 14)
        proposal = parse_declaration("Two friends are coming over tonight", now)
        self.assertEqual(proposal["people"], 2)
        self.assertTrue(proposal["confirm_required"])
        self.assertEqual(datetime.fromtimestamp(proposal["start_ms"] / 1000).hour, 17)
        self.assertEqual(datetime.fromtimestamp(proposal["end_ms"] / 1000).hour, 2)
        self.assertIsNone(parse_declaration("What did the cameras see today?", now))
        self.assertEqual(parse_declaration("3 contractors arriving tomorrow", now)["people"], 3)

    def test_temporary_and_restricted_areas_excluded_by_default(self):
        now = at(0, 12)
        visit_ = ExpectedVisit("ev", now, "owner", now, now + 48 * 3_600_000)
        with self.assertRaises(ValueError):
            validate_visit(visit_, now, 24, set(ZONES))
        visit_ = ExpectedVisit("ev", now, "owner", now, now + 3_600_000)
        validate_visit(visit_, now, 24, set(ZONES))
        self.assertTrue(visit_.covers_zone("porch", "entrance"))
        self.assertFalse(visit_.covers_zone("shed", "restricted"))


# ---------------------------------------------------------------------------- reasoning


class ReasoningTests(unittest.TestCase):
    def _assess(self, events, *, zones, opened_ms, expected=(), routine=None, identities=None, feedback=(), severity="medium"):
        return assess(incident(events, opened_ms=opened_ms, zones=zones, severity=severity), events, zones=ZONES, routine=routine,
                      expected=list(expected), identities=identities or {}, feedback=list(feedback), arm_mode="away")

    def test_afternoon_doorstep_is_routine_low_risk(self):
        routine = trained_routine(days=21)
        observation = {"category": "person", "zone_id": "porch", "action": "seen", "timestamp_ms": at(21, 15), "subject_id": "s"}
        result = assess_activity(observation, zones=ZONES, routine=routine, expected=[])
        self.assertEqual(result["classification"], "routine")
        self.assertEqual(result["recommended_action"], "log_only")
        night = assess_activity(dict(observation, timestamp_ms=at(21, 3)), zones=ZONES, routine=routine, expected=[])
        self.assertEqual(night["classification"], "unusual")
        self.assertEqual(night["recommended_action"], "include_in_summary")  # information only

    def test_restricted_area_at_night_is_urgent_and_not_dismissed_by_expected_visit(self):
        start = at(1, 2)
        tonight = ExpectedVisit("ev1", start - 3_600_000, "owner", start - 3_600_000, start + 3_600_000, people=2)
        events = [event(start, zone="shed", severity="high")]
        result = self._assess(events, zones=["shed"], opened_ms=start, expected=[tonight], severity="high")
        self.assertEqual(result["classification"], "urgent_review")
        self.assertEqual(result["recommended_action"], "review_now")
        self.assertTrue(any(item["basis"] == "configuration" for item in result["context"]))
        self.assertEqual(result["expected_visit_id"], "")  # restricted areas are outside the declared visit
        for item in result["observed"]:
            self.assertEqual(item["basis"], "observed")

    def test_expected_visit_and_its_limits(self):
        start = at(0, 19)
        tonight = ExpectedVisit("ev1", start - 60_000, "owner", start - 60_000, start + 3 * 3_600_000, people=2)
        seen = {"subject": {"first_seen_ms": start - 5000}}  # in view together before entering, as the engine reports
        two = [event(start, site="site_1", details=seen), event(start + 1000, site="site_2", details=seen)]
        self.assertEqual(self._assess(two, zones=["porch"], opened_ms=start, expected=[tonight])["classification"], "expected")
        three = two + [event(start + 2000, site="site_3", details=seen)]
        result = self._assess(three, zones=["porch"], opened_ms=start, expected=[tonight])
        self.assertEqual(result["classification"], "needs_attention")
        self.assertIn("more people than the declared visit", result["reasons"])

    # ---- F15: more visitors than declared, counted without double-counting ----

    def _visit_events(self, start, sites, *, severity="low", zone="porch"):
        return [event(start + 1000 * n, zone=zone, severity=severity, site=site, rule_id="porch_low",
                      details={"subject": {"first_seen_ms": first, "ambiguous_with": ambiguous}})
                for n, (site, first, ambiguous) in enumerate(sites)]

    def test_f15_extra_visitor_on_a_low_severity_incident_is_a_question_not_routine(self):
        start = at(0, 19)
        one_friend = ExpectedVisit("ev1", start - 60_000, "owner", start - 60_000, start + 3 * 3_600_000, people=1)
        events = self._visit_events(start, [("site_1", start - 4000, []), ("site_2", start - 3000, [])])
        result = self._assess(events, zones=["porch"], opened_ms=start, expected=[one_friend], severity="low")
        self.assertEqual(result["classification"], "needs_attention")
        self.assertEqual(result["recommended_action"], "ask_owner", "a question, not a review or an alert")
        self.assertTrue(result["more_than_declared"])
        self.assertEqual((result["subjects"]["people_seen_together"], result["declared_people"]), (2, 1))
        self.assertTrue(any("declared 1" in reason for reason in result["reasons"]))
        self.assertTrue(all(neutral(text) for text in result["reasons"] + [c["text"] for c in result["context"]]))
        self.assertEqual(result["alert"], {"notified": False, "severity": ""}, "advisory: the alert decision is reported, never changed")
        from sentinel.brain.questions import question_text

        text = question_text(result, {"porch": "Porch"})
        self.assertIn("2 people were here together", text)
        self.assertIn("but you mentioned 1", text)
        self.assertTrue(neutral(text))

    def test_f15_one_visitor_seen_twice_is_not_two_people(self):
        start = at(0, 19)
        one_friend = ExpectedVisit("ev1", start - 60_000, "owner", start - 60_000, start + 3 * 3_600_000, people=1)
        # Lost behind the garage and found again 40 s later: a second subject, but never two at once.
        sequential = self._visit_events(start, [("site_1", start - 4000, [])]) +             [event(start + 40_000, severity="low", site="site_2", rule_id="porch_low", details={"subject": {"first_seen_ms": start + 38_000}})]
        result = self._assess(sequential, zones=["porch"], opened_ms=start, expected=[one_friend], severity="low")
        self.assertEqual(result["classification"], "expected")
        self.assertFalse(result["more_than_declared"])
        self.assertTrue(any("may include the same person" in c["text"] for c in result["context"]))
        # Two overlapping subjects the correlator could not tell apart count as one, too.
        ambiguous = self._visit_events(start, [("site_1", start - 4000, ["site_2"]), ("site_2", start - 3000, ["site_1"])])
        self.assertEqual(self._assess(ambiguous, zones=["porch"], opened_ms=start, expected=[one_friend], severity="low")["classification"], "expected")

    def test_f15_rules_and_declarations_keep_their_precedence(self):
        start = at(0, 19)
        two = ExpectedVisit("ev1", start - 60_000, "owner", start - 60_000, start + 3 * 3_600_000, people=2)
        three = [("site_1", start - 5000, []), ("site_2", start - 5000, []), ("site_3", start - 5000, [])]
        medium = self._assess(self._visit_events(start, three, severity="medium"), zones=["porch"], opened_ms=start, expected=[two])
        self.assertEqual((medium["classification"], medium["recommended_action"]), ("needs_attention", "review_clip"))
        high = self._assess(self._visit_events(start, three, severity="high"), zones=["porch"], opened_ms=start, expected=[two], severity="high")
        self.assertEqual(high["classification"], "urgent_review")
        anyone = ExpectedVisit("ev2", start - 60_000, "owner", start - 60_000, start + 3 * 3_600_000, people=None)
        self.assertEqual(self._assess(self._visit_events(start, three), zones=["porch"], opened_ms=start, expected=[anyone], severity="low")[
            "classification"], "expected", "a declaration without a number covers any number")
        answered = ExpectedVisit("ev3", start, "owner", start, start + 7_200_000, people=None, incident_id="inc_1", source="question_reply")
        self.assertEqual(self._assess(self._visit_events(start, three), zones=["porch"], opened_ms=start, expected=[two, answered], severity="low")[
            "classification"], "expected", "the owner's answer about this visit outranks the earlier head count")
        expired = ExpectedVisit("ev4", start - 7_200_000, "owner", start - 7_200_000, start - 3_600_000, people=3)
        self.assertNotEqual(self._assess(self._visit_events(start, three), zones=["porch"], opened_ms=start, expected=[expired], severity="low")[
            "classification"], "expected", "declarations stay temporary")

    def test_unusual_never_raises_above_information(self):
        routine = trained_routine(days=21)
        low = [event(at(21, 3), severity="low")]
        result = self._assess(low, zones=["porch"], opened_ms=at(21, 3), routine=routine, severity="low")
        self.assertEqual(result["classification"], "unusual")
        self.assertEqual(result["recommended_action"], "include_in_summary")
        self.assertLess(result["level"], 4)

    def test_confirmed_feedback_calms_repeated_unusual_activity(self):
        routine = trained_routine(days=21)
        feedback = [{"incident_id": f"i{n}", "label": "expected_activity", "zone_ids": ["porch"], "rule_ids": ["r1"], "hour": 3} for n in range(3)]
        low = [event(at(21, 3), severity="low")]
        result = self._assess(low, zones=["porch"], opened_ms=at(21, 3), routine=routine, feedback=feedback, severity="low")
        self.assertEqual(result["classification"], "routine")
        self.assertTrue(any(item["basis"] == "feedback" for item in result["context"]))
        # ... but feedback never calms a rule the owner set to medium
        medium = [event(at(21, 3), severity="medium")]
        self.assertEqual(self._assess(medium, zones=["porch"], opened_ms=at(21, 3), routine=routine, feedback=feedback)["classification"],
                         "needs_attention")

    def test_household_member_recognition(self):
        events = [event(at(0, 18), severity="low")]
        member = {"site_1": fuse_identity({"status": "known", "member_id": "m1"}, [])}
        result = self._assess(events, zones=["porch"], opened_ms=at(0, 18), identities=member, severity="low")
        self.assertEqual(result["classification"], "household")
        high = [event(at(0, 18), severity="high", zone="shed")]
        self.assertEqual(self._assess(high, zones=["shed"], opened_ms=at(0, 18), identities=member, severity="high")["classification"],
                         "urgent_review")

    def test_text_is_neutral_and_confidence_not_claimed_calibrated(self):
        result = self._assess([event(at(1, 2), zone="shed", severity="high")], zones=["shed"], opened_ms=at(1, 2), severity="high")
        texts = [result["summary"], *result["reasons"], *(item["text"] for item in result["context"])]
        self.assertTrue(all(neutral(text) for text in texts), texts)
        self.assertFalse(result["confidence"]["calibrated"])
        self.assertIn("alert policy", result["alert_note"])


class QuestionTests(unittest.TestCase):
    def test_reply_interpretation(self):
        cases = {"Yes, they're my friends": "expected", "yes": "expected", "That's my wife": "expected", "No": "not_expected",
                 "not expected": "not_expected", "I don't know who that is": "not_expected", "not sure": "unsure", "maybe": "unsure",
                 "No worries, it's my friend": None, "what's the weather": None}
        for text, expected in cases.items():
            self.assertEqual(interpret_reply(text)["reply_id"], expected, text)
        self.assertTrue(interpret_reply("They're my friends, remember them")["trust_request"])
        self.assertFalse(interpret_reply("Yes")["trust_request"])

    def test_question_policy(self):
        base = {"classification": "needs_attention", "subjects": {"categories": ["person"]}, "resolution": ""}
        standard = Preferences()
        self.assertTrue(should_ask(base, standard, 0, False)[0])
        self.assertFalse(should_ask(base, standard, 3, False)[0])  # daily budget
        self.assertFalse(should_ask(base, Preferences(personality="quiet_security"), 0, False)[0])
        self.assertFalse(should_ask(dict(base, classification="household"), Preferences(personality="companion_guardian"), 0, False)[0])
        self.assertFalse(should_ask(dict(base, subjects={"categories": ["animal"]}), standard, 0, False)[0])
        with self.assertRaises(ValueError):
            validate_preferences({"personality": "chatty"})
        with self.assertRaises(ValueError):
            validate_preferences({"quiet_hours": {"start": "25:00", "end": "07:00"}})


# ---------------------------------------------------------------------------- contracts and safeguards


class ContractTests(unittest.TestCase):
    def test_source_policies_follow_the_product_boundaries(self):
        self.assertTrue(SOURCE_POLICIES["fixed_camera"].feeds_routine)
        for kind in ("drone", "indoor_drone", "ground_robot"):
            policy = SOURCE_POLICIES[kind]
            self.assertFalse(policy.feeds_zone_rules or policy.feeds_routine or policy.identity_linkable, kind)
        request = {"request_id": "r1", "incident_id": "inc_1", "drone_id": "d1",
                   "observations": {"video": {"coverage": "partial"}, "observations": [{"observation_id": "o1", "label": "person", "last_ms": 5,
                                                                                          "max_confidence": 0.7, "frames": 4, "position": {}}]}}
        [observation] = observations_from_inspection(request)
        self.assertEqual((observation.source_kind, observation.subject_id, observation.zone_id), ("drone", "", ""))
        short = ShortTermMemory(BrainSettings(enabled=True))
        short.add(observation)
        self.assertEqual(short.subjects, {})  # never linked to a fixed-camera subject

    def test_no_physical_or_outside_actions(self):
        for name in RECOMMENDED_ACTIONS:
            for word in ("dispatch", "confront", "deter", "chase", "fly", "launch", "call", "police", "unlock", "siren", "spray"):
                self.assertNotIn(word, name)

    def test_brain_never_commands_hardware_or_enrolls(self):
        source = "\n".join(path.read_text(encoding="utf-8") for path in SRC.glob("*.py"))
        for forbidden in ("request_inspection(", ".approve(", ".goto(", "set_mode(", "add_member(", "add_templates(", "update_settings(",
                          "site.save(", "SiteConfigManager"):
            self.assertNotIn(forbidden, source, forbidden)

    def test_core_is_standard_library(self):
        for path in SRC.glob("*.py"):
            if path.name == "routes.py":
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                names = [alias.name for alias in node.names] if isinstance(node, ast.Import) else [node.module or ""] if isinstance(node, ast.ImportFrom) else []
                for name in names:
                    self.assertFalse(name.split(".")[0] in ("cv2", "numpy", "fastapi", "pydantic"), f"{path.name} imports {name}")

    def test_config_validation(self):
        errors = []
        validate_brain({"brain": {"enabled": "yes", "rare_rate": 0.3, "common_rate": 0.2, "bogus": 1, "retention_days": {"message": 0}}}, errors)
        self.assertEqual(len(errors), 4, errors)
        validate_config(make_config(brain={"enabled": True, "retention_days": {"feedback": 400}}))

    def test_event_observation(self):
        payload = event(at(0, 12), event_type="activity", severity="info")
        observation = observation_from_event(payload, {"porch": "entrance"})
        self.assertEqual((observation.action, observation.zone_type, observation.source_kind), ("seen", "entrance", "fixed_camera"))
        self.assertIsNone(observation_from_event(dict(payload, event_type="camera_offline"), {}))


# ---------------------------------------------------------------------------- end to end


SHED_HIGH = {"id": "shed_entry", "type": "zone_entry", "zones": ["shed"], "classes": ["person"], "severity": "high"}
YARD_MEDIUM = {"id": "yard_entry", "type": "zone_entry", "zones": ["yard"], "classes": ["person"], "severity": "medium"}


class RuntimeDriver:
    """Scripted detections through the real tracker, engine, incidents, alert policy and brain."""

    def __init__(self, runtime: SentinelRuntime, start_ms: int, fps: float = 5.0):
        self.runtime = runtime
        self.now = start_ms
        self.step = int(1000 / fps)
        self.trackers = {camera_id: IoUTracker(camera_id, TrackerConfig(min_hits=2)) for camera_id in runtime.camera_configs}

    def run(self, seconds: float, detections: dict | None = None):
        for _ in range(int(seconds * 1000 / self.step)):
            self.now += self.step
            for camera_id, tracker in self.trackers.items():
                active, ended = tracker.update((detections or {}).get(camera_id, []), self.now)
                self.runtime.update_camera_status(camera_id, connected=True, last_frame_ms=self.now)
                self.runtime.process_camera_update(camera_id, self.now, active, ended)
            if self.now % 1000 < self.step:
                self.runtime.housekeeping(self.now)
        return self


class EndToEndTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.notifications = []
        self.topics = []

    def tearDown(self):
        self.folder.cleanup()

    def runtime(self, rules, brain=None, **overrides):
        config = make_config(rules=rules, brain={"enabled": True} if brain is None else brain, **overrides)
        runtime = SentinelRuntime(config, storage_dir=self.folder.name, notifiers=[CallbackNotifier("capture", self.notifications.append)])
        runtime.update_settings({"arm_mode": "away"}, "test")
        runtime.bus.subscribe(lambda topic, payload: self.topics.append((topic, payload)))
        return runtime

    def walk_into(self, runtime, start_ms, x=0.75):
        driver = RuntimeDriver(runtime, start_ms)
        driver.run(6, {"cam_a": [person(x, 0.6)]}).run(200)  # in view, then gone; the incident closes
        runtime.brain.flush(10)
        return driver

    def test_vertical_slice_question_reply_and_memory(self):
        runtime = self.runtime([YARD_MEDIUM])
        try:
            self.walk_into(runtime, at(0, 19), x=0.25)
            [assessment] = runtime.brain.assessments()
            self.assertEqual(assessment["classification"], "needs_attention")
            self.assertTrue(assessment["question_id"])
            topics = {topic for topic, _ in self.topics}
            for key in ("observation", "incident", "question", "action_recommended"):
                self.assertIn(TOPICS[key], topics)
            [question] = runtime.brain.questions("open")
            self.assertIn("Were you expecting", question["text"])
            self.assertTrue(neutral(question["text"]))

            result = runtime.brain.answer(question["question_id"], "owner", text="Yes, they're my friends. Remember them from now on.")
            self.assertEqual(result["reply_id"], "expected")
            self.assertTrue(result["trust_request"])
            self.assertIn("I'll treat this visit as expected", result["acknowledgement"])
            self.assertIn("consent", result["acknowledgement"])
            self.assertFalse(result["household_members_changed"])
            self.assertEqual(runtime.identity_gallery.members(), [])  # nobody enrolled, nothing trusted
            visits = runtime.brain.expected_visits(include_past=True)
            self.assertEqual(len(visits), 1)
            self.assertLessEqual(visits[0]["end_ms"] - visits[0]["start_ms"], 2 * 3_600_000)
            self.assertTrue(visits[0]["subject_ids"])  # this visit only

            memory = runtime.brain.recall(assessment["incident_id"])
            self.assertEqual(memory["incident"]["resolution"], "expected_activity")
            self.assertEqual(memory["assessment"]["classification"], "expected")
            self.assertEqual([m["role"] for m in memory["conversation"]], ["guardian", "owner", "guardian"])
            self.assertEqual(memory["feedback"][0]["label"], "expected_activity")
            for key in ("owner_response", "feedback", "memory_updated"):
                self.assertIn(TOPICS[key], {topic for topic, _ in self.topics})
            context = runtime.brain.context(assessment["incident_id"])
            self.assertIn("never enrolls anyone", " ".join(context["guardrails"]))
        finally:
            runtime.close()

    def test_brain_never_changes_alerts(self):
        notifications = {}
        for enabled in (False, True):
            self.notifications.clear()
            self.folder.cleanup()
            self.folder = tempfile.TemporaryDirectory()
            runtime = self.runtime([SHED_HIGH, YARD_MEDIUM], brain={"enabled": enabled})
            try:
                if enabled:
                    runtime.brain.declare_visit({"start_ms": int(time.time() * 1000), "end_ms": int(time.time() * 1000) + 3_600_000}, "owner")
                driver = RuntimeDriver(runtime, at(1, 2))
                driver.run(6, {"cam_a": [person(0.25, 0.6)]}).run(6, {"cam_a": [person(0.75, 0.6)]}).run(200)
                if enabled:
                    runtime.brain.flush(10)
                notifications[enabled] = [(n.severity, n.kind) for n in self.notifications]
                if not enabled:
                    self.assertIsNone(runtime.brain)
                    db = sqlite3.connect(Path(self.folder.name) / "sentinel.db")
                    try:
                        self.assertEqual(db.execute("SELECT COUNT(*) FROM brain_records").fetchone()[0], 0)
                    finally:
                        db.close()
            finally:
                runtime.close()
        self.assertTrue(notifications[False])
        self.assertEqual(notifications[True], notifications[False])

    def test_memory_persists_across_restart(self):
        runtime = self.runtime([YARD_MEDIUM])
        try:
            self.walk_into(runtime, at(0, 19), x=0.25)
            [question] = runtime.brain.questions("open")
            runtime.brain.answer(question["question_id"], "owner", reply_id="not_expected")
            runtime.brain.update_preferences({"personality": "companion_guardian"}, "owner")
            runtime.brain.routine.learn_visit(visit(at(0, 12), zone="yard", zone_type="yard"))
            incident_id = question["incident_id"]
        finally:
            runtime.close()
        runtime = self.runtime([YARD_MEDIUM])
        try:
            brain = runtime.brain
            self.assertEqual(brain.preferences.personality, "companion_guardian")
            self.assertIn("yard|person", brain.routine.baselines)
            memory = brain.recall(incident_id)
            self.assertEqual(memory["assessment"]["incident_id"], incident_id)
            self.assertEqual(memory["questions"][0]["status"], "answered")
            self.assertEqual(memory["feedback"][0]["label"], "not_expected")
            self.assertEqual(memory["conversation"][1]["text"], "No, not expected")
            self.assertEqual(len(brain.assessments(classification="needs_attention")), 1)
            self.assertEqual(brain.assessments(text="yard")[0]["incident_id"], incident_id)
            deleted = brain.forget("conversation", "owner")
            self.assertGreater(deleted["conversation"], 0)
            self.assertEqual(brain.conversation(incident_id), [])
        finally:
            runtime.close()

    def test_queue_overflow_never_blocks_and_is_reported(self):
        runtime = self.runtime([], brain={"enabled": True, "queue_size": 10})
        try:
            with runtime.brain._lock:  # worker stuck: the bus callback must still return at once
                started = time.monotonic()
                for index in range(200):
                    runtime.bus.publish("event", event(at(0, 12) + index, event_type="activity", severity="info"))
                self.assertLess(time.monotonic() - started, 1.0)
            self.assertGreater(runtime.brain.dropped, 0)
            runtime.housekeeping(at(0, 12))
            self.assertEqual(runtime.health.components["brain"]["state"], "degraded")
        finally:
            runtime.close()


    def test_processing_error_is_contained_and_reported(self):
        runtime = self.runtime([YARD_MEDIUM])
        try:
            runtime.bus.publish("incident", {"incident_id": "broken"})  # malformed: the worker fails on it
            runtime.brain.flush(5)
            self.assertEqual(runtime.brain.errors, 1)
            runtime.housekeeping(at(0, 19))
            self.assertEqual(runtime.health.components["brain"]["state"], "degraded")
            self.walk_into(runtime, at(0, 19), x=0.25)  # and keeps working
            self.assertEqual(len(runtime.brain.assessments()), 1)
        finally:
            runtime.close()

    def test_consent_withdrawal_reaches_brain_memory(self):
        runtime = self.runtime([YARD_MEDIUM])
        try:
            member = runtime.identity_gallery.add_member("Alex", {"agreed": True, "given_by": "Alex", "relationship": "self", "method": "in_person",
                                                                  "statement_version": CONSENT_STATEMENT_VERSION},
                                                         "owner", 1)
            device = runtime.brain.pair_device("Alex's phone", member["member_id"], "owner")
            runtime.brain.memory.save_assessment({"incident_id": "inc_x", "assessed_ms": 1, "opened_ms": 1, "classification": "household",
                                                  "summary": "", "identities": {"s": {"status": "household_member", "member_id": member["member_id"]}}}, 1)
            removed = runtime.identity_member_removed(member["member_id"], "owner")
            self.assertEqual(removed["brain"], {"devices_unlinked": 1, "assessments_scrubbed": 1})
            self.assertEqual(runtime.brain.devices()[0]["member_id"], "")
            self.assertEqual(runtime.brain.memory.get_assessment("inc_x")["identities"]["s"]["member_id"], "")
            self.assertNotIn(device["secret"], json.dumps(runtime.store.list_brain_records("device")))
        finally:
            runtime.close()

    def test_quiet_hours_delay_questions_except_urgent(self):
        from sentinel.brain.questions import new_question

        prefs = Preferences(quiet_hours={"start": "22:00", "end": "07:00"})
        night = {"incident_id": "i", "assessed_ms": at(0, 23), "classification": "needs_attention", "zones": ["yard"], "observed": [],
                 "subjects": {"people": 1, "categories": ["person"], "site_track_ids": ["s"]}, "identities": {}}
        question = new_question("q_i", night, {"yard": "Yard"}, prefs)
        self.assertEqual(datetime.fromtimestamp(question["deliver_after_ms"] / 1000).hour, 7)
        urgent = new_question("q_j", dict(night, classification="urgent_review"), {"yard": "Yard"}, prefs)
        self.assertEqual(urgent["deliver_after_ms"], at(0, 23))


class AuditFixIntegrationTests(unittest.TestCase):
    """Audit findings F02, F03, F04 and F12 through tracking -> rules -> incidents -> alerts -> brain -> memory."""

    setUp, tearDown, runtime, walk_into = EndToEndTests.setUp, EndToEndTests.tearDown, EndToEndTests.runtime, EndToEndTests.walk_into

    def test_f02_outage_never_revives_a_stale_track(self):
        runtime = self.runtime([YARD_MEDIUM])
        try:
            driver = RuntimeDriver(runtime, at(0, 19))
            driver.run(4, {"cam_a": [person(0.25, 0.6)]})
            for _ in range(60):  # an hour without frames; housekeeping keeps running
                driver.now += 60_000
                runtime.housekeeping(driver.now)
            driver.run(4, {"cam_a": [person(0.25, 0.6)]}).run(200)  # same place after the outage
            runtime.brain.flush(10)
            entries = sorted((e for e in runtime.store.list_events(limit=500) if e["event_type"] == "zone_entry"), key=lambda e: e["timestamp_ms"])
            self.assertEqual(len(entries), 2, "the person seen after the outage is a new subject with its own entry")
            self.assertNotEqual(entries[0]["site_track_id"], entries[1]["site_track_id"])
            self.assertNotEqual(entries[0]["track_ids"], entries[1]["track_ids"])
            self.assertNotEqual(entries[0]["incident_id"], entries[1]["incident_id"])
            visits = runtime.store.list_visits()
            self.assertEqual(len(visits), 2)
            self.assertTrue(all(visit["dwell_s"] < 60 for visit in visits), "the outage is never counted as a stay (routine memory)")
            first, second = sorted(runtime.brain.assessments(), key=lambda a: a["assessed_ms"])
            self.assertFalse(set(first["subjects"]["site_track_ids"]) & set(second["subjects"]["site_track_ids"]))
            self.assertLess(first["assessed_ms"], at(0, 19, 1), "nothing after the outage was added to the earlier incident")
        finally:
            runtime.close()

    def test_f03_information_never_raises_the_severity_the_brain_sees(self):
        runtime = self.runtime([])
        start = at(0, 19)

        def make(n, kind, severity):
            return SecurityEvent(f"evt_f03_{n}", kind, severity, "cam_a", start + n, start + n, 0.9, f"Person {kind} {n}", label="person",
                                 zone_id="yard", site_track_id="st_x")

        try:
            runtime._handle_events([make(1, "zone_entry", "medium"), make(2, "dwell", "medium")], start + 2)
            runtime._handle_events([make(3, "identity", "info")], start + 3)
            runtime.brain.flush(5)
            [incident] = runtime.incidents.open.values()
            self.assertEqual(incident.severity, "medium")
            self.assertEqual(runtime.brain.memory.get_assessment(incident.incident_id)["classification"], "needs_attention")
            self.assertEqual([n.severity for n in self.notifications], ["medium"])
            runtime._handle_events([make(4, "zone_entry", "high")], start + 4)  # genuine escalation
            runtime.brain.flush(5)
            self.assertEqual(incident.severity, "high")
            self.assertEqual(runtime.brain.memory.get_assessment(incident.incident_id)["classification"], "urgent_review")
            self.assertEqual([n.severity for n in self.notifications], ["medium", "high"])
        finally:
            runtime.close()

    def test_f04_config_edit_never_merges_unrelated_people(self):
        porch = {"id": "porch_entry", "type": "zone_entry", "zones": ["porch"], "classes": ["person"], "severity": "medium"}
        runtime = self.runtime([YARD_MEDIUM, porch], topology={"links": []})
        try:
            driver = RuntimeDriver(runtime, at(0, 19))
            driver.run(3, {"cam_a": [person(0.25, 0.6)]}).run(5)  # gone; the incident stays open
            runtime.reconfigure(runtime.config)  # a config edit replaces the engine
            driver.run(3, {"cam_b": [person(0.5, 0.6)]})  # someone else, on an unlinked camera
            runtime.brain.flush(10)
            incidents = list(runtime.incidents.open.values())
            self.assertEqual(len(incidents), 2, [(i.site_track_ids, i.cameras) for i in incidents])
            self.assertFalse(set(incidents[0].site_track_ids) & set(incidents[1].site_track_ids))
            self.assertEqual(sorted(len(i.cameras) for i in incidents), [1, 1])
            for site_id in incidents[0].site_track_ids + incidents[1].site_track_ids:
                self.assertTrue(site_id.startswith(f"st_{runtime.site_ids.namespace}_"))
            subjects = [set(a["subjects"]["site_track_ids"]) for a in runtime.brain.assessments()]
            self.assertEqual(len(subjects), 2)
            self.assertFalse(subjects[0] & subjects[1], "the brain never sees one subject in both")
        finally:
            runtime.close()

    def test_f04_subject_ids_from_an_earlier_session_never_match(self):
        runtime = self.runtime([YARD_MEDIUM])
        try:
            self.walk_into(runtime, at(0, 19), x=0.25)
            [earlier] = runtime.brain.assessments()
            old_site = earlier["subjects"]["site_track_ids"][0]
            visit = ExpectedVisit("ev_old", 1, "owner", at(0, 0), at(0, 23), subject_ids=[old_site], zone_ids=["yard"])
            runtime.brain.expected.append(visit)
            runtime.brain.memory.save_expected(visit.as_dict())
        finally:
            runtime.close()
        runtime = self.runtime([YARD_MEDIUM])  # restart on the same storage
        try:
            self.walk_into(runtime, at(0, 20), x=0.25)
            [later] = [a for a in runtime.brain.assessments() if a["incident_id"] != earlier["incident_id"]]
            self.assertNotIn(old_site, later["subjects"]["site_track_ids"])
            self.assertEqual(later["classification"], "needs_attention", "a visit scoped to an earlier subject never covers a new one")
        finally:
            runtime.close()

    def test_f12_withdrawal_reaches_assessments_and_survives_restart(self):
        identity = {"enabled": True, "zones": ["yard"], "detector_model": "missing.onnx"}  # no model needed: statuses come from events
        runtime = self.runtime([YARD_MEDIUM], identity=identity)
        start = at(0, 19)
        consent = {"agreed": True, "given_by": "Alex", "relationship": "self", "method": "in_person", "statement_version": CONSENT_STATEMENT_VERSION}
        try:
            member = runtime.identity_gallery.add_member("Alex", consent, "owner", 1)
            known = {"status": "known", "member_id": member["member_id"], "display_name": "Alex", "reason": "consistent_matches"}

            def entry(n, details):
                return SecurityEvent(f"evt_f12_{n}", "zone_entry", "medium", "cam_a", start + n, start + n, 0.9, "Person entered Yard",
                                     label="person", zone_id="yard", site_track_id="st_w", details=details)

            runtime._handle_events([entry(1, {"identity": dict(known)})], start + 1)
            runtime.brain.flush(5)
            [incident] = runtime.incidents.open.values()
            self.assertEqual(runtime.brain.memory.get_assessment(incident.incident_id)["identities"]["st_w"]["status"], "household_member")
            removed = runtime.identity_member_removed(member["member_id"], "owner")
            self.assertEqual(removed["brain"]["assessments_scrubbed"], 1)
            runtime._handle_events([entry(2, {})], start + 2)  # the incident is reassessed from its cached events
            runtime.brain.flush(5)
            assessment = runtime.brain.memory.get_assessment(incident.incident_id)
            self.assertEqual(assessment["identities"]["st_w"]["status"], "unverified")
            self.assertNotIn(member["member_id"], json.dumps(assessment))
            self.assertNotIn(member["member_id"], json.dumps(runtime.store.list_brain_records("assessment")))
        finally:
            runtime.close()
        runtime = self.runtime([YARD_MEDIUM], identity=identity)  # restart: an event that still names the member counts for nothing
        try:
            stale = SecurityEvent("evt_f12_9", "zone_entry", "medium", "cam_a", start + 9, start + 9, 0.9, "Person entered Yard", label="person",
                                  zone_id="yard", site_track_id="st_v", details={"identity": dict(known)})
            runtime._handle_events([stale], start + 9)
            runtime.brain.flush(5)
            [incident] = runtime.incidents.open.values()
            self.assertEqual(runtime.brain.memory.get_assessment(incident.incident_id)["identities"]["st_v"]["status"], "unverified")
        finally:
            runtime.close()


def _seed_assessments(store, member_id, count, start=0, other=None):
    """`count` stored assessments naming `member_id` (and `other` beside it), in one transaction."""
    rows = []
    for n in range(start, start + count):
        identities = {"st_a": {"status": "household_member", "member_id": member_id, "confidence": 0.7}}
        context = [{"basis": "identity", "status": "household_member", "text": "recognized", "confidence": 0.7}]
        if other:
            identities["st_b"] = {"status": "household_member", "member_id": other, "confidence": 0.7}
            context.append({"basis": "identity", "status": "household_member", "text": "recognized", "confidence": 0.7})
        body = {"incident_id": f"inc_{n}", "assessed_ms": n + 1, "classification": "household", "summary": "", "identities": identities,
                "context": context}
        rows.append((f"assess_inc_{n}", "assessment", f"inc_{n}", n + 1, json.dumps(body)))
    with store._lock, store._db:
        store._db.executemany("INSERT OR REPLACE INTO brain_records VALUES (?,?,?,?,?)", rows)


class AuditF16Tests(unittest.TestCase):
    """F16: consent withdrawal scrubs every retained assessment, not one page of 5,000."""

    setUp, tearDown, runtime = EndToEndTests.setUp, EndToEndTests.tearDown, EndToEndTests.runtime

    def test_scrub_covers_every_record_and_keeps_other_members(self):
        with tempfile.TemporaryDirectory() as folder:
            store = EventStore(Path(folder) / "sentinel.db")
            try:
                _seed_assessments(store, "m_gone", 5001)
                _seed_assessments(store, "m_gone", 3, start=6000, other="m_kept")
                _seed_assessments(store, "m_kept", 2, start=7000)
                memory = BrainMemory(store, BrainSettings(enabled=True))
                self.assertEqual(memory.scrub_member("m_gone"), 5004)
                self.assertEqual(store.brain_records_containing("assessment", "m_gone"), [])
                kept = store.brain_records_containing("assessment", "m_kept")
                self.assertEqual(len(kept), 5)
                shared = next(row for row in kept if row["incident_id"] == "inc_6000")
                self.assertEqual(shared["identities"]["st_a"]["status"], "unverified")
                self.assertEqual(shared["identities"]["st_b"]["member_id"], "m_kept")
                self.assertEqual([line["status"] for line in shared["context"]], ["unverified", "household_member"])
                self.assertEqual(memory.referenced_members(), {"m_kept"})
                self.assertEqual(memory.scrub_member("m_gone"), 0)  # nothing left to change
            finally:
                store.close()

    def test_a_failed_scrub_changes_nothing_and_is_retried(self):
        runtime = self.runtime([YARD_MEDIUM])
        try:
            member = runtime.identity_gallery.add_member("Alex", {"agreed": True, "given_by": "Alex", "relationship": "self", "method": "in_person",
                                                                  "statement_version": CONSENT_STATEMENT_VERSION}, "owner", 1)
            _seed_assessments(runtime.store, member["member_id"], 5001)
            with runtime.store._lock, runtime.store._db:  # the database refuses the 2,500th update (stands in for a full disk)
                runtime.store._db.execute("CREATE TRIGGER refuse BEFORE UPDATE ON brain_records WHEN NEW.record_id = 'assess_inc_2500' "
                                          "BEGIN SELECT RAISE(ABORT, 'simulated write failure'); END")
            removed = runtime.identity_member_removed(member["member_id"], "owner")
            self.assertIsNone(removed["brain"]["assessments_scrubbed"])
            self.assertIn("retries", removed["brain"]["scrub_pending"])
            self.assertEqual(len(runtime.store.brain_records_containing("assessment", member["member_id"])), 5001, "all or nothing")
            self.assertEqual(runtime.brain.health_report()[0], "degraded")
            with runtime.store._lock, runtime.store._db:
                runtime.store._db.execute("DROP TRIGGER refuse")
            runtime.brain.activity([], at(0, 12), True)  # the minute tick retries
            runtime.brain.flush(30)
            self.assertEqual(runtime.store.brain_records_containing("assessment", member["member_id"]), [])
            self.assertFalse(runtime.brain._scrub_pending)
        finally:
            runtime.close()

    def test_restart_scrubs_members_no_longer_in_the_gallery(self):
        runtime = self.runtime([YARD_MEDIUM], brain={"enabled": False})
        try:
            consent = {"agreed": True, "given_by": "Sam", "relationship": "self", "method": "in_person", "statement_version": CONSENT_STATEMENT_VERSION}
            kept = runtime.identity_gallery.add_member("Sam", consent, "owner", 1)
            # Records left by an earlier run: a member removed while the brain was off, and one still enrolled.
            _seed_assessments(runtime.store, "m_removed_offline", 5001, other=kept["member_id"])
        finally:
            runtime.close()
        runtime = self.runtime([YARD_MEDIUM])  # brain on: the start-up check runs on its worker
        try:
            runtime.brain.flush(30)
            deadline = time.monotonic() + 30
            while runtime.store.brain_records_containing("assessment", "m_removed_offline") and time.monotonic() < deadline:
                time.sleep(0.1)
            self.assertEqual(runtime.store.brain_records_containing("assessment", "m_removed_offline"), [])
            self.assertEqual(len(runtime.store.brain_records_containing("assessment", kept["member_id"])), 5001)
        finally:
            runtime.close()

    def test_withdrawal_with_the_brain_off_still_scrubs_old_assessments(self):
        runtime = self.runtime([YARD_MEDIUM], brain={"enabled": False})
        try:
            member = runtime.identity_gallery.add_member("Alex", {"agreed": True, "given_by": "Alex", "relationship": "self", "method": "in_person",
                                                                  "statement_version": CONSENT_STATEMENT_VERSION}, "owner", 1)
            _seed_assessments(runtime.store, member["member_id"], 5001)
            removed = runtime.identity_member_removed(member["member_id"], "owner")
            self.assertEqual(removed["brain"]["assessments_scrubbed"], 5001)
            self.assertEqual(runtime.store.brain_records_containing("assessment", member["member_id"]), [])
        finally:
            runtime.close()


class AuditF15Tests(unittest.TestCase):
    """F15 through the real tracker, engine, incidents, alert policy and brain."""

    setUp, tearDown, runtime = EndToEndTests.setUp, EndToEndTests.tearDown, EndToEndTests.runtime

    def test_two_people_after_declaring_one_friend_gets_a_question_and_no_alert_change(self):
        yard_low = {"id": "yard_low", "type": "zone_entry", "zones": ["yard"], "classes": ["person"], "severity": "low"}
        runtime = self.runtime([yard_low])
        try:
            start = at(0, 19)
            # "One friend is coming over tonight" (on the simulated clock; declare_visit checks the wall clock).
            runtime.brain.expected.append(ExpectedVisit("ev_friend", start - 60_000, "owner", start - 60_000, start + 3 * 3_600_000, people=1))
            driver = RuntimeDriver(runtime, start)
            driver.run(6, {"cam_a": [person(0.2, 0.6), person(0.3, 0.6)]}).run(200)  # two people walk in together
            runtime.brain.flush(10)
            [assessment] = runtime.brain.assessments()
            self.assertEqual(assessment["classification"], "needs_attention")
            self.assertEqual(assessment["recommended_action"], "ask_owner")
            self.assertEqual(assessment["subjects"]["people_seen_together"], 2)
            [question] = runtime.brain.questions("open")
            self.assertIn("but you mentioned 1", question["text"])
            self.assertEqual(self.notifications, [], "a low-severity rule pushes nothing, with or without the brain")
            self.assertEqual(assessment["alert"]["notified"], False)
        finally:
            runtime.close()

    def test_people_who_stay_without_new_events_still_count(self):
        """scripts/guardian_demo.py: two visitors shift on the porch (their tracks end and are linked back
        to the same subjects, with no new zone entry) as a third arrives. Events alone would show the
        first two as gone; the tracker's own sightings show three people together."""
        yard_low = {"id": "yard_low", "type": "zone_entry", "zones": ["yard"], "classes": ["person"], "severity": "low"}
        runtime = self.runtime([yard_low])
        try:
            start = at(0, 19)
            runtime.brain.expected.append(ExpectedVisit("ev_two", start - 60_000, "owner", start - 60_000, start + 3 * 3_600_000, people=2))
            driver = RuntimeDriver(runtime, start)
            driver.run(6, {"cam_a": [person(0.20, 0.6), person(0.40, 0.6)]})
            driver.run(6, {"cam_a": [person(0.15, 0.6), person(0.30, 0.6), person(0.45, 0.6)]}).run(200)
            runtime.brain.flush(10)
            [assessment] = runtime.brain.assessments()
            self.assertEqual(assessment["subjects"]["people_seen_together"], 3)
            self.assertTrue(assessment["more_than_declared"])
            [question] = runtime.brain.questions("open")
            self.assertIn("3 people were here together", question["text"])
            self.assertIn("but you mentioned 2", question["text"])
        finally:
            runtime.close()


class AuditF17Tests(unittest.TestCase):
    """F17: the brain worker stops even with a full queue, and a stopped worker stays silent."""

    setUp, tearDown, runtime, walk_into = EndToEndTests.setUp, EndToEndTests.tearDown, EndToEndTests.runtime, EndToEndTests.walk_into

    @staticmethod
    def brain_threads():
        import threading

        return [thread for thread in threading.enumerate() if thread.name == "sentinel-brain" and thread.is_alive()]

    def test_full_queue_and_blocked_handler_still_stop_without_later_writes(self):
        import threading

        runtime = self.runtime([YARD_MEDIUM], brain={"enabled": True, "queue_size": 10})
        brain = runtime.brain
        entered, release = threading.Event(), threading.Event()
        real_handle = brain._handle

        def blocked(topic, payload):
            if payload.get("block"):
                entered.set()
                release.wait(10)
                # what a long-running handler does after stop: both must be refused
                brain.memory.save_assessment({"incident_id": "late", "assessed_ms": 1, "opened_ms": 1, "identities": {}}, 1)
                brain._publish("incident", {"incident_id": "late"})
                return
            real_handle(topic, payload)

        brain._handle = blocked
        try:
            brain._enqueue(("activity", {"block": True}))
            self.assertTrue(entered.wait(5))
            for n in range(20):  # 10 fit, 10 overflow
                brain._enqueue(("activity", {"visits": [], "now_ms": at(0, 12) + n, "monitoring": True}))
            self.assertEqual(brain._queue.qsize(), 10)
            published_before = len(self.topics)
            brain.stop(wait=False)  # the sentinel cannot be queued behind a full queue any more
            self.assertEqual(brain.discarded, 10, "queued work that had not started is discarded")
            release.set()
            brain._thread.join(3)
            self.assertFalse(brain.alive, "the worker exited after its current item")
            self.assertIsNone(runtime.store.get_brain_record("assess_late"), "no memory write after stop")
            self.assertEqual(len(self.topics), published_before, "no publication after stop")
            self.assertGreaterEqual(brain.suppressed, 1)
            brain._enqueue(("activity", {"visits": [], "now_ms": at(0, 13), "monitoring": True}))
            self.assertEqual(brain._queue.qsize(), 0, "a stopped brain accepts no new work")
            self.assertTrue(brain.flush(1), "flush never waits on a stopped worker")
        finally:
            release.set()
            runtime.close()

    def test_repeated_enable_disable_leaves_exactly_one_worker(self):
        runtime = self.runtime([YARD_MEDIUM])
        try:
            config = runtime.config
            first = runtime.brain
            for round_ in range(4):
                runtime.reconfigure(config | {"brain": {"enabled": False}})
                runtime.reconfigure(config | {"brain": {"enabled": True, "queue_size": 100 + round_}})  # a settings change replaces it
            deadline = time.monotonic() + 5
            while len(self.brain_threads()) > 1 and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertEqual(len(self.brain_threads()), 1, "no stale worker survives a restart")
            self.assertFalse(first.alive)
            self.topics.clear()
            self.walk_into(runtime, at(0, 19), x=0.25)
            assessments = [payload for topic, payload in self.topics if topic == TOPICS["incident"]]
            self.assertTrue(assessments)
            self.assertEqual(len({a["revision"] for a in assessments}), len(assessments), "one brain assessed: no duplicate revisions")
            runtime.reconfigure(config | {"brain": {"enabled": False}})
            deadline = time.monotonic() + 5
            while self.brain_threads() and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertEqual(self.brain_threads(), [])
        finally:
            runtime.close()

    def test_clean_stop_saves_memory_and_a_new_worker_carries_on(self):
        runtime = self.runtime([YARD_MEDIUM])
        try:
            self.walk_into(runtime, at(0, 19), x=0.25)
            runtime.brain.activity([visit(at(0, 19, 5), zone="yard", zone_type="yard")], at(0, 19, 6), True)
            runtime.brain.flush(5)
            runtime.brain.stop()  # wait=True: joined, routine saved
            self.assertFalse(runtime.brain.alive)
            saved = runtime.store.get_brain_record("routine")
            self.assertTrue(saved, "the learned routine was persisted at stop")
            from sentinel.brain.service import BrainService

            runtime.brain = BrainService(runtime, runtime.brain.settings)
            runtime.brain.start()
            self.assertTrue(runtime.brain.routine.baselines, "the new worker starts from the saved routine")
            self.assertEqual(len(runtime.brain.assessments()), 1)
            self.walk_into(runtime, at(0, 20), x=0.25)
            self.assertEqual(len(runtime.brain.assessments()), 2)
            self.assertEqual(len(self.brain_threads()), 1)
        finally:
            runtime.close()


class MemoryEncryptionTests(unittest.TestCase):
    def test_owner_text_is_sealed_at_rest(self):
        with tempfile.TemporaryDirectory() as folder:
            store = EventStore(Path(folder) / "sentinel.db")
            memory = BrainMemory(store, BrainSettings(enabled=True), protect=lambda data: data[::-1], unprotect=lambda data: data[::-1])
            memory.add_message({"message_id": "m1", "incident_id": "i1", "created_ms": 1, "role": "owner", "kind": "message",
                                "text": "Sam and Ali are visiting"}, owner_text=True)
            raw = store.list_brain_records("message")[0]
            self.assertNotIn("Sam", json.dumps(raw))
            self.assertEqual(memory.list_messages()[0]["text"], "Sam and Ali are visiting")
            store.close()


class ApiContractTests(unittest.TestCase):
    def test_phase2_routes(self):
        try:
            from fastapi.testclient import TestClient
        except ImportError:
            self.skipTest("fastapi not installed")
        from sentinel.api import create_app
        from sentinel.service import SentinelService

        with tempfile.TemporaryDirectory() as folder:
            config = make_config(rules=[YARD_MEDIUM], brain={"enabled": True}, storage={"dir": folder})
            service = SentinelService(config, start_cameras=False)
            try:
                client = TestClient(create_app(service, api_token=None), base_url="http://127.0.0.1")
                self.assertTrue(client.get("/api/v1/brain").json()["enabled"])
                now = int(time.time() * 1000)
                declared = client.post("/api/v1/brain/expected-visits", json={"start_ms": now, "end_ms": now + 3_600_000, "people": 2})
                self.assertEqual(declared.status_code, 200, declared.text)
                # Extra fields are refused: an expected visit cannot carry trust or enrollment.
                self.assertEqual(client.post("/api/v1/brain/expected-visits",
                                             json={"start_ms": now, "end_ms": now + 1000, "trusted": True}).status_code, 422)
                self.assertEqual(client.post("/api/v1/brain/expected-visits", json={"start_ms": now, "end_ms": now + 90 * 3_600_000}).status_code, 400)
                proposal = client.post("/api/v1/brain/messages", json={"text": "Two friends are coming over tonight"}).json()
                self.assertEqual(proposal["kind"], "expected_visit_proposal")
                self.assertEqual(proposal["proposal"]["people"], 2)
                self.assertEqual(len(client.get("/api/v1/brain/expected-visits").json()), 1)  # a proposal is not saved
                self.assertEqual(client.put("/api/v1/brain/preferences", json={"personality": "quiet_security"}).json()["personality"], "quiet_security")
                self.assertEqual(client.put("/api/v1/brain/preferences", json={"personality": "loud"}).status_code, 422)
                device = client.post("/api/v1/brain/devices", json={"label": "Owner phone"}).json()
                sent = int(time.time() * 1000)
                signature = sign(device["secret"], device["device_id"], sent, "home")
                body = {"device_id": device["device_id"], "sent_ms": sent, "state": "home"}
                self.assertEqual(client.post("/api/v1/brain/presence", json=body, headers={"X-Sentinel-Signature": signature}).status_code, 200)
                self.assertEqual(client.post("/api/v1/brain/presence", json=dict(body, sent_ms=sent + 1),
                                             headers={"X-Sentinel-Signature": "0" * 64}).status_code, 403)
                self.assertNotIn("secret", json.dumps(client.get("/api/v1/brain/devices").json()))
                self.assertEqual(client.post("/api/v1/brain/devices", json={"label": "x", "member_id": "nobody"}).status_code, 400)
                self.assertEqual(client.get("/api/v1/brain/incidents/none").status_code, 404)
                self.assertEqual(client.delete("/api/v1/brain/memory/expected_visits").status_code, 200)
                self.assertEqual(client.get("/api/v1/brain/expected-visits").json(), [])
                self.assertIn("baselines", client.get("/api/v1/brain/routine").json())
            finally:
                service.stop()

    def test_off_by_default(self):
        try:
            from fastapi.testclient import TestClient
        except ImportError:
            self.skipTest("fastapi not installed")
        from sentinel.api import create_app
        from sentinel.service import SentinelService

        with tempfile.TemporaryDirectory() as folder:
            service = SentinelService(make_config(storage={"dir": folder}), start_cameras=False)
            try:
                client = TestClient(create_app(service, api_token=None), base_url="http://127.0.0.1")
                self.assertEqual(client.get("/api/v1/brain").json(), {"enabled": False})
                self.assertEqual(client.get("/api/v1/brain/questions").status_code, 409)
            finally:
                service.stop()


if __name__ == "__main__":
    unittest.main()
