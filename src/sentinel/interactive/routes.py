"""HTTP routes for the Interactive Guardian app, under /api/v1/app.

Two kinds of caller:
- the owner on the hub (the dashboard's normal authentication): creates pairing
  codes, lists and revokes phones;
- a paired phone (`Authorization: Bearer <device token>`): everything else.

A phone can read activity, incidents, recordings and camera pictures, talk to
the Guardian, answer questions, give feedback, declare expected visits, set
temporary watches and change interaction preferences. Changes to alert
behaviour (sensitivity, arm mode) and consent withdrawal need an explicit
`confirm: true`. No route here changes rules, cameras, network or drone
settings, commands a drone or enrolls anyone. While `interactive.enabled` is
false (or the brain is off) every route answers 409."""

from __future__ import annotations

import copy
import re
import secrets
import time
from typing import Any, Literal

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field

from ..assistant.privacy import scrub_secrets
from .devices import PairingError
from .settings import InteractiveSettings

MAX_WAIT_S = 25.0
INCIDENT_ACTIONS = ("expected", "friends_family", "false_alarm", "not_sure", "not_expected", "investigate", "real_concern")


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class PairBody(Strict):
    code: str = Field(min_length=6, max_length=20)
    name: str = Field(default="Phone", max_length=60)
    platform: str = Field(default="", max_length=20)


class PushTokenBody(Strict):
    push_token: str = Field(default="", max_length=200)


class VoiceBody(Strict):
    speak_replies: bool = False
    language: str = Field(default="en-US", max_length=20)
    voice: str = Field(default="", max_length=100)
    rate: float = Field(default=1.0, ge=0.5, le=2.0)
    on_device_recognition_only: bool = True


class ChatBody(Strict):
    text: str = Field(min_length=1, max_length=1000)


class AnswerBody(Strict):
    reply_id: str | None = Field(default=None, max_length=40)
    text: str = Field(default="", max_length=1000)


class ActionBody(Strict):
    action: Literal[INCIDENT_ACTIONS]  # type: ignore[valid-type]
    note: str = Field(default="", max_length=500)


class SettingsBody(Strict):
    personality: Literal["quiet_security", "standard_guardian", "companion_guardian"] | None = None
    quiet_hours: dict[str, str] | None = None
    questions_per_day: int | None = Field(default=None, ge=0, le=20)
    interaction_style: Literal["brief", "detailed"] | None = None
    notification_frequency: Literal["immediate", "summary"] | None = None
    remember_conversations: bool | None = None
    sensitivity: Literal["low", "normal", "high"] | None = None
    arm_mode: Literal["disarmed", "home", "away", "night", "vacation"] | None = None
    confirm: bool = False  # required for sensitivity and arm mode: they change when alerts go out


class ConfirmBody(Strict):
    confirm: bool = False


class AISettingsBody(Strict):
    """The owner on the hub: which AI answers the phone conversation, its limits, and the DeepSeek key
    (stored in the credential store shared with the Guide, never in the config or a response)."""
    provider: Literal["none", "deepseek"] | None = None
    model: str | None = Field(default=None, max_length=60)
    api_key: str | None = Field(default=None, max_length=200)
    forget_api_key: bool = False
    daily_token_limit: int | None = Field(default=None, ge=1000, le=50_000_000)
    daily_spend_limit: float | None = None
    prices_per_million_tokens: dict[str, float] | None = None
    max_requests_per_hour: int | None = Field(default=None, ge=1, le=1000)
    confirm_external: bool = False  # required to turn DeepSeek on: the owner's messages and activity summaries leave the hub


class _Holder:
    def __init__(self) -> None:
        self.instance = None
        self.settings: InteractiveSettings | None = None


def add_routes(app: FastAPI, service: Any, require_auth: Any, *, push_send=None, ai_provider=None) -> None:
    runtime = service.runtime
    holder = _Holder()
    app.state.interactive = holder

    def current():
        """The running service, started or restarted to match the config (and stopped when off)."""
        settings = InteractiveSettings.from_dict(runtime.config.get("interactive"))
        wanted = settings.enabled and runtime.brain is not None
        if holder.instance is not None and (not wanted or holder.settings != settings):
            holder.instance.stop()
            holder.instance = None
        if wanted and holder.instance is None:
            from .service import InteractiveService

            holder.instance = InteractiveService(runtime, settings, push_send=push_send, ai_provider=ai_provider)
            holder.settings = settings
            holder.instance.start()
        return holder.instance

    current()  # start with the server, so questions asked before any phone connects are in the feed

    def ix():
        instance = current()
        if instance is None:
            raise HTTPException(status_code=409, detail="the Interactive Guardian is off (interactive.enabled and brain.enabled in the site config)")
        return instance

    def device_auth(request: Request) -> dict[str, Any]:
        instance = ix()
        header = request.headers.get("authorization", "")
        device = instance.devices.authenticate(header[7:] if header.lower().startswith("bearer ") else "")
        if device is None:
            raise HTTPException(status_code=401, detail="this phone is not paired (or was revoked)")
        return device

    def actor(device: dict[str, Any]) -> str:
        return f"app:{device['device_id']}"

    def brain():
        if runtime.brain is None:
            raise HTTPException(status_code=409, detail="the Sentinel Brain is off")
        return runtime.brain

    # ---- the owner on the hub ------------------------------------------------------------------

    @app.get("/api/v1/app/status")
    def app_status(_: str = Depends(require_auth)) -> dict[str, Any]:
        instance = current()
        return instance.status() if instance else {"enabled": False}

    @app.post("/api/v1/app/pairing-codes")
    def pairing_code(who: str = Depends(require_auth)) -> dict[str, Any]:
        return ix().devices.create_code(who)

    @app.get("/api/v1/app/devices")
    def list_devices(_: str = Depends(require_auth)) -> list[dict[str, Any]]:
        return ix().devices.list()

    @app.delete("/api/v1/app/devices/{device_id}")
    def revoke_device(device_id: str, who: str = Depends(require_auth)) -> dict[str, Any]:
        try:
            return ix().devices.revoke(device_id, who)
        except KeyError:
            raise HTTPException(status_code=404, detail="unknown device") from None

    # ---- pairing and the phone itself -------------------------------------------------------------

    @app.post("/api/v1/app/pair")
    def pair(body: PairBody) -> dict[str, Any]:
        try:
            return ix().devices.pair(body.code, body.name, body.platform)
        except PairingError as error:
            raise HTTPException(status_code=403, detail=str(error)) from None

    @app.get("/api/v1/app/me")
    def me(device: dict = Depends(device_auth)) -> dict[str, Any]:
        return ix().devices.public(device) | {"voice": device.get("voice") or VoiceBody().model_dump(), "site": runtime.config.get("site", {}).get("name", "")}

    @app.delete("/api/v1/app/me")
    def unpair_self(device: dict = Depends(device_auth)) -> dict[str, Any]:
        return ix().devices.revoke(device["device_id"], actor(device))

    @app.put("/api/v1/app/me/push-token")
    def push_token(body: PushTokenBody, device: dict = Depends(device_auth)) -> dict[str, Any]:
        ix().devices.set_push_token(device, body.push_token)
        instance = ix()
        return {"push_enabled_on_hub": instance.push.enabled, "content": instance.push.content,
                "note": "Push is off on the hub; the app still syncs while open." if not instance.push.enabled else ""}

    @app.put("/api/v1/app/me/voice")
    def voice(body: VoiceBody, device: dict = Depends(device_auth)) -> dict[str, Any]:
        ix().devices.set_voice(device, body.model_dump())
        return body.model_dump()

    # ---- real-time feed -------------------------------------------------------------------------

    @app.get("/api/v1/app/sync")
    def sync(after: int = 0, wait: float = 0.0, _: dict = Depends(device_auth)) -> dict[str, Any]:
        """Items after `after`; with `wait`, holds the request up to 25 s until something new
        arrives (long poll), so the app is near real time and reconnects simply by asking again."""
        instance = ix()
        if wait > 0:
            instance.outbox.wait(after, min(wait, MAX_WAIT_S))
        return instance.outbox.since(after)

    @app.get("/api/v1/app/home")
    def home(device: dict = Depends(device_auth)) -> dict[str, Any]:
        instance = ix()
        reply = instance.chat._status({})
        b = runtime.brain
        open_incidents = [incident.as_dict() for incident in list(runtime.incidents.open.values())]
        recent = runtime.store.list_incidents(limit=20)
        def with_assessment(incident: dict[str, Any]) -> dict[str, Any]:
            assessment = b.memory.get_assessment(incident["incident_id"]) if b else None
            return incident | {"assessment": {k: assessment.get(k) for k in ("classification", "summary", "reasons", "recommended_action", "recommended_text",
                                                                               "confidence")} if assessment else None}
        return {"status_text": reply["text"], "coverage": reply["cards"][0]["coverage"], "open_incidents": [with_assessment(i) for i in open_incidents],
                "recent_incidents": [with_assessment(i) for i in recent], "questions": b.questions("open") if b else [],
                "expected_visits": b.expected_visits() if b else [], "watches": instance.watches(), "outbox_head": instance.outbox.seq,
                "settings": runtime.settings}

    # ---- incidents, questions, cameras, media ---------------------------------------------------------

    @app.get("/api/v1/app/incidents")
    def incidents(limit: int = 50, _: dict = Depends(device_auth)) -> list[dict[str, Any]]:
        b = runtime.brain
        rows = runtime.store.list_incidents(limit=max(1, min(limit, 200)))
        return [row | {"assessment": b.memory.get_assessment(row["incident_id"]) if b else None} for row in rows]

    @app.get("/api/v1/app/incidents/{incident_id}")
    def incident(incident_id: str, _: dict = Depends(device_auth)) -> dict[str, Any]:
        try:
            return brain().recall(incident_id)
        except KeyError:
            raise HTTPException(status_code=404, detail="unknown incident") from None

    @app.post("/api/v1/app/incidents/{incident_id}/actions")
    def incident_action(incident_id: str, body: ActionBody, device: dict = Depends(device_auth)) -> dict[str, Any]:
        b, who = brain(), actor(device)
        open_question = next((q for q in b.questions("open") if q["incident_id"] == incident_id), None)
        reply = {"expected": "expected", "friends_family": "expected", "not_sure": "unsure", "not_expected": "not_expected"}.get(body.action)
        try:
            if reply and open_question:
                result = b.answer(open_question["question_id"], who, reply_id=reply)
                text = result["acknowledgement"]
            elif body.action == "investigate":
                runtime.acknowledge(incident_id, who)
                text = "Marked as seen. Here is what was observed."
            else:
                label = {"expected": "expected_activity", "friends_family": "expected_activity", "false_alarm": "false_alarm", "not_sure": "unclear",
                         "not_expected": "not_expected", "real_concern": "real_concern"}[body.action]
                b.add_feedback(incident_id, label, who, note=body.note)
                if body.action == "real_concern":
                    runtime.protect(incident_id, who, True)
                text = {"expected_activity": "Noted as expected.", "false_alarm": "Noted as a false alarm. Your rules and alerts stay as they are.",
                        "unclear": "Noted. The incident stays open for review.", "not_expected": "Noted: not expected. Please review the recording.",
                        "real_concern": "Noted as a real concern; the recordings are kept longer. Sentinel doesn't contact anyone else on its own."}[label]
        except KeyError:
            raise HTTPException(status_code=404, detail="unknown incident") from None
        except ValueError as error:
            raise HTTPException(status_code=409, detail=str(error)) from None
        return {"text": text, "incident": b.recall(incident_id), "household_members_changed": False}

    @app.get("/api/v1/app/questions")
    def questions(status: Literal["open", "answered", "expired"] | None = "open", _: dict = Depends(device_auth)) -> list[dict[str, Any]]:
        return brain().questions(status)

    @app.post("/api/v1/app/questions/{question_id}/answer")
    def answer(question_id: str, body: AnswerBody, device: dict = Depends(device_auth)) -> dict[str, Any]:
        if body.reply_id is None and not body.text.strip():
            raise HTTPException(status_code=400, detail="give reply_id or text")
        try:
            return brain().answer(question_id, actor(device), reply_id=body.reply_id, text=body.text)
        except KeyError:
            raise HTTPException(status_code=404, detail="unknown question") from None
        except ValueError as error:
            raise HTTPException(status_code=409, detail=str(error)) from None

    @app.get("/api/v1/app/cameras")
    def cameras(_: dict = Depends(device_auth)) -> list[dict[str, Any]]:
        with runtime._lock:
            return [{"camera_id": camera_id, "name": camera.get("name", camera_id), "state": runtime.camera_status.get(camera_id, {}).get("health", {}).get("state", "starting"),
                     "last_frame_ms": runtime.camera_status.get(camera_id, {}).get("last_frame_ms", 0),
                     "snapshot": f"/api/v1/app/cameras/{camera_id}/snapshot.jpg"} for camera_id, camera in runtime.camera_configs.items()]

    @app.get("/api/v1/app/cameras/{camera_id}/snapshot.jpg")
    def snapshot(camera_id: str, _: dict = Depends(device_auth)) -> Response:
        if camera_id not in runtime.camera_configs:
            raise HTTPException(status_code=404, detail="unknown camera")
        jpeg = runtime.latest_jpeg.get(camera_id)  # privacy-masked before it was stored
        if not jpeg:
            raise HTTPException(status_code=503, detail="no picture yet")
        status = runtime.camera_status.get(camera_id, {})
        age_ms = max(0, int(time.time() * 1000) - int(status.get("last_frame_ms") or 0))
        return Response(jpeg, media_type="image/jpeg", headers={"Cache-Control": "no-store", "X-Frame-Age-Ms": str(age_ms),
                                                                "X-Sentinel-Monitoring": "true" if status.get("health", {}).get("monitoring") else "false"})

    @app.get("/api/v1/app/media/{media_path:path}")
    def media(media_path: str, _: dict = Depends(device_auth)) -> FileResponse:
        root = runtime.media_root.resolve()
        target = (root / media_path).resolve()
        if root not in target.parents or not target.is_file():
            raise HTTPException(status_code=404, detail="not found")
        return FileResponse(target, headers={"Cache-Control": "private, no-store"})

    # ---- conversation -----------------------------------------------------------------------------

    @app.get("/api/v1/app/chat")
    def chat_history(limit: int = 100, _: dict = Depends(device_auth)) -> list[dict[str, Any]]:
        return brain().conversation(None, max(1, min(limit, 500)))

    @app.post("/api/v1/app/chat")
    def chat(body: ChatBody, device: dict = Depends(device_auth)) -> dict[str, Any]:
        instance, b = ix(), brain()
        text, removed = scrub_secrets(body.text)  # passwords never enter the conversation (stored or answered)
        keep = bool(b.preferences.remember_conversations)
        now = int(time.time() * 1000)
        tag = secrets.token_hex(3)
        owner = b.memory.add_message({"message_id": f"m_{now}_o_{tag}", "incident_id": "", "created_ms": now, "role": "owner",
                                      "kind": "chat", "text": text, "device_id": device["device_id"]}, owner_text=True, keep_text=keep)
        try:
            reply = instance.chat.respond(text, device)
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from None
        if removed:
            reply["text"] = ("I removed what looked like a password or key from your message; passwords belong only in Sentinel's "
                             "sign-in forms on the hub.\n" + reply["text"])
        guardian = b.memory.add_message({"message_id": f"m_{now + 1}_g_{tag}", "incident_id": "", "created_ms": now + 1,
                                         "role": "guardian", "kind": "chat", "text": reply["text"], "intent": reply["intent"], "cards": reply["cards"],
                                         "suggestions": reply["suggestions"], "source": reply.get("source", "local"),
                                         "provider": reply.get("provider", "")}, owner_text=False)
        instance.outbox.append("chat", {"message_ids": [owner["message_id"], guardian["message_id"]], "device_id": device["device_id"]}, "")
        return {"owner": {"message_id": owner["message_id"], "text": text, "created_ms": now}, "reply": guardian | reply}

    @app.post("/api/v1/app/proposals/{proposal_id}/{decision}")
    def proposal(proposal_id: str, decision: Literal["confirm", "cancel"], device: dict = Depends(device_auth)) -> dict[str, Any]:
        instance = ix()
        context = instance.chat._context(device["device_id"])
        try:
            if decision == "confirm":
                reply = instance.chat.confirm(proposal_id, context, actor(device))
            else:
                if (context.get("pending") or {}).get("id") != proposal_id:
                    raise KeyError(proposal_id)
                context.pop("pending", None)
                reply = {"intent": "proposal_cancelled", "text": "Okay, I haven't saved anything."}
        except KeyError:
            raise HTTPException(status_code=404, detail="no such proposal (it may have expired)") from None
        instance.chat._save_context(device["device_id"], context)
        return reply

    # ---- the conversation's AI ---------------------------------------------------------------------------

    def ai_status() -> dict[str, Any]:
        instance = current()
        if instance is not None and instance.ai is not None:
            return instance.ai.status()
        from .ai import PRIVACY, SETUP

        configured = ((runtime.config.get("interactive") or {}).get("ai") or {}).get("provider", "none")
        return {"configured_provider": configured, "mode": "local", "provider": None, "model": None, "setup": SETUP, "privacy": PRIVACY,
                "reason": "The Guardian conversation answers on the hub; no AI service is selected." if instance is not None
                          else "The Interactive Guardian is off."}

    @app.get("/api/v1/app/ai")
    def app_ai(_: dict = Depends(device_auth)) -> dict[str, Any]:
        """For the phone: whether answers come from DeepSeek or the hub, why, and how the owner sets it up (on the hub)."""
        return ai_status()

    @app.get("/api/v1/app/ai/settings")
    def get_ai_settings(_: str = Depends(require_auth)) -> dict[str, Any]:
        return ai_status() | {"settings": {"provider": "none"} | dict((runtime.config.get("interactive") or {}).get("ai") or {})}

    @app.put("/api/v1/app/ai/settings")
    def put_ai_settings(body: AISettingsBody, who: str = Depends(require_auth)) -> dict[str, Any]:
        from ..assistant.provider import PROVIDER_KEYS
        from ..site_config import SiteConfigError

        changes = body.model_dump(exclude_unset=True)
        api_key = str(changes.pop("api_key", None) or "").strip()
        forget = changes.pop("forget_api_key", False)
        confirmed = changes.pop("confirm_external", False)
        config = {key: value for key, value in copy.deepcopy(service.site.config).items() if not key.startswith("_")}
        block = dict(config.get("interactive") or {})
        ai = {"provider": "none"} | dict(block.get("ai") or {})
        if changes.get("provider") == "deepseek" and ai.get("provider") != "deepseek" and not confirmed:
            raise HTTPException(status_code=428, detail="turning DeepSeek on sends your chat messages and summaries of recorded activity to "
                                                        "DeepSeek's service (never video, pictures, names, passwords or the location); "
                                                        "send confirm_external: true")
        ai.update({key: value for key, value in changes.items() if key != "model" or value})
        block["ai"] = ai
        config["interactive"] = block
        if api_key and not re.fullmatch(r"[A-Za-z0-9_\-]{20,200}", api_key):
            raise HTTPException(status_code=400, detail="that does not look like an API key")
        try:
            service.site.replace(config, who, "guardian AI settings saved")
        except SiteConfigError as error:
            raise HTTPException(status_code=400, detail=str(error)) from None
        if api_key:
            runtime.secrets.set(PROVIDER_KEYS["deepseek"][1], api_key)
        if forget:
            runtime.secrets.delete(PROVIDER_KEYS["deepseek"][1])
        runtime.store.audit(who, "app_ai_settings", {"provider": ai["provider"], "key_saved": bool(api_key), "key_forgotten": bool(forget)})
        return get_ai_settings(who)

    # ---- temporary instructions and preferences ---------------------------------------------------------

    @app.get("/api/v1/app/expected-visits")
    def expected_visits(_: dict = Depends(device_auth)) -> list[dict[str, Any]]:
        return brain().expected_visits()

    @app.delete("/api/v1/app/expected-visits/{visit_id}")
    def cancel_visit(visit_id: str, device: dict = Depends(device_auth)) -> dict[str, Any]:
        try:
            return brain().cancel_visit(visit_id, actor(device))
        except KeyError:
            raise HTTPException(status_code=404, detail="unknown expected visit") from None

    @app.get("/api/v1/app/watches")
    def watches(_: dict = Depends(device_auth)) -> list[dict[str, Any]]:
        return ix().watches()

    @app.delete("/api/v1/app/watches/{watch_id}")
    def cancel_watch(watch_id: str, device: dict = Depends(device_auth)) -> dict[str, bool]:
        try:
            ix().cancel_watch(watch_id, actor(device))
        except KeyError:
            raise HTTPException(status_code=404, detail="unknown watch") from None
        return {"ok": True}

    @app.get("/api/v1/app/weekly-visits")
    def weekly_visits(_: dict = Depends(device_auth)) -> list[dict[str, Any]]:
        return ix().standing_visits()

    @app.delete("/api/v1/app/weekly-visits/{standing_id}")
    def delete_weekly_visit(standing_id: str, device: dict = Depends(device_auth)) -> dict[str, bool]:
        try:
            ix().delete_standing_visit(standing_id, actor(device))
        except KeyError:
            raise HTTPException(status_code=404, detail="unknown preference") from None
        return {"ok": True}

    @app.get("/api/v1/app/notes")
    def notes(_: dict = Depends(device_auth)) -> list[dict[str, Any]]:
        return ix().notes()

    @app.delete("/api/v1/app/notes/{note_id}")
    def delete_note(note_id: str, device: dict = Depends(device_auth)) -> dict[str, bool]:
        try:
            ix().delete_note(note_id, actor(device))
        except KeyError:
            raise HTTPException(status_code=404, detail="unknown note") from None
        return {"ok": True}

    @app.get("/api/v1/app/settings")
    def get_settings(device: dict = Depends(device_auth)) -> dict[str, Any]:
        instance = ix()
        return {"preferences": instance.preferences(), "sensitivity": runtime.settings.get("sensitivity"), "arm_mode": runtime.settings.get("arm_mode"),
                "push": {"provider": instance.push.provider, "content": instance.push.content}, "voice": device.get("voice") or VoiceBody().model_dump()}

    @app.put("/api/v1/app/settings")
    def put_settings(body: SettingsBody, device: dict = Depends(device_auth)) -> dict[str, Any]:
        changes = body.model_dump(exclude_unset=True)
        confirm = changes.pop("confirm", False)
        alert_changes = {key: changes.pop(key) for key in ("sensitivity", "arm_mode") if key in changes}
        if alert_changes and not confirm:
            raise HTTPException(status_code=428, detail="changing sensitivity or arm mode changes when alerts go out; send confirm: true")
        try:
            if changes:
                brain().update_preferences(changes, actor(device))
            if alert_changes:
                runtime.update_settings(alert_changes, actor(device))
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from None
        return get_settings(device)

    @app.get("/api/v1/app/memory")
    def memory(_: dict = Depends(device_auth)) -> dict[str, Any]:
        return ix().memory_overview()

    @app.delete("/api/v1/app/memory/{layer}")
    def forget(layer: Literal["conversation", "feedback", "routine", "expected_visits", "assessments", "watches", "weekly_visits",
                              "notes"],
               device: dict = Depends(device_auth)) -> dict[str, Any]:
        instance = ix()
        if layer == "watches":
            return {"watches": runtime.store.delete_brain_records("app_watch")}
        if layer == "weekly_visits":
            return {"weekly_visits": runtime.store.delete_brain_records("app_standing")}
        if layer == "notes":
            return {"notes": runtime.store.delete_brain_records("app_note")}
        if layer == "conversation":
            runtime.store.delete_brain_records("app_context")
        return brain().forget(layer, actor(device)) | {"by": instance.devices.public(device)["name"]}

    @app.get("/api/v1/app/household")
    def household(_: dict = Depends(device_auth)) -> dict[str, Any]:
        return ix().memory_overview()["verified_identity"] | {"enrollment": "Enroll on the hub's Setup screen, with the person's consent."}

    @app.delete("/api/v1/app/household/{member_id}")
    def withdraw(member_id: str, body: ConfirmBody, device: dict = Depends(device_auth)) -> dict[str, Any]:
        if not body.confirm:
            raise HTTPException(status_code=428, detail="withdrawing consent deletes the person's face templates; send confirm: true")
        try:
            removed = runtime.identity_member_removed(member_id, actor(device))
        except KeyError:
            raise HTTPException(status_code=404, detail="unknown household member") from None
        return {"member_id": member_id, "templates_deleted": removed.get("templates_deleted"), "events_scrubbed": removed.get("events_scrubbed")}
