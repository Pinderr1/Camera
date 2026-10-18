"""Contextual reasoning: an explainable assessment of one incident. Pure function,
standard library only, deterministic (it reads event times, never the wall clock).

Inputs are what Sentinel already knows: the incident and its events (rules the owner
configured fired on observations), the zones, the learned routine, expected visits the
owner declared, fused identity evidence, and earlier owner feedback on similar
incidents. The output separates observed facts from context, names the reasons for
the classification, and recommends one action from `contracts.RECOMMENDED_ACTIONS`.

Ground rules:
- Rule severity comes from the owner's rules. Routine and feedback can only explain
  or calm an assessment below `needs_attention`; they never raise it ("unusual is not
  a threat"). Expected visits and household recognition never dismiss a
  high-severity rule.
- The assessment is advisory. Whether a push goes out is decided by the alert policy,
  and the assessment reports that decision; it does not change it.
- Confidence figures are derived from detector and link confidence; they are not
  calibrated against labelled household footage (none exists yet), and say so."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from ..incidents import CONTEXT_EVENT_TYPES
from ..models import SEVERITY_RANK
from .contracts import CLASSIFICATIONS, LEVELS, RECOMMENDED_ACTIONS
from .expectations import ExpectedVisit
from .routine import RoutineMemory

ACTIVITY_CATEGORIES = ("person", "vehicle", "bicycle")
NIGHT_HOURS = (22, 6)  # local; used for context wording only
NON_BEHAVIOUR = CONTEXT_EVENT_TYPES  # the same events never set incident severity (incidents.py)


def _clock(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000).strftime("%H:%M")


def _is_night(ms: int) -> bool:
    hour = datetime.fromtimestamp(ms / 1000).hour
    return hour >= NIGHT_HOURS[0] or hour < NIGHT_HOURS[1]


def similar_feedback(feedback: list[dict[str, Any]], zone_ids: set[str], rule_ids: set[str], ms: int) -> dict[str, int]:
    """Owner labels on earlier incidents in the same zones (and with the same rules, when
    any fired) at a similar time of day (± 2 h)."""
    hour = datetime.fromtimestamp(ms / 1000).hour
    counts: dict[str, int] = {}
    for item in feedback:
        if not set(item.get("zone_ids", [])) & zone_ids:
            continue
        if rule_ids and not set(item.get("rule_ids", [])) & rule_ids:
            continue
        if min((item.get("hour", hour) - hour) % 24, (hour - item.get("hour", hour)) % 24) > 2:
            continue
        counts[item["label"]] = counts.get(item["label"], 0) + 1
    return counts


def assess_activity(observation: dict[str, Any], *, zones: dict[str, dict[str, Any]], routine: RoutineMemory | None,
                    expected: list[ExpectedVisit]) -> dict[str, Any] | None:
    """Context for ordinary activity that opened no incident (a person seen at the front
    door at 15:00): routine, expected, or unusual. Information only; never an incident."""
    category, zone_id = observation.get("category", ""), observation.get("zone_id", "")
    if observation.get("action") != "seen" or category not in ACTIVITY_CATEGORIES or not zone_id:
        return None
    zone = zones.get(zone_id, {})
    at_ms = int(observation["timestamp_ms"])
    row = routine.expectation(zone_id, category, at_ms, zone.get("name", zone_id)) if routine is not None else {"status": "learning", "text": ""}
    visit = next((v for v in expected if v.active(at_ms) and category in v.categories and v.covers_zone(zone_id, zone.get("type", ""))
                  and (not v.subject_ids or observation.get("subject_id") in v.subject_ids)), None)
    if visit is not None:
        classification, reason = "expected", "matches a visit the owner declared"
    elif row["status"] == "rare":
        classification, reason = "unusual", "rarely seen here at this time (information only)"
    else:
        classification = "routine"
        reason = {"common": "commonly seen here at this time", "occasional": "seen here at this time on some days",
                  "learning": "ordinary activity; no rule fired (routine still being learned)"}[row["status"]]
    return {"classification": classification, "reasons": [reason], "routine": row, "expected_visit_id": visit.visit_id if visit else "",
            "recommended_action": "include_in_summary" if classification == "unusual" else "log_only"}


def people_seen_together(events: list[dict[str, Any]], people: list[str], presence: dict[str, tuple[int, int]] | None = None) -> int:
    """The most people certainly present at once: the largest number of person subjects
    whose sightings overlap in time. Sightings that never overlap may be one person lost
    and found again, so they are not counted twice, and subjects the correlator could not
    tell apart (`ambiguous_with`) count as one. A cautious lower bound, never a guess high.

    `presence`: the tracker's first and last sighting of each subject (subject id ->
    (first_ms, last_ms)). Events alone under-state presence: a person already counted
    in a zone produces no new event while they stay, so without it two people waiting
    on the porch when a third arrives could look like they had already left."""
    spans: dict[str, list[int]] = {}
    links: dict[str, set[str]] = {}
    wanted = set(people)
    for site, (first, last) in (presence or {}).items():
        if site in wanted:
            spans[site] = [int(first), int(last)]
    for event in events:
        site = event.get("site_track_id")
        if site not in wanted:
            continue
        subject = (event.get("details") or {}).get("subject") or {}
        start = int(subject.get("first_seen_ms") or event.get("started_ms") or event["timestamp_ms"])
        span = spans.setdefault(site, [start, int(event["timestamp_ms"])])
        span[0], span[1] = min(span[0], start), max(span[1], int(event["timestamp_ms"]))
        links.setdefault(site, set()).update(other for other in subject.get("ambiguous_with") or [] if other in wanted)
    # Possibly-the-same subjects are merged into one span before counting.
    parent = {site: site for site in spans}

    def root(site: str) -> str:
        while parent[site] != site:
            parent[site] = parent[parent[site]]
            site = parent[site]
        return site

    for site, others in links.items():
        for other in others:
            if site in parent and other in parent:
                parent[root(site)] = root(other)
    merged: dict[str, list[int]] = {}
    for site, (start, end) in spans.items():
        group = merged.setdefault(root(site), [start, end])
        group[0], group[1] = min(group[0], start), max(group[1], end)
    points = sorted([(start, 1) for start, _ in merged.values()] + [(end, -1) for _, end in merged.values()], key=lambda p: (p[0], -p[1]))
    best = current = 0
    for _, step in points:  # a start and an end at the same moment count as overlapping
        current += step
        best = max(best, current)
    return best


def assess(
    incident: dict[str, Any],
    events: list[dict[str, Any]],
    *,
    zones: dict[str, dict[str, Any]],
    routine: RoutineMemory | None,
    expected: list[ExpectedVisit],
    identities: dict[str, dict[str, Any]],
    feedback: list[dict[str, Any]],
    arm_mode: str,
    alert: dict[str, Any] | None = None,
    presence: dict[str, tuple[int, int]] | None = None,
) -> dict[str, Any]:
    events = sorted(events, key=lambda event: event["timestamp_ms"])
    at_ms = int(incident.get("updated_ms") or (events[-1]["timestamp_ms"] if events else 0))
    started_ms = int(incident.get("opened_ms") or at_ms)
    zone_name = lambda zone_id: zones.get(zone_id, {}).get("name", zone_id)  # noqa: E731
    zone_type = lambda zone_id: zones.get(zone_id, {}).get("type", "")  # noqa: E731

    # ---- observed facts ----------------------------------------------------------
    observed = []
    subjects: dict[str, str] = {}  # site track -> category
    for event in events:
        if event.get("site_track_id") and event.get("label"):
            subjects.setdefault(event["site_track_id"], event["label"])
        if event["event_type"] == "identity":
            continue
        observed.append({
            "time_ms": event["timestamp_ms"], "text": event["summary"], "event_type": event["event_type"], "camera_id": event["camera_id"],
            "zone_id": event.get("zone_id", ""), "zone_type": zone_type(event.get("zone_id", "")), "category": event.get("label", ""),
            "confidence": event.get("confidence"), "severity": event["severity"], "rule_id": event.get("rule_id", ""),
            # One subject across cameras is Sentinel's inference from timing and topology, not an observation.
            "basis": "inferred" if event["event_type"] == "multi_camera" else "observed",
        })
    behaviour = [event for event in events if event["event_type"] not in NON_BEHAVIOUR]
    peak = max((event["severity"] for event in behaviour), key=lambda s: SEVERITY_RANK.get(s, 0), default="info")
    zone_ids = [zone_id for zone_id in incident.get("zones", []) if zone_id]
    restricted = [zone_id for zone_id in zone_ids if zone_type(zone_id) == "restricted"]
    rule_ids = {event["rule_id"] for event in behaviour if event.get("rule_id")}
    people = [site for site, label in subjects.items() if label == "person"]
    categories = sorted({label for label in subjects.values()} | {label for label in incident.get("labels", []) if label})

    # ---- context ------------------------------------------------------------------
    context: list[dict[str, Any]] = []
    reasons: list[str] = []
    if restricted:
        context.append({"basis": "configuration", "text": "Entered an area set up as restricted: " + ", ".join(zone_name(z) for z in restricted) + "."})
    night = _is_night(started_ms)
    context.append({"basis": "clock", "text": f"Started at {_clock(started_ms)}" + (" (night hours)." if night else ".")})
    context.append({"basis": "arm_mode", "text": f"Arm mode: {arm_mode}."})

    routine_rows = []
    if routine is not None:
        for zone_id in zone_ids[:4]:
            for category in categories:
                if category not in ACTIVITY_CATEGORIES:
                    continue
                row = routine.expectation(zone_id, category, started_ms, zone_name(zone_id))
                routine_rows.append(row)
                context.append({"basis": "routine", "status": row["status"], "text": row["text"]})
        for event in behaviour:
            if event["event_type"] == "dwell" and "dwell_s" in event.get("details", {}):
                stay = routine.stay_expectation(event.get("zone_id", ""), event.get("label", ""), event["details"]["dwell_s"], event["timestamp_ms"])
                if stay.get("text"):
                    context.append({"basis": "routine", "status": stay["status"], "text": stay["text"]})
                    routine_rows.append({"status": "rare" if stay["status"] == "long" else stay["status"]})
    rare = any(row["status"] == "rare" for row in routine_rows)
    learning = not routine_rows or all(row["status"] == "learning" for row in routine_rows)
    common = bool(routine_rows) and all(row["status"] in ("common", "learning", "usual") for row in routine_rows) and not learning

    fused = {site: identities[site] for site in people if site in identities}
    household = bool(people) and all(fused.get(site, {}).get("status") == "household_member" for site in people)
    for site, identity in fused.items():
        context.append({"basis": "identity", "status": identity["status"],
                        "text": {"household_member": "A person was recognized as an enrolled household member.",
                                 "possible_household_member": "A person may be a household member (weak evidence).",
                                 "not_recognized": "A person did not match any enrolled household member (this does not mean unwelcome).",
                                 "unverified": "Whether a person is a household member is not known."}[identity["status"]],
                        "confidence": identity["confidence"], "caveats": identity.get("caveats", [])})

    matching = []
    for visit in expected:
        if visit.incident_id == incident["incident_id"] and visit.cancelled_ms is None:
            matching.append(visit)  # the owner answered that this very visit was expected
            continue
        if not visit.active(started_ms) and not visit.active(at_ms):
            continue
        if visit.subject_ids and not set(visit.subject_ids) & set(subjects):
            continue
        if not any(category in visit.categories for category in categories if category in ACTIVITY_CATEGORIES):
            continue
        if zone_ids and not all(visit.covers_zone(zone_id, zone_type(zone_id)) for zone_id in zone_ids):
            continue
        matching.append(visit)
    # The owner's answer about this very incident outranks an earlier declaration (whose head count it may exceed).
    matching.sort(key=lambda visit: visit.incident_id != incident["incident_id"])
    expected_visit = matching[0] if matching else None
    # Head count against the declaration: only people seen at the same time are certainly different people.
    # One person lost and found again becomes a second subject, so the plain subject count may double-count.
    together = people_seen_together(events, people, presence)
    declared = expected_visit.people if expected_visit is not None else None
    too_many = declared is not None and together > declared
    maybe_more = declared is not None and not too_many and len(people) > declared
    if expected_visit is not None:
        if too_many:
            count_text = (f"; {together} people were seen at the same time, more than declared. Asking whether the extra "
                          f"{'person is' if together - declared == 1 else 'people are'} expected (an unexpected visitor is not a concern by itself).")
        elif maybe_more:
            count_text = (f"; {len(people)} separate sightings, which may include the same person seen again (at most {together} "
                          "at the same time), so this still matches.")
        else:
            count_text = "."
        context.append({"basis": "owner_declaration", "visit_id": expected_visit.visit_id,
                        "text": f"The owner said to expect {expected_visit.people or 'some'} "
                                f"{'person' if expected_visit.people == 1 else 'people'} between {_clock(expected_visit.start_ms)} and {_clock(expected_visit.end_ms)}"
                                + count_text})

    labels = similar_feedback(feedback, set(zone_ids), rule_ids, started_ms)
    calm_feedback = labels.get("expected_activity", 0) + labels.get("false_alarm", 0)
    if labels:
        context.append({"basis": "feedback", "counts": labels,
                        "text": "Your earlier answers on similar activity here: " + ", ".join(f"{count} {label.replace('_', ' ')}" for label, count in sorted(labels.items())) + "."})

    # ---- classification -------------------------------------------------------------
    rule_level = "urgent_review" if peak == "high" else "needs_attention" if peak == "medium" or restricted else None
    if rule_level == "urgent_review":
        classification = "urgent_review"
        reasons.append("a high-severity rule fired")
        if expected_visit is not None or household:
            reasons.append("an expected visit or a recognized household member does not dismiss a high-severity rule; check who it is")
    elif household and not restricted:
        classification = "household"
        reasons.append("every person involved was recognized as an enrolled household member")
    elif expected_visit is not None and not too_many:
        classification = "expected"
        reasons.append("matches a visit the owner declared")
    elif rule_level == "needs_attention":
        classification = "needs_attention"
        reasons.append("a restricted area was entered" if restricted and peak != "medium" else "a medium-severity rule fired")
        if too_many:
            reasons.append("more people than the declared visit")
    elif too_many:
        # Low severity, ordinary area: the declaration covers some of these people but not all. Ask, don't presume.
        classification = "needs_attention"
        reasons.append(f"{together} people were seen at the same time but the owner declared {declared}; "
                       "worth asking whether the others are expected (not a sign of a problem by itself)")
    elif rare and not (calm_feedback >= 3 and not labels.get("real_concern")):
        classification = "unusual"
        reasons.append("rarely seen here at this time (information only)")
    else:
        classification = "routine"
        if calm_feedback >= 3 and rare:
            reasons.append(f"the owner marked {calm_feedback} similar incidents as expected or a false alarm")
        elif common:
            reasons.append("commonly seen here at this time")
        elif learning:
            reasons.append("no rule above low severity fired; routine still being learned")
        else:
            reasons.append("no rule above low severity fired")

    # ---- recommendation ------------------------------------------------------------------
    action = {"routine": "log_only", "household": "log_only", "expected": "log_only", "unusual": "include_in_summary",
              "needs_attention": "review_clip", "urgent_review": "review_now"}[classification]
    if classification == "needs_attention" and too_many and rule_level is None:
        action = "ask_owner"  # only the head count differs: a question, not a review

    detection = [event["confidence"] for event in behaviour if event.get("confidence") is not None]
    links = [(event.get("details", {}).get("subject") or {}).get("link_confidence") for event in behaviour]
    link_values = [value for value in links if isinstance(value, (int, float)) and value > 0]
    confidence = {
        "detection": round(max(detection), 3) if detection else None,
        "cross_camera_link": round(min(link_values), 3) if link_values and any(e["event_type"] == "multi_camera" for e in behaviour) else None,
        "routine_basis": "learning" if learning else "established",
        "calibrated": False,
        "note": "Derived from detector and link confidence; not yet calibrated against labelled footage from this property.",
    }

    place = ", ".join(zone_name(zone_id) for zone_id in zone_ids[:3]) or "the property"
    noun = " and ".join(categories) if categories else "activity"
    summary = f"{noun.capitalize()} in {place} from {_clock(started_ms)}: {CLASSIFICATIONS[classification].lower()}."
    return {
        "incident_id": incident["incident_id"], "assessed_ms": at_ms, "classification": classification, "level": LEVELS[classification],
        "summary": summary, "observed": observed[-20:], "context": context, "reasons": reasons, "confidence": confidence,
        "recommended_action": action, "recommended_text": RECOMMENDED_ACTIONS[action],
        "subjects": {"people": len(people), "people_seen_together": together, "categories": categories, "site_track_ids": sorted(subjects)},
        "zones": zone_ids, "rule_ids": sorted(rule_ids), "peak_rule_severity": peak, "expected_visit_id": expected_visit.visit_id if expected_visit else "",
        "declared_people": expected_visit.people if expected_visit else None, "more_than_declared": too_many,
        "identities": fused, "routine": [row for row in routine_rows if "zone_id" in row],
        "alert": alert or {"notified": bool(incident.get("notified_severity")), "severity": incident.get("notified_severity", "")},
        "alert_note": "Whether to notify is decided by the alert policy; this assessment does not change it.",
        "incident_status": incident.get("status", "open"), "resolution": incident.get("resolution", ""),
    }
