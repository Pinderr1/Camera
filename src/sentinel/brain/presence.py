"""Paired household phones that report whether they are home. Standard library only.

A phone is paired by an authenticated owner action, which creates a device id and
a secret shown once. The secret lives in the credential store (DPAPI on Windows),
never in the brain records or the API. Each report is signed:

    signature = HMAC-SHA256(secret, f"{device_id}|{sent_ms}|{state}")  (hex)

Reports must be fresh (`MAX_CLOCK_SKEW_MS`) and newer than the last accepted one
(replay protection). Sentinel never scans Bluetooth or Wi-Fi and never collects
MAC addresses: presence is only what a paired phone reports about itself.
Revoking a device deletes its secret and its presence at once."""

from __future__ import annotations

import hashlib
import hmac
import secrets
from typing import Any, Callable

MAX_CLOCK_SKEW_MS = 120_000
STATES = ("home", "away")


def sign(secret: str, device_id: str, sent_ms: int, state: str) -> str:
    return hmac.new(secret.encode(), f"{device_id}|{int(sent_ms)}|{state}".encode(), hashlib.sha256).hexdigest()


class PresenceError(ValueError):
    pass


class PresenceRegistry:
    def __init__(self, get_secret: Callable[[str], str | None], set_secret: Callable[[str, str], None], delete_secret: Callable[[str], None],
                 devices: list[dict[str, Any]] | None = None) -> None:
        self._get, self._set, self._delete = get_secret, set_secret, delete_secret
        self.devices: dict[str, dict[str, Any]] = {device["device_id"]: device for device in devices or []}
        self.reports: dict[str, dict[str, Any]] = {}  # device_id -> {state, sent_ms, received_ms, changed_ms}

    @staticmethod
    def secret_name(device_id: str) -> str:
        return f"brain_device_{device_id}"

    def pair(self, label: str, member_id: str, actor: str, now_ms: int) -> tuple[dict[str, Any], str]:
        device_id = f"dev_{secrets.token_hex(6)}"
        secret = secrets.token_urlsafe(32)
        self._set(self.secret_name(device_id), secret)
        device = {"device_id": device_id, "label": label.strip()[:60], "member_id": member_id, "paired_ms": now_ms, "paired_by": actor}
        self.devices[device_id] = device
        return device, secret

    def revoke(self, device_id: str) -> dict[str, Any]:
        device = self.devices.pop(device_id, None)
        if device is None:
            raise KeyError(device_id)
        self._delete(self.secret_name(device_id))
        self.reports.pop(device_id, None)
        return device

    def report(self, device_id: str, sent_ms: int, state: str, signature: str, now_ms: int) -> dict[str, Any]:
        """Verify and accept a presence report. Raises PresenceError with a reason that
        does not reveal whether the device exists."""
        if state not in STATES:
            raise PresenceError(f"state must be one of {list(STATES)}")
        secret = self._get(self.secret_name(device_id)) if device_id in self.devices else None
        expected = sign(secret or "-", device_id, sent_ms, state)
        if secret is None or not hmac.compare_digest(expected, signature or ""):
            raise PresenceError("signature not valid")
        if abs(now_ms - int(sent_ms)) > MAX_CLOCK_SKEW_MS:
            raise PresenceError("report too old or clock out of step")
        previous = self.reports.get(device_id)
        if previous and int(sent_ms) <= previous["sent_ms"]:
            raise PresenceError("report already seen")
        changed = previous["changed_ms"] if previous and previous["state"] == state else int(sent_ms)
        self.reports[device_id] = {"state": state, "sent_ms": int(sent_ms), "received_ms": now_ms, "changed_ms": changed}
        return {"device_id": device_id, "state": state, "changed": changed == int(sent_ms)}

    def current(self, now_ms: int, max_age_s: float) -> list[dict[str, Any]]:
        rows = []
        for device_id, report in self.reports.items():
            device = self.devices.get(device_id)
            if device is None:
                continue
            rows.append({"device_id": device_id, "member_id": device.get("member_id", ""), "state": report["state"],
                         "changed_ms": report["changed_ms"], "age_s": round((now_ms - report["received_ms"]) / 1000, 1),
                         "fresh": now_ms - report["received_ms"] <= max_age_s * 1000})
        return rows

    def forget_member(self, member_id: str) -> list[str]:
        """Consent withdrawn for a member: their phones stop counting as their evidence."""
        changed = []
        for device in self.devices.values():
            if device.get("member_id") == member_id:
                device["member_id"] = ""
                changed.append(device["device_id"])
        return changed
