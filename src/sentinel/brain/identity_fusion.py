"""Combining identity evidence about one person on camera. Standard library only.

Sources, and what each can and cannot show:
- **Face recognition** (identity/, consent-based, off by default): `known` means several
  frames agreed on one enrolled household member. No liveness check exists yet, so a
  photo or a screen could match; the result always says so.
- **A paired household phone** (presence.py): an authenticated report that a phone is
  home. It shows where the phone is, not who the person on camera is. On its own it only
  supports "possible household member", and only when the phone arrived within
  `ARRIVAL_WINDOW_MS` of the person (someone inside with their phone says nothing about
  a person at the door).
- **Routine** is never identity evidence: an arrival at the usual time is context in the
  assessment, never part of this result.

The result never grants anything: no access, no permanent trust, no enrollment.
Household membership is created only through consented enrollment (docs/identity.md)."""

from __future__ import annotations

from typing import Any

ARRIVAL_WINDOW_MS = 120_000
STATUSES = ("household_member", "possible_household_member", "not_recognized", "unverified")


def fuse_identity(face: dict[str, Any] | None, presence: list[dict[str, Any]], *, subject_first_ms: int | None = None) -> dict[str, Any]:
    """`face`: the identity details on the subject's events ({status, member_id, display_name, reason}),
    or None when recognition is off. `presence`: current reports of paired phones
    ({device_id, member_id, state, fresh, changed_ms})."""
    evidence: list[dict[str, Any]] = []
    caveats: list[str] = []
    fresh = [report for report in presence if report.get("fresh")]
    status, member_id, confidence = "unverified", "", 0.0
    face_status = (face or {}).get("status") or ("off" if face is None else "unverified")

    if face_status == "known":
        member_id = face.get("member_id", "")
        status, confidence = "household_member", 0.7
        evidence.append({"source": "face", "finding": "matched an enrolled household member in several agreeing frames", "supports": True})
        caveats.append("Face recognition has no liveness check yet: a photo or a screen could be matched.")
        own = [report for report in fresh if report.get("member_id") == member_id]
        if any(report["state"] == "home" for report in own):
            confidence = 0.9
            evidence.append({"source": "phone", "finding": "this member's paired phone reports being home", "supports": True})
        elif any(report["state"] == "away" for report in own):
            status, confidence = "possible_household_member", 0.4
            evidence.append({"source": "phone", "finding": "this member's paired phone reports being away", "supports": False})
            caveats.append("The face matched, but the member's phone says it is away; the two disagree.")
        else:
            caveats.append("No current phone report for this member; the face match is the only identity evidence.")
    elif face_status == "unknown":
        status, confidence = "not_recognized", 0.6
        evidence.append({"source": "face", "finding": "faces were compared and matched no enrolled household member", "supports": False})
        if any(report["state"] == "home" for report in fresh):
            caveats.append("A household phone is home, which does not show who this person is.")
        caveats.append("Not recognized only means not an enrolled household member, never unwelcome.")
    else:
        if face_status == "off":
            caveats.append("Household-member recognition is off.")
        else:
            caveats.append(f"Face recognition has not decided ({(face or {}).get('reason') or 'not checked'}).")
        arrivals = [report for report in fresh if report["state"] == "home" and report.get("member_id") and subject_first_ms is not None
                    and abs(int(report.get("changed_ms") or 0) - subject_first_ms) <= ARRIVAL_WINDOW_MS]
        if len({report["member_id"] for report in arrivals}) == 1:
            status, member_id, confidence = "possible_household_member", arrivals[0]["member_id"], 0.35
            evidence.append({"source": "phone", "finding": "a paired household phone arrived home within two minutes of this person", "supports": True})
            caveats.append("Phone presence shows where a phone is, not who is carrying it.")
        elif fresh:
            caveats.append("Paired phones are reporting, but none arrived with this person; phone presence does not identify anyone on camera.")
    return {"status": status, "member_id": member_id, "confidence": round(confidence, 2), "evidence": evidence, "caveats": caveats,
            "routine_used": False, "grants": "none"}
