"""HTTP routes for the Sentinel Brain, under /api/v1/brain: the backend contract the
Phase 2 app uses for incidents, questions, replies, expected visits, feedback,
conversation history, preferences and paired phones. Same authentication as the
rest of the API; presence reports are also signed by the paired phone.

While `brain.enabled` is false every route except the status answers 409."""

from __future__ import annotations

from typing import Any, Literal

from fastapi import Depends, FastAPI, Header, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from .contracts import CLASSIFICATIONS
from .expectations import CATEGORIES
from .memory import LAYERS
from .presence import PresenceError


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")  # e.g. no way to slip "trusted" or "enroll" into an expected visit


class AnswerBody(Strict):
    reply_id: str | None = Field(default=None, max_length=40)
    text: str = Field(default="", max_length=1000)


class MessageBody(Strict):
    text: str = Field(min_length=1, max_length=1000)
    incident_id: str = Field(default="", max_length=80)


class VisitBody(Strict):
    start_ms: int
    end_ms: int
    people: int | None = Field(default=None, ge=1, le=50)
    categories: list[Literal[CATEGORIES]] = Field(default_factory=lambda: ["person"], min_length=1)  # type: ignore[valid-type]
    zone_ids: list[str] = Field(default_factory=list, max_length=50)
    note: str = Field(default="", max_length=300)


class FeedbackBody(Strict):
    label: Literal["expected_activity", "false_alarm", "real_concern", "unclear", "not_expected", "wrong_classification"]
    corrected_classification: Literal[tuple(CLASSIFICATIONS)] | None = None  # type: ignore[valid-type]
    note: str = Field(default="", max_length=500)


class PreferencesBody(Strict):
    personality: Literal["quiet_security", "standard_guardian", "companion_guardian"] | None = None
    questions_per_day: int | None = Field(default=None, ge=0, le=20)
    quiet_hours: dict[str, str] | None = None
    language: str | None = None
    interaction_style: Literal["brief", "detailed"] | None = None
    notification_frequency: Literal["immediate", "summary"] | None = None
    remember_conversations: bool | None = None


class DeviceBody(Strict):
    label: str = Field(min_length=1, max_length=60)
    member_id: str = Field(default="", max_length=80)


class PresenceBody(Strict):
    device_id: str = Field(max_length=40)
    sent_ms: int
    state: Literal["home", "away"]


def add_routes(app: FastAPI, service: Any, require_auth: Any) -> None:
    runtime = service.runtime

    def brain() -> Any:
        if runtime.brain is None:
            raise HTTPException(status_code=409, detail="the Sentinel Brain is off (brain.enabled in the site config)")
        return runtime.brain

    def not_found(error: KeyError) -> HTTPException:
        return HTTPException(status_code=404, detail=f"not found: {error.args[0] if error.args else ''}")

    @app.get("/api/v1/brain")
    def brain_status(_: str = Depends(require_auth)) -> dict[str, Any]:
        return runtime.brain.status() if runtime.brain is not None else {"enabled": False}

    @app.get("/api/v1/brain/assessments")
    def assessments(since_ms: int | None = None, until_ms: int | None = None, classification: str | None = None, zone_id: str | None = None,
                    q: str | None = None, limit: int = 50, _: str = Depends(require_auth)) -> list[dict[str, Any]]:
        return brain().assessments(since_ms=since_ms, until_ms=until_ms, classification=classification, zone_id=zone_id, text=q,
                                   limit=max(1, min(limit, 500)))

    @app.get("/api/v1/brain/incidents/{incident_id}")
    def recall(incident_id: str, _: str = Depends(require_auth)) -> dict[str, Any]:
        try:
            return brain().recall(incident_id)
        except KeyError as error:
            raise not_found(error) from error

    @app.get("/api/v1/brain/incidents/{incident_id}/context")
    def context(incident_id: str, _: str = Depends(require_auth)) -> dict[str, Any]:
        try:
            return brain().context(incident_id)
        except KeyError as error:
            raise not_found(error) from error

    @app.post("/api/v1/brain/incidents/{incident_id}/feedback")
    def feedback(incident_id: str, body: FeedbackBody, actor: str = Depends(require_auth)) -> dict[str, Any]:
        try:
            return brain().add_feedback(incident_id, body.label, actor, corrected_classification=body.corrected_classification, note=body.note)
        except KeyError as error:
            raise not_found(error) from error
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error

    @app.get("/api/v1/brain/questions")
    def questions(status: Literal["open", "answered", "expired"] | None = None, _: str = Depends(require_auth)) -> list[dict[str, Any]]:
        return brain().questions(status)

    @app.post("/api/v1/brain/questions/{question_id}/answer")
    def answer(question_id: str, body: AnswerBody, actor: str = Depends(require_auth)) -> dict[str, Any]:
        if body.reply_id is None and not body.text.strip():
            raise HTTPException(status_code=400, detail="give reply_id (a quick reply) or text")
        try:
            return brain().answer(question_id, actor, reply_id=body.reply_id, text=body.text)
        except KeyError as error:
            raise not_found(error) from error
        except ValueError as error:
            raise HTTPException(status_code=409, detail=str(error)) from error

    @app.post("/api/v1/brain/messages")
    def message(body: MessageBody, actor: str = Depends(require_auth)) -> dict[str, Any]:
        try:
            return brain().owner_message(body.text, actor, incident_id=body.incident_id)
        except KeyError as error:
            raise not_found(error) from error
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error

    @app.get("/api/v1/brain/conversation")
    def conversation(incident_id: str | None = None, limit: int = 100, _: str = Depends(require_auth)) -> list[dict[str, Any]]:
        return brain().conversation(incident_id, max(1, min(limit, 500)))

    @app.get("/api/v1/brain/expected-visits")
    def expected(include_past: bool = False, _: str = Depends(require_auth)) -> list[dict[str, Any]]:
        return brain().expected_visits(include_past)

    @app.post("/api/v1/brain/expected-visits")
    def declare(body: VisitBody, actor: str = Depends(require_auth)) -> dict[str, Any]:
        try:
            return brain().declare_visit(body.model_dump(), actor)
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error

    @app.delete("/api/v1/brain/expected-visits/{visit_id}")
    def cancel(visit_id: str, actor: str = Depends(require_auth)) -> dict[str, Any]:
        try:
            return brain().cancel_visit(visit_id, actor)
        except KeyError as error:
            raise not_found(error) from error

    @app.get("/api/v1/brain/routine")
    def routine(_: str = Depends(require_auth)) -> dict[str, Any]:
        return brain().routine_view()

    @app.get("/api/v1/brain/preferences")
    def preferences(_: str = Depends(require_auth)) -> dict[str, Any]:
        return brain().preferences.as_dict()

    @app.put("/api/v1/brain/preferences")
    def update_preferences(body: PreferencesBody, actor: str = Depends(require_auth)) -> dict[str, Any]:
        changes = body.model_dump(exclude_unset=True)
        try:
            return brain().update_preferences(changes, actor)
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error

    @app.get("/api/v1/brain/devices")
    def devices(_: str = Depends(require_auth)) -> list[dict[str, Any]]:
        return brain().devices()

    @app.post("/api/v1/brain/devices")
    def pair(body: DeviceBody, actor: str = Depends(require_auth)) -> dict[str, Any]:
        try:
            return brain().pair_device(body.label, body.member_id, actor)
        except KeyError as error:
            raise HTTPException(status_code=400, detail="member_id must be an enrolled household member (or empty)") from error

    @app.delete("/api/v1/brain/devices/{device_id}")
    def revoke(device_id: str, actor: str = Depends(require_auth)) -> dict[str, Any]:
        try:
            return brain().revoke_device(device_id, actor)
        except KeyError as error:
            raise not_found(error) from error

    @app.post("/api/v1/brain/presence")
    def presence(body: PresenceBody, x_sentinel_signature: str = Header(default=""), _: str = Depends(require_auth)) -> dict[str, Any]:
        try:
            return brain().presence_report(body.device_id, body.sent_ms, body.state, x_sentinel_signature)
        except PresenceError as error:
            raise HTTPException(status_code=403, detail=str(error)) from error

    @app.delete("/api/v1/brain/memory/{layer}")
    def forget(layer: Literal[LAYERS + ("all",)], actor: str = Depends(require_auth)) -> dict[str, Any]:  # type: ignore[valid-type]
        return brain().forget(layer, actor)
