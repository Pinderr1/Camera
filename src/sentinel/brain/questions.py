"""Guardian questions to the owner and what replies may change. Standard library only.

Questions are generated from templates (no language model). Each has quick replies
with a fixed meaning; free text is mapped to one of them by a small, predictable
matcher, or left unanswered. A future conversational model may phrase questions and
read replies, but must produce the same structured reply ids.

**Safety rule.** A reply can mark one visit as expected (a temporary expected visit
scoped to the people already in view, plus the owner's outcome on the incident). It
never enrolls anyone, never stores who they are, and never grants lasting trust:
"remember them" or "they're family" gets an explanation that household members are
added only through consented enrollment, and nothing else happens."""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any

from .preferences import Preferences

QUICK_REPLIES = {
    "visit_expected": [
        {"id": "expected", "label": "Yes, expected"},
        {"id": "not_expected", "label": "No, not expected"},
        {"id": "unsure", "label": "Not sure"},
    ],
}
QUESTION_TTL_MS = 6 * 3_600_000
TRUST_PATTERNS = (r"\bremember (them|him|her|this person)\b", r"\btrust(ed)? (them|him|her)\b", r"\balways (allow|let)\b", r"\badd (them|him|her)\b",
                  r"\bthey('re| are) family\b", r"\b(lives?|living) here\b", r"\bpermanent", r"\bwhitelist", r"\benrol", r"\bdon'?t (ask|alert) (again|about them)\b",
                  r"\bfrom now on\b")
UNSURE = (r"\bnot sure\b", r"\bunsure\b", r"\bdon'?t know\b(?! (them|him|her|who))", r"\bmaybe\b", r"\bno idea\b", r"\bcan'?t tell\b")
BARE_NO = r"^\s*(no|nope|nah)\b"
NEGATIVE = (r"\bnot expect", r"\bwasn'?t expect", r"\bweren'?t expect", r"\bdon'?t know (them|him|her|who)\b", r"\bdon'?t recogni[sz]e\b",
            r"\bnobody should\b", r"\bno one should\b", r"\bnot mine\b", r"\bnot ours\b")
POSITIVE = (r"^\s*(yes|yeah|yep|yup|sure|ok|okay)\b", r"\bexpect(ed|ing)?\b", r"\bfriends?\b", r"\bfamily\b", r"\bguests?\b", r"\bdeliver", r"\bmy (wife|husband|partner|son|daughter|mom|mum|dad|brother|sister|kids?)\b",
            r"\bthat'?s (fine|ok|okay|me|us)\b", r"\bit'?s (me|us|fine|ok)\b", r"\bi know (them|him|her)\b", r"\bneighbou?r\b", r"\bcleaner|contractor|plumber|electrician|gardener\b")


def interpret_reply(text: str) -> dict[str, Any]:
    """{reply_id or None, trust_request}. Unsure is checked before no, no before yes,
    so "not sure" and "not expected" are never read as agreement; a bare "no" next to
    words of agreement ("no worries, it's my friend") is ambiguous and left unanswered."""
    lowered = text.lower().strip()
    trust = any(re.search(pattern, lowered) for pattern in TRUST_PATTERNS)
    found = lambda patterns: any(re.search(pattern, lowered) for pattern in patterns)  # noqa: E731
    if found(UNSURE):
        reply_id = "unsure"
    elif found(NEGATIVE):
        reply_id = "not_expected"
    elif re.search(BARE_NO, lowered):
        reply_id = None if found(POSITIVE) else "not_expected"
    elif found(POSITIVE):
        reply_id = "expected"
    else:
        reply_id = None
    return {"reply_id": reply_id, "trust_request": trust}


TRUST_EXPLANATION = ("That covers this visit only: I don't remember people or treat anyone as trusted from a reply. "
                     "Household members are added only through enrollment with their consent (Setup → Household members).")


def acknowledgement(reply_id: str | None, trust_request: bool) -> str:
    text = {
        "expected": "Understood. I'll treat this visit as expected.",
        "not_expected": "Noted: this visit was not expected. Please review the recording. Sentinel does not contact anyone else on its own.",
        "unsure": "Noted. I've kept this incident open for your review.",
        None: "I didn't understand that. Please choose: Yes, expected / No, not expected / Not sure.",
    }[reply_id]
    if trust_request and reply_id != "not_expected":
        text += " " + TRUST_EXPLANATION
    return text


def _clock(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000).strftime("%H:%M")


def question_text(assessment: dict[str, Any], zone_names: dict[str, str]) -> str:
    people = assessment["subjects"]["people"]
    categories = assessment["subjects"]["categories"]
    place = ", ".join(zone_names.get(zone_id, zone_id) for zone_id in assessment["zones"][:2]) or "the property"
    when = _clock(assessment["observed"][0]["time_ms"]) if assessment["observed"] else _clock(assessment["assessed_ms"])
    declared = assessment.get("declared_people")
    if people and assessment.get("more_than_declared") and declared:
        # A follow-up to what the owner said earlier, not a fresh question. Counted from people seen
        # at the same time, so one visitor seen twice is never reported as two.
        together = assessment["subjects"].get("people_seen_together") or people
        extra = together - declared
        return (f"{together} people were here together at {place} (from {when}), but you mentioned {declared}. "
                + ("Is the extra person expected?" if extra == 1 else f"Are the {extra} extra people expected?"))
    if people:
        who = "A person was" if people == 1 else f"{people} people were"
        identities = [identity["status"] for identity in assessment.get("identities", {}).values()]
        recognized = " (not recognized as household members)" if identities and len(identities) == people and all(s == "not_recognized" for s in identities) else ""
        return f"{who} seen in {place} at {when}{recognized}. Were you expecting {'this visitor' if people == 1 else 'these visitors'}?"
    noun = "A vehicle" if "vehicle" in categories else "Activity"
    return f"{noun} was seen in {place} at {when}. Were you expecting it?"


def should_ask(assessment: dict[str, Any], preferences: Preferences, asked_today: int, already_asked: bool) -> tuple[bool, str]:
    """(ask, reason). Never about household members, expected visits or routine activity;
    only about people or vehicles; at most once per incident; within the daily budget."""
    if already_asked:
        return False, "already_asked"
    if assessment["classification"] not in preferences.asks_about():
        return False, "classification_not_asked_about"
    if not {"person", "vehicle"} & set(assessment["subjects"]["categories"]):
        return False, "no_people_or_vehicles"
    if assessment.get("resolution"):
        return False, "owner_already_reviewed"
    if asked_today >= preferences.question_budget():
        return False, "daily_question_budget_used"
    return True, "ask"


def new_question(question_id: str, assessment: dict[str, Any], zone_names: dict[str, str], preferences: Preferences) -> dict[str, Any]:
    created = int(assessment["assessed_ms"])
    deliver = preferences.quiet_hours_end_ms(created) if preferences.in_quiet_hours(created) and assessment["classification"] != "urgent_review" else created
    return {
        "question_id": question_id, "kind": "visit_expected", "incident_id": assessment["incident_id"], "created_ms": created,
        "deliver_after_ms": deliver, "expires_ms": max(deliver, created) + QUESTION_TTL_MS, "status": "open",
        "text": question_text(assessment, zone_names), "quick_replies": QUICK_REPLIES["visit_expected"],
        "about": {"classification": assessment["classification"], "zones": assessment["zones"], "people": assessment["subjects"]["people"],
                  "categories": assessment["subjects"]["categories"], "site_track_ids": assessment["subjects"]["site_track_ids"]},
        "answer": None,
    }
