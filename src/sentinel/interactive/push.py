"""Push notifications to paired phones through Expo's push service (which hands
them to Apple and Google). Standard library only (urllib).

Off unless `interactive.push.provider` is "expo": push sends notification text
to services outside the hub. With `content: "minimal"` (the default) the text
says only that Sentinel has a question or an alert, with no place, time,
description, picture or name; the phone fetches the details from the hub
itself. Pictures are never pushed. A failed push never affects monitoring: the
item stays in the outbox and the app shows it at its next sync."""

from __future__ import annotations

import json
import logging
import urllib.request
from typing import Any, Callable

log = logging.getLogger("sentinel.interactive.push")
EXPO_URL = "https://exp.host/--/api/v2/push/send"
CATEGORIES = {"question": "guardian_question", "alert": "guardian_alert", "watch": "guardian_watch"}
MINIMAL = {"question": ("Sentinel has a question", "Open the app to answer."),
           "alert": ("Sentinel alert", "Open the app to see what was observed."),
           "watch": ("Sentinel update", "Something you asked about was seen. Open the app for details.")}


def expo_send(messages: list[dict[str, Any]], timeout: float = 10.0) -> list[dict[str, Any]]:
    request = urllib.request.Request(EXPO_URL, data=json.dumps(messages).encode(), method="POST",
                                     headers={"Content-Type": "application/json", "Accept": "application/json"})
    with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310 (fixed https URL)
        return json.loads(response.read().decode() or "{}").get("data", [])


def build_message(push_token: str, kind: str, item: dict[str, Any], content: str) -> dict[str, Any]:
    payload = item["payload"]
    title, body = MINIMAL[kind]
    if content == "summary":
        title = {"question": "Sentinel asks", "alert": f"Sentinel {payload.get('severity', '')} alert".replace("  ", " "),
                 "watch": "Sentinel update"}[kind]
        body = str(payload.get("text") or payload.get("title") or body)[:180]
    return {"to": push_token, "title": title, "body": body, "sound": "default", "categoryId": CATEGORIES[kind],
            "priority": "high" if kind == "alert" and payload.get("severity") == "high" else "default",
            # Only references: the app reads the details from the hub over its own authenticated connection.
            "data": {"seq": item["seq"], "kind": kind, "incident_id": payload.get("incident_id", ""), "question_id": payload.get("question_id", "")}}


class PushSender:
    def __init__(self, settings: dict[str, Any], send: Callable[[list[dict[str, Any]]], list[dict[str, Any]]] | None = None) -> None:
        self.provider = settings.get("provider", "none")
        self.content = settings.get("content", "minimal")
        self.send = send or expo_send
        self.sent = self.failed = 0
        self.last_error = ""

    @property
    def enabled(self) -> bool:
        return self.provider == "expo"

    def push(self, devices: list[dict[str, Any]], kind: str, item: dict[str, Any]) -> int:
        if not self.enabled or kind not in CATEGORIES:
            return 0
        messages = [build_message(device["push_token"], kind, item, self.content) for device in devices
                    if str(device.get("push_token", "")).startswith(("ExponentPushToken[", "ExpoPushToken["))]
        if not messages:
            return 0
        try:
            self.send(messages)
        except Exception as error:  # network down, Expo unavailable: the outbox still has the item
            self.failed += 1
            self.last_error = str(error)[:200]
            log.warning("push not delivered (%s); the app shows it at its next sync", self.last_error)
            return 0
        self.sent += len(messages)
        return len(messages)
