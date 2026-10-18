"""Hardware-independent contracts of the Sentinel Brain: what any device reports
(an `Observation`), what each kind of device is allowed to influence (a
`SourcePolicy`), the bus topics the brain publishes, and the only actions it
may recommend. Standard library only.

A new device kind (indoor drone, ground robot, door sensor) plugs in by
producing `Observation`s under its source kind; the reasoning, memory and owner
conversation do not change. What a source may influence is decided here, once,
from the product boundaries, not by each adapter."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any

# Bus topics (also forwarded to the API's server-sent event stream). Named `brain.*`
# because `guardian` already names Wilderness Guardian (config key and /api/v1/guardian).
TOPICS = {
    "observation": "brain.observation",
    "incident": "brain.incident",  # an assessment of an incident (created or revised)
    "question": "brain.question",
    "owner_response": "brain.owner_response",
    "feedback": "brain.feedback",
    "memory_updated": "brain.memory_updated",
    "action_recommended": "brain.action_recommended",
}


@dataclass(frozen=True)
class SourcePolicy:
    """What observations from one kind of source may influence."""

    feeds_zone_rules: bool  # may count as presence in a configured zone
    feeds_routine: bool  # may shape the learned routine baselines
    identity_linkable: bool  # may be linked to fixed-camera subjects or household identities
    mobile: bool
    note: str = ""


SOURCE_POLICIES: dict[str, SourcePolicy] = {
    "fixed_camera": SourcePolicy(True, True, True, False, "the security cameras: the only source of zone presence and routines"),
    # Boundary 7: drone video never feeds zone rules and is never linked to fixed-camera identities.
    "drone": SourcePolicy(False, False, False, True, "inspection evidence on an incident only"),
    "indoor_drone": SourcePolicy(False, False, False, True, "future: inspection evidence on an incident only"),
    "ground_robot": SourcePolicy(False, False, False, True, "future: inspection evidence on an incident only"),
    # Boundary 11: registered sensors are simulated or planned today and never open incidents.
    "sensor": SourcePolicy(False, False, False, False, "context only; never opens or raises an incident"),
    "phone_presence": SourcePolicy(False, False, False, True, "identity evidence for a paired household phone only"),
}

# The only recommendations the brain makes. None of them moves hardware, contacts
# anyone outside the household, or acts on a person: recommendations are text for people.
RECOMMENDED_ACTIONS: dict[str, str] = {
    "log_only": "Kept in the history; nothing to do.",
    "include_in_summary": "Mentioned in the next activity summary.",
    "ask_owner": "Ask the owner whether this was expected.",
    "review_clip": "Review the recording when convenient.",
    "review_now": "Look at the live view or the recording now.",
}

CLASSIFICATIONS: dict[str, str] = {
    "routine": "Activity like what is usually seen here at this time",
    "household": "Every person involved was recognized as an enrolled household member",
    "expected": "Matches a visit the owner said to expect",
    "unusual": "Rarely seen here at this time; information only, not a concern by itself",
    "needs_attention": "A rule you set up fired, or a restricted area was entered",
    "urgent_review": "A high-severity rule fired; look now",
}
LEVELS = {name: rank for rank, name in enumerate(("routine", "household", "expected", "unusual", "needs_attention", "urgent_review"))}

# Boundary 1: brain text describes behaviour, never intent or identity.
FORBIDDEN_TERMS = ("intruder", "burglar", "suspicious", "criminal", "trespass", "thief", "prowler", "stranger", "threat")


def neutral(text: str) -> bool:
    lowered = text.lower()
    return not any(term in lowered for term in FORBIDDEN_TERMS)


@dataclass(frozen=True)
class Observation:
    """One thing a source saw, in hardware-independent terms."""

    observation_id: str
    source_kind: str
    source_id: str
    timestamp_ms: int
    category: str  # person | vehicle | animal | ... | "" for non-object observations
    action: str  # seen | entered | stayed | repeated_visits | moved_through | crossed_cameras | approached | combined | identity_status | ...
    confidence: float
    zone_id: str = ""
    zone_type: str = ""
    subject_id: str = ""  # cross-camera subject (site track) for fixed cameras; never set for mobile sources
    incident_id: str = ""
    severity: str = "info"
    rule_id: str = ""
    summary: str = ""
    evidence: tuple[str, ...] = ()
    details: dict[str, Any] = field(default_factory=dict)

    @property
    def policy(self) -> SourcePolicy:
        return SOURCE_POLICIES[self.source_kind]

    def as_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["evidence"] = list(self.evidence)
        return payload


EVENT_ACTIONS = {
    "activity": "seen", "zone_entry": "entered", "dwell": "stayed", "repeated_presence": "repeated_visits",
    "sequence": "moved_through", "multi_camera": "crossed_cameras", "zone_approach": "approached", "combination": "combined",
    "identity": "identity_status",
}
NON_OBSERVATIONS = {"camera_offline", "camera_online", "camera_frozen", "camera_ai_failed", "camera_stalled", "camera_restarting",
                    "camera_failed", "camera_unverified", "system_health", "scene_condition"}


def observation_from_event(event: dict[str, Any], zone_types: dict[str, str]) -> Observation | None:
    """A fixed-camera `SecurityEvent` (as published on the bus) as an observation.
    Health and scene-condition events are not observations of activity."""
    kind = event.get("event_type", "")
    if kind in NON_OBSERVATIONS or not event.get("camera_id"):
        return None
    action = EVENT_ACTIONS.get(kind) or ("wildlife_movement" if kind.startswith("wildlife_") else kind)
    evidence = tuple(path for path in (event.get("snapshot_path"), event.get("clip_path")) if path)
    details = {key: event["details"][key] for key in ("dwell_s", "identity", "notify", "original_severity", "distance_body_heights")
               if key in event.get("details", {})}
    links = (event.get("details", {}).get("subject") or {}).get("links", [])
    if links:
        details["link_confidence"] = (event["details"]["subject"] or {}).get("link_confidence")
    return Observation(
        observation_id=event["event_id"], source_kind="fixed_camera", source_id=event["camera_id"], timestamp_ms=int(event["timestamp_ms"]),
        category=event.get("label", ""), action=action, confidence=float(event.get("confidence") or 0.0), zone_id=event.get("zone_id", ""),
        zone_type=zone_types.get(event.get("zone_id", ""), ""), subject_id=event.get("site_track_id", ""), incident_id=event.get("incident_id", ""),
        severity=event.get("severity", "info"), rule_id=event.get("rule_id", ""), summary=event.get("summary", ""), evidence=evidence, details=details,
    )


def observations_from_inspection(request: dict[str, Any]) -> list[Observation]:
    """Objects a drone inspection saw (drone/observation.py summary). They are evidence
    attached to the incident only: no zone, no subject, no identity (boundary 7)."""
    summary = request.get("observations") or {}
    coverage = (summary.get("video") or {}).get("coverage", "none")
    result = []
    for row in summary.get("observations", []):
        result.append(Observation(
            observation_id=f"{request.get('request_id', 'inspection')}:{row.get('observation_id', len(result))}", source_kind="drone",
            source_id=request.get("drone_id", "drone"), timestamp_ms=int(row.get("last_ms") or request.get("updated_ms") or 0),
            category=row.get("label", ""), action="seen_from_air", confidence=float(row.get("max_confidence") or 0.0),
            incident_id=request.get("incident_id") or "", summary=f"{(row.get('label') or 'object').capitalize()} seen in drone video",
            evidence=tuple(path for path in (row.get("snapshot_path"),) if path),
            details={"video_coverage": coverage, "frames": row.get("frames", 0),
                     "position_uncertainty_m": (row.get("position") or {}).get("uncertainty_m")},
        ))
    return result
