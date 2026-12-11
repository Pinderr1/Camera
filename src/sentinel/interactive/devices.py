"""Phones paired with Sentinel for the Interactive Guardian app. Standard library only.

Pairing: the owner, signed in on the hub (dashboard, API token or the
`python -m sentinel.interactive pair` command), creates a one-time code that is
valid for a few minutes. The phone sends the code once and receives a device
token `<device_id>.<secret>`, shown only to that phone. Only a SHA-256 hash of
the secret is stored. Every request is checked against the stored device
record, so revoking a device (or pairing in another process) takes effect at
once. Failed code attempts are limited.

A paired phone acts for the owner on the app's routes only (/api/v1/app). It
cannot change cameras, rules, network or drone settings; the routes it can use
are listed in routes.py."""

from __future__ import annotations

import hashlib
import hmac
import secrets
import threading
import time
from collections import deque
from typing import Any

CODE_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"  # no 0/O, 1/I/L
MAX_FAILED_ATTEMPTS = 5  # per 10 minutes, across all codes
TOUCH_INTERVAL_MS = 60_000


class PairingError(ValueError):
    pass


def _hash(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _now() -> int:
    return int(time.time() * 1000)


class AppDevices:
    def __init__(self, store: Any, *, code_minutes: float = 10.0, max_devices: int = 10) -> None:
        self.store = store
        self.code_minutes = code_minutes
        self.max_devices = max_devices
        self._failures: deque[int] = deque()
        self._lock = threading.Lock()

    # ---- pairing -------------------------------------------------------------------

    def create_code(self, actor: str, now_ms: int | None = None) -> dict[str, Any]:
        now_ms = now_ms or _now()
        self.store.delete_brain_records("app_pairing", before_ms=now_ms - int(self.code_minutes * 60_000))
        code = "".join(secrets.choice(CODE_ALPHABET) for _ in range(8))
        expires = now_ms + int(self.code_minutes * 60_000)
        self.store.put_brain_record(f"pair_{_hash(code)}", "app_pairing", "", now_ms, {"expires_ms": expires, "by": actor})
        self.store.audit(actor, "app_pairing_code_created", {"expires_ms": expires})
        return {"code": f"{code[:4]}-{code[4:]}", "expires_ms": expires}

    def pair(self, code: str, name: str, platform: str, now_ms: int | None = None) -> dict[str, Any]:
        now_ms = now_ms or _now()
        normalized = "".join(ch for ch in str(code).upper() if ch.isalnum())
        with self._lock:
            while self._failures and now_ms - self._failures[0] > 600_000:
                self._failures.popleft()
            if len(self._failures) >= MAX_FAILED_ATTEMPTS:
                raise PairingError("too many failed pairing attempts; create a new code in 10 minutes")
            record_id = f"pair_{_hash(normalized)}"
            entry = self.store.get_brain_record(record_id) if len(normalized) == 8 else None
            if entry is None or entry["expires_ms"] < now_ms:
                self._failures.append(now_ms)
                raise PairingError("this pairing code is not valid or has expired")
            if len(self.list()) >= self.max_devices:
                raise PairingError(f"already {self.max_devices} paired devices; revoke one first")
            self.store.delete_brain_records("app_pairing", record_id=record_id)  # one use only
            device_id = f"app_{secrets.token_hex(6)}"
            secret = secrets.token_urlsafe(32)
            device = {"device_id": device_id, "name": str(name).strip()[:60] or "Phone", "platform": str(platform)[:20],
                      "token_hash": _hash(secret), "paired_ms": now_ms, "paired_by": entry.get("by", ""), "last_seen_ms": now_ms,
                      "push_token": "", "role": "owner"}
            self.store.put_brain_record(device_id, "app_device", "", now_ms, device)
        self.store.audit(entry.get("by", "owner"), "app_device_paired", {"device_id": device_id, "name": device["name"], "platform": device["platform"]})
        return {"device_id": device_id, "token": f"{device_id}.{secret}", "name": device["name"],
                "note": "Keep this token on the phone only (secure storage). Revoking the device makes it useless at once."}

    # ---- requests ------------------------------------------------------------------

    def authenticate(self, token: str, now_ms: int | None = None) -> dict[str, Any] | None:
        """The device record for a valid token, or None. Reads the stored record every time
        (revocation from any process applies immediately)."""
        device_id, _, secret = str(token or "").partition(".")
        if not device_id.startswith("app_") or not secret:
            return None
        device = self.store.get_brain_record(device_id)
        if device is None or not hmac.compare_digest(device.get("token_hash", ""), _hash(secret)):
            return None
        now_ms = now_ms or _now()
        if now_ms - device.get("last_seen_ms", 0) >= TOUCH_INTERVAL_MS:
            device = self.store.update_brain_record(device_id, "app_device", {"last_seen_ms": now_ms},
                                                    expected={"token_hash": device["token_hash"]})
        return device

    def list(self) -> list[dict[str, Any]]:
        return [self.public(device) for device in self.store.list_brain_records("app_device", limit=200)]

    @staticmethod
    def public(device: dict[str, Any]) -> dict[str, Any]:
        return {key: device.get(key) for key in ("device_id", "name", "platform", "paired_ms", "paired_by", "last_seen_ms", "role")} | {
            "push_enabled": bool(device.get("push_token"))}

    def revoke(self, device_id: str, actor: str) -> dict[str, Any]:
        device = self.store.get_brain_record(device_id)
        if device is None or not device_id.startswith("app_"):
            raise KeyError(device_id)
        self.store.delete_brain_records("app_device", record_id=device_id, strict=True)
        self.store.audit(actor, "app_device_revoked", {"device_id": device_id, "name": device.get("name", "")})
        return self.public(device)

    def set_push_token(self, device: dict[str, Any], push_token: str) -> None:
        self._update(device, {"push_token": str(push_token or "")[:200]})

    def set_voice(self, device: dict[str, Any], voice: dict[str, Any]) -> None:
        self._update(device, {"voice": voice})

    def _update(self, device: dict[str, Any], changes: dict[str, Any]) -> None:
        updated = self.store.update_brain_record(device["device_id"], "app_device", changes,
                                                expected={"token_hash": device.get("token_hash")})
        if updated is None:
            raise PairingError("this phone is no longer paired")
        device.update(updated)

    def clear_push_token(self, device_id: str, token: str) -> None:
        # A delayed rejection must not clear a newer token, or recreate a revoked phone.
        self.store.update_brain_record(device_id, "app_device", {"push_token": ""}, expected={"push_token": token})

    def push_targets(self) -> list[dict[str, Any]]:
        return [device for device in self.store.list_brain_records("app_device", limit=200) if device.get("push_token")]
