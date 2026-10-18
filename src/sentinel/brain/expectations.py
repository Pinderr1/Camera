"""Expected visits: temporary context the owner gives ("two friends are coming over
tonight", or "yes, expected" to a question). Standard library only.

An expected visit is a time window, an optional number of people, categories and a
place scope. It never names or describes anyone, and it never enrolls anyone or
grants lasting trust: it expires (at most `expected_visit_max_hours`), and lasting
household membership exists only through consented enrollment (identity/).
Restricted areas are outside every expected visit unless the owner lists them
explicitly. Expected visits change only the brain's advisory assessment; alerts are
still decided by the alert policy."""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from typing import Any

PROPERTY_ZONE_TYPES = {"driveway", "entrance", "yard", "perimeter", "general"}  # restricted only when listed by zone id
CATEGORIES = ("person", "vehicle", "bicycle")


@dataclass
class ExpectedVisit:
    visit_id: str
    created_ms: int
    created_by: str
    start_ms: int
    end_ms: int
    people: int | None = None  # None: any number
    categories: list[str] = field(default_factory=lambda: ["person"])
    zone_ids: list[str] = field(default_factory=list)  # empty: every property zone except restricted ones
    subject_ids: list[str] = field(default_factory=list)  # set only when it comes from a reply about a visit already in view
    incident_id: str = ""
    source: str = "owner_declaration"  # owner_declaration | question_reply
    note: str = ""
    cancelled_ms: int | None = None

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)

    def active(self, ms: int) -> bool:
        return self.cancelled_ms is None and self.start_ms <= ms <= self.end_ms

    def covers_zone(self, zone_id: str, zone_type: str) -> bool:
        if self.zone_ids:
            return zone_id in self.zone_ids
        return zone_type in PROPERTY_ZONE_TYPES


def validate_visit(visit: ExpectedVisit, now_ms: int, max_hours: float, known_zones: set[str]) -> None:
    if visit.end_ms <= visit.start_ms:
        raise ValueError("an expected visit must end after it starts")
    if visit.end_ms - visit.start_ms > max_hours * 3_600_000:
        raise ValueError(f"an expected visit can last at most {max_hours:g} hours; Sentinel does not keep lasting exceptions")
    if visit.end_ms < now_ms:
        raise ValueError("this expected visit has already ended")
    if visit.start_ms > now_ms + 7 * 86_400_000:
        raise ValueError("expected visits can be declared at most 7 days ahead")
    if visit.people is not None and not 1 <= visit.people <= 50:
        raise ValueError("people must be from 1 to 50")
    if not visit.categories or any(category not in CATEGORIES for category in visit.categories):
        raise ValueError(f"categories must be from {list(CATEGORIES)}")
    unknown = [zone_id for zone_id in visit.zone_ids if zone_id not in known_zones]
    if unknown:
        raise ValueError(f"unknown zones: {unknown}")


NUMBERS = {"a": 1, "an": 1, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
           "couple": 2, "a couple": 2, "a few": 3}
PEOPLE_WORDS = r"(?:friends?|people|persons?|guests?|visitors?|family|relatives?|workers?|contractors?|cleaners?|kids|children|neighbou?rs?)"


def parse_declaration(text: str, now_ms: int) -> dict[str, Any] | None:
    """Turn an owner's sentence into a proposed expected visit, or None if it does not
    look like one. Deliberately small and predictable: the proposal is shown to the
    owner, who confirms or edits it. A future conversational model fills the same
    proposal; it never bypasses the confirmation."""
    lowered = " " + re.sub(r"[^a-z0-9 ']", " ", text.lower()) + " "
    if not re.search(r"\b(coming|come|visit|visiting|arriv|expect|over|stopping by|drop(ping)? (by|off)|deliver|picking up|here)", lowered):
        return None
    now = datetime.fromtimestamp(now_ms / 1000)
    people = None
    match = re.search(r"\b(\d{1,2}|a couple|a few|couple|one|two|three|four|five|six|seven|eight|nine|ten|an?)\s+(?:of\s+)?(?:my\s+|our\s+)?(?:\w+\s+)?" + PEOPLE_WORDS, lowered)
    if match:
        word = match.group(1)
        people = int(word) if word.isdigit() else NUMBERS.get(word)
    categories = ["person"]
    if re.search(r"\b(car|truck|van|vehicle|driv)", lowered):
        categories.append("vehicle")
    if re.search(r"\b(deliver|package|parcel|courier)", lowered):
        people = people or 1
    start, end, when = now, now + timedelta(hours=4), "the next 4 hours"
    hours = re.search(r"\bfor (?:the next )?(\d{1,2}) hours?\b", lowered)
    in_hours = re.search(r"\bin (\d{1,2}) hours?\b", lowered)
    if "tomorrow" in lowered:
        day = (now + timedelta(days=1)).replace(minute=0, second=0, microsecond=0)
        start, end, when = day.replace(hour=8), day.replace(hour=22), "tomorrow 08:00–22:00"
        if "evening" in lowered or "night" in lowered:
            start, end, when = day.replace(hour=17), day.replace(hour=23, minute=59), "tomorrow evening"
    elif "tonight" in lowered or "this evening" in lowered:
        start = max(now, now.replace(hour=17, minute=0, second=0, microsecond=0))
        end = (now + timedelta(days=1)).replace(hour=2, minute=0, second=0, microsecond=0)
        when = "tonight until 02:00"
    elif "this afternoon" in lowered:
        start, end, when = max(now, now.replace(hour=12, minute=0, second=0, microsecond=0)), now.replace(hour=18, minute=0, second=0, microsecond=0), "this afternoon"
    elif "this morning" in lowered:
        start, end, when = now, now.replace(hour=12, minute=0, second=0, microsecond=0), "this morning"
    elif "today" in lowered:
        start, end, when = now, now.replace(hour=23, minute=59, second=0, microsecond=0), "today"
    if in_hours:
        start = now + timedelta(hours=int(in_hours.group(1)))
        end, when = start + timedelta(hours=3), f"from about {start:%H:%M} for 3 hours"
    if hours:
        end, when = start + timedelta(hours=int(hours.group(1))), f"for {int(hours.group(1))} hours from {start:%H:%M}"
    if end <= start:
        return None
    return {"people": people, "categories": categories, "start_ms": int(start.timestamp() * 1000), "end_ms": int(end.timestamp() * 1000),
            "zone_ids": [], "when": when, "confirm_required": True,
            "text": f"Expect {people or 'some'} {'person' if people == 1 else 'people'}"
                    + (" and vehicles" if "vehicle" in categories else "") + f" {when}, in the property's ordinary areas (not restricted ones)."}
