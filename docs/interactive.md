# Interactive Guardian (Phase 2)

The Interactive Guardian connects the Sentinel Brain ([brain.md](brain.md)) to the owner's phone. Sentinel asks questions when something is worth the owner's attention. It answers questions about the property from what it actually recorded, takes instructions and feedback, and remembers the conversation.

It is **off by default** (`"interactive": {"enabled": true}`) and needs the brain (`"brain": {"enabled": true}`). While it is off, no app route answers and nothing is stored. Detection, rules and alerts work exactly as before whether the app is connected, disconnected or switched off.

## Parts

| Part | Where | What it does |
| --- | --- | --- |
| Conversation | `src/sentinel/interactive/conversation.py` | Deterministic, local intents that answer from the event store, the brain and camera health. Every reply lists its `sources`. Its safety guard runs before any AI. |
| Conversation AI | `interactive/ai.py` | Optional DeepSeek layer (off by default): grounded tools, allowlisted actions, checked answers, budgets, fallback to the deterministic conversation. See [Conversation AI](#conversation-ai-deepseek). |
| Devices | `interactive/devices.py` | One-time pairing codes and device tokens (only a hash is stored), checked on every request, so revocation is immediate. |
| Outbox | `interactive/outbox.py` | An ordered, deduplicated feed for phones: sync after a sequence number, long-poll wait, kept 30 days. |
| Push | `interactive/push.py` | Expo push, off by default. Minimal content unless configured otherwise. Failures never touch monitoring. |
| Service | `interactive/service.py` | Turns bus traffic into feed items and pushes. Handles temporary watches, weekly visit preferences, owner-confirmed notes, proactive messages, quiet-hours delivery and the memory overview. |
| Routes | `interactive/routes.py` | `/api/v1/app` (see [api.md](api.md#interactive-guardian-app)). |
| CLI | `python -m sentinel.interactive pair\|list\|revoke --config C` | Pairing without the dashboard. Works while Sentinel runs. |
| App | `mobile/` (Expo / React Native) | Guardian conversation, Activity, Incident and Settings screens (see [mobile/README.md](../mobile/README.md)). |
| Demo | `python scripts/guardian_demo.py [--ai mock\|deepseek]` | Simulated visitors and a simulated phone through the real stack; `--ai` runs the conversation AI path. |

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
| Note | "Yeah, that's my brother. He visits quite often." (answering a question) | The answer is recorded, then Sentinel asks "Should I remember that your brother visits regularly?". Only "yes" (or Save) stores the note (`app_note`, sealed at rest). Notes are context for later conversations: they never identify, enroll or trust anyone and never change alerts or assessments |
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
| Owner-confirmed preferences | weekly visits (`app_standing`), notes (`app_note`), interaction preferences | the owner (explicit confirmation) | Settings; `DELETE /weekly-visits/{id}`, `/notes/{id}`, `/memory/weekly_visits`, `/memory/notes` |
| Conversational context | brain messages (owner text sealed with DPAPI), per-phone context | — | `DELETE /memory/conversation` |
| Verified identity | the consented face gallery (identity/) | enrollment with consent on the hub | Settings → Household (consent withdrawal) |

Owner-written text (messages, weekly-visit notes) is encrypted at rest on Windows. Passwords typed into the chat are removed before anything is stored or answered (`assistant.privacy.scrub_secrets`). With `remember_conversations` off, the owner's words are not kept at all. Nothing in the conversation is sent to an external AI service unless the owner turns on the conversation AI (below).

## Conversation AI (DeepSeek)

Off by default. When the owner turns it on, DeepSeek reads the owner's message and answers in natural language, using Sentinel's data through tools. The deterministic conversation stays the fallback, and detection, rules and alerts never depend on DeepSeek.

**Reused, not duplicated.** The provider and DeepSeek client are the Guide's (`assistant/provider.py`, `deepseek.py`). So is the key: `DEEPSEEK_API_KEY` or the credential-store entry `assistant.deepseek_api_key`. Every piece of text and every tool result bound for DeepSeek passes the Guide's privacy boundary (`Aliases.outbound` / `outbound_data`, audit F01).

**Turning it on** (on the hub, never on the phone):
1. Dashboard → Guide → Assistant settings → **Phone Guardian AI**. Paste the DeepSeek key there; a key already saved for the Guide is reused. The key is stored encrypted and never shown again. Alternatively, set `DEEPSEEK_API_KEY` in the hub's environment file.
2. Tick **Use DeepSeek for the phone conversation** and Save. The browser asks the owner to confirm what is shared. The API equivalent is `PUT /api/v1/app/ai/settings` with `"confirm_external": true`, or `"interactive": {"ai": {"provider": "deepseek"}}` in the site config.
3. The phone's Settings → Conversation AI shows the mode, the reason when the hub is answering, today's usage and what is shared. With DeepSeek selected but no key saved, the phone says so once (and every six hours) and the hub answers.

**One owner message:**

```text
owner text -> passwords removed (route) -> _guard: a pending yes/no, drone, alerts-off and trust requests answered on the hub
           -> GuardianAI: limits, cache -> context: a status block (coverage, people in view, open incidents, the open question,
              the incident and window in focus, a pending proposal, active expected visits, confirmed notes) + the last 8 messages
           -> DeepSeek, with tools (at most 4 rounds and a 35 s deadline per message)
           -> checks on the answer -> caveats added -> the phone      (on any failure: the deterministic answer)
```

| Tools | What they read or do |
| --- | --- |
| `get_status`, `get_activity` (window, areas, categories, only what stood out), `explain_incident` (latest alert, in focus, or an id), `list_incidents`, `get_cameras` (coverage, outages in 24 h, other registered devices, blind spots), `get_routines`, `get_expected` (expected visits, watches, weekly visits, notes), `get_rules`, `get_feedback` | Read-only. They reuse the deterministic handlers, so they give the same grounded answers with sources and stated gaps. Results are capped at 8,000 characters. |
| `answer_open_question` | Accepted only if the owner's own words agree with the deterministic reader (`interpret_reply`). An "expected" reading the reader can't confirm becomes quick-reply buttons for the owner to tap. |
| `declare_expected_visit`, `add_watch` | Only when the owner's message talks about visitors coming, or asks to be told. They are applied as temporary instructions with Undo / Cancel, exactly as in the deterministic path. |
| `record_feedback` | Only on an incident the conversation was shown. |
| `propose_note`, `propose_weekly_visit` | Proposals only. The owner's "yes" (handled by `_guard`, never by DeepSeek) or the Save button stores them. Notes that would trust anyone, change alerts or hold a code are refused. |

There is no tool for rules, alerts, arm mode, sensitivity, cameras, recordings, network, drones, identity or trust. An unknown tool name gets an error that says so.

**The answer is untrusted.** It is shown only if it passes these checks:
- the neutral-wording check (boundary 1);
- no safety or protection claim ("your home is safe", "nothing to worry about", boundary 11);
- no claim of a change that no action made ("I've saved", "I'll let you know" without a watch);
- no "same person" link (boundary 2);
- no household member's name;
- no clock time that is missing from the data DeepSeek was given.

Otherwise the deterministic conversation answers, with a short note. If actions were already applied, their backend acknowledgements are shown instead, so nothing is applied twice. Coverage gaps from the tools, and the "same or different people" caveat, are added when DeepSeek leaves them out. The trust explanation is added when the owner asked for trust.

**What leaves the hub:** the owner's message, the status block, the last few messages and tool results, after the privacy boundary:
- addresses, postal codes, coordinates, e-mail addresses and phone numbers become placeholders (turned back into real values only on the hub);
- network addresses become placeholders;
- passwords and keys are removed;
- enrolled household members' names become "a household member";
- the property name becomes a placeholder.

Video, pictures, recordings and face data are never sent. Tested on the real DeepSeek client's request body.

**Cost and reliability:**

| Control | Default | Setting (`interactive.ai`) |
| --- | --- | --- |
| Calls only for owner messages (never per frame, event or proactive message) | always | — |
| Compact context: status block plus last messages, tool results capped | 8 messages | `history_messages` |
| Rounds and deadline per message; request timeout; output tokens (including DeepSeek's reasoning) | 4 rounds, 35 s, 20 s, 4,000 | `max_tool_rounds`, `turn_deadline_s`, `timeout_s`, `max_output_tokens` |
| Daily token limit (persisted, survives restarts; estimated from text size if a provider reports nothing) | 300,000 | `daily_token_limit` |
| Daily spending limit, from prices the owner copies from DeepSeek's pricing page (Sentinel records no prices) | none | `daily_spend_limit`, `prices_per_million_tokens {input, cached_input, output}` |
| Hourly request limit | 60 | `max_requests_per_hour` |
| Cache for the same read-only question while nothing changed (not for actions or proposals) | 120 s | `cache_seconds` |
| Pause after a provider error (rate limit, outage, timeout), so messages don't each wait | 60 s | `outage_cooldown_s` |

**Proactive messages.** These are templates from recorded data, with no AI call and no extra push. They appear in the conversation so a follow-up ("why?", "what did I miss?") has something to refer to:
- a coverage notification (a camera stopped or resumed monitoring), for every personality (boundary 10);
- repeated unusual activity in one area within a day: Quiet Security never, Standard Guardian from the third, Companion Guardian from the second, once per area per day, worded as information, not a concern.

Unexpected visitors and important events keep using the existing questions and alerts. Personality also sets the answer length DeepSeek is asked for.

**Try a real conversation.** On a test site, turn it on as above and pair the phone. Then ask "Hey Sentinel, anything unusual today?" or "Why did you send me that alert?". Each answer is marked "answered with DeepSeek" or comes from the hub. Without a phone: `DEEPSEEK_API_KEY=... python scripts/guardian_demo.py --ai deepseek` sends the simulated conversation to DeepSeek; `--ai mock` runs the same path offline with a scripted stand-in.

## Security

- **Pairing:** an 8-character one-time code (10 minutes) is created by the owner, signed in on the hub with the API token, or with the CLI. Failed attempts are limited (5 per 10 minutes). The phone receives `<device_id>.<secret>`, and only SHA-256 of the secret is stored. Every request reads the device record, so revocation from the dashboard, the CLI or the phone applies at once.
- **Scope:** a phone token works only on `/api/v1/app/*` and is not the hub token. Phone routes cannot change rules, cameras, network or drone settings, cannot command a drone and cannot enroll anyone. Alert-behaviour changes (sensitivity, arm mode) and consent withdrawal need `confirm: true`.
- **Network:** Sentinel is never exposed to the internet. Use the home network or a VPN (Tailscale, WireGuard). Binding beyond loopback requires `SENTINEL_API_TOKEN`. The phone sends no `Origin` header, so the dashboard's BrowserGuard lets it through, and cross-site browser requests are still refused. Pictures and clips are fetched with the token in a header, never in a URL.
- **Push:** off by default. With Expo push on, `content: "minimal"` (the default) sends only "Sentinel has a question" or "Sentinel alert" plus a sequence number: no place, time, description, picture or name. `summary` sends the neutral one-line text. Pictures are never pushed.
- **Trust:** replies and declarations never enroll anyone, store who they are, or grant lasting trust ([brain.md](brain.md#owner-conversation-contracts-phase-2)).
- **Alerts:** expected visits and watches never hide a high-severity alert (tested). Learning never switches off a protection.

## Reliability

- SentinelService owns the app worker. Saved enable/disable and push/AI settings apply without a phone request; shutdown cancels queued work and stops the worker before closing storage. A stopped worker does not resume queued deliveries or make another AI tool round.
- Device updates patch existing records in a database transaction. An in-flight last-seen, voice or push-token update cannot recreate a revoked phone; a rejected old push token cannot clear a newer one.
- The global **Push notifications enabled** switch gates Expo and phone-local notifications as well as the original channels. Muted items remain in the authenticated feed with `payload.notify: false`; sync also suppresses local notification of older items while muted. Coverage notifications remain independent of arm mode, and respect this global switch.
- Push responses are checked per ticket, with at most three attempts for transient transport/rate-limit failures. Invalid tokens are cleared only if still current. `push.sent` / `accepted` count provider-accepted tickets, not receipt or display on a phone. Persisted tickets are checked for receipts after 15 minutes and expire as unconfirmed at 24 hours. `provider_received` means handoff to Apple/Google; phone display remains unconfirmed. See [Expo's ticket and receipt contract](https://docs.expo.dev/push-notifications/sending-notifications/).
- Processing, overflow and push problems appear in the `interactive` health component. Provider error text and push tokens never enter its logs or public status.
- The phone timestamps a successful home response. Offline, reconnecting or stale coverage is labelled **Last confirmed status**, with update time/age; it never claims the hub kept monitoring while unreachable.
- Bus callbacks only enqueue (bounded queue, overflow counted). One worker writes the outbox and sends pushes, and any failure there is contained.
- Phones catch up after being offline or reconnecting by asking from their last sequence number. A phone further behind than the kept page (or one ahead after a restore) gets `gap: true` and reloads its lists.
- Questions created in quiet hours are delivered when quiet hours end. A camera clock up to a minute ahead of the hub's does not delay a question, and windows ending "now" reach 5 minutes ahead for the same reason.
- If the app disconnects, push fails or the worker stops, cameras, rules, incidents and alerts are unaffected.

## Configuration

```json
"interactive": {
  "enabled": false,
  "pairing_code_minutes": 10, "max_devices": 10, "outbox_days": 30, "watch_max_hours": 24,
  "push": {"provider": "none", "content": "minimal"},
  "ai": {
    "provider": "none",            // "deepseek" turns the conversation AI on (the key is in the credential store, never here)
    "model": "",                   // empty: the Guide's DeepSeek model, else deepseek-flash
    "effort": "low", "timeout_s": 20, "turn_deadline_s": 35, "max_tool_rounds": 4, "max_output_tokens": 4000,
    "history_messages": 8, "daily_token_limit": 300000, "max_requests_per_hour": 60,
    "daily_spend_limit": null, "prices_per_million_tokens": null,   // e.g. {"input": ..., "cached_input": ..., "output": ...} from DeepSeek's pricing page
    "cache_seconds": 120, "outage_cooldown_s": 60
  }
}
```

Validated by `interactive.settings.validate_interactive`, called from `config.validate_config`; `ai` by `interactive.ai.validate_ai` (API keys are refused in the config, and a spending limit needs prices). `enabled` requires `brain.enabled`.

## Limits (not built yet)

- **The conversation AI has not been run against the live DeepSeek API.** It has been tested with a scripted provider and with the real DeepSeek client over a mocked transport. The answer checks are pattern-based: they catch invented clock times and the listed claims, not every possible invented count or place. Without the AI, phrasing outside the deterministic patterns gets an honest "I can't answer that yet".
- **No streaming.** React Native's `fetch` has no streamed response bodies without a native module. The app shows "Sentinel is checking…" until the whole answer arrives (within the hub's 35 s deadline).
- **Proactive messages** cover coverage notifications and repeated unusual activity. Routine-change summaries and planner blind spots are not proactive yet; ask "are there blind spots?" for cameras that aren't monitoring.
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

`tests/test_sentinel_interactive_ai.py` (scripted provider; the real DeepSeek client over a mocked transport) covers natural questions answered from tools, follow-ups using the conversation and the incident in focus, answers refused by the checks (invented time, intent wording, safety claim, claimed change, same-person link), caveats added, area matching, the brother conversation (answer, proposal, yes on the hub, sealed note, used as later context, nobody enrolled, rules unchanged), notes refusing trust and codes, the offline learning offer, guard requests never reaching the model, rejected tools and contradicting answers, the outbound payload, provider outage with pause and alerts unaffected, contained failures, caching, token, spending and hourly limits, setup without a key and secure key entry, config validation and proactive messages per personality.

`mobile/src/logic/feed.test.ts` (`node --test`) covers feed merging, back-off, notification buttons and the hub-address check.
