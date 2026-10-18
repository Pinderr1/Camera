# Sentinel architecture

## Overview

```mermaid
flowchart LR
  subgraph per camera [CameraWorker thread, one per camera]
    src["FrameSource\nRTSP/HTTP/USB/file/sim"] --> mask["Privacy masks"] --> gate["Motion gate"] --> det["Detector\nEfficientDet-Lite"] --> filt["Filter\nmin size, ignore zones"] --> trk["IoUTracker"]
    mask --> rec["ClipRecorder\npre-roll ring buffer"]
  end
  trk --> rt["SentinelRuntime"]
  rt --> eng["TemporalEventEngine\nZoneMap + rules"]
  eng <--> cor["CrossCameraCorrelator\nSiteTracks"]
  eng --> inc["IncidentManager"] --> pol["AlertPolicy"] --> disp["NotificationDispatcher\nntfy / MQTT / log"]
  rt --> store[("SQLite\nevents, incidents, audit")]
  rt --> bus(("EventBus"))
  bus --> api["FastAPI\nREST + SSE + MJPEG"] --> dash["Dashboard / mobile app"]
  bus --> mqtt["MQTT mirror"]
  rt --> drone["DroneManager\nreadiness, approvals, routes, safety, flight log"] --> adapter["DroneAdapter\nsimulated / MAVLink (telemetry) / SITL"]
  adapter -. "MAVLink via companion relay" .-> fc["ArduPilot flight controller"]
  dvideo["DroneVideoWorker\nonly during inspections"] --> drone
```

Data flows one way: frames → detections → tracks → events → incidents → notifications. Every stage after tracking runs on event timestamps only, so a scenario replays deterministically (`sentinel.replay`).

## Stages

### 1. Ingestion (`sources.py`, `streams.py`, `onboarding.py`, `onvif.py`, `simulation.py`)
- Camera sources are **structured** (`host`, `port`, brand `template`, `channel`, `username`, `credential` reference, `prefer_substream`, `hw_decode`) or legacy `url` strings with `${ENV}` / `${secret:NAME}` placeholders. `streams.build_url` assembles the decoder URL at the last moment. `streams.public_source` is the only representation that may leave the process. See [camera-setup.md](./camera-setup.md).
- Source types: `rtsp`, `http` (MJPEG stream or polled JPEG `snapshot`), `usb`/`capture` (device index, backend, requested resolution), `file`, `simulated`.
- The sub-stream is used for AI when available. Hardware decoding is tried first (`hw_decode: auto`) with software fallback. Each source reports `stream`, `resolution`, `source_fps`, `hw_decode_active`, `reconnects`, and `error_kind` (classified with an RTSP-level probe).
- `OpenCVSource` runs a reader thread that keeps only the newest frame, so a slow detector never builds up latency. It forces RTSP over TCP and reconnects with exponential backoff (1 s up to 30 s).
- `SimulatedSource` renders a scripted scenario and attaches ground-truth boxes, so the whole stack runs without cameras.
- Network troubleshooting (`netdiag/`): a platform collector reads adapters, routes and firewall profiles. Probes (TCP, ICMP, SADP, ONVIF, one HTTP GET) run behind a `NetworkBackend`: `SystemNetwork` for the real network, `SimulatedNetwork` for tests and `serve --simulate-network`. Pure rules in `diagnose.py` turn observations into findings (`confirmed` / `suspected` / `ruled_out` / `info` / `ok`) with evidence and fix steps. It is read-only and probes private addresses only. The simulation is a CLI flag, not a config key. See [camera-setup.md](./camera-setup.md#network-troubleshooter).
- Camera health: see section 11. A camera counts as monitoring only while new, changing frames reach a working detector; otherwise it is `offline`, `frozen`, `ai_failed`, `restarting`, or `failed`, and the outage is recorded and, if it lasts, pushed.

### 2. Privacy and cost control (`vision.py`, `pipeline.py`)
- `privacy_masks` (normalized polygons) are blacked out **before** detection, recording, and streaming.
- `MotionGate` runs frame differencing on a 160x90 grayscale image. The detector runs when there is motion, when tracks are active, or at least every `idle_detect_interval_s`.
- Detections smaller than `min_box_area`, or whose ground point falls in an `ignore` zone, are dropped.

### 2b. Categories and environment (`models.py`, `environment.py`)
- **Categories:** `person`, `vehicle`, `bicycle`, `animal`, `bag`, `unknown_motion`, each with `detect` and `alerts`. Defaults are overridden by site `categories`, then by camera `categories`. `detect` sets the detector's class allowlist and filters boxes. With `alerts: false`, events are downgraded to `info`, so they never open incidents.
- **Environment:** `EnvironmentMonitor` classifies scene conditions (lighting change, IR mode, precipitation/noise, moving shadows, recurring motion, near-camera object) and proposes `unknown_motion` boxes. Conditions go to camera status and rate-limited `scene_condition` info events. See [environmental-intelligence.md](./environmental-intelligence.md).

### 3. Detection (`detectors.py`, `detectors_onnx.py`)
- Interface: `Detector.detect(frame) -> list[Detection]`, with normalized boxes. Labels are COCO names, folded into canonical classes: `person`, `vehicle`, `bicycle`, `animal`, `bag`.
- **Default: `{"type": "onnx", "model": "auto"}`.** `resolve_detector_settings` picks a measured profile for the machine:
  - **GPU present** (CUDA, DirectML, or OpenVINO provider installed): YOLOX-s at 960x544, threshold 0.5.
  - **CPU only:** YOLOX-tiny at 416, threshold 0.45.
  - **ONNX Runtime missing:** EfficientDet-Lite0 via MediaPipe, which is kept as the fallback.
  - Override the profiles with `detector.profiles.gpu` and `detector.profiles.cpu`.
- `OnnxDetector` decodes two model families:
  - **YOLOX:** letterbox, BGR 0–255, grid/stride decode, NMS. The official ONNX files declare a fixed 416 or 640 input, but the graph is shape-agnostic. When `input_size` differs, a resolution-flexible copy (`*.dynamic.onnx`) is written once with the `onnx` package, with the weights unchanged.
  - **DETR family** (RT-DETRv2, D-FINE, RF-DETR exports from onnx-community): resize, RGB 0–1 (ImageNet normalization for RF-DETR), sigmoid scores, no NMS needed. These have dynamic input shapes. `keep_aspect: true` keeps the frame's aspect, with the longest side set to `input_size[0]`.
- **Registry** (`detectors_onnx.MODELS`): each entry records the download URL, `license`, `training_data`, and `commercial_ok`. Only `commercial_ok` models may be shipped defaults (see `sources.md`). D-FINE is forced to CPU because its export returns corrupted outputs on DirectML.
- **Optional animal detector** (`detector.animal_detector`, site-wide or per camera; off unless present): `{"model": "mdv6_apa_rtdetr_c", "score_threshold": 0.6, "enabled": true}` (also `model_path`, `input_size`, `cpu_threads`, and the schedule below). `create_detector` wraps the main detector in `AnimalAugmentedDetector`. The main detector runs on every processed frame and its non-animal boxes (people, vehicles) are never changed. MegaDetector V6 (Apache variant, classes animal/person/vehicle) runs on a schedule (`AnimalSchedule`): every `scan_interval_s` (1 s) while no animal is around, and at `follow_interval_s` (0 = every processed frame) for `follow_s` (3 s) after either detector last saw an animal; `scan_interval_s: 0` runs it on every frame. Boxes on tracks Guardian has set aside (the camera worker passes them in `frame.meta["set_aside_boxes"]`) do not keep it following, so moving water cannot hold it at full rate. On frames where it runs, `merge: animal_box` (default) pairs each MegaDetector box one-to-one with an overlapping main-detector animal box (IoU ≥ 0.3): the animal keeps the main detector's label ("bear") and takes MegaDetector's box; unpaired boxes from either detector are kept. `merge: add_missing` is the first version: keep the main detector's boxes, add MegaDetector animals that no main-detector animal box overlaps (IoU ≥ 0.5). It inherits the camera's `providers` (and the CPU fallback), and is skipped when the camera's `animal` category is off. If its model is missing or an inference fails, the camera keeps the main detector's boxes and the non-notifying `animal_detector:<camera>` health component says why. The ONNX file is exported once (`scripts/guardian/export_megadetector_onnx.py`); there is no automatic download. Measurements: [guardian-datasets.md](./guardian-datasets.md#animal-detector-megadetector-v6).
- **Providers** (`providers`): `"auto"` (CUDA, then DirectML, then OpenVINO, then CPU), or an explicit list such as `["dml", "cpu"]`. `cpu_threads` limits ONNX intra-op threads per session.
- **Sessions are shared across cameras** running the same model, so there is one copy of the weights on the GPU. **Every DirectML call in the process (all cameras, YOLOX, MegaDetector, SpeciesNet) is serialised by one lock**: measured on ONNX Runtime 1.24 / Iris Xe, two different DirectML sessions running at the same moment crash the process. A caller that cannot get the GPU within `GPU_WAIT_S` (10 s) gets an inference error instead of waiting forever, so a hung GPU call ends in the existing CPU fallback rather than stalling every camera.
- **Precision** (`detector.precision`, `fp32` default or `fp16`): `fp16` runs a pre-converted `<model>.fp16.onnx` (`scripts/convert_onnx_fp16.py`, fp32 inputs and outputs) on a GPU provider only; on CPU, with the copy missing, or when it fails to load it stays fp32 and logs why. Measured for YOLOX-s on MOT16/CAVIAR: same accuracy within 0.3 points, about 30 % less detection time on DirectML ([benchmarking.md](./benchmarking.md#yolox-s-in-fp16-2026-10-16)). MegaDetector V6 does not load in fp16 under DirectML and is never converted.
- **Thresholds:** `score_threshold` is the confidence at which a box counts as a reported detection. The sensitivity setting shifts it: low +0.10, high −0.08. The optional `low_score_threshold` also passes weaker boxes to the tracker for track extension only (see section 4).
- `min_box_area` (default 0.0004 of the frame) drops tiny boxes. The old 0.0015 discarded correctly detected distant people once the detector improved.
- `tiles: [cols, rows]` adds overlapping tile passes for any backend. Tile detections clipped at an inner tile edge are dropped when contained in another box. This was measured as inferior to a higher input resolution with YOLOX (more group-box false positives).
- `MediaPipeObjectDetector` (EfficientDet-Lite0/2) runs in IMAGE mode.

### 4. Tracking (`tracker.py`)
- Matching uses constant-velocity prediction (box centre), then greedy assignment by IoU, with a centre-distance fallback for fast movers. Tracks never match across classes.
- A track that missed detections is extrapolated for at most `tracker.max_predict_ms` (default 500), so a person hidden behind a shelf or another person is looked for near where they vanished. Centre-distance matches also need a box height ratio of at most `tracker.max_size_ratio` (default 1.5): a hidden person's id is never handed to a neighbour of another size. Measurements are in `ROADMAP.md` (tracking fix, 2026-10-17).
- Optional ByteTrack-style second stage (`tracker.high_score`, set automatically from `detector.low_score_threshold`): boxes below the reporting threshold may extend an existing track by IoU, but never start one. It is measured as mixed: more alert events found, fewer identity switches with YOLOX-m, slightly more false notifications. It is opt-in.
- A track is confirmed after `min_hits` matches and expires after `max_missed_ms` without one. Expired tracks are retired *before* new detections are matched, so after a camera outage (no frames, so no updates) a person at the same place starts a new track, and the old one ends at its last real sighting; a timestamp that goes backwards ends every track too. The tracker records the displacement from a track's first position, which the engine uses to decide whether a vehicle *arrived* or was already parked.

### 5. Zones (`engine.ZoneMap`)
- Each zone belongs to one camera and has an image-space `polygon`, plus an optional `map_polygon` in site metres (x east, y south) for the map and drone targets. Zone ids are unique across the site.
- Zone types: `driveway`, `entrance`, `yard`, `perimeter`, `restricted`, `street`, `ignore`, `general`. `street` and `ignore` are *quiet* zones: rules skip them unless they name them explicitly.
- Membership uses the track's ground point (bottom-centre of the box), with hysteresis: a track counts as entered after `zone_enter_ms` inside and as exited after `zone_exit_ms` outside.
- **Visits** belong to site tracks. A dropout shorter than `presence_grace_ms` continues the same visit, so occlusions don't produce duplicate entries or reset dwell timers.

### 6. Cross-camera correlation (`correlation.py`)
A `SiteTrack` is one object across the property. Site-track ids come from one `SiteIds` allocator the runtime owns for its lifetime and hands to every engine a config edit builds; they are namespaced per session (`st_<session>_<n>`), so an id is never reused for another object, in open incidents, recognition, stored history or brain memory. A camera-track id that reappears for a different object (different first sighting) starts a new subject. A new camera track joins an existing site track only when all of these hold:
- **Re-acquisition (same camera):** the site track went inactive at most `reacquire_s` ago and the new track appears within `reacquire_distance` of where it was last seen.
- **Topology link (between cameras):** a configured link exists, the transit gap is within `[min_transit_s, max_transit_s]`, optional `from_zones`/`to_zones` constraints match, the class matches, and the subject is not still visible on another camera (unless the link is marked `overlap: true`).
- **Scoring:** score = 0.4 + 0.25·timing + 0.35·appearance, where appearance is a neutral 0.5 when no histogram is available. The best candidate must reach `min_link_confidence` **and** beat the runner-up by `ambiguity_margin`. Otherwise no merge happens: a new site track starts and records `ambiguous_with`.
- The weakest link's score becomes the site track's `link_confidence`, which feeds the confidence of cross-camera events.

### 7. Temporal rules (`engine.py`)
Every rule has `id`, `type`, `severity` (`info|low|medium|high`), and optional `classes` (default `["person"]`), `zones` / `zone_types`, `arm_modes`, `active_hours` (`{"start":"22:00","end":"06:00"}`, which can wrap midnight), `min_confidence`, and `enabled`.

| Type | Fires when | Extra keys | Fires at most |
| --- | --- | --- | --- |
| `zone_entry` | a new visit to a matching zone starts | | once per visit |
| `dwell` | a visit lasts longer than `min_dwell_s` × the sensitivity multiplier (low 1.4, normal 1.0, high 0.7) | `require_arrival` (ignore objects that were stationary from the moment they were first seen). `max_roam` (body heights): fire only if the subject's ground positions over the dwell window span at most this many body heights, so walking through or circling a large zone is not treated as lingering | once per visit |
| `repeated_presence` | `count` new visits to a zone within `window_s`, from any subjects | | once per window per zone |
| `sequence` | a site track visits `zones` in order within `within_s`; other zones may come in between | | once per site track |
| `multi_camera` | a site track is seen on at least `min_cameras` cameras within `window_s` | | once per site track |
| `combination` | at least `min_matches` of the listed `rules` matched within `within_s`, for one linked subject (`scope: subject`) or anywhere (`scope: site`) | `rules`, `min_matches`, `scope` | once per subject / once per window |

Every rule may also set `name`, `description`, `active_days` (an overnight window belongs to the day it starts), `min_observations` (detections before it may fire), `cooldown_s` (repeats inside the cooldown are recorded as `info` with `rule_cooldown`), and `notify` (`auto`, `always`, or `never`). A `zone_entry` is judged at the moment of entry and may wait up to 15 s for enough observations, so arming later never fires for someone already inside. Arm modes are `disarmed`, `home`, `away`, `night`, and `vacation`. Each event carries `details.subject` (cameras, link scores, ambiguous candidates) and `details.observation` (track hits, box, kind) for explanations. See [intelligence.md](./intelligence.md).

The engine also emits one `activity` event (severity `info`) the first time a person or vehicle enters a non-quiet zone. This is the ordinary-activity log: it is stored and shown, but it never opens an incident.

### 8. Incidents and alerts (`incidents.py`)
- An event joins an open incident if it shares the site track (or a site track listed in `details.site_track_ids`), or if it is severity low or above on the same camera within `merge_window_s`. Otherwise a new incident opens, but only if the event is severity low or above.
- Severity is computed from the evidence on every update: the highest severity among *concerning* events (low or above, and not `activity`, `identity` or `scene_condition`; see `incidents.is_concerning`), raised one level once when `corroboration_behaviors` distinct concerning behaviour types (default 3) appear in one incident. Info events (ordinary activity, recognition statuses, rule events held back by a cooldown or a category switch) join incidents but never raise them, and repeated updates cannot ratchet severity up. The title follows the most severe behaviour.
- An incident stays open while its subjects are visible, and closes after `close_after_s` of quiet.
- `AlertPolicy`: the arm mode sets the minimum severity for a notification (default disarmed none, home high, away medium, night medium, vacation low). A rule's `notify: never` records without pushing; `notify: always` pushes in any armed mode regardless of the level. A notification ends with a "Why: rule … matched." line before the disclaimer. An incident notifies once, again only if its severity rises, under a global limit of `max_notifications` per `rate_window_s`. Held-back notifications are counted in the next message. An unacknowledged high incident sends one escalation after `ack_timeout_s`.
- Operator outcomes are `expected_activity`, `false_alarm`, `real_concern`, and `unclear`. They are the labels for future tuning.

### 9. Recording and storage (`recorder.py`, `store.py`)
- The pre-roll is a ring buffer of JPEG frames (`pre_roll_s`). An event in an incident starts or extends an MP4 clip, which stops after `post_roll_s` with no new triggers, or at `max_clip_s`. The writer tries H.264 (`avc1`) first and falls back to `mp4v`; many OpenCV pip wheels only provide mp4v, which browsers will not play inline, so the dashboard offers a download.
- An annotated snapshot is saved for a new incident and for any event of medium severity or above.
- SQLite tables: `events`, `incidents`, `audit` (settings changes, notifications, drone commands), plus `drone_inspections` (purged with incident retention, protected with their incident), `drone_flights`, `drone_maintenance` and `drone_companions` (aircraft records, kept). An hourly purge applies `privacy.retention_days.events` and `.media`. Media paths are stored relative to `<storage.dir>/media`.

### 10. Distribution (`runtime.EventBus`, `api.py`, `mqtt.py`, `notify.py`)
- Bus topics: `event`, `incident`, `notification`, `settings`, `drone`, `drone_inspection`, `config`, `health`.
- The API streams them over SSE, and `MqttPublisher` mirrors them to `<prefix>/<site_id>/<topic>`. Settings and drone topics are retained, and an LWT `status` topic reports online/offline.
- Notifiers run on a background thread. A failure in one channel never blocks the others or the video loop.

### 11. Reliability (`health.py`, `supervisor.py`, `storage_guard.py`, `resources.py`, `backup.py`, `daemon.py`)
Full detail: [reliability.md](./reliability.md).
- `HealthMonitor` (stdlib, runs in housekeeping) derives one state per camera from the worker heartbeat, the last processed frame, `FreezeDetector` (pixel-identical frames), the detector state, and the supervisor state. It writes `camera_status[...]["health"]`, opens and closes `outages` (SQLite), writes `camera_*` / `system_health` timeline events that **never open incidents**, and sends grouped, rate-limited `kind="health"` notifications after `notify_after_s`, regardless of arm mode.
- `WorkerSupervisor` restarts crashed workers and replaces stalled ones (abandoning the stuck thread), with exponential backoff, a restart budget per window, and a cooldown circuit breaker. Too many stuck threads raise a fatal condition, so the process restarts under `sentinel run`.
- `CameraWorker` reports a heartbeat, capture-to-decision and detection latency (p50/p95), skipped frames, and detector state. Repeated GPU inference errors switch to the CPU profile; without a fallback the camera is `ai_failed` until a reloaded detector succeeds on a real frame.
- `StorageGuard` keeps free space above `storage.min_free_mb`/`min_free_pct` by deleting the oldest unprotected media, then pauses recording (detection continues). `EventStore` writes never raise; failures mark the database component degraded.
- `backup.open_store` quick-checks the database at start, applies staged restores, and replaces a damaged file with the newest verified backup. `SiteConfigManager.load_effective` falls back to `config_history/` when `site.json` is damaged.
- `RunState` (`runstate.json`) heartbeats every 10 s, so a restart can tell a planned stop from a crash and record the downtime. `daemon.supervise` (`sentinel run`) restarts the server process; Windows background start uses Task Scheduler (`sentinel service install`).

### 12. Security intelligence (`rules.py`, `rule_lab.py`, `explain.py`, `insights.py`, `reports.py`)
Full detail: [intelligence.md](./intelligence.md).
- `rules.py`: plain-language rule descriptions, templates, and the fields the builder may set. `SiteConfigManager.save_rule` / `delete_rule` / `set_rule_enabled` validate and apply live.
- `rule_lab.py`: tests a candidate rule with the real tracker, engine, incidents and alert policy (`replay.run_scenario`). Sources are a simulated walk through zones, a scripted scenario, or recorded zone visits; it uses a throwaway database.
- `explain.py`: a structured explanation for an incident, separating observed from inferred (cross-camera links, repeated visits, site-wide combinations).
- The engine emits completed zone **visits** and **trips** (`drain_activity`), stored in SQLite `visits` / `trips` with no images, positions or identities. `insights.py` computes descriptive patterns, explained unusual observations, and suggestions that need the owner's approval; none of it raises alerts.
- `reports.py`: per-rule and per-camera nuisance rates from feedback, missed-event reports, and incident exports with SHA-256 evidence fingerprints (`evidence` table, written when a clip or snapshot is finished).

### 13. Installation and devices (`devices.py`, `planner.py`, `installation.py`)
Full detail: [installation.md](./installation.md).
- `devices.py` (stdlib): device categories and capabilities, hardware compatibility profiles with support levels, `validate_devices`, and live entries per camera/device with a `level` (`registered` → `connected` → `video` → `ai_verified`) earned only from received data. `SimulatedSensors` gives simulated sensors check-ins and battery.
- `planner.py` (stdlib): plan validation, coverage on a grid with line of sight, the benchmark-based detection range, recommendations, equipment estimates, checklists, and the printable report.
- `installation.py` (stdlib): `InstallationManager` persists the journey in `<storage>/installation.json` (separate from the site config, so planning never restarts cameras), and `readiness()` turns live devices, health and config into checks and a plain statement.
- `SentinelService` holds the drone fleet (`drones`, `primary_drone`; `runtime.drone` is the primary), rebuilt from config changes unless a drone is airborne, and the simulated sensors (stepped by the drone loop, which now always runs).

### 14. Sentinel AI Guide (`assistant/`)
Full detail: [assistant.md](./assistant.md).
- `assistant/tools.py`: a fixed tool set over existing services: `read` tools (live data), `ui` tools (buttons, cards, the secure sign-in form) and `propose` tools that store a pending proposal; `Toolbox.apply` runs a confirmed proposal through the existing validated backend calls.
- `assistant/core.py`: conversations, the provider tool loop (bounded rounds, append-only history), fallback to the built-in guide, confirmations and follow-ups computed from backend results.
- `assistant/guide.py`: the deterministic built-in guide over the same tools. `assistant/provider.py`: provider interface, selection and the Anthropic implementation (optional `anthropic` SDK). `assistant/deepseek.py`: DeepSeek over its OpenAI-format Chat Completions API (`httpx`), translating messages, tool calls and `reasoning_content`. `assistant/privacy.py`: secret scrubbing and address placeholders. `assistant/store.py`: conversations under `<storage>/assistant/`. `assistant/routes.py`: `/api/v1/assistant`.
- Settings: the `assistant` config section (validated in `assistant/settings.py`); provider keys live in the credential store or `DEEPSEEK_API_KEY` / `ANTHROPIC_API_KEY`.

### 15. Sentinel Brain (`brain/`, off by default)
Full detail: [brain.md](./brain.md). An advisory layer over the pipeline above: it never changes alerts, rules, config or devices.
- `brain/contracts.py`: hardware-independent `Observation`, `SOURCE_POLICIES` (what fixed cameras, drones, robots, sensors and phones may influence), `brain.*` bus topics, `RECOMMENDED_ACTIONS`, neutral-wording check.
- `brain/routine.py`: incremental routine baselines per zone and category (weekday/weekend × hour ± 1, stay histogram), decayed by half-life; aggregates only.
- `brain/identity_fusion.py` + `brain/presence.py`: face status × signed reports from paired phones; routine is never identity evidence; results grant nothing.
- `brain/reasoning.py`: `assess()` (incident → observed facts, context with basis, classification, reasons, uncalibrated confidence, recommended action, the alert policy's decision) and `assess_activity()` for ordinary activity.
- `brain/questions.py`, `brain/expectations.py`, `brain/preferences.py`: owner questions with quick replies, reply interpretation, temporary expected visits and the declaration parser, personalities.
- `brain/memory.py`: short-term memory and the long-term layers in the `brain_records` table (owner text DPAPI-encrypted). `brain/service.py`: the bus subscriber, worker and owner actions. `brain/routes.py`: `/api/v1/brain`.

### 16. Interactive Guardian (`interactive/`, off by default; needs the brain)
Full detail: [interactive.md](./interactive.md). The owner's phone app on top of the brain.
- `interactive/devices.py`: one-time pairing codes and device tokens (SHA-256 of the secret stored in `brain_records`; every request re-reads the record, so revocation is immediate).
- `interactive/outbox.py`: ordered, deduplicated feed for phones (sync after a sequence number, long-poll wait); `interactive/push.py`: Expo push, off by default, minimal content.
- `interactive/conversation.py`: deterministic local intents answered from the event store, brain and camera health, with sources, honest gaps and per-phone context; temporary expected visits and watches; weekly preferences as confirmed proposals.
- `interactive/ai.py`: optional language-model layer (DeepSeek, `interactive.ai`, off by default). Reuses the Guide's provider, key and privacy boundary; read tools over the deterministic handlers, allowlisted actions checked against the owner's words, answer checks (wording, safety claims, claimed changes, same-person links, ungrounded times), budgets, cache and cool-down; falls back to `conversation.py`. `conversation._guard` (confirmations, drone, alerts-off, trust) runs before it.
- `interactive/service.py`: bus traffic (brain questions, notifications, assessments, coverage, events) -> outbox and push; quiet-hours delivery; weekly preferences -> that day's expected visit; owner-confirmed notes; proactive conversation messages (coverage notifications; repeated unusual activity per personality). `interactive/routes.py`: `/api/v1/app`. App: `mobile/` (Expo / React Native).

## Configuration editing (`site_config.py`, `credentials.py`)
- `SiteConfigManager` owns the editable config. `load_effective` prefers `<storage>/site.json` over the file the service was started with (which is never modified). Every mutation is validated as a whole, written atomically (10 backups in `config_history/`), and then passed to `SentinelService.apply_config`.
- `apply_config` → `SentinelRuntime.reconfigure`: rebuilds the engine (zones, rules, topology, correlator), alert policy, and incident settings. It keeps open incidents, settings, and history. In-flight tracks restart because zone geometry may have changed. Only camera workers whose config changed are restarted.
- The managed copy keeps `${ENV}` placeholders unresolved, so environment secrets are never written to disk by the editor. Passwords live in `SecretStore` (DPAPI on Windows, a 0600 file elsewhere).

## Config reference

See `config/sentinel.example.json`. Top-level keys: `site` (id, name, `map` with `width_m`, `height_m`, `origin_geo`, `buildings`, `image`), `categories`, `environment`, `cameras[]` (id, name, fps, source, map pose, privacy_masks, zones, optional `recorder`; the list may be empty), `devices[]` (recorders, drones, docks, sensors: `id`, `category`, `name`, `profile`, `simulated`, `map`, `zone_id`, and per category `host`/`channels`/`model`, `adapter`/`connection`/`indoor`/`drone_model`/`drone_options`/`video` (set through the write-only `video_url`), `drone_id`), `topology.links[]`, `detector`, `tracker`, `engine`, `correlation`, `rules[]`, `incidents`, `alerts` (thresholds, rate limit, `channels[]`), `recording`, `privacy` (including `retention_days.protected`), `health` (timeouts, notifications, `supervisor`, `process`, `heartbeat`), `storage` (dir, free-space thresholds, `max_media_gb`, `backups`), `logging`, `mqtt`, `api` (host, port, `allowed_hosts` and `allowed_origins` for the Host/Origin checks in [api.md](./api.md#authentication)), `settings_defaults`, `assistant` (AI Guide provider settings; never a key), `drone` (plus `device` for the primary registered drone and `inspection_points[]`; when enabled it needs `site.map.origin_geo` and a `geofence`; its keys, including `safety.lost_contact_s`, `safety.safe_action_retry_s` and `video.check_every_s`, are listed in [drone-integration.md](./drone-integration.md#configuration)). An ntfy channel may use `topic_credential` (a credential-store entry) instead of `topic`. The reliability keys are listed in [reliability.md](./reliability.md#configuration-reference). Simulated cameras accept `source.faults` for failure testing. `python -m sentinel validate` checks identifiers, polygons, references between sections, rule parameters, and literal passwords.

Drone keys (`drone.adapter`, `connection`, `allow_flight_commands` (SITL only), `gcs_system_id`, `firmware_tested`, `drone_model`, and the extended `safety`, `weather` and `video`) are described in [drone-integration.md](./drone-integration.md#configuration). A drone's model (`drone/catalog.py`, [drone-models.md](./drone-models.md)) supplies defaults for weather limits, the simulator, camera geometry and tested firmware; explicit config values win.

Wildlife movement intelligence (`guardian/`): top-level `guardian` (enabled, cameras, protected_zones, protected_zone_types, approach_camera, min_confidence, min_track_s, sustained_s, hold_s, cooldown_s, reacquire_s, reacquire_body_heights, closing_rate, closing_rate_m, notify_min_level, ignore_kinds, sensitivity, species, species_classifier, movement, risk) and per-camera `guardian` (`moving_camera`, `calibration.image_points`/`ground_points_m`). Off by default. See [wilderness-guardian.md](./wilderness-guardian.md#configuration).

Optional species recognition: `guardian.species_classifier` (enabled, model_dir, providers, min_confidence, min_margin, group_confidence, min_agreeing, reclassify_s, max_crops_per_track, min_box_px, pad, country, admin1_region, queue_size, cpu_threads, blank_confidence, blank_recheck_s, settle_confidence; off by default). A species confirmed at `settle_confidence` (0.95) by `min_agreeing` crops is not re-classified (each crop holds the shared GPU for about 0.35 s on the Iris Xe; 1 turns this off). Camera workers call `runtime.guardian_species_frame()` after each processed frame. It copies the boxes of guardian tracks that are due (`GuardianMonitor.species_requests`) and hands them to one background `SpeciesWorker` (bounded queue: full means skip, never wait), which runs SpeciesNet on ONNX Runtime and returns scores to `GuardianMonitor.species_result` under the runtime lock. `guardian/species.py` (stdlib) decides confirmed / uncertain / unknown. The ONNX session loads on the first animal. A missing model degrades the `guardian_species` health component and Guardian keeps its detector labels. A track that only the camera-trap animal detector's generic `animal` label has described is set aside (no level, event or overlay; `set_aside` in the view) once `min_agreeing` crops agree it is `blank` at `blank_confidence` (0.8; 1 turns it off); a generic box whose first crop looks blank is re-checked after `blank_recheck_s` (1 s) instead of `reclassify_s`. See [guardian-datasets.md](./guardian-datasets.md#species-recognition-speciesnet).

Household-member recognition (`identity/`, off by default): top-level `identity` (enabled, zones, detector_model, recognizer_model, match_threshold, unknown_below, min_margin, min_agreeing, min_unknown, min_face_px, min_face_score, recheck_s, max_attempts, queue_size, cpu_threads, enroll_min_face_px, enroll_min_photos, max_templates). `zones` is required when enabled and may not name street, sidewalk or ignore zones. Rule fields `identity_filter` (`any` | `not_known`) and `identity_wait_s` (0–10, `zone_entry` only). Camera workers call `runtime.identity_frame()` after each processed frame; `IdentityMonitor.requests` picks person tracks in recognition zones that are due, the camera thread copies the upper part of each box, and one `IdentityService` worker (bounded queue) finds the face, compares its template with the gallery, discards the template and hands only the verdict to `IdentityMonitor.result` under the runtime lock. The engine reads `identity_lookup(site_track_id)` only when recognition is on. Status changes become `identity` info events. The gallery is `<storage>/identity/gallery.dat` (DPAPI). See [identity.md](./identity.md).

Interactive Guardian (`interactive/`, off by default): top-level `interactive` (enabled, pairing_code_minutes, max_devices, outbox_days, watch_max_hours, push {provider none|expo, content minimal|summary}, ai {provider none|deepseek, model, effort, timeout_s, turn_deadline_s, max_tool_rounds, max_output_tokens, history_messages, daily_token_limit, daily_spend_limit, prices_per_million_tokens {input, cached_input, output}, max_requests_per_hour, cache_seconds, outage_cooldown_s}); `enabled` requires `brain.enabled`; `ai` is validated in `interactive/ai.validate_ai` (no keys in the config; a spending limit needs prices). Validated in `interactive/settings.validate_interactive`. `interactive.routes.add_routes` starts the service with the API (and restarts or stops it on the next request after a config edit). Records live in `brain_records` (kinds app_device, app_pairing, app_outbox, app_context, app_watch, app_standing, app_note, app_ai_usage). See [interactive.md](./interactive.md).

Sentinel Brain (`brain/`, off by default): top-level `brain` (enabled, routine_half_life_days, routine_min_days, rare_rate, common_rate, routine_max_keys, short_term_minutes, short_term_max, queue_size, presence_max_age_s, expected_visit_max_hours, encrypt_text, retention_days {assessment, question, message, feedback, expected_visit, memory_update}). Validated in `brain/settings.validate_brain`. The runtime builds `BrainService` when enabled; bus callbacks only enqueue, and `housekeeping` queues finished visits and a minute tick, and reports the `brain` health component. Records live in `brain_records` (`sentinel.db`). See [brain.md](./brain.md).

New rule type `zone_approach` (`zones` required; `within` 0.1–20 body heights, default 2; `min_closing` 0.2–20, default 1; `window_s` 1–60, default 4).

Drone person standoff: `drone.safety.person_standoff_m` (10–100, default 30). People are reported by the incident behind a request (the inspected zone, when the incident involved a person), by the fixed cameras (`runtime.person_map_areas()`, a lock-free snapshot of zones with a person present now) and by the drone's own video. See [identity.md](./identity.md#drone-person-standoff).

Runtime settings (arm mode, sensitivity, notifications on/off) are changed through the API and persisted to `<storage.dir>/settings.json`.

## Threading model

- One thread per camera: the capture reader (OpenCV sources only) plus the worker, owned by `WorkerSupervisor`.
- `SentinelRuntime` serializes engine, incident, and store access with an `RLock`.
- Separate threads handle housekeeping (1 s: supervision, expiry, incident close, escalations, camera health; 10 s: run-state heartbeat; 15 s: resource sampling; 60 s: storage guard; hourly: retention; daily: backup, on its own short-lived thread), the drone safety loop (0.5 s), and the notification dispatcher.
- The optional Interactive Guardian runs one worker thread (bounded queue) for the phone feed and push; app long-polls (`/api/v1/app/sync`) wait at most 25 s on a condition variable in the API's thread pool.
- The optional Sentinel Brain runs one worker thread fed by a bounded queue. Its lock order is brain → runtime: the worker never takes the runtime lock, and the runtime never waits for the brain.
- Under `sentinel run`, a separate supervisor process owns the server process.
- Uvicorn serves the API on its own event loop. SSE subscribers receive bus messages through `loop.call_soon_threadsafe`.

## Optional accessory and agricultural configuration

`drone/accessories.py` supplies the existing compatibility and payload catalog.
`flame/` implements field mapping, records, thermal simulation, operation
monitoring and reports against the same service, store, drone manager, API and
Guide. See [FLAME Mode](flame.md). Physical accessory profiles are planning-only.
Fixed-camera processing is independent of the selected drone configuration.

`FlameService` reads the applied `SentinelService.config` snapshot. Site saves
hold the editor lock while calling `apply_config`, which may acquire fleet and
manager locks. Readiness and FLAME hooks must not take the editor lock while
holding those locks. The snapshot is replaced before fleet rebuilds. Damaged
`flame.json` files are preserved with hashes before defaults can be saved.

## Known limitations

- The IoU tracker can still swap identities when people cross paths while both are hidden for several frames (it has no appearance evidence). Cross-camera linking without appearance evidence is deliberately conservative, so the same person may appear as two site tracks.
- One clip writer per camera: overlapping incidents on one camera share a clip.
- `active_hours` use the server's local time zone.
- There is a single shared API token, with no per-user accounts or roles yet (Phase 2).
- Not yet validated on real cameras at night (infrared), in rain or snow, or under headlight glare.
