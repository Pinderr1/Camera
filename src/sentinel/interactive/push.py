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
import threading
import time
import urllib.error
import urllib.request
from typing import Any, Callable

log = logging.getLogger("sentinel.interactive.push")
EXPO_URL = "https://exp.host/--/api/v2/push/send"
EXPO_RECEIPTS_URL = "https://exp.host/--/api/v2/push/getReceipts"
CATEGORIES = {"question": "guardian_question", "alert": "guardian_alert", "watch": "guardian_watch"}
MINIMAL = {"question": ("Sentinel has a question", "Open the app to answer."),
           "alert": ("Sentinel alert", "Open the app to see what was observed."),
           "watch": ("Sentinel update", "Something you asked about was seen. Open the app for details.")}


def expo_send(messages: list[dict[str, Any]], timeout: float = 10.0) -> list[dict[str, Any]]:
    request = urllib.request.Request(EXPO_URL, data=json.dumps(messages).encode(), method="POST",
                                     headers={"Content-Type": "application/json", "Accept": "application/json"})
    with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310 (fixed https URL)
        return json.loads(response.read().decode() or "{}").get("data", [])


def expo_receipts(ids: list[str]) -> dict[str, Any]:
    request = urllib.request.Request(EXPO_RECEIPTS_URL, data=json.dumps({"ids": ids}).encode(), method="POST",
                                     headers={"Content-Type": "application/json", "Accept": "application/json"})
    with urllib.request.urlopen(request, timeout=10) as response:  # fixed https URL
        data = json.loads(response.read().decode() or "{}")
    if not isinstance(data.get("data"), dict):
        raise ValueError("invalid push receipt response")
    return data["data"]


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
    def __init__(self, settings: dict[str, Any], send: Callable[[list[dict[str, Any]]], list[dict[str, Any]]] | None = None,
                 *, store=None, clear_token=None, allowed=None, stopping=None, receipts=None) -> None:
        self.provider = settings.get("provider", "none")
        self.content = settings.get("content", "minimal")
        self.send = send or expo_send
        self.receipts = receipts if receipts is not None else (expo_receipts if send is None else None)
        self.store = store
        self.clear_token = clear_token or (lambda device_id, token: None)
        self.allowed = allowed or (lambda: True)
        self.stopping = stopping or threading.Event()
        self.sent = self.failed = self.submitted = self.provider_received = 0
        self.last_error = ""
        self.last_problem_ms = 0
        self._pending = {row["ticket_id"]: row for row in (store.list_brain_records("app_push_receipt", limit=2000) if store else [])}

    @property
    def enabled(self) -> bool:
        return self.provider == "expo"

    def push(self, devices: list[dict[str, Any]], kind: str, item: dict[str, Any]) -> int:
        """Return provider-accepted tickets, never a claim of delivery to a phone.
        Retry only transient failures, with a bounded, cancellation-aware backoff."""
        if not self.enabled or kind not in CATEGORIES or not self.allowed():
            return 0
        pending = [device for device in devices if str(device.get("push_token", "")).startswith(("ExponentPushToken[", "ExpoPushToken["))]
        accepted = 0
        for attempt in range(3):
            if not pending or not self.allowed() or self.stopping.is_set():
                break
            messages = [build_message(device["push_token"], kind, item, self.content) for device in pending]
            self.submitted += len(messages)
            try:
                tickets = self.send(messages)
            except Exception as error:
                retryable = isinstance(error, OSError) and (not isinstance(error, urllib.error.HTTPError) or error.code == 429 or error.code >= 500)
                self._problem("push submission unavailable" if retryable else "push submission rejected")
                if not retryable or attempt == 2:
                    self.failed += len(pending)
                    break
            else:
                if self.stopping.is_set():
                    break
                if not isinstance(tickets, list) or len(tickets) != len(pending):
                    self.failed += len(pending)
                    self._problem("invalid push ticket response; delivery is unconfirmed")
                    break  # acceptance is unknown: do not duplicate the batch
                retry = []
                for device, ticket in zip(pending, tickets):
                    if isinstance(ticket, dict) and ticket.get("status") == "ok" and isinstance(ticket.get("id"), str) and ticket["id"]:
                        accepted += 1
                        self.sent += 1
                        self._remember(ticket["id"], device)
                    else:
                        code = (ticket.get("details") or {}).get("error") if isinstance(ticket, dict) and isinstance(ticket.get("details", {}), dict) else None
                        self._problem("push token is no longer registered" if code == "DeviceNotRegistered" else "push ticket rejected or malformed")
                        if code == "DeviceNotRegistered":
                            self.clear_token(device.get("device_id", ""), device["push_token"])
                        if code == "MessageRateExceeded" and attempt < 2:
                            retry.append(device)
                        else:
                            self.failed += 1
                pending = retry
            if pending and attempt < 2 and self.stopping.wait(0.5 * 2**attempt):
                break
        return accepted

    def _problem(self, text: str) -> None:
        # Provider errors may contain push tokens; only fixed descriptions enter logs/health.
        self.last_error = text
        self.last_problem_ms = int(time.time() * 1000)
        log.warning("%s; push delivery remains unconfirmed", text)

    def _remember(self, ticket_id: str, device: dict[str, Any]) -> None:
        if self.stopping.is_set():
            return
        row = {"ticket_id": ticket_id, "device_id": device.get("device_id", ""), "push_token": device["push_token"],
               "created_ms": int(time.time() * 1000)}
        self._pending[ticket_id] = row
        if self.store:
            self.store.put_brain_record(f"push_{ticket_id}", "app_push_receipt", "", row["created_ms"], row)

    def poll_receipts(self, now_ms: int) -> None:
        """Receipts confirm handoff to Apple/Google, not display on the phone.
        Poll after 15 minutes; missing receipts remain unconfirmed and expire at 24 h."""
        if not self.enabled or not self.allowed() or self.stopping.is_set() or self.receipts is None:
            return
        due = {key: row for key, row in self._pending.items() if now_ms - row["created_ms"] >= 900_000}
        for key, row in list(due.items()):
            if now_ms - row["created_ms"] >= 86_400_000:
                self.failed += 1
                self._problem("push receipt expired; delivery is unconfirmed")
                self._pending.pop(key, None)
                due.pop(key, None)
                if self.store:
                    self.store.delete_brain_records("app_push_receipt", record_id=f"push_{key}")
        if not due:
            return
        try:
            receipts = self.receipts(list(due)[:1000])
            if not isinstance(receipts, dict):
                raise ValueError("invalid receipt response")
        except Exception:
            self._problem("push receipts unavailable; delivery is unconfirmed")
            return
        for key, row in list(due.items())[:1000]:
            if self.stopping.is_set():
                return
            receipt = receipts.get(key)
            if not isinstance(receipt, dict) or receipt.get("status") not in ("ok", "error"):
                self._problem("push receipt missing; delivery is unconfirmed")
                if now_ms - row["created_ms"] < 86_400_000:
                    continue
                self.failed += 1
            elif receipt["status"] == "ok":
                self.provider_received += 1
            else:
                self.failed += 1
                self._problem("push provider rejected delivery")
                if isinstance(receipt.get("details"), dict) and receipt["details"].get("error") == "DeviceNotRegistered":
                    self.clear_token(row["device_id"], row["push_token"])
            self._pending.pop(key, None)
            if self.store:
                self.store.delete_brain_records("app_push_receipt", record_id=f"push_{key}")
