# Sentinel Brain

The Sentinel Brain (`src/sentinel/brain/`) is the shared intelligence layer every Sentinel device feeds: fixed cameras today, and drones, indoor drones, ground robots and sensors later. It turns observations into explained, remembered assessments, asks the owner questions, and takes the owner's answers, expected visits and corrections. It is the backend foundation for Phase 2 (the Interactive Guardian in the mobile app).

**Off by default** (`"brain": {"enabled": true}` turns it on). While it is off, nothing subscribes, nothing is stored and V1 behaviour is unchanged. Added on 2026-10-17 at the owner's request, as an exception to the V1 feature freeze.

**Advisory only.** The brain never changes alerts, rules, the site config or the arm mode. It never commands a drone or any device, never contacts anyone, and never enrolls anyone or grants trust. The alert policy still decides every push; each assessment reports that decision and says so.

## Pipeline

```text
camera worker -> tracker -> engine (rules) -> incidents -> alert policy -> store + EventBus
                                                                              |
           (bounded queue; overflow counted, never blocks a camera)  <--------+   + finished visits from housekeeping
                                                                              |
  BrainService worker:  Perception  observation_from_event / observations_from_inspection   (contracts.py)
                        Context     zones, clock, arm mode, routine (routine.py), expected visits (expectations.py)
                        Identity    face status x paired-phone presence (identity_fusion.py, presence.py)
                        Memory      short-term (memory.ShortTermMemory) + long-term layers (brain_records)
                        Reasoning   assess() / assess_activity() (reasoning.py)
                        Decision    one recommendation from RECOMMENDED_ACTIONS; maybe a question (questions.py)
                        Learning    owner replies, outcomes and corrections -> feedback memory -> later assessments
                              |
                              v
             brain.* bus topics (SSE /api/v1/stream)  +  /api/v1/brain (Phase 2 contract)
```

The core is standard library only. Only `routes.py` imports FastAPI.

## Hardware independence

Every source reports `contracts.Observation` (source kind and id, time, category, action, zone, subject, confidence, evidence). What a source may influence is fixed once in `SOURCE_POLICIES`, from the product boundaries, instead of in each adapter:

| Source kind | Zone presence | Routine | Identity linking | Notes |
| --- | --- | --- | --- | --- |
| `fixed_camera` | yes | yes | yes | today's only source of zone presence and routines |
| `drone`, `indoor_drone`, `ground_robot` | no | no | no | inspection evidence on an incident only (boundary 7) |
| `sensor` | no | no | no | context only; never opens or raises an incident (boundary 11) |
| `phone_presence` | no | no | no | identity evidence for a paired household phone only |

Adapters today: `observation_from_event` (fixed-camera `SecurityEvent`s from the bus) and `observations_from_inspection` (a finished drone inspection, `drone_inspection` bus topic; attached to the incident's assessment as `inspection`, never linked to people the cameras saw). A new device kind adds a source kind with its policy and an adapter; reasoning, memory and the owner conversation do not change.

## Memory

| Layer | Where | What | Retention (default) |
| --- | --- | --- | --- |
| Short-term | in process (`ShortTermMemory`) | recent observations (`short_term_minutes`, at most `short_term_max`), open incidents with events, latest identity status per subject | minutes; bounded |
| Long-term events | existing `events`/`incidents` tables + `assessment` records | incidents, events, clips; the brain's assessment per incident (searchable by time, classification, zone, text) | events: `privacy.retention_days`; assessments 90 days |
| Routine | one `routine` record | baselines per zone and category (below) | decays; never purged |
| Identity | identity gallery (DPAPI) and `device` records | consented household members (identity/), paired phones (secrets in the credential store); the brain keeps member ids, never names | until withdrawal or revocation |
| Feedback | `feedback` records | owner labels, corrections and outcomes with the zones, rules, hour and categories they concern | 365 days |
| Conversation | `question` and `message` records | guardian questions, owner replies and messages, acknowledgements, linked to incidents | 90 days |
| Expected visits | `expected_visit` records | temporary owner declarations | 30 days |

All long-term layers live in one `brain_records` table in the existing `sentinel.db`, so backups, salvage and recovery cover them. Text the owner writes (replies, messages, notes) is encrypted at rest when `brain.encrypt_text` is on: DPAPI on Windows. Elsewhere there is no encryption beyond file permissions, the same as the credential store. A backup restored under another Windows account shows that text as unreadable. Owners can turn off `remember_conversations` (preferences) so their text is not kept at all, and they can delete any layer (`DELETE /api/v1/brain/memory/{layer}`, audited). Withdrawing household-member consent also unlinks that member's phones and scrubs their id from **every** stored assessment (one transaction, no page limit; also when the brain is off and by `python -m sentinel.identity remove`). If the database refuses the change, nothing is half-done: the withdrawal reports the scrub as pending, the brain retries every minute, and at each start it scrubs any member that stored assessments still name but the gallery no longer holds (skipped while the gallery cannot be read).

No raw video is stored by the brain. Evidence references point at the existing clips and snapshots, which keep their own retention.

## Routine learning

`routine.py` learns incrementally from each finished zone visit (the engine's activity log). It is one dictionary update per visit, so nothing is retrained. Per zone and category it keeps:
- for weekdays and weekends separately, how many observed days had activity around each hour (that hour ± 1);
- a stay-length histogram.

Every value decays with a half-life (`routine_half_life_days`, default 28), so baselines follow seasons and changed household routines. A day counts as observed only while Sentinel was monitoring. Quiet days matter, because without them every hour would look common. Nothing is called common or rare before `routine_min_days` weighted days of that day type (default 7). Results: `common` (at least `common_rate` of days), `occasional`, `rare` (at most `rare_rate`), or `learning`. On first start the brain learns from the activity log already kept (up to 90 days). Days without recorded activity are then not known to have been monitored, which errs toward fewer "rare" results.

Only aggregates are kept: zone, category, hour and stay length. There are no subject ids, positions, images, appearance or identities, so people passing on the street are counted, never profiled. **Unusual is not a threat**: a rare result is context, never an alert.

## Identity evidence (`identity_fusion.py`)

| Evidence | Result | Confidence |
| --- | --- | --- |
| Face matched member M, and M's paired phone reports home | `household_member` | 0.9 |
| Face matched M, no current phone report | `household_member` | 0.7 |
| Face matched M, but M's phone reports away | `possible_household_member` | 0.4 |
| No face decision, and one member's phone arrived home within 2 minutes of this person | `possible_household_member` | 0.35 |
| No face decision, phones home but none arrived with this person | `unverified` | 0 |
| Faces compared, no enrolled member matched | `not_recognized` | 0.6 |

Every result carries its evidence and caveats. Face recognition has **no liveness check** yet, and every face-based result says a photo or screen could match. Routine is never identity evidence (`routine_used: false`). Results never grant anything (`grants: "none"`). Only `household_member` affects a classification, and never above a high-severity rule.

Phone presence comes from paired phones only. The owner pairs a phone (`POST /api/v1/brain/devices`), which creates a device id and a secret that is shown once and stored in the credential store. The phone then sends signed reports: `X-Sentinel-Signature = HMAC-SHA256(secret, "{device_id}|{sent_ms}|{state}")` (hex), where `state` is `home` or `away`. Reports must be within 2 minutes of the Hub's clock and newer than the last accepted one. Sentinel never scans Bluetooth or Wi-Fi and never collects MAC addresses (boundary 9). A phone may be linked to an enrolled member only. Revoking a device deletes its secret and presence at once.

## Reasoning (`reasoning.py`)

`assess(incident, events, ...)` is a pure, deterministic function: it reads event times, never the wall clock. It returns:
- `observed`: facts from events (`basis` observed, or inferred for cross-camera links);
- `context`: statements with their basis (`configuration`, `clock`, `arm_mode`, `routine`, `identity`, `owner_declaration`, `feedback`);
- `classification`, `level`, and `reasons`;
- `confidence`: detection and cross-camera link confidence, routine basis, `calibrated: false` (no labelled footage from the property exists yet);
- `recommended_action`, one of `log_only`, `include_in_summary`, `ask_owner`, `review_clip`, `review_now`;
- `alert`: what the alert policy actually did, plus a note that the assessment does not change it.

| Classification | When |
| --- | --- |
| `urgent_review` | a high-severity rule fired. An expected visit or a recognized member never dismisses it; the reasons say to check who it is |
| `household` | every person was a `household_member` and no restricted area was involved |
| `expected` | an active expected visit covers the time, categories, zones (restricted only if listed) and number of people, or the owner answered that this visit was expected |
| `needs_attention` | a medium-severity rule fired, a restricted area was entered, or more people came than declared (then `ask_owner` when no rule above low fired) |
| `unusual` | otherwise, if the activity is rare here at this time or a stay is long. Information only |
| `routine` | everything else, including rare activity the owner marked 3 or more times as expected or a false alarm (with no real concern) at a similar time |

Routine and feedback can only explain or calm an assessment below `needs_attention`. They never raise it, and feedback never calms a rule the owner set to medium or high. Ordinary activity that opens no incident (a person at the front door at 15:00) gets a lightweight `assess_activity` result inside its `brain.observation` (`routine`, `expected` or `unusual`); it is never an incident.

Example outcomes (unit tests): a weekday-afternoon front-door visit after three weeks of afternoon visits is `routine` / `log_only`. A person entering the restricted shed at 02:00 under a high-severity rule is `urgent_review` / `review_now`, even with "two friends tonight" declared, because restricted areas are outside a declared visit.

## Owner conversation contracts (Phase 2)

Questions are templated, with no language model. One kind exists today, `visit_expected`: "2 people were seen in Front porch at 19:04. Were you expecting these visitors?" Its quick replies are `expected`, `not_expected` and `unsure`. When more people arrive than the owner declared, the question follows up on that declaration instead: "3 people were here together at Front porch (from 19:04), but you mentioned 2. Is the extra person expected?" The owner's answer about an incident outranks the earlier head count when it is reassessed. The head count is cautious: only people seen at the same time are certainly different people (`subjects.people_seen_together`, from the tracker's first and last sighting of each subject as well as the events, since someone who stays in a zone produces no new event), so one visitor lost behind the garage and found again, or two subjects the correlator could not tell apart, is never counted twice; the assessment then still matches the declaration and says that some sightings may be the same person. A mismatch is a question, not a concern: it never changes the alert policy. The question is asked at most once per incident, only about people or vehicles, never about household members, expected visits or routine activity, and within the personality's daily budget. During quiet hours, `deliver_after_ms` is moved to the end of quiet hours, except for urgent reviews.

Replies are given as a quick-reply id or as free text, which a small predictable matcher maps to a reply id, or leaves unanswered with a request to choose. "Not sure" and "not expected" are never read as agreement, and "No worries, it's my friend" is ambiguous.

| Reply | Effect |
| --- | --- |
| `expected` | a 2-hour expected visit scoped to the people already in view (their subject ids) and linked to the incident; incident outcome `expected_activity` (through `runtime.resolve`, audited); reassessed as `expected`; "Understood. I'll treat this visit as expected." |
| `not_expected` | feedback `not_expected`; "please review the recording"; Sentinel contacts nobody (boundary 8) |
| `unsure` | feedback `unclear`; the incident stays open for review |

**Safety rule.** A reply never enrolls anyone, stores who they are, or grants lasting trust. Phrases such as "remember them", "they're family" or "from now on" get an explanation that household members are added only through consented enrollment (identity/), and nothing else happens (`household_members_changed: false`). Expected visits refuse extra fields (no `trusted`, no member), last at most `expected_visit_max_hours` (default 24), and never cover restricted areas unless the owner lists them.

Owner messages (`POST /api/v1/brain/messages`) are answers to the open question on that incident, or expected-visit declarations. "Two friends are coming over tonight" becomes a **proposal** (2 people, 17:00–02:00, ordinary areas) that the owner confirms with `POST /api/v1/brain/expected-visits`. Anything else gets a short "here is what I can do" answer. A future conversational model may phrase questions and read replies, but it must use the same structured contracts and confirmations. `GET /api/v1/brain/incidents/{id}/context` returns the incident, assessment, conversation, open question, expected visits, preferences and guardrails as a compact context for such a model. Text sent to an external provider must still pass the Guide's privacy filter.

### Bus topics

All are forwarded to the SSE stream (`/api/v1/stream`), and none to MQTT. Topics are named `brain.*` because `guardian` already names Wilderness Guardian (config key and `/api/v1/guardian`).

| Topic | Payload |
| --- | --- |
| `brain.observation` | an `Observation`, with `assessment` for ordinary activity |
| `brain.incident` | an assessment (created or revised; `revision` counts) |
| `brain.question` | a question |
| `brain.owner_response` | `question_id`, `incident_id`, `reply_id`, `trust_request`, `by`, `ms` |
| `brain.feedback` | a feedback record (without the owner's note) |
| `brain.memory_updated` | `layer`, `change`, `ref_id` |
| `brain.action_recommended` | when the recommended action changes to something other than `log_only` |

## Personality and preferences

| Personality | Questions per day | Asks about |
| --- | --- | --- |
| `quiet_security` | 1 | urgent reviews only |
| `standard_guardian` (default) | 3 | urgent reviews and incidents that need attention |
| `companion_guardian` | 8 | also unusual (not concerning) visits |

Other preferences: `questions_per_day` (override), `quiet_hours`, `language` (only `en`, because generated text is English), `interaction_style`, `notification_frequency` (stored for the Phase 2 app), and `remember_conversations`. Alert sensitivity stays the existing `sensitivity` setting. Personalities never change detection or alerts.

## Reliability and cost

- No cloud calls, no language model, no new detector. Reasoning is a few dictionary lookups per incident update.
- Bus callbacks only enqueue (bounded `queue_size`). If the queue overflows, the dropped count is reported as the `brain` health component (degraded, never notified). Detection and alerts are unaffected.
- **Stopping** (disable, settings change, shutdown) works with a full queue: work that has not started is discarded (`discarded`; every event is still in the event store), the worker checks for stop on its own and exits after its current item, and from the moment of stop it neither writes memory nor publishes (`suppressed`), so a replacement brain never races a stale one. A clean shutdown waits for the worker and saves the routine once more; a restart through a settings change does not wait (it may lose up to ten minutes of routine learning since the last periodic save).
- One worker thread. Lock order is always brain → runtime. The worker never takes the runtime lock, and the runtime never waits for the brain.
- Processing errors are contained, counted and reported the same way.
- Memory is bounded everywhere: short-term caps, routine key cap, retention per layer.

## Not built yet

- **Fence peeking or climbing, and window activity:** these need body-pose or keypoint evidence and labelled footage. Until then, draw a `restricted` or `perimeter` zone along the fence or below windows and use the existing rules (`zone_entry`, `dwell`, `zone_approach`, `repeated_presence`).
- **Liveness and anti-spoofing** for face recognition (also blocks sale; see identity.md).
- **A conversational model and accounts:** the phone app, push and a local deterministic conversation are built in the Interactive Guardian ([interactive.md](interactive.md)); no language model and no per-user accounts yet.
- **Calibrated confidence:** this needs labelled footage from real properties.
- **Member-level routines** (for example "Alex usually arrives at 17:00"): this needs an owner decision, because activity records hold no identities today.
- **HTTP ingestion for non-camera sources:** the contract exists, but no external source posts observations yet.

## Configuration

```json
"brain": {
  "enabled": false,
  "routine_half_life_days": 28, "routine_min_days": 7, "rare_rate": 0.05, "common_rate": 0.2, "routine_max_keys": 1000,
  "short_term_minutes": 30, "short_term_max": 2000, "queue_size": 2000,
  "presence_max_age_s": 600, "expected_visit_max_hours": 24, "encrypt_text": true,
  "retention_days": {"assessment": 90, "question": 90, "message": 90, "feedback": 365, "expected_visit": 30, "memory_update": 90}
}
```

Validated by `brain.settings.validate_brain` (called from `config.validate_config`). `sentinel replay` returns `assessments` when the brain is on.

## Tests

`tests/test_sentinel_brain.py` covers: routine learning, weekday/weekend separation, adaptation and long stays; identity fusion cases; presence signing, replay and revocation; declaration parsing and visit limits; reasoning (routine doorstep, restricted area at night, expected visits and their limits, unusual stays information only, feedback calming, household, neutral wording); reply interpretation and question policy; source policies; the absence of hardware commands and enrollment calls; a standard-library-only core; config validation. End to end, it runs scripted detections through the real tracker, engine, incidents, alert policy and brain: question → reply → expected visit → reassessment → recall; identical notifications with the brain off and on; persistence across a restart; deleting a layer; queue overflow; encryption at rest; and the `/api/v1/brain` routes.
