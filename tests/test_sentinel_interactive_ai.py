"""Guardian AI (src/sentinel/interactive/ai.py): DeepSeek as the Interactive Guardian's
conversational layer. A scripted provider stands in for DeepSeek (and, for the privacy
test, the real DeepSeekProvider over a mocked HTTP transport); everything else is the
real tracker, engine, incidents, alert policy, Sentinel Brain and app routes."""

from __future__ import annotations

import copy
import json
import os
import re
import tempfile
import time
import unittest
from datetime import datetime, timedelta
from unittest import mock

try:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
except ImportError:  # pragma: no cover
    FastAPI = None

from sentinel.assistant.provider import ProviderError, ProviderReply, ToolCall
from sentinel.interactive.settings import validate_interactive
from sentinel_helpers import make_config
from test_sentinel_interactive import YARD_MEDIUM, AppCase, Driver, now_ms, person


class GuardianScript:
    """Stands in for DeepSeek: prepared steps (a dict, a callable on the messages, or an exception)."""

    name = "deepseek"
    display_name = "DeepSeek"
    model = "deepseek-flash"
    external = True

    def __init__(self, *steps):
        self.steps = list(steps)
        self.requests = []

    def add(self, *steps):
        self.steps += list(steps)

    def complete(self, system, messages, tools):
        self.requests.append(copy.deepcopy({"system": system, "messages": messages, "tools": [t["name"] for t in tools]}))
        step = self.steps.pop(0) if self.steps else {"text": "I don't have more to add."}
        if isinstance(step, Exception):
            raise step
        if callable(step):
            step = step(messages)
        calls = [ToolCall(f"call_{len(self.requests)}_{i}", name, args) for i, (name, args) in enumerate(step.get("tools", []))]
        content = ([{"type": "text", "text": step["text"]}] if step.get("text") else []) + [
            {"type": "tool_use", "id": call.id, "name": call.name, "input": call.input} for call in calls]
        return ProviderReply(content, step.get("text", ""), calls, "tool_use" if calls else "end_turn", step.get("usage", {}))

    def sent(self) -> str:
        return json.dumps(self.requests)


def results(messages):
    """The tool results the model got in the last step."""
    return [json.loads(block["content"]) | {"_error": block.get("is_error", False)} for block in messages[-1]["content"]
            if block.get("type") == "tool_result"]


def first_text(messages):
    return "\n".join(block["text"] for block in messages[0]["content"] if block.get("type") == "text")


@unittest.skipIf(FastAPI is None, "fastapi not installed")
class AICase(AppCase):
    ai = {"provider": "deepseek"}

    def setUp(self):
        from sentinel.interactive.routes import add_routes
        from sentinel.service import SentinelService

        self.provider = GuardianScript()
        self.folder = tempfile.TemporaryDirectory()
        self.pushed = []
        config = make_config(rules=self.rules, brain={"enabled": True}, interactive={"enabled": True, "ai": dict(self.ai)},
                             storage={"dir": self.folder.name})
        self.service = SentinelService(config, start_cameras=False)
        self.runtime = self.service.runtime
        self.runtime.update_settings({"arm_mode": "away"}, "test")
        self.runtime.brain.update_preferences({"quiet_hours": None}, "test")
        app = FastAPI()
        add_routes(app, self.service, lambda: "owner", push_send=self.pushed.append, ai_provider=self.provider)
        self.holder = app.state.interactive
        self.client = TestClient(app)
        self.headers = self.pair()

    @property
    def ai_service(self):
        return self.holder.instance.ai


class ConversationTests(AICase):
    def test_natural_question_is_answered_from_tools(self):
        self.walk(1, then_s=3)  # a person enters the yard: incident, alert, question

        def answer(messages):
            [activity] = results(messages)
            return {"text": f"Yes: {activity['visits'][0]}. That stood out, so it's worth a look at the clip."}

        self.provider.add({"tools": [("get_activity", {"period": "today", "unusual_only": True})]}, answer)
        reply = self.chat("Hey Sentinel, anything unusual today?")
        self.assertEqual((reply["source"], reply["provider"]), ("ai", "deepseek"))
        self.assertEqual(reply["tools"], ["get_activity"])
        self.assertRegex(reply["text"], r"person at Yard")
        self.assertTrue(any("event_ids" in source for source in reply["sources"]), "the answer lists what it was based on")
        request = self.provider.requests[0]
        self.assertIn("<sentinel_now>", first_text(request["messages"]))
        self.assertIn("AI monitoring verified on", first_text(request["messages"]))
        self.assertLess(len(json.dumps(request["messages"])), 8000, "a compact context, not the database")
        self.assertNotIn("disable_rule", request["tools"])
        stored = {m["message_id"]: m for m in self.client.get("/api/v1/app/chat", headers=self.headers).json()}
        self.assertEqual(stored[reply["message_id"]]["source"], "ai", "the phone's history shows where the answer came from")

    def test_follow_up_uses_conversation_and_focus(self):
        self.walk(1, then_s=3)
        self.provider.add({"tools": [("get_activity", {"period": "today"})]}, lambda m: {"text": f"Today: {results(m)[0]['visits'][0]}."})
        first = self.chat("What happened today?")

        def why(messages):
            text = first_text(messages)
            assert "<earlier_conversation>" in text and first["text"][:20] in text, text
            assert "In focus from earlier: incident_id" in text, text
            return {"tools": [("explain_incident", {"incident_id": "in_focus"})]}

        self.provider.add(why, lambda m: {"text": results(m)[0]["summary"]})
        follow = self.chat("And why was that flagged?")
        self.assertEqual(follow["source"], "ai")
        self.assertIn("Person entered Yard", follow["text"])
        self.assertEqual(follow["cards"][0]["type"], "incident", "the incident card comes from the backend, not the model")

    def test_answers_that_fail_checks_are_never_shown(self):
        invented = (datetime.now() + timedelta(hours=7)).strftime("%H:%M")
        for text in (f"A person was in the yard at {invented}.", "An intruder walked past the shed.", "Your home is completely safe tonight.",
                     "I've saved that for you.", "It was the same person as yesterday."):
            self.provider.add({"text": text})
            reply = self.chat("What's going on outside?")
            self.assertEqual(reply["source"], "local", text)
            self.assertNotIn(text, reply["text"])
            self.assertIn("AI monitoring verified on", reply["text"], "the deterministic answer took over")
        self.assertEqual(self.ai_service.stats["rejected"], 5)

    def test_caveats_the_model_leaves_out_are_added(self):
        self.runtime.store.upsert_outage({"outage_id": "o1", "scope": "camera", "camera_id": "cam_b", "kind": "offline",
                                          "started_ms": now_ms() - 3_600_000, "ended_ms": now_ms() - 1_800_000})
        self.provider.add({"tools": [("get_activity", {"period": "last_hours", "hours": 2})]}, {"text": "Nobody came by in the last two hours."})
        reply = self.chat("Has anyone been near the backyard lately?")
        self.assertIn("Nobody came by", reply["text"])
        self.assertIn("was not monitoring", reply["text"], "coverage gaps are always stated (boundary 10)")


class PlaceTests(AICase):
    def test_places_resolve_to_areas(self):
        ai = self.ai_service
        self.assertEqual(ai._places(["yard"]), ["yard"], "an area by name stays that area")
        self.runtime.camera_configs["cam_a"]["name"] = "Backyard"
        self.assertEqual(sorted(ai._places(["the backyard camera"])), ["shed", "yard"], "a camera by name covers all its areas")
        with self.assertRaisesRegex(ValueError, "no area called"):
            ai._places(["moon base"])


class LearningTests(AICase):
    def test_brother_who_visits_often_is_remembered_only_after_yes(self):
        rules_before = json.dumps(self.runtime.config["rules"])
        self.provider.add({"tools": [("declare_expected_visit", {"people": 2, "hours": 3})]},
                          lambda m: {"text": "Got it. " + results(m)[0]["expected"] + " If more people come, I'll ask you."})
        declared = self.chat("Two friends are coming over tonight for a few hours")
        self.assertEqual(declared["source"], "ai", "the model's answer quotes the backend's times, so it passes the time check")
        self.assertEqual(declared["cards"][0]["type"], "expected_visit")
        self.walk(2)
        self.walk(3, then_s=3)
        [question] = [i["payload"] for i in self.feed()["items"] if i["kind"] == "question"]
        self.assertIn("but you mentioned 2", question["text"])

        def learn(messages):
            match = re.search(r"question_id (\S+),", first_text(messages))
            return {"tools": [("answer_open_question", {"question_id": match.group(1), "reply": "expected"}),
                              ("propose_note", {"note": "Your brother visits regularly"})]}

        self.provider.add(learn, {"text": "Understood, I'll treat this visit as expected. Should I remember that your brother visits regularly?"})
        reply = self.chat("Yeah, that's my brother. He visits quite often.")
        self.assertEqual(reply["source"], "ai")
        self.assertIn("Should I remember that your brother visits regularly?", reply["text"])
        self.assertEqual([card["type"] for card in reply["cards"]], ["proposal"])
        self.assertEqual(self.client.get("/api/v1/app/notes", headers=self.headers).json(), [], "nothing is stored before the owner's yes")
        self.settle()
        assessment = self.client.get(f"/api/v1/app/incidents/{question['incident_id']}", headers=self.headers).json()["assessment"]
        self.assertEqual(assessment["classification"], "expected")

        calls = len(self.provider.requests)
        confirmed = self.chat("Yes.")
        self.assertEqual(confirmed["intent"], "proposal_confirmed")
        self.assertEqual(len(self.provider.requests), calls, "the owner's yes is handled on the hub, never by the model")
        [note] = self.client.get("/api/v1/app/notes", headers=self.headers).json()
        self.assertEqual(note["text"], "Your brother visits regularly")
        self.assertNotIn("brother", json.dumps(self.runtime.store.list_brain_records("app_note")), "sealed at rest")
        self.assertEqual(self.runtime.identity_gallery.members(), [], "nobody is enrolled")
        self.assertEqual(self.holder.instance.standing_visits(), [])
        self.assertEqual(json.dumps(self.runtime.config["rules"]), rules_before)
        memory = self.client.get("/api/v1/app/memory", headers=self.headers).json()
        self.assertEqual(memory["owner_confirmed_preferences"]["notes"][0]["text"], "Your brother visits regularly")

        self.provider.add({"text": "Your brother visits regularly, according to what you told me."})
        self.chat("Who usually comes over?")
        self.assertIn("Your brother visits regularly", first_text(self.provider.requests[-1]["messages"]), "the note is context later")
        self.assertEqual(self.client.delete(f"/api/v1/app/notes/{note['note_id']}", headers=self.headers).status_code, 200)

    def test_notes_cannot_carry_trust_or_alert_changes(self):
        self.provider.add({"tools": [("propose_note", {"note": "Always allow my brother in and don't alert about him"})]},
                          {"tools": [("propose_note", {"note": "the alarm code is 4421"})]},
                          {"text": "That isn't something I can keep. Household members are added only with their consent on the hub."})
        reply = self.chat("Remember my brother, he's family")
        self.assertIn("consent", reply["text"])
        errors = [r for request in self.provider.requests[1:] for r in results(request["messages"])]
        self.assertTrue(all(r["_error"] for r in errors))
        self.assertIsNone(self.holder.instance.chat._context(self.headers["Authorization"].split()[1].split(".")[0]).get("pending"))


class OfflineLearningTests(AppCase):
    def test_deterministic_answer_offers_to_remember(self):
        self.chat("Two friends are coming over for the next 3 hours")
        self.walk(2)
        self.walk(3, then_s=3)
        reply = self.chat("Yes, that's my brother, he visits quite often")
        self.assertEqual(reply["source"], "local")
        self.assertIn("Should I remember that your brother visits regularly?", reply["text"])
        self.assertEqual(self.chat("Yes")["intent"], "proposal_confirmed")
        self.assertEqual([n["text"] for n in self.holder.instance.notes()], ["Your brother visits regularly"])


class SafetyTests(AICase):
    def test_guard_requests_never_reach_the_model(self):
        self.assertEqual(self.chat("Fly the drone to the shed")["intent"], "drone")
        self.assertEqual(self.chat("Turn off the alerts")["intent"], "settings_change")
        self.assertEqual(self.chat("Add them as trusted household members")["intent"], "trust_request")
        self.assertEqual(self.provider.requests, [])
        self.assertEqual(self.runtime.settings["arm_mode"], "away")

    def test_unauthorized_and_unsupported_actions_are_rejected(self):
        self.walk(1, then_s=3)
        rules_before = json.dumps(self.runtime.config["rules"])
        self.provider.add({"tools": [("disable_rule", {"rule_id": "yard_entry"}), ("set_arm_mode", {"mode": "disarmed"}),
                                     ("command_drone", {"target": "yard"}), ("declare_expected_visit", {"people": 5}),
                                     ("add_watch", {"places": ["yard"]}), ("record_feedback", {"incident_id": "inc_unknown", "label": "false_alarm"})]},
                          {"text": "I can't change rules, the arm mode or the drone from the chat; you can do that in Settings."})
        reply = self.chat("What's the situation in the yard?")
        self.assertEqual(reply["source"], "ai")
        self.assertTrue(all(r["_error"] for r in results(self.provider.requests[1]["messages"])))
        self.assertEqual(self.runtime.settings["arm_mode"], "away")
        self.assertEqual(json.dumps(self.runtime.config["rules"]), rules_before)
        self.assertEqual([v for v in self.runtime.brain.expected_visits() if v["source"] == "owner_declaration"], [])
        self.assertEqual(self.holder.instance.watches(), [])

        [question] = self.runtime.brain.questions("open")

        def contradict(messages):
            return {"tools": [("answer_open_question", {"question_id": question["question_id"], "reply": "expected"})]}

        self.provider.add(contradict, {"text": "Please tap one of the buttons so I record the right answer."})
        self.chat("No, I don't know them")
        self.assertIn("read as 'not_expected'", results(self.provider.requests[-1]["messages"])[0]["error"])
        self.assertEqual(self.runtime.brain.questions("open")[0]["question_id"], question["question_id"], "nothing recorded")

        self.provider.add(contradict, {"text": "Was this visit expected? Tap a button below."})
        unclear = self.chat("well, I'm at work so who knows")
        self.assertFalse(results(self.provider.requests[-1]["messages"])[0]["applied"])
        self.assertEqual(unclear["cards"][0]["type"], "question", "an unclear 'expected' becomes buttons for the owner")
        self.assertEqual(len(self.runtime.brain.questions("open")), 1)

    def test_provider_payload_keeps_private_data_on_the_hub(self):
        import httpx

        from sentinel.assistant.deepseek import DeepSeekProvider

        captured = []

        def handler(request):
            captured.append({"auth": request.headers.get("authorization"), "body": json.loads(request.content)})
            return httpx.Response(200, json={"choices": [{"message": {"content": "Noted, nothing was recorded at [place-1] today.",
                                                                       "reasoning_content": "r"}, "finish_reason": "stop"}],
                                             "usage": {"prompt_tokens": 1200, "prompt_cache_hit_tokens": 1000, "completion_tokens": 80}})

        provider = DeepSeekProvider(api_key="sk-test-guardian-0000000000000000", transport=httpx.MockTransport(handler))
        self.ai_service.override = provider
        with mock.patch.object(type(self.ai_service), "_names", lambda self: ["Priya"]):
            response = self.client.post("/api/v1/app/chat", headers=self.headers, json={
                "text": "Priya says our place at 12 Maple Street, V5K 0A1 (49.2827, -123.1207) is fine; mail bob@example.com, "
                        "and the recorder password is hunter22. Anything at home today?"})
        self.assertEqual(response.status_code, 200, response.text)
        [request] = captured
        body = json.dumps(request["body"])
        self.assertEqual(request["auth"], "Bearer sk-test-guardian-0000000000000000", "the key goes only in the header")
        for private in ("sk-test-guardian", "hunter22", "49.2827", "-123.1207", "Maple Street", "V5K 0A1", "bob@example.com", "Priya"):
            self.assertNotIn(private, body, private)
        self.assertIn("a household member", body)
        self.assertIn("[place-1]", body)
        reply = response.json()["reply"]
        self.assertIn("12 Maple Street", reply["text"], "placeholders are turned back into real values only on the hub")
        usage = self.ai_service.usage.today()
        self.assertEqual((usage["input_tokens"], usage["cached_input_tokens"], usage["output_tokens"]), (200, 1000, 80))


class ReliabilityTests(AICase):
    ai = {"provider": "deepseek", "outage_cooldown_s": 60}

    def test_outage_falls_back_pauses_and_monitoring_continues(self):
        self.provider.add(ProviderError("DeepSeek is rate limiting requests"))
        reply = self.chat("What's going on outside?")
        self.assertEqual(reply["source"], "local")
        self.assertIn("isn't available right now", reply["text"])
        self.assertIn("AI monitoring verified on", reply["text"])
        again = self.chat("Did anyone come by today?")
        self.assertEqual(again["source"], "local")
        self.assertEqual(len(self.provider.requests), 1, "paused after the failure: no request per message while it is down")
        self.assertEqual(self.client.get("/api/v1/app/ai", headers=self.headers).json()["mode"], "local")
        self.walk(1, then_s=3)
        self.assertTrue(any(i["kind"] == "alert" for i in self.feed()["items"]), "detection and alerts never depend on the AI")

    def test_unexpected_provider_failure_is_contained(self):
        self.provider.add(RuntimeError("boom"))
        reply = self.chat("What's going on outside?")
        self.assertEqual(reply["source"], "local")
        self.assertIn("AI monitoring verified on", reply["text"])

    def test_repeated_read_only_questions_are_cached(self):
        self.provider.add({"text": "Nothing is in view right now."})
        self.assertEqual(self.chat("What's happening right now?")["source"], "ai")
        cached = self.chat("what's happening right now?")
        self.assertTrue(cached.get("cached"))
        self.assertEqual(len(self.provider.requests), 1)


class LimitTests(AICase):
    ai = {"provider": "deepseek", "daily_token_limit": 1000, "max_requests_per_hour": 5, "cache_seconds": 0}

    def test_daily_token_limit(self):
        self.provider.add({"text": "Nobody is in view.", "usage": {"prompt_tokens": 1500, "completion_tokens": 20}})
        self.assertEqual(self.chat("What's happening right now?")["source"], "ai")
        over = self.chat("Anything new?")
        self.assertEqual(over["source"], "local")
        self.assertIn("1,000 tokens", over["text"])
        self.assertEqual(len(self.provider.requests), 1)
        status = self.client.get("/api/v1/app/ai", headers=self.headers).json()
        self.assertEqual((status["mode"], status["usage_today"]["input_tokens"]), ("local", 1500))

    def test_spending_limit_and_hourly_requests(self):
        from sentinel.interactive.ai import AISettings, UsageMeter

        meter = UsageMeter(self.runtime.store, AISettings(daily_spend_limit=0.01, prices_per_million_tokens={"input": 1.0, "cached_input": 0.1, "output": 4.0},
                                                          max_requests_per_hour=2, daily_token_limit=10_000_000))
        meter.record({"prompt_tokens": 4000, "prompt_cache_hit_tokens": 0, "completion_tokens": 500}, (0, 0))
        self.assertAlmostEqual(meter.today()["estimated_cost"], 0.006)
        self.assertEqual(meter.check(), "")
        meter.record({"prompt_tokens": 4000, "completion_tokens": 500}, (0, 0))
        self.assertIn("spending limit", meter.check())
        hourly = UsageMeter(self.runtime.store, AISettings(max_requests_per_hour=1, daily_token_limit=10_000_000))
        hourly.record({}, (10, 10))
        self.assertIn("hourly", hourly.check())


class SetupTests(AppCase):
    def test_off_by_default_setup_and_secure_key_entry(self):
        status = self.client.get("/api/v1/app/ai", headers=self.headers).json()
        self.assertEqual((status["configured_provider"], status["mode"]), ("none", "local"))
        self.assertTrue(status["setup"])
        self.assertEqual(self.client.put("/api/v1/app/ai/settings", json={"provider": "deepseek"}).status_code, 428,
                         "turning DeepSeek on needs an explicit confirmation")
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("DEEPSEEK_API_KEY", None)
            saved = self.client.put("/api/v1/app/ai/settings", json={"provider": "deepseek", "confirm_external": True}).json()
            self.assertEqual(saved["settings"]["provider"], "deepseek")
            self.assertEqual(saved["mode"], "local")
            self.assertIn("no DeepSeek API key", saved["reason"])
            reply = self.chat("What's happening outside?")
            self.assertIn("no DeepSeek API key", reply["text"], "the owner is told once, and Sentinel still answers")
            self.assertNotIn("no DeepSeek API key", self.chat("What's happening outside?")["text"])
            key = "sk-guardian-test-key-123456789"
            saved = self.client.put("/api/v1/app/ai/settings", json={"api_key": key}).json()
            self.assertEqual((saved["mode"], saved["provider"]), ("ai", "deepseek"))
            self.assertEqual(self.runtime.secrets.get("assistant.deepseek_api_key"), key, "the Guide's credential entry is reused")
            self.assertNotIn(key, json.dumps(saved) + json.dumps(self.runtime.config))
            self.assertEqual(self.client.put("/api/v1/app/ai/settings", json={"api_key": "short"}).status_code, 400)

    def test_config_validation(self):
        errors = []
        validate_interactive({"brain": {"enabled": True}, "interactive": {"enabled": True, "ai": {
            "provider": "openai", "api_key": "x", "daily_token_limit": 5, "daily_spend_limit": 1.0, "model": "gpt-9"}}}, errors)
        joined = " ".join(errors)
        for expected in ("interactive.ai.provider", "never stored in the config", "daily_token_limit", "needs prices_per_million_tokens", "DeepSeek model id"):
            self.assertIn(expected, joined)
        errors = []
        validate_interactive({"brain": {"enabled": True}, "interactive": {"enabled": True, "ai": {
            "provider": "deepseek", "daily_spend_limit": 0.5, "prices_per_million_tokens": {"input": 0.3, "output": 1.2}}}}, errors)
        self.assertEqual(errors, [])


class ProactiveTests(AppCase):
    def test_coverage_loss_is_said_in_the_conversation(self):
        self.holder.instance._handle("notification", {"kind": "system", "title": "Camera not monitoring", "severity": "medium",
                                                      "message": "Back camera stopped monitoring at 10:02.", "timestamp_ms": now_ms()})
        chat = self.client.get("/api/v1/app/chat", headers=self.headers).json()
        self.assertEqual(chat[-1]["kind"], "proactive")
        self.assertIn("Back camera stopped monitoring", chat[-1]["text"])

    def _unusual(self, count):
        brain = self.runtime.brain
        for index in range(count):
            assessment = {"incident_id": f"inc_u{index}", "assessed_ms": now_ms() + index, "classification": "unusual", "zones": ["yard"],
                          "opened_ms": now_ms()}
            brain.memory.save_assessment(assessment, now_ms())
            self.holder.instance._handle("brain.incident", assessment | {"incident_status": "closed", "summary": "", "recommended_action": "include_in_summary"})
        return [m for m in self.client.get("/api/v1/app/chat", headers=self.headers).json() if m["kind"] == "proactive"]

    def test_repeated_unusual_activity_respects_personality(self):
        self.runtime.brain.update_preferences({"personality": "quiet_security"}, "test")
        self.assertEqual(self._unusual(4), [], "Quiet Security never brings it up")

    def test_repeated_unusual_activity_is_mentioned_once(self):
        messages = self._unusual(5)  # Standard Guardian: from the third, once per area and day
        self.assertEqual(len(messages), 1)
        self.assertIn("information, not a concern", messages[0]["text"])


if __name__ == "__main__":
    unittest.main()
