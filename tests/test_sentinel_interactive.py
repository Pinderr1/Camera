"""Interactive Guardian (src/sentinel/interactive/): pairing and device auth, the app
feed (sync, dedupe, reconnection), push, the Guardian conversation, temporary
visitors and watches, feedback, memory, redaction and the trust boundary, driven
through the real tracker, engine, incidents, alert policy and Sentinel Brain."""

from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
from datetime import datetime

try:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
except ImportError:  # pragma: no cover
    FastAPI = None

from sentinel.interactive.devices import AppDevices, PairingError
from sentinel.interactive.outbox import AppOutbox
from sentinel.interactive.push import PushSender, build_message
from sentinel.interactive.settings import validate_interactive
from sentinel.store import EventStore
from sentinel.tracker import IoUTracker, TrackerConfig
from sentinel_helpers import make_config, person

YARD_MEDIUM = {"id": "yard_entry", "type": "zone_entry", "zones": ["yard"], "classes": ["person"], "severity": "medium"}
SHED_HIGH = {"id": "shed_entry", "type": "zone_entry", "zones": ["shed"], "classes": ["person"], "severity": "high"}


def now_ms() -> int:
    return int(time.time() * 1000)


class Driver:
    """Scripted detections through the real tracker and runtime, in (near) wall-clock time."""

    def __init__(self, runtime, start_ms=None, fps=5.0):
        self.runtime, self.now, self.step = runtime, start_ms or now_ms(), int(1000 / fps)
        self.trackers = {camera_id: IoUTracker(camera_id, TrackerConfig(min_hits=2)) for camera_id in runtime.camera_configs}

    def run(self, seconds, detections=None):
        for _ in range(int(seconds * 1000 / self.step)):
            self.now += self.step
            for camera_id, tracker in self.trackers.items():
                active, ended = tracker.update((detections or {}).get(camera_id, []), self.now)
                self.runtime.update_camera_status(camera_id, connected=True, last_frame_ms=self.now)
                self.runtime.process_camera_update(camera_id, self.now, active, ended)
            if self.now % 1000 < self.step:
                self.runtime.housekeeping(self.now)
        return self


@unittest.skipIf(FastAPI is None, "fastapi not installed")
class AppCase(unittest.TestCase):
    rules = [YARD_MEDIUM]

    def setUp(self):
        from sentinel.interactive.routes import add_routes
        from sentinel.service import SentinelService

        self.folder = tempfile.TemporaryDirectory()
        self.pushed: list[list[dict]] = []
        config = make_config(rules=self.rules, brain={"enabled": True}, interactive={"enabled": True, "push": {"provider": "expo"}},
                             storage={"dir": self.folder.name})
        self.service = SentinelService(config, start_cameras=False)
        self.runtime = self.service.runtime
        self.runtime.update_settings({"arm_mode": "away"}, "test")
        self.runtime.brain.update_preferences({"quiet_hours": None}, "test")  # questions are delivered at once, whatever the hour
        app = FastAPI()
        add_routes(app, self.service, lambda: "owner", push_send=self.capture_push)
        self.holder = app.state.interactive
        self.client = TestClient(app)
        self.headers = self.pair()

    def tearDown(self):
        if self.holder.instance is not None:
            self.holder.instance.stop()
        self.service.stop()
        self.folder.cleanup()

    def capture_push(self, messages):
        self.pushed.append(messages)
        return [{"status": "ok", "id": f"test_ticket_{len(self.pushed)}_{index}"} for index in range(len(messages))]

    def pair(self, name="Owner phone"):
        code = self.client.post("/api/v1/app/pairing-codes").json()["code"]
        token = self.client.post("/api/v1/app/pair", json={"code": code, "name": name, "platform": "android"}).json()["token"]
        self.client.put("/api/v1/app/me/push-token", json={"push_token": "ExponentPushToken[test]"}, headers={"Authorization": f"Bearer {token}"})
        return {"Authorization": f"Bearer {token}"}

    def settle(self):
        self.runtime.brain.flush(10)
        self.holder.instance.flush(10)

    def chat(self, text):
        response = self.client.post("/api/v1/app/chat", json={"text": text}, headers=self.headers)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["reply"]

    def walk(self, people, zone_x=0.25, seconds=4, start_ms=None, then_s=0):
        driver = Driver(self.runtime, start_ms)
        driver.run(seconds, {"cam_a": [person(zone_x - 0.12 + 0.08 * i, 0.6) for i in range(people)]})
        if then_s:
            driver.run(then_s)
        self.settle()
        return driver

    def feed(self, after=0):
        return self.client.get(f"/api/v1/app/sync?after={after}", headers=self.headers).json()


class PairingTests(AppCase):
    def test_pairing_auth_and_revocation(self):
        self.assertEqual(self.client.get("/api/v1/app/me", headers=self.headers).status_code, 200)
        for path in ("/api/v1/app/home", "/api/v1/app/sync", "/api/v1/app/chat", "/api/v1/app/incidents", "/api/v1/app/cameras",
                     "/api/v1/app/memory", "/api/v1/app/settings", "/api/v1/app/questions"):
            self.assertEqual(self.client.get(path).status_code, 401, path)
            self.assertEqual(self.client.get(path, headers={"Authorization": "Bearer app_x.y"}).status_code, 401, path)
        code = self.client.post("/api/v1/app/pairing-codes").json()["code"]
        self.assertEqual(self.client.post("/api/v1/app/pair", json={"code": code}).status_code, 200)
        self.assertEqual(self.client.post("/api/v1/app/pair", json={"code": code}).status_code, 403, "a code works once")
        device_id = self.headers["Authorization"].split()[1].split(".")[0]
        # Revoked from another process (the CLI) takes effect on the next request.
        other = EventStore(f"{self.folder.name}/sentinel.db")
        AppDevices(other).revoke(device_id, "cli")
        other.close()
        self.assertEqual(self.client.get("/api/v1/app/sync", headers=self.headers).status_code, 401)
        stored = json.dumps(self.runtime.store.list_brain_records("app_device"))
        self.assertNotIn(self.headers["Authorization"].split(".")[1], stored, "only a hash of the token is kept")

    def test_failed_codes_are_limited(self):
        devices = AppDevices(self.runtime.store)
        for _ in range(5):
            with self.assertRaises(PairingError):
                devices.pair("AAAA-BBBB", "x", "")
        good = devices.create_code("owner")["code"]
        with self.assertRaisesRegex(PairingError, "too many"):
            devices.pair(good, "x", "")

    def test_off_by_default_and_needs_brain(self):
        errors = []
        validate_interactive({"interactive": {"enabled": True}}, errors)
        self.assertTrue(any("brain.enabled" in e for e in errors))
        from sentinel.interactive.routes import add_routes
        from sentinel.service import SentinelService

        with tempfile.TemporaryDirectory() as folder:
            service = SentinelService(make_config(storage={"dir": folder}), start_cameras=False)
            try:
                app = FastAPI()
                add_routes(app, service, lambda: "owner")
                client = TestClient(app)
                self.assertEqual(client.post("/api/v1/app/pair", json={"code": "AAAA-BBBB"}).status_code, 409)
                self.assertEqual(client.get("/api/v1/app/status").json(), {"enabled": False})
            finally:
                service.stop()


@unittest.skipIf(FastAPI is None, "fastapi not installed")
class FullApiTests(unittest.TestCase):
    def test_phone_reaches_the_real_api_over_the_home_network(self):
        from sentinel.api import create_app
        from sentinel.service import SentinelService

        with tempfile.TemporaryDirectory() as folder:
            config = make_config(rules=[YARD_MEDIUM], brain={"enabled": True}, interactive={"enabled": True}, storage={"dir": folder})
            service = SentinelService(config, start_cameras=False)
            app = create_app(service, api_token="hub-secret")
            try:
                phone = TestClient(app, base_url="http://192.168.1.20:8080")  # LAN address; a phone app sends no Origin
                self.assertEqual(phone.post("/api/v1/app/pairing-codes").status_code, 401, "codes need the hub's own sign-in")
                code = phone.post("/api/v1/app/pairing-codes", headers={"Authorization": "Bearer hub-secret"}).json()["code"]
                token = phone.post("/api/v1/app/pair", json={"code": code, "name": "Phone"}).json()["token"]
                headers = {"Authorization": f"Bearer {token}"}
                self.assertEqual(phone.get("/api/v1/app/sync", headers=headers).status_code, 200)
                self.assertEqual(phone.get("/api/v1/incidents", headers=headers).status_code, 401, "a phone token is not the hub token")
                cross_site = phone.post("/api/v1/app/chat", json={"text": "hi"}, headers=headers | {"Origin": "https://evil.example"})
                self.assertEqual(cross_site.status_code, 403, "browser requests from other sites are still refused")
            finally:
                app.state.interactive.instance and app.state.interactive.instance.stop()
                service.stop()


class FeedTests(unittest.TestCase):
    def test_sync_dedupe_wait_and_restart(self):
        with tempfile.TemporaryDirectory() as folder:
            store = EventStore(f"{folder}/sentinel.db")
            outbox = AppOutbox(store)
            first, created = outbox.append("alert", {"x": 1}, "alert:i1:medium")
            self.assertTrue(created)
            self.assertFalse(outbox.append("alert", {"x": 1}, "alert:i1:medium")[1], "the same alert is delivered once")
            outbox.append("question", {"q": 1}, "question:q1")
            page = outbox.since(0)
            self.assertEqual([item["seq"] for item in page["items"]], [1, 2])
            self.assertEqual(outbox.since(page["last_seq"])["items"], [])
            woke = []
            waiter = threading.Thread(target=lambda: woke.append(outbox.wait(2, 5)))
            waiter.start()
            time.sleep(0.1)
            outbox.append("chat", {}, "")
            waiter.join(2)
            self.assertEqual(woke, [True], "a waiting phone wakes when something new arrives")
            self.assertFalse(outbox.wait(3, 0.05))
            reopened = AppOutbox(store)  # restart: numbering continues, dedupe remembered
            self.assertEqual(reopened.seq, 3)
            self.assertFalse(reopened.append("alert", {}, "alert:i1:medium")[1])
            self.assertTrue(reopened.since(99)["gap"], "a phone ahead of the hub (restore) is told to reload")
            store.close()

    def test_push_content_and_failure(self):
        item = {"seq": 7, "payload": {"incident_id": "i1", "severity": "high", "text": "Person entered Shed at 02:04", "title": "HIGH: Person entered Shed"}}
        minimal = build_message("ExponentPushToken[x]", "alert", item, "minimal")
        self.assertNotIn("Shed", json.dumps(minimal), "minimal push carries no place, time or description")
        self.assertEqual(minimal["data"], {"seq": 7, "kind": "alert", "incident_id": "i1", "question_id": ""})
        self.assertIn("Shed", build_message("ExponentPushToken[x]", "alert", item, "summary")["body"])

        def broken(messages):
            raise OSError("network down")

        sender = PushSender({"provider": "expo"}, send=broken)
        self.assertEqual(sender.push([{"push_token": "ExponentPushToken[x]"}], "alert", item), 0)
        self.assertEqual(sender.failed, 1)
        self.assertEqual(PushSender({"provider": "none"}, send=broken).push([{"push_token": "ExponentPushToken[x]"}], "alert", item), 0)


class WindowTests(unittest.TestCase):
    def test_today_just_before_midnight_and_last_night(self):
        from types import SimpleNamespace
        from unittest import mock

        from sentinel.interactive.conversation import GuardianChat

        class Late(datetime):
            @classmethod
            def now(cls, tz=None):
                return cls(2026, 10, 17, 23, 58)

        chat = GuardianChat(SimpleNamespace(runtime=None, preferences=lambda: {}))
        with mock.patch("sentinel.interactive.conversation.datetime", Late):
            since, until, label = chat._window(" did anyone come by today ", {})
            night = chat._window(" what happened while i was sleeping ", {})
        self.assertEqual((datetime.fromtimestamp(since / 1000).date().day, label), (17, "today"), "the clock slack never moves 'today' to tomorrow")
        self.assertGreater(until, since)
        # Asked at 23:58, "while I was sleeping" is the night in progress: from 22:00 until now.
        self.assertEqual((datetime.fromtimestamp(night[0] / 1000).hour, datetime.fromtimestamp(night[0] / 1000).day), (22, 17))
        self.assertLessEqual(night[1], int(datetime(2026, 10, 18, 0, 5).timestamp() * 1000))


class ConversationTests(AppCase):
    rules = [YARD_MEDIUM, SHED_HIGH]

    def test_end_to_end_question_reply_feedback_memory(self):
        self.walk(1, then_s=3)  # a person enters the yard: medium rule, arm mode away
        feed = self.feed()
        kinds = [item["kind"] for item in feed["items"]]
        self.assertIn("question", kinds)
        self.assertIn("alert", kinds)
        question = next(item for item in feed["items"] if item["kind"] == "question")["payload"]
        self.assertIn("Were you expecting", question["text"])
        self.assertTrue(any(m["categoryId"] == "guardian_question" for batch in self.pushed for m in batch), "the phone is notified")
        self.assertFalse(any("Yard" in json.dumps(batch) for batch in self.pushed), "minimal push: no place names leave the hub")

        reply = self.chat("Yes, they're my friends. Remember them from now on.")
        self.assertEqual(reply["intent"], "answer")
        self.assertIn("I'll treat this visit as expected", reply["text"])
        self.assertIn("consent", reply["text"], "lasting trust is explained, not granted")
        self.assertEqual(self.runtime.identity_gallery.members(), [])
        self.settle()
        incident = self.client.get(f"/api/v1/app/incidents/{question['incident_id']}", headers=self.headers).json()
        self.assertEqual(incident["assessment"]["classification"], "expected")
        self.assertEqual(incident["incident"]["resolution"], "expected_activity")

        history = self.chat("Did anyone come by today?")
        self.assertEqual(history["intent"], "history")
        self.assertIn("1 person visit", history["text"])
        self.assertIn("same or different", history["text"])
        why = self.chat("Why did you alert me?")
        self.assertEqual(why["intent"], "why")
        self.assertIn("I alerted you at", why["text"])
        self.assertIn("Person entered Yard", why["text"])
        self.assertIn("not yet calibrated", why["text"])
        follow = self.chat("Show me")
        self.assertEqual(follow["intent"], "cameras")
        self.assertEqual(follow["cards"][0]["camera_id"], "cam_a", "follow-up uses the incident we were talking about")

        chat = self.client.get("/api/v1/app/chat", headers=self.headers).json()
        self.assertTrue(any(m["kind"] == "question" for m in chat), "the guardian's question is part of the conversation")
        raw = json.dumps(self.runtime.store.list_brain_records("message", limit=200))
        self.assertNotIn("Remember them from now on", raw, "owner text is sealed at rest")

    def test_declared_visitors_and_contextual_follow_up(self):
        reply = self.chat("Two friends are coming over for the next 3 hours")
        self.assertEqual(reply["intent"], "expected_visit")
        self.assertIn("I'll expect 2 visitors", reply["text"])
        self.walk(2, then_s=0)  # the two friends in the yard: expected, no question
        self.assertEqual([i for i in self.feed()["items"] if i["kind"] == "question"], [])
        self.walk(3, then_s=3)  # a third person arrives with them
        questions = [i["payload"] for i in self.feed()["items"] if i["kind"] == "question"]
        self.assertEqual(len(questions), 1)
        self.assertIn("but you mentioned 2", questions[0]["text"])
        self.assertEqual(self.chat("Yes, that's my brother")["intent"], "answer")
        self.settle()
        assessment = self.client.get(f"/api/v1/app/incidents/{questions[0]['incident_id']}", headers=self.headers).json()["assessment"]
        self.assertEqual(assessment["classification"], "expected", "the answer about this visit outranks the earlier head count")
        undo = reply["cards"][0]["undo"]
        self.assertEqual(self.client.delete(undo, headers=self.headers).status_code, 200)

    def test_high_priority_alerts_are_preserved(self):
        self.chat("Two friends are coming over for the next 3 hours")
        self.chat("Let me know if anyone approaches the shed")
        self.walk(1, zone_x=0.75, then_s=3)  # into the restricted shed
        alerts = [i["payload"] for i in self.feed()["items"] if i["kind"] == "alert"]
        self.assertEqual(alerts[0]["severity"], "high", "a declared visit never hides a high-severity alert")
        self.assertEqual(alerts[0]["actions"], ["expected", "false_alarm", "not_sure", "investigate", "show_cameras"])

    def test_watch_notifies_once_per_subject_and_expires(self):
        reply = self.chat("Let me know if anyone approaches the yard")
        self.assertEqual(reply["intent"], "watch")
        self.assertIn("not a security rule", reply["text"])
        self.walk(1, then_s=1)
        watch_items = [i for i in self.feed()["items"] if i["kind"] == "watch"]
        self.assertEqual(len(watch_items), 1)
        self.assertIn("you asked me to let you know", watch_items[0]["payload"]["text"])
        self.assertTrue(any(m["categoryId"] == "guardian_watch" for batch in self.pushed for m in batch))
        self.assertEqual(self.chat("Let me know if anyone walks on the sidewalk")["intent"], "watch")

    def test_status_history_and_honest_limits(self):
        status = self.chat("What's happening outside?")
        self.assertEqual(status["intent"], "status")
        self.assertIn("AI monitoring verified on", status["text"])
        for word in ("secure", "protected", "safe"):
            self.assertNotIn(word, status["text"].lower())
        self.runtime.store.upsert_outage({"outage_id": "o1", "scope": "camera", "camera_id": "cam_b", "kind": "offline",
                                          "started_ms": now_ms() - 3_600_000, "ended_ms": now_ms() - 1_800_000})
        today = self.chat("What happened in the last 2 hours?")
        self.assertIn("was not monitoring", today["text"], "coverage gaps are stated, not hidden")
        same = self.chat("Has that vehicle been here before?")
        self.assertEqual(same["intent"], "same_again")
        self.assertIn("can't tell whether it was the same", same["text"])
        self.assertIn("licence plates", same["text"])

    def test_feedback_false_alarm_keeps_rules_and_alerts(self):
        rules_before = json.dumps(self.runtime.config["rules"])
        self.walk(1, then_s=3)
        self.chat("What happened today?")
        reply = self.chat("That was a false alarm")
        self.assertEqual(reply["intent"], "feedback")
        self.assertIn("rules and alerts stay as they are", reply["text"])
        self.assertEqual(json.dumps(self.runtime.config["rules"]), rules_before)
        feedback = self.client.get("/api/v1/app/memory", headers=self.headers).json()["owner_feedback"]
        self.assertTrue(any(item["label"] in ("false_alarm", "expected_activity") for item in feedback))

    def test_lasting_preference_needs_confirmation(self):
        reply = self.chat("Remember that my sister usually visits on Sundays")
        self.assertEqual(reply["intent"], "standing_visit")
        self.assertIn("Should I save that preference?", reply["text"])
        self.assertEqual(self.client.get("/api/v1/app/weekly-visits", headers=self.headers).json(), [], "nothing saved before confirmation")
        confirmed = self.chat("Yes, save it")
        self.assertEqual(confirmed["intent"], "proposal_confirmed")
        [saved] = self.client.get("/api/v1/app/weekly-visits", headers=self.headers).json()
        self.assertEqual(saved["weekdays"], [6])
        self.assertIn("sister", saved["note"])
        self.assertNotIn("sister", json.dumps(self.runtime.store.list_brain_records("app_standing")), "the note is sealed at rest")
        # A preference for today becomes today's temporary expected visit in the brain.
        self.holder.instance.add_standing_visit({"weekdays": [datetime.now().weekday()], "start": "00:00", "end": "23:59"}, "app:test")
        if datetime.now().strftime("%H:%M") < "23:55":  # a window ending at 23:59 has passed in the day's last minutes
            self.assertTrue(any(v["note"] == "weekly preference" for v in self.runtime.brain.expected_visits()))
        self.assertEqual(self.client.delete(f"/api/v1/app/weekly-visits/{saved['standing_id']}", headers=self.headers).status_code, 200)

    def test_safety_boundaries_in_conversation(self):
        self.assertEqual(self.chat("Add them as trusted household members")["intent"], "trust_request")
        self.assertEqual(self.runtime.identity_gallery.members(), [])
        drone = self.chat("Fly the drone to the backyard")
        self.assertEqual(drone["intent"], "drone")
        self.assertIn("can't command the drone", drone["text"])
        off = self.chat("Turn off the alerts")
        self.assertEqual(off["intent"], "settings_change")
        self.assertEqual(self.runtime.settings["arm_mode"], "away")
        secret = self.client.post("/api/v1/app/chat", json={"text": "my camera password is hunter2"}, headers=self.headers).json()
        self.assertIn("removed what looked like a password", secret["reply"]["text"])
        everything = json.dumps(self.runtime.store.list_brain_records("message", limit=500)) + json.dumps(secret)
        self.assertNotIn("hunter2", everything)

    def test_settings_need_confirmation_for_alert_changes(self):
        response = self.client.put("/api/v1/app/settings", json={"sensitivity": "high"}, headers=self.headers)
        self.assertEqual(response.status_code, 428)
        self.assertEqual(self.client.put("/api/v1/app/settings", json={"sensitivity": "high", "confirm": True}, headers=self.headers).json()["sensitivity"], "high")
        self.client.put("/api/v1/app/settings", json={"personality": "quiet_security"}, headers=self.headers)
        quiet = self.chat("What's happening outside?")
        self.client.put("/api/v1/app/settings", json={"personality": "companion_guardian"}, headers=self.headers)
        companion = self.chat("What's happening outside?")
        self.assertLess(len(quiet["text"]), len(companion["text"]), "personality changes wording, not safety")
        self.assertEqual(self.client.put("/api/v1/app/settings", json={"trusted": True}, headers=self.headers).status_code, 422)

    def test_conversation_survives_restart(self):
        self.chat("What's happening outside?")
        self.holder.instance.stop()
        self.service.stop()
        from sentinel.interactive.routes import add_routes
        from sentinel.service import SentinelService

        self.service = SentinelService(self.runtime.config, start_cameras=False)
        self.runtime = self.service.runtime
        app = FastAPI()
        add_routes(app, self.service, lambda: "owner")
        self.holder = app.state.interactive
        self.client = TestClient(app)
        chat = self.client.get("/api/v1/app/chat", headers=self.headers).json()
        self.assertEqual([m["text"] for m in chat if m["role"] == "owner"], ["What's happening outside?"])

    def test_incident_quick_actions(self):
        self.walk(1, then_s=3)
        alert = next(i for i in self.feed()["items"] if i["kind"] == "alert")["payload"]
        result = self.client.post(f"/api/v1/app/incidents/{alert['incident_id']}/actions", json={"action": "friends_family"}, headers=self.headers).json()
        self.assertIn("expected", result["text"])
        self.assertFalse(result["household_members_changed"])
        self.assertEqual(self.client.post(f"/api/v1/app/incidents/{alert['incident_id']}/actions", json={"action": "unlock_door"},
                                          headers=self.headers).status_code, 422)


if __name__ == "__main__":
    unittest.main()
