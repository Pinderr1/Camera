"""Settings for the Sentinel Brain (`brain` in the site config). Off by default:
while `brain.enabled` is false nothing subscribes, nothing is stored, and V1
behaviour is unchanged. Standard library only."""

from __future__ import annotations

from dataclasses import dataclass, field, fields
from typing import Any

DEFAULT_RETENTION_DAYS = {"assessment": 90, "question": 90, "message": 90, "feedback": 365, "expected_visit": 30, "memory_update": 90}


@dataclass(frozen=True)
class BrainSettings:
    enabled: bool = False
    # Routine memory: older days count half as much after this many days, so baselines follow
    # seasons and changed household routines without retraining anything.
    routine_half_life_days: float = 28.0
    routine_min_days: int = 7  # weighted days observed (per weekday/weekend) before anything is called common or rare
    rare_rate: float = 0.05  # activity at this hour on at most this share of observed days is "rare"
    common_rate: float = 0.2  # ... on at least this share is "common"; in between is "occasional"
    routine_max_keys: int = 1000  # zone/category baselines kept (bounded memory)
    short_term_minutes: float = 30.0
    short_term_max: int = 2000
    queue_size: int = 2000  # bus messages waiting for the brain worker; overflow is counted and reported, never blocks cameras
    presence_max_age_s: float = 600.0  # a phone presence report older than this is no longer evidence
    expected_visit_max_hours: float = 24.0  # expected visits are temporary by design
    encrypt_text: bool = True  # owner-written text (replies, notes) is encrypted at rest (DPAPI on Windows)
    retention_days: dict[str, float] = field(default_factory=lambda: dict(DEFAULT_RETENTION_DAYS))

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "BrainSettings":
        data = dict(data or {})
        known = {item.name for item in fields(cls)}
        values = {key: value for key, value in data.items() if key in known}
        if "retention_days" in values:
            values["retention_days"] = DEFAULT_RETENTION_DAYS | dict(values["retention_days"])
        return cls(**values)


def validate_brain(config: dict[str, Any], errors: list[str]) -> None:
    brain = config.get("brain")
    if brain is None:
        return
    if not isinstance(brain, dict):
        errors.append("brain must be an object")
        return
    known = {item.name for item in fields(BrainSettings)}
    for key in brain:
        if key not in known:
            errors.append(f"brain.{key} is not a known setting")
    if "enabled" in brain and not isinstance(brain["enabled"], bool):
        errors.append("brain.enabled must be true or false")
    if "encrypt_text" in brain and not isinstance(brain["encrypt_text"], bool):
        errors.append("brain.encrypt_text must be true or false")
    for key, low, high in (("routine_half_life_days", 1, 3650), ("routine_min_days", 1, 365), ("rare_rate", 0, 0.5), ("common_rate", 0.01, 1),
                           ("routine_max_keys", 10, 100_000), ("short_term_minutes", 1, 1440), ("short_term_max", 10, 100_000),
                           ("queue_size", 10, 100_000), ("presence_max_age_s", 10, 86_400), ("expected_visit_max_hours", 1, 72)):
        if key in brain:
            value = brain[key]
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not low <= value <= high:
                errors.append(f"brain.{key} must be a number from {low} to {high}")
    if isinstance(brain.get("rare_rate"), (int, float)) and isinstance(brain.get("common_rate"), (int, float)) and brain["rare_rate"] >= brain["common_rate"]:
        errors.append("brain.rare_rate must be lower than brain.common_rate")
    retention = brain.get("retention_days", {})
    if not isinstance(retention, dict):
        errors.append("brain.retention_days must be an object")
    else:
        for key, value in retention.items():
            if key not in DEFAULT_RETENTION_DAYS:
                errors.append(f"brain.retention_days.{key} must be one of {sorted(DEFAULT_RETENTION_DAYS)}")
            elif isinstance(value, bool) or not isinstance(value, (int, float)) or not 1 <= value <= 3650:
                errors.append(f"brain.retention_days.{key} must be a number of days from 1 to 3650")
