"""Owner interaction preferences and Guardian personalities. Standard library only.

Personalities change how often the brain asks questions; they never change what
is detected or whether an alert goes out (alert sensitivity stays the existing
`sensitivity` setting, /api/v1/settings). Delivery fields (`notification_frequency`,
`language`, `interaction_style`) are stored for the Phase 2 app; today only English
text is generated."""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field, fields
from datetime import datetime, timedelta
from typing import Any

PERSONALITIES: dict[str, dict[str, Any]] = {
    "quiet_security": {"label": "Quiet Security", "questions_per_day": 1, "ask_about": ("urgent_review",),
                       "description": "Minimal interruptions: questions only about urgent incidents."},
    "standard_guardian": {"label": "Standard Guardian", "questions_per_day": 3, "ask_about": ("urgent_review", "needs_attention"),
                          "description": "Important alerts and occasional questions about visits that need attention."},
    "companion_guardian": {"label": "Companion Guardian", "questions_per_day": 8, "ask_about": ("urgent_review", "needs_attention", "unusual"),
                           "description": "More conversational: also asks about unusual (but not concerning) visits to learn what is normal."},
}
STYLES = ("brief", "detailed")
FREQUENCIES = ("immediate", "summary")
LANGUAGES = ("en",)  # generated text; other languages need translated templates
_CLOCK = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


@dataclass
class Preferences:
    personality: str = "standard_guardian"
    questions_per_day: int | None = None  # None: the personality's default
    quiet_hours: dict[str, str] | None = field(default_factory=lambda: {"start": "22:00", "end": "07:00"})
    language: str = "en"
    interaction_style: str = "brief"
    notification_frequency: str = "immediate"
    remember_conversations: bool = True

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "Preferences":
        data = data or {}
        return cls(**{item.name: data[item.name] for item in fields(cls) if item.name in data})

    def as_dict(self) -> dict[str, Any]:
        return asdict(self) | {"personality_label": PERSONALITIES[self.personality]["label"],
                               "effective_questions_per_day": self.question_budget(), "asks_about": list(self.asks_about())}

    def question_budget(self) -> int:
        return PERSONALITIES[self.personality]["questions_per_day"] if self.questions_per_day is None else self.questions_per_day

    def asks_about(self) -> tuple[str, ...]:
        return PERSONALITIES[self.personality]["ask_about"]

    def in_quiet_hours(self, ms: int) -> bool:
        if not self.quiet_hours:
            return False
        now = datetime.fromtimestamp(ms / 1000).strftime("%H:%M")
        start, end = self.quiet_hours["start"], self.quiet_hours["end"]
        return start <= now < end if start <= end else now >= start or now < end

    def quiet_hours_end_ms(self, ms: int) -> int:
        """When a question created during quiet hours may be delivered."""
        moment = datetime.fromtimestamp(ms / 1000)
        hour, minute = (int(part) for part in self.quiet_hours["end"].split(":"))
        end = moment.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if end <= moment:
            end += timedelta(days=1)
        return int(end.timestamp() * 1000)


def validate_preferences(changes: dict[str, Any]) -> None:
    known = {item.name for item in fields(Preferences)}
    for key, value in changes.items():
        if key not in known:
            raise ValueError(f"unknown preference {key}")
        if key == "personality" and value not in PERSONALITIES:
            raise ValueError(f"personality must be one of {list(PERSONALITIES)}")
        if key == "questions_per_day" and value is not None and (isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 20):
            raise ValueError("questions_per_day must be from 0 to 20, or null for the personality's default")
        if key == "quiet_hours" and value is not None and (not isinstance(value, dict) or set(value) != {"start", "end"}
                                                          or not all(isinstance(v, str) and _CLOCK.match(v) for v in value.values())):
            raise ValueError("quiet_hours must be {\"start\": \"HH:MM\", \"end\": \"HH:MM\"} or null")
        if key == "language" and value not in LANGUAGES:
            raise ValueError(f"language must be one of {list(LANGUAGES)} (generated text is English only so far)")
        if key == "interaction_style" and value not in STYLES:
            raise ValueError(f"interaction_style must be one of {list(STYLES)}")
        if key == "notification_frequency" and value not in FREQUENCIES:
            raise ValueError(f"notification_frequency must be one of {list(FREQUENCIES)}")
        if key == "remember_conversations" and not isinstance(value, bool):
            raise ValueError("remember_conversations must be true or false")
