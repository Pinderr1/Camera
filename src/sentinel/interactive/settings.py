"""Settings for the Interactive Guardian (`interactive` in the site config): the
mobile app's pairing, sync, push and conversation. Off by default, and it needs
the Sentinel Brain (`brain.enabled`). While off, no route answers and nothing is
stored. Standard library only."""

from __future__ import annotations

from dataclasses import dataclass, field, fields
from typing import Any

PUSH_PROVIDERS = ("none", "expo")
PUSH_CONTENT = ("minimal", "summary")


@dataclass(frozen=True)
class InteractiveSettings:
    enabled: bool = False
    pairing_code_minutes: float = 10.0
    max_devices: int = 10
    outbox_days: float = 30.0  # how long sync items are kept for phones that were offline
    watch_max_hours: float = 24.0  # "let me know if ..." requests are temporary
    # Push through Expo's service (Apple/Google underneath) is off unless the owner turns it on:
    # it sends notification text off the hub. "minimal" sends no place, time or description.
    push: dict[str, Any] = field(default_factory=lambda: {"provider": "none", "content": "minimal"})
    # The conversation's language model (ai.py). Off ("none") until the owner chooses DeepSeek: turning it on
    # sends the owner's messages and summaries of recorded activity (never video, pictures or names) to it.
    ai: dict[str, Any] = field(default_factory=lambda: {"provider": "none"})

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "InteractiveSettings":
        data = dict(data or {})
        known = {item.name for item in fields(cls)}
        values = {key: value for key, value in data.items() if key in known}
        if "push" in values:
            values["push"] = {"provider": "none", "content": "minimal"} | dict(values["push"])
        if "ai" in values:
            values["ai"] = {"provider": "none"} | dict(values["ai"] or {})
        return cls(**values)


def validate_interactive(config: dict[str, Any], errors: list[str]) -> None:
    block = config.get("interactive")
    if block is None:
        return
    if not isinstance(block, dict):
        errors.append("interactive must be an object")
        return
    known = {item.name for item in fields(InteractiveSettings)}
    for key in block:
        if key not in known:
            errors.append(f"interactive.{key} is not a known setting")
    if "enabled" in block and not isinstance(block["enabled"], bool):
        errors.append("interactive.enabled must be true or false")
    if block.get("enabled") and not (config.get("brain") or {}).get("enabled"):
        errors.append("interactive.enabled needs brain.enabled: the conversation, questions and memory come from the Sentinel Brain")
    for key, low, high in (("pairing_code_minutes", 1, 60), ("max_devices", 1, 50), ("outbox_days", 1, 365), ("watch_max_hours", 1, 72)):
        if key in block:
            value = block[key]
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not low <= value <= high:
                errors.append(f"interactive.{key} must be a number from {low} to {high}")
    if "ai" in block:
        from .ai import validate_ai

        validate_ai(block["ai"], errors)
    push = block.get("push", {})
    if not isinstance(push, dict):
        errors.append("interactive.push must be an object")
        return
    for key in push:
        if key not in ("provider", "content"):
            errors.append(f"interactive.push.{key} is not a known setting")
    if push.get("provider", "none") not in PUSH_PROVIDERS:
        errors.append(f"interactive.push.provider must be one of {list(PUSH_PROVIDERS)}")
    if push.get("content", "minimal") not in PUSH_CONTENT:
        errors.append(f"interactive.push.content must be one of {list(PUSH_CONTENT)}")
