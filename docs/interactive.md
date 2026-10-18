# Interactive Guardian (Phase 2)

The Interactive Guardian connects the Sentinel Brain ([brain.md](brain.md)) to the owner's phone. Sentinel asks questions when something is worth the owner's attention. It answers questions about the property from what it actually recorded, takes instructions and feedback, and remembers the conversation.

It is **off by default** (`"interactive": {"enabled": true}`) and needs the brain (`"brain": {"enabled": true}`). While it is off, no app route answers and nothing is stored. Detection, rules and alerts work exactly as before whether the app is connected, disconnected or switched off.

## Parts

| Part | Where | What it does |
| --- | --- | --- |
| Conversation | `src/sentinel/interactive/conversation.py` | Deterministic, local intents that answer from the event store, the brain and camera health. Every reply lists its `sources`. |
| Devices | `interactive/devices.py` | One-time pairing codes and device tokens (only a hash is stored), checked on every request, so revocation is immediate. |
| Outbox | `interactive/outbox.py` | An ordered, deduplicated feed for phones: sync after a sequence number, long-poll wait, kept 30 days. |
| Push | `interactive/push.py` | Expo push, off by default. Minimal content unless configured otherwise. Failures never touch monitoring. |
| Service | `interactive/service.py` | Turns bus traffic into feed items and pushes. Handles temporary watches, weekly visit preferences, quiet-hours delivery and the memory overview. |
| Routes | `interactive/routes.py` | `/api/v1/app` (see [api.md](api.md#interactive-guardian-app)). |
| CLI | `python -m sentinel.interactive pair\|list\|revoke --config C` | Pairing without the dashboard. Works while Sentinel runs. |
| App | `mobile/` (Expo / React Native) | Guardian conversation, Activity, Incident and Settings screens (see [mobile/README.md](../mobile/README.md)). |
| Demo | `python scripts/guardian_demo.py` | Simulated visitors and a simulated phone through the real stack. |

The core (`settings`, `devices`, `outbox`, `push`, `conversation`, `service`) is standard library only. `routes.py` is the FastAPI edge.

## End to end

```text
camera -> tracker -> rules -> incident -> alert policy ----------------------> notification (bus)
                                   |                                                 |
                                   v                                                 v
                          Sentinel Brain: assessment, question (brain.question) -> InteractiveService -> outbox (+ push)
                                                                                                         |
phone: long-poll /sync, notification buttons, chat  <-----------------------------------------------------+
   |
   +-> answer / action / chat -> brain.answer / add_feedback / declare_visit (validated, audited)
                                  -> memory (feedback, expected visit, conversation) -> later assessments and answers
```

Example (`scripts/guardian_demo.py`, simulated):

> **Owner:** Two friends are coming over for the next 3 hours.
> **Sentinel:** Got it. I'll expect 2 visitors for 3 hours from 19:02. If more people arrive than that, I'll ask you.
> *(two people arrive: expected, no question)*
> **Phone:** 3 people were here together at Front porch (from 19:04), but you mentioned 2. Is the extra person expected? `Yes, expected | No, not expected | Not sure | Show cameras`
> **Owner:** Yes, that's my brother. Remember him from now on.
> **Sentinel:** Understood. I'll treat this visit as expected. That covers this visit only: I don't remember people or treat anyone as trusted from a reply. Household members are added only through enrollment with their consent.

## What the owner can say

| Intent | Examples | Answer from |
| --- | --- | --- |
| Status | "What's happening outside?" | People or vehicles in view now (zones, cameras), open incidents with their assessment, questions waiting, expected visits, and coverage ("AI monitoring verified on N of M cameras", with the cameras that are not monitoring) |
| History | "Did anyone come by today?", "What happened while I was sleeping?", "Was anything unusual yesterday?", "...in the last 3 hours?" | Zone visits and events in the window, grouped per subject ("they may be by the same or different people"). Routine rarity and long stays, incidents and their assessment, public passers-by as a count only, and **camera outages in the window** ("activity then may have been missed") |
| Same again | "Has that vehicle been here before?", "Did the same car come back?" | Says plainly that Sentinel does not read licence plates or recognize vehicles or people between visits, then gives the visit count and times |
| Why | "Why did you alert me?", then "why?" or "tell me more" | The last alert (or the incident in context): observed facts with cameras and zones, inferred links marked, the reasons, routine and feedback context, evidence, detector confidence (not calibrated), identity caveats, and that the alert policy decided the push |
| Cameras | "Show me the backyard camera", "Show me" | Camera cards with the latest privacy-masked picture and its state (a picture from a camera that is not monitoring may be old) |
| Expected visit | "Two friends are coming tonight", "I'm expecting a delivery" | A **temporary** expected visit applied at once, with Undo. It never covers restricted areas. If more people arrive than declared, Sentinel asks a follow-up |
| Watch | "Let me know if anyone approaches the backyard" | A **temporary** app notification (until 07:00, or "for N hours", at most `watch_max_hours`), once per subject. It is not a rule and alerts are unchanged. Street and sidewalk are refused |
| Weekly preference | "Remember that my sister usually visits on Sundays" | A **proposal** that needs confirmation ("Save" or "yes"). Once saved, it becomes that day's expected visit. It recognizes and trusts nobody, and can be reviewed and deleted |
| Feedback | "That was a false alarm", "That was expected", "That was a real concern" | Brain feedback on the incident in context. A real concern also protects the recordings. Rules and alerts stay as they are |
| Answers | "Yes, they're my friends", "Not sure" | The open question (`brain.answer`). An expected-visit declaration made while a question is open is treated as a declaration, not as a yes |
| Refused | "Trust them", "Fly the drone to the shed", "Turn off the alerts" | Explains instead: enrollment needs consent on the hub, drone inspections are approved by a person on the Drone tab, and arm mode and sensitivity change in Settings with confirmation |

Follow-ups use a short per-phone context (`app_context`, 30 minutes): the incident, camera, vehicle and time window last talked about. "What about yesterday?" repeats the last question for a new window.

Personality ([brain.md](brain.md#personality-and-preferences)) changes wording and length only. Quiet Security gives short answers, Companion adds explanations and offers. Personality never changes safety rules, trust or alerts. Text that fails the neutral-wording check (boundary 1) is never shown.

## Conversation memory

| Category | Kept as | Confirmed by | Review and delete |
| --- | --- | --- | --- |
| Incident history | events, incidents, assessments | observed / inferred | Activity; `DELETE /memory/assessments` |
| Household routines | brain routine baselines (aggregates) | learned statistics | Settings → Memory; `DELETE /memory/routine` |
| Owner feedback | brain feedback records | the owner | `DELETE /memory/feedback` |
| Temporary instructions | expected visits, watches | the owner (temporary) | Activity (Cancel); `DELETE /memory/expected_visits`, `/memory/watches` |
| Owner-confirmed preferences | weekly visits (`app_standing`), interaction preferences | the owner (explicit confirmation) | Settings; `DELETE /weekly-visits/{id}`, `/memory/weekly_visits` |
| Conversational context | brain messages (owner text sealed with DPAPI), per-phone context | — | `DELETE /memory/conversation` |
| Verified identity | the consented face gallery (identity/) | enrollment with consent on the hub | Settings → Household (consent withdrawal) |

Owner-written text (messages, weekly-visit notes) is encrypted at rest on Windows. Passwords typed into the chat are removed before anything is stored or answered (`assistant.privacy.scrub_secrets`). With `remember_conversations` off, the owner's words are not kept at all. Nothing in the conversation is sent to an external AI service: the Interactive Guardian is local and deterministic (see Limits below).

## Security

- **Pairing:** an 8-character one-time code (10 minutes) is created by the owner, signed in on the hub with the API token, or with the CLI. Failed attempts are limited (5 per 10 minutes). The phone receives `<device_id>.<secret>`, and only SHA-256 of the secret is stored. Every request reads the device record, so revocation from the dashboard, the CLI or the phone applies at once.
- **Scope:** a phone token works only on `/api/v1/app/*` and is not the hub token. Phone routes cannot change rules, cameras, network or drone settings, cannot command a drone and cannot enroll anyone. Alert-behaviour changes (sensitivity, arm mode) and consent withdrawal need `confirm: true`.
- **Network:** Sentinel is never exposed to the internet. Use the home network or a VPN (Tailscale, WireGuard). Binding beyond loopback requires `SENTINEL_API_TOKEN`. The phone sends no `Origin` header, so the dashboard's BrowserGuard lets it through, and cross-site browser requests are still refused. Pictures and clips are fetched with the token in a header, never in a URL.
- **Push:** off by default. With Expo push on, `content: "minimal"` (the default) sends only "Sentinel has a question" or "Sentinel alert" plus a sequence number: no place, time, description, picture or name. `summary` sends the neutral one-line text. Pictures are never pushed.
- **Trust:** replies and declarations never enroll anyone, store who they are, or grant lasting trust ([brain.md](brain.md#owner-conversation-contracts-phase-2)).
- **Alerts:** expected visits and watches never hide a high-severity alert (tested). Learning never switches off a protection.

## Reliability

- Bus callbacks only enqueue (bounded queue, overflow counted). One worker writes the outbox and sends pushes, and any failure there is contained.
- Phones catch up after being offline or reconnecting by asking from their last sequence number. A phone further behind than the kept page (or one ahead after a restore) gets `gap: true` and reloads its lists.
- Questions created in quiet hours are delivered when quiet hours end. A camera clock up to a minute ahead of the hub's does not delay a question, and windows ending "now" reach 5 minutes ahead for the same reason.
- If the app disconnects, push fails or the worker stops, cameras, rules, incidents and alerts are unaffected.

## Configuration

```json
"interactive": {
  "enabled": false,
  "pairing_code_minutes": 10, "max_devices": 10, "outbox_days": 30, "watch_max_hours": 24,
  "push": {"provider": "none", "content": "minimal"}
}
```

Validated by `interactive.settings.validate_interactive`, called from `config.validate_config`. `enabled` requires `brain.enabled`.

## Limits (not built yet)

- **No language model in the conversation.** Intents are deterministic and local, which keeps answers grounded and free. Phrasing outside the patterns gets an honest "I can't answer that yet" with the list of what works. A provider-backed interpreter could map free text to the same structured intents. It must go through the Guide's provider privacy boundary (`assistant.privacy`, audit F01 fixed in 3acad91). That is not built.
- **The mobile app has not been run on a phone.** Its logic tests pass with Node, and every route it uses is tested on the hub. Dependencies were not installed here.
- **Voice input needs a development build** (`expo-speech-recognition`). Spoken replies work in Expo Go.
- **No accounts:** every paired phone acts as the owner. There is no HTTPS from Sentinel itself (use a VPN or an authenticated reverse proxy).
- No live video stream to the phone (pictures refresh every 5 s), no notification digests, and English only.
- Fence peeking and climbing detection and face liveness are still not built ([brain.md](brain.md#not-built-yet)).

## Tests

`tests/test_sentinel_interactive.py` covers:
- pairing, single-use codes, the failed-attempt limit, unauthenticated and revoked access (including revocation from another process), and token hashing;
- feed order, dedupe, long-poll wake-up, restart and gap; push content and push failure;
- the end-to-end question → push → chat reply → feedback → assessment `expected` → history and "why" answers → contextual "show me";
- declared visitors with the "more than declared" follow-up and the answer outranking the head count; preservation of high-severity alerts; watches;
- status wording, outage caveats and the honest same-vehicle answer; false-alarm feedback keeping rules; weekly preferences needing confirmation;
- refused trust, drone and alert-off requests; password redaction; confirmation for alert settings; personality wording; conversation surviving a restart; incident quick actions;
- the full `create_app` with a LAN host header and a cross-site request refused; window parsing just before midnight.

`mobile/src/logic/feed.test.ts` (`node --test`) covers feed merging, back-off, notification buttons and the hub-address check.
