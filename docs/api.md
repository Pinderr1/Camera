# Sentinel API (v1)

The dashboard and any future mobile app share this one API. Interactive OpenAPI docs are served at `/api/docs`, and the schema at `/api/openapi.json`.

## Authentication

- Set `SENTINEL_API_TOKEN` in the service environment. Without it, the server only binds to loopback and auth is disabled. Use that for local development only.
- **Apps:** send `Authorization: Bearer <token>`.
- **Browser:** `POST /api/v1/session {"token": "..."}` sets an HttpOnly, SameSite=Strict cookie (marked Secure over HTTPS), so `<img>` MJPEG and `EventSource` work without the token appearing in URLs. `DELETE /api/v1/session` signs out.
- Optional header `X-Sentinel-Operator: <name>` sets the actor recorded in the audit log.
- Remote access: put the server behind a VPN (WireGuard/Tailscale) or an authenticated HTTPS reverse proxy. Never port-forward it.
- **Host and Origin checks** (every route, before authentication):
  - Without a token, the `Host` header must name loopback (`127.0.0.1`, `localhost`, `[::1]`) or a name in `api.allowed_hosts`; anything else gets `400`. This blocks DNS rebinding (a web page whose own name resolves to 127.0.0.1). With a token, `Host` is checked only when `api.allowed_hosts` is set.
  - A browser request that changes something (`POST`, `PUT`, `PATCH`, `DELETE`) must carry an `Origin` equal to the `Host` it was sent to (or to `X-Forwarded-Host` set by a reverse proxy), or listed in `api.allowed_origins`; otherwise `403`. Any browser request to `/api/` marked `Sec-Fetch-Site: cross-site` gets `403`, so another website cannot drive or embed the API. Apps and scripts send no `Origin` and are unaffected; the bearer token still applies to them.
  - `api.allowed_hosts`: host names or addresses only (e.g. `sentinel.home.arpa`, a Tailscale address). `api.allowed_origins`: origins only (e.g. `https://sentinel.example.net`). Both are validated.
- Connection tests (`POST /api/v1/onboarding/test`, `/onboarding/onvif/inspect`, `/onboarding/channels`) only reach local or private IPv4 devices: the scheme is checked (RTSP/RTSPS, HTTP/HTTPS), the name is resolved once and that address is used for the connection, ONVIF endpoints and stream addresses a camera reports are kept on the inspected device, and redirects are not followed. A refused ONVIF address returns `422`; a refused test returns `kind: "target_refused"`. File sources must be files on the hub (no URLs or network shares).
- A connection test of a **saved** camera (`camera_id` present) returns its preview with the camera's privacy masks applied (`privacy_masks_applied`), or no preview at all if masking fails.

## Resources

| Method | Path | Notes |
| --- | --- | --- |
| GET | `/api/v1/health` | No auth. Liveness only |
| GET | `/api/v1/site` | Site map, cameras (no source URLs), zones, topology, rules, privacy, `drone_enabled`, `drone_points` (drone inspection locations) |
| GET | `/api/v1/state` | Settings, camera status, open incidents, active site tracks, `coverage` (`state`: `full\|unverified\|degraded\|none\|not_running\|no_cameras`, `monitoring`, `total`, `not_monitoring[]`, `components`) |
| GET | `/api/v1/cameras` | Cameras with `status`: `health` (`state`, `label`, `monitoring`, `since_ms`, `reason`, `warnings`), `connected`, `fps`, `target_fps`, `last_frame_ms`, `error`, `metrics`, `detector_state`, `worker_state`, `restarts_total` |
| GET | `/api/v1/cameras/{id}/snapshot.jpg` | Latest annotated frame (privacy-masked). `X-Sentinel-Monitoring: true\|false` and `X-Frame-Age-Ms` say whether it is live |
| POST | `/api/v1/cameras/{id}/restart` | Restart the camera's processing and reset its restart budget. 409 when cameras are not running in this session |
| GET | `/api/v1/cameras/{id}/stream.mjpg` | MJPEG preview at the camera's fps |
| GET | `/api/v1/events` | Filters: `since_ms`, `until_ms`, `camera_id`, `min_severity`, `incident_id`, `limit` (≤1000) |
| GET | `/api/v1/incidents` | Filters: `status=open\|closed`, `since_ms`, `limit` |
| GET | `/api/v1/incidents/{id}` | Incident plus its events |
| POST | `/api/v1/incidents/{id}/acknowledge` | Idempotent |
| POST | `/api/v1/incidents/{id}/resolve` | `{"outcome": "expected_activity\|false_alarm\|real_concern\|unclear"}` |
| GET | `/api/v1/search/incidents` | Filters: `since_ms`, `until_ms`, `camera_id`, `zone_id`, `label`, `min_severity`, `outcome` (`expected_activity\|false_alarm\|real_concern\|unclear\|unreviewed`), `rule_id`, `q` (text), `limit` |
| GET | `/api/v1/incidents/{id}/explanation` | Structured explanation: `headline`, `objects`, `cameras` (with `basis`), `zones`, `sequence` (each `observed` or `inferred`), `rules` (plain description, matched details, downgrades), `confidence` (detection range, cross-camera links, uncertainty), `severity.reasons`, `evidence` (drone snapshots as `drone_snapshot`), `statement`, and `drone_inspections` when the drone inspected for this incident (reported separately from the fixed cameras) |
| POST | `/api/v1/incidents/{id}/notes` | `{"text"}`, appended (never edited) and audited |
| GET | `/api/v1/incidents/{id}/export` | Zip: `report.html`, `report.json`, `manifest.json` (SHA-256 per file), and with `?include_media=true` the recordings. Evidence is reported as intact, changed, missing, or not fingerprinted. Audited |
| POST / GET | `/api/v1/missed` | Report activity Sentinel did not report: `{"occurred_ms", "camera_id", "zone_id"?, "category"?, "description"?}`. Stores what Sentinel recorded on that camera within ±5 min. `GET ?days=` lists reports |
| GET | `/api/v1/reports/performance?days=` | Per rule and per camera: matches, recorded-only matches, incidents, notifications, outcomes, `nuisance_rate`, `genuine_rate`, missed reports |
| GET | `/api/v1/insights?days=` | Activity statistics, changes, unusual observations (information only) and suggestions; see [intelligence.md](./intelligence.md) |
| POST | `/api/v1/incidents/{id}/protect` | `{"protected": true\|false}`. Protected recordings skip disk-space purges and use `retention_days.protected` |
| GET | `/api/v1/media/{path}` | Clips and snapshots referenced by events and incidents |
| GET / PATCH | `/api/v1/settings` | `arm_mode` (`disarmed\|home\|away`), `sensitivity` (`low\|normal\|high`), `notifications_enabled`. A save failure returns 503 with saved and running settings unchanged. The push switch applies to every channel, including Expo and phone-local notifications. |
| GET | `/api/v1/audit` | Operator and system actions |
| GET | `/api/v1/stream` | Server-sent events: `event`, `incident`, `notification`, `settings`, `drone`, `drone_inspection` (an inspection finished), `config`, `health` (the coverage object, on every health transition) |
| GET | `/api/v1/drone` | Primary drone: `drone_id`, `adapter`, `physical`, `mode` (`propose`: the pilot flies exported routes; `command`: simulators only) and `mode_reason`, `telemetry` (including flight mode, landed state, EKF, pre-arm, HDOP, wind, gimbal angle, recent FC messages), `flight_state`, `safety_state`, `preflight_blockers`, `readiness`, `parameter_audit`, `conditions`, `advisories`, `companion`, `video`, `flight` (open flight), `maintenance`, `requests` (each with `aircraft` and, once approved, `flight_estimate`), `geofence`, `safe_transit_altitude_m`, `home`, `model` (`id`, `name`, `tier`, `status`, `camera`, `capabilities`, `options`, `limitations`, `label`), `health` (`state` ok/info/warn/critical, `conditions` [{`id`, `severity`, `text`, `evidence`}] for stale, implausible or alarming telemetry, `return_home_possible` and why, battery `drain` against the model estimate), `records_ok` (false after a record write failed), `journey` (see `/drone/journey`). Telemetry adds per-signal times (`gps_ms`, `battery_ms`, `gimbal_ms`, `ekf_ms`), rejected and jumping positions, `fc_reboots`, `link_signed`, `link_delay_ms`, `battery_state`, `fence_breach`, `other_vehicles`. `video` adds `stream_check` and the states `unverified`, `ready`, `unreachable`, `frozen`, `blank`, `no_video` |
| GET | `/api/v1/drone/readiness` | `{"ready", "mode", "model", "blockers", "checks": [{"id", "label", "state": "pass\|fail\|warn\|na", "detail", "blocker"}]}`. Model checks include `lockout`, `daylight`, a required `companion` or `video`; approval also refuses routes that exceed the model's estimated endurance (`route_exceeds_endurance`) |
| GET | `/api/v1/drone/link` | MAVLink link state, reconnects, parameter count, fence vertices (never credentials) |
| POST | `/api/v1/drone/conditions` | Operator's on-site confirmation: `{"precipitation": bool, "visibility_ok": bool, "wind_mps"?, "temperature_c"?, "note"?, "daylight"?: bool, "lights_ok"?: bool}` (valid `drone.weather.conditions_ttl_s`). Day-only models refuse approval when `daylight` is false; night flights need `lights_ok` |
| GET | `/api/v1/drone/models` | Drone model comparison: `models` (Lite, Pro, Thermal with hardware, capabilities, camera, flight estimates, requirements, options, limitations, `support_note`), `rows` (capability by model: `yes`/`optional`/`limited`/`no`), `facts`, `shared`, `all` (including `generic_ardupilot`), `capabilities`. No prices. Available before any drone is registered |
| POST | `/api/v1/drone/models/recommend` | `{"night"?, "windy"?, "zoom"?, "obstacles"?, "property_size_m"?, "budget"?}` → `{"model", "name", "reasons", "limitations", "cautions", "alternatives"}` |
| GET | `/api/v1/drone/diagnosis` | `?drone_id=` (default primary) → `{"summary", "findings": [{"check", "label", "state", "detail", "blocks_approval", "causes", "steps"}], "next_step": {"check", "label", "step", "cause", "remaining_steps"} | null, "retest"}`, model-specific; findings include live flight-health conditions (`health:<id>`) and the drone camera (`video:<state>`) when no readiness check already covers them. 404 for planned or unknown drones |
| GET | `/api/v1/drone/journey` | The drone setup journey from evidence only: `{"level", "level_text", "level_index", "steps": [{"id", "title", "state": "done\|attention\|todo", "detail", "action"}], "next", "simulated", "records", "notes"}`. Levels: `planned`, `simulated`, `hardware_detected`, `connected`, `partially_configured`, `configured`, `bench_verified` (a passing bench record matching the current parameter fingerprint), `flight_test_verified`, `operationally_authorized` (records a named person made). None of them enables flight commands to a real aircraft |
| POST | `/api/v1/drone/inspections` | `{"zone_id": "..."}`, `{"point_id": "..."}` (one of `drone.inspection_points`), or `{"lat":..,"lon":..}`, plus optional `incident_id`. Creates a pending request on the primary drone; this never flies |
| GET | `/api/v1/drone/inspections` | Stored inspections (`?incident_id=`, `limit`), including finished ones with `observations` and `evidence_paths` |
| GET | `/api/v1/drone/inspections/{id}` | One inspection: status, phase, mode, route, times, flight id, observations |
| GET | `/api/v1/drone/inspections/{id}/route` | The approved route, or a `preview` of the route approval would produce |
| GET | `/api/v1/drone/inspections/{id}/mission` | Download for a ground station: `?format=plan` (QGroundControl JSON, with the geofence) or `waypoints` (`QGC WPL 110`). Audited |
| POST | `/api/v1/drone/inspections/{id}/approve` | Operator approval. Fails with 409 while readiness has blockers or the route leaves the geofence. `propose` mode: status `approved` until the pilot flies it within `approval_window_s`. `command` mode (simulators): Sentinel flies it |
| POST | `/api/v1/drone/inspections/{id}/deny` | `{"note": "..."}` |
| POST | `/api/v1/drone/commands` | `{"action": "takeoff\|goto\|hold\|return_home\|land", "params": {...}}`. Simulators only; real aircraft refuse (409) |
| GET | `/api/v1/drone/flights` | Flight log: start/end, duration, max altitude, distance, battery, flight states, FC messages, safety events, linked inspection |
| GET, POST | `/api/v1/drone/maintenance` | Records (`inspection`, `repair`, `battery`, `propellers`, `firmware`, `calibration`, `commissioning`, `equipment_check`, `bench_test`, `flight_test`, `authorization`, `note`) and a summary. POST `{"kind", "note"?, "verdict"?: "pass\|fail"}`: `bench_test` and `flight_test` need a verdict; those and `authorization` are refused for the built-in simulator and store the current parameter fingerprint. `commissioning` stores the FC parameters as the reference for later change detection (not returned) |
| GET | `/api/v1/drone/video.mjpg` | Annotated drone camera during an inspection (404 without `drone.video`) |
| GET | `/api/v1/drone/companions` | Paired companion computers with state (`reporting`/`silent`/`revoked`) and their last health report. Never secrets |
| POST | `/api/v1/drone/companions/code` | `{"drone_id"?}` → `{"code": "ABCD-EFGH", "expires_ms"}`: one-time pairing code, 10 minutes |
| DELETE | `/api/v1/drone/companions/{id}` | Revoke: sessions end, the secret is deleted |
| POST | `/api/v1/drone/companion/pair` | **Device endpoint** (no operator token): `{"code", "name", "hardware"}` → `{"companion_id", "drone_id", "secret"}` once. 403 for wrong or expired codes; pairing pauses after 10 failures |
| POST | `/api/v1/drone/companion/session` | **Device endpoint**: `{"companion_id", "timestamp_ms", "nonce", "mac"}` with `mac = HMAC-SHA256(secret, "sentinel-companion-session-v1\|id\|timestamp\|nonce")` → `{"token", "expires_ms"}` (30 min). Replays and clocks off by more than 120 s are refused |
| POST | `/api/v1/drone/companion/report` | **Device endpoint**, `Authorization: Companion <token>`: `{"health", "relay", "video"}` |

### Security rules

| Method | Path | Notes |
| --- | --- | --- |
| GET | `/api/v1/rules` | `rules` (each with `display_name` and `plain` {what, when, then}), `templates`, `catalog` (types, classes, modes, days, severities, zones, zone types, scenarios, mode notification levels) |
| POST | `/api/v1/rules` | Create from builder fields; the id comes from the name. Validated with the whole config (422 on errors), saved, audited, and applied live |
| PUT / DELETE | `/api/v1/rules/{id}` | Replace or delete. A rule used by a combination cannot be deleted (422) |
| PUT | `/api/v1/rules/{id}/enabled` | `{"enabled": bool}` |
| POST | `/api/v1/rules/check` | Validate and describe a draft without saving: `{"valid", "errors", "plain"}` |
| POST | `/api/v1/rules/test` | `{"rule", "source": "walk\|scenario\|history", "arm_mode", "start"?, "steps"?: [{"zone_id","stay_s","gap_s"}], "label"?, "scenario"?, "days"?}`. Runs the real engine on a throwaway database; returns `fired`, `incidents`, `notifications`, `other_rules_fired`, `notes`, `verdict`. Audited |

`PATCH /api/v1/settings` accepts `arm_mode` `disarmed|home|away|night|vacation`.

### System health and backups

See [reliability.md](./reliability.md). None of these return stream addresses or passwords; backup contents never leave the server.

| Method | Path | Notes |
| --- | --- | --- |
| GET | `/api/v1/system/health` | `coverage`; `cameras[]` (health, fps, `metrics` with `detect_ms_p50/p95`, `latency_ms_p50/p95`, `frames_processed`, `frames_skipped`; reconnects, restarts, detector provider and state); `resources` (CPU, memory, NVIDIA GPU, disk); `storage` (free space, threshold, recording paused, media size); `database` (write failures, last recovery); `backups`; `service`; recent `notifications` |
| GET | `/api/v1/system/outages` | Filters: `since_ms`, `camera_id`, `limit`. Each: `outage_id`, `scope` (`camera\|storage\|database\|service\|process\|notifications`), `kind`, `states`, `camera_id`, `started_ms`, `ended_ms` (null while ongoing), `duration_s`, `reason`, `notified` |
| GET | `/api/v1/system/backups` | Name, `created_ms`, `label`, `files`, `size_bytes`, `includes_credentials` |
| POST | `/api/v1/system/backups` | `{"label": "manual"}`. Writes a backup now |
| POST | `/api/v1/system/backups/{name}/verify` | `{"ok", "problems"}` |
| POST | `/api/v1/system/backups/{name}/restore` | `{"parts": ["config", "settings", "database"]}`. Writes a `pre-restore` backup, applies config and settings now, and stages the database for the next start. Returns `applied`, `staged`, `safety_backup` |

### Setup (configuration)

All changes are validated as a whole, saved to `<storage>/site.json` with backups, audited, published on the `config` SSE topic, and applied to the running pipeline. Only cameras whose settings changed are restarted.

| Method | Path | Notes |
| --- | --- | --- |
| GET | `/api/v1/config` | Editable site config. Camera `source` is the safe public view (no URLs, paths, or passwords). `catalog` lists zone types, categories (with defaults and COCO labels), source types, and brand templates |
| POST | `/api/v1/config/cameras` | `{"name", "fps", "enabled", "draft_id"}`, where `draft_id` comes from a connection test. Returns `{"id"}` |
| PUT | `/api/v1/config/cameras/{id}` | Same fields. A new `draft_id` replaces the source; a `source` object can be sent instead (write-only fields are kept when omitted) |
| DELETE | `/api/v1/config/cameras/{id}` | Removes zones from rules (disabling rules left without zones), drops links, deletes the stored credential |
| PUT | `/api/v1/config/camera-order` | `{"order": [ids]}` |
| PUT | `/api/v1/config/cameras/{id}/zones` | `{"zones": [{"id"?, "name", "type", "polygon"}], "privacy_masks": [polygon]}`, normalized 0–1. Returns `{"zones", "notes"}` |
| PUT | `/api/v1/config/map` | `{"width_m", "height_m", "cameras": [{"id","x","y","heading_deg","fov_deg"}], "zones": [{"id","map_polygon"\|null}]}`, in metres (x east, y south) |
| PUT / GET | `/api/v1/config/map/image` | Raw PNG/JPEG body (≤ 10 MB) / the stored image |
| PUT | `/api/v1/config/topology` | `{"links": [{"from","to","min_transit_s","max_transit_s","overlap","bidirectional","from_zones","to_zones"}]}` |
| PUT | `/api/v1/config/categories` | `{"categories": {"animal": {"detect": true, "alerts": false}, ...}}` site-wide |
| PUT | `/api/v1/config/cameras/{id}/categories` | Per-camera override |
| GET | `/api/v1/cameras/{id}/frame.jpg` | Clean (privacy-masked, unannotated) frame for the editors, refreshed once a second |

### Onboarding

| Method | Path | Notes |
| --- | --- | --- |
| POST | `/api/v1/onboarding/test` | `{"source": {..., "password"?}, "camera_id"?}`, `{"draft_id"}`, or `{"camera_id"}` (stored source). Returns `ok`, `kind`, `message`, per-stream `resolution`/`measured_fps`/`codec`/`hw_decode_active`, `ai_stream`, `diagnostics`, `snapshot_jpeg_b64`, and `draft_id`. Never echoes addresses or passwords |
| GET | `/api/v1/onboarding/templates` | Brand templates (labels and whether they have sub-streams and snapshots) |
| GET | `/api/v1/onboarding/decode` | Hardware-decoding capability of this build |
| POST | `/api/v1/onboarding/local-devices` | Probes USB/capture device indices (opens devices briefly) |
| POST | `/api/v1/onboarding/onvif/discover` | WS-Discovery (3 s) on the local segment |
| POST | `/api/v1/onboarding/onvif/inspect` | `{"xaddr", "username", "password"}`. Returns device info, profile summaries, and a `draft_id` |
| GET | `/api/v1/onboarding/network?refresh=` | This computer's adapters (name, type, IPv4/prefix, gateway, DHCP, DNS, Windows network profile), firewall profiles, network-level `findings`, and the troubleshooter's `brands`. Cached 30 s; `refresh=true` re-reads. No MAC addresses, Wi-Fi names, or public IPs |
| POST | `/api/v1/onboarding/network/diagnose` | `{"host", "brand"?, "device_mask"?, "device_gateway"?, "rtsp_port"?, "http_port"?, "discover"?}`. Probes one private address (ping, TCP 80/443/554/8000/9000/37777, the routers involved, optional SADP/ONVIF) and returns `reachable`, `summary`, `route`, `checks`, `identity`, `discovered`, and `findings`. Public addresses and bad masks: 422 |
| POST | `/api/v1/onboarding/network/discover` | `{"confirm": true, "sadp"?, "onvif"?, "port_check"?}`. User-approved search of this computer's own networks. `port_check` covers at most the /24 around each local address. Without `confirm`: 422. Returns `devices` (with `on_local_network` and `network`), `networks_searched`, `notes` |
| POST | `/api/v1/onboarding/channels` | `{"source": {..., "password"?}}` or `{"draft_id"}`, `max_channels` (≤ 64). RTSP DESCRIBE per recorder channel (stops on the first login failure). Each channel that answers carries its own `draft_id` for `POST /config/cameras` |

| GET | `/api/v1/onboarding/guidance/new-cameras` | Symptom → checks for new PoE, Wi-Fi and login/codec problems (read-only guidance) |

A **finding** is `{"code", "status", "title", "explanation", "evidence": [...], "steps": [...], "data": {...}}`. `status` is `confirmed` (Sentinel observed the fault), `suspected` (a likely cause the evidence cannot prove), `ruled_out` (checked, not the problem), `info`, or `ok`. Codes are stable identifiers (for example `unreachable`, `subnet_mismatch`, `rtsp_closed`, `vpn_route`, `public_profile`, `found_elsewhere` with `data.host`); titles and text may change. Diagnosis, discovery, and channel searches are written to the audit log (address and outcome only).

### Devices and installation

See [installation.md](./installation.md). Device registration records what is installed; `level` (`registered\|connected\|video\|ai_verified`) is earned only from data Sentinel received.

| Method | Path | Notes |
| --- | --- | --- |
| GET | `/api/v1/devices` | `devices[]`: this computer (`hub_local`), cameras, recorders, drones, docks, sensors. Each has `id`, `category`, `name`, `profile`, `support`, `simulated`, `capabilities`, `level`, `state`, `detail`, `warnings`, `removable`, plus category fields (camera `zones`/`privacy_masks`/`recorder`; recorder `host`/`channels_added`; drone `battery_pct`/`docked`/`primary`/`safety_state`; sensor `battery_pct`/`last_event`). Never stream addresses or passwords |
| GET | `/api/v1/devices/catalog` | `categories`, `registrable`, `capabilities`, `support_levels`, `levels`, `profiles` (hardware compatibility profiles) |
| POST | `/api/v1/devices` | Register a recorder, drone, dock or sensor: `{"category", "name", "profile"?, "simulated"?, "map"?: {"x","y"}, "zone_id"?, "host"?, "channels"?, "model"?, "connection"?, "indoor"?, "drone_id"?, "drone_model"?, "drone_options"?, "video_url"? (write-only; responses show `url_set`)}`. Cameras use `/config/cameras`. Unsupported profiles, unknown drone models and options a model does not offer: 422 |
| PUT | `/api/v1/devices/{id}` | Same fields (category cannot change) |
| DELETE | `/api/v1/devices/{id}` | Removes a device **or a camera** and unlinks it (recorder links, docks, primary drone, plan items). Returns `notes`, `plan_items_unlinked` |
| POST | `/api/v1/devices/{id}/test` | Simulated sensors only: records an `info` `sensor_test` event (never an incident) |
| PUT | `/api/v1/config/drone` | `{"enabled"?, "device"? (primary), "home_map"?, "geofence"?: {"property": true} or {"map_polygon", "min_altitude_m", "max_altitude_m"}, "inspection_points"?: [{"name", "map": [x, y]}]}`. Needs `site.map.origin_geo` |
| PUT | `/api/v1/config/notifications` | `{"ntfy"?: {"enabled", "server", "topic"? (stored in the credential store), "attach_snapshot"}, "mqtt"?: {"enabled"}}`. Applied without a restart. Returns the notification view (never the topic) |
| GET | `/api/v1/installation` | `state` (path, property, questionnaire, recommendation, plan, step marks, current step, completion), `steps`, `paths`, `property_types`, `site`, `devices`, `readiness` (`levels`, `statement`, `checks[]` with `step`/`status` `pass\|warn\|fail\|pending`/`blocking`, `steps`, `blocking`, `open_issues`, `can_complete`), `drone`, `notifications`, `processing` |
| PUT | `/api/v1/installation` | `{"path"?, "property"?, "current_step"?, "steps"?: {"plan": "done\|skipped\|pending"}}` |
| POST | `/api/v1/installation/property` | `{"name", "property_type", "width_m", "height_m", "latitude"?, "longitude"?, "notes"?}`. Saves the site name and map size (and location) through the config editor |
| POST | `/api/v1/installation/recommend` | Questionnaire → camera suggestion (saved with the installation) |
| GET / PUT | `/api/v1/installation/plan` | The property plan `{"items": [...]}`. PUT validates, saves, and returns the plan with `coverage` |
| POST | `/api/v1/installation/plan/coverage` | Coverage analysis and equipment `estimate` for a posted (unsaved) plan, or the saved one when `items` is absent |
| GET | `/api/v1/installation/report` / `report.html` | Installation plan as JSON, or as a printable self-contained page (`?download=true` for a file) |
| POST | `/api/v1/installation/test-notification` | Sends a labelled test through every enabled channel and returns per-channel outcomes |
| POST | `/api/v1/installation/complete` | `{"acknowledge_issues": bool}`. 409 while a blocking check fails, or when open issues are not acknowledged |
| POST | `/api/v1/installation/reopen` / `reset` | Reopen a completed installation; reset the journey (`{"keep_plan": true}`), keeping cameras, devices and settings |

### Assistant

Sentinel AI Guide; see [assistant.md](./assistant.md). Conversations live on the hub. Messages, cards and actions never contain passwords, API keys or stream addresses.

| Method | Path | Notes |
| --- | --- | --- |
| GET | `/api/v1/assistant` | `mode` (`ai` or `guide`), `provider`, `provider_display`, `model`, `configured_provider`, `configured_model`, `providers` (choices with their models), `external`, `reason` (why the built-in guide is answering), `privacy` (what is shared), `starters`, `welcome` |
| PUT | `/api/v1/assistant/settings` | `{"provider"?: "none\|deepseek\|anthropic", "model"? (`deepseek-flash`, `deepseek-v4-pro`, `claude-opus-5-5`), "effort"?, "share_network_details"?, "api_key"? (write-only, credential store), "key_provider"? (`deepseek\|anthropic`; default: the selected provider), "forget_api_key"?}`. Validated through the config editor; returns the status |
| GET / POST | `/api/v1/assistant/conversations` | List (id, title, updated, message count) / create |
| GET / DELETE | `/api/v1/assistant/conversations/{id}` | `messages[]`: `{id, role: user\|assistant\|note, text, source: ai\|guide\|system, cards[], actions[], ms}` / delete permanently |
| POST | `/api/v1/assistant/conversations/{id}/messages` | `{"text"}` (≤ 2000 chars; passwords and keys are removed before storing). Returns the new messages. Cards: `choices`, `proposal` (`action_id`, `title`, `summary`, `effects`, `status`), `recorder_login` (host, brand, template, port), `preview` (camera ids), `devices_found`. Actions: `{"type": "open", "target", "label", ...}` |
| POST | `/api/v1/assistant/conversations/{id}/actions/{action_id}` | `{"confirm": bool}`. Confirm runs the existing backend call and returns its result; 409 if the proposal is no longer pending |
| POST | `/api/v1/assistant/conversations/{id}/events` | `{"event": "channels_scanned\|cameras_added"}` after the secure sign-in form; the outcome is read from Sentinel's own audit log and config, not from the browser |

Errors use standard status codes with `{"detail": "..."}`: 401 (auth), 404 (unknown id), 409 (drone rejected, for example preflight blocked; camera processing not running), 422 (validation), 507 (backup could not be written).

## Wilderness Guardian

`GET /api/v1/guardian[?camera_id=]` returns `enabled`, `levels`, `notify_min_level`, `calibrated_cameras`, `species_classifier` (`{"enabled": false}`, or the optional SpeciesNet worker's `state` starting/ready/failed/stopped, `error`, `model`, `provider`, `load_ms`, `classified`, `dropped`, `failures`, `mean_ms` and the decision `settings`) and `tracks[]`. Each track has `guardian_track_id`, `camera_id`, `track_id`, `kind`, `species` (display, concern, status `detector_class` / `classifier` / `classifier_uncertain` / `unknown`, note, detector_label, detector_labels, `species_confidence` (only when confirmed), `species_specific_guidance_allowed` (true only for a confirmed species) and `classifier`: status confirmed/uncertain/unknown, key, display, confidence, the classifier's own `taxon` with taxonomy and score, rolled-up `group`, `reasons`, `top` five labels and `crops`), `bbox`, `trail`, `lost`, `reacquired`, `ambiguous_with`, `movement` (movement, relative_speed in body heights/s, growth_rate, image_heading, turned, sped_up, reasons), `targets`, `estimates` (metres and seconds only when the camera is calibrated), `assessment` (level, level_name, score, confidence, factors, held_back; `null` while set aside) and `set_aside` (empty, or why the track is ignored: a generic camera-trap box the species classifier agrees is blank). `GET /api/v1/state` includes the same tracks under `guardian`. Wildlife events have `event_type` `wildlife_approaching`, `wildlife_elevated_concern` or `wildlife_urgent_review`, with the assessment in `details`. See [wilderness-guardian.md](wilderness-guardian.md).

## Household-member recognition

Optional, off by default. Responses never contain face templates, face crops or photos. See [identity.md](identity.md).

| Method | Path | Body / notes |
| --- | --- | --- |
| GET | `/api/v1/identity` | `enabled`, `settings`, `members[]` (`member_id`, `display_name`, `role`, `consent` {agreed, given_by, relationship, method, statement_version, note, recorded_by, recorded_ms}, `enrolled_ms`, `updated_ms`, `photos_enrolled`), `gallery_error`, `subjects[]` (live site tracks: `site_track_id`, `status` known/unknown/unverified, `member_id`, `display_name`, `reason`, `deciding`, `evidence` counts, `cameras`), `worker` (state, faces_checked, dropped, failures, mean_ms, members_ready), `consent` (statement, statement_version, relationships, methods), `models`, `statuses` |
| POST | `/api/v1/identity/members` | `{"display_name", "consent": {"agreed": true, "given_by", "relationship": "self\|parent_or_guardian", "method": "in_person\|written\|digital", "statement_version", "note"}}`; 422 without a valid consent |
| POST | `/api/v1/identity/members/{id}/photos` | `{"images": [base64 JPEG/PNG, 1–10, at most 8 MB each]}`: one clear face per photo; refused (422) if the photos disagree or match another member; returns `enrollment_complete` |
| POST | `/api/v1/identity/members/{id}/capture` | `{"camera_id"}`: enroll from the camera's current privacy-masked picture (member alone in view); 503 without a current picture |
| DELETE | `/api/v1/identity/members/{id}` | Consent withdrawn: deletes the member and every template, scrubs their id and name from stored events; returns `templates_deleted`, `events_scrubbed` |

`GET /api/v1/state` includes `identity` (`enabled`, `subjects`, `worker`). Events of type `identity` (info) record status changes of a subject; person events carry `details.identity` while recognition is on. `zone_approach` events describe a subject moving toward an area. Drone status includes `person_standoff` (`standoff_m`, `people_reported[]`); routes include `station` (the hover point) and `person_standoff`; new route problems `no_inspection_point_clear_of_people`, `route_passes_near_people`; `goto` can be refused with `target_near_person`; safety state `person_too_close`.

## Sentinel Brain

Optional, off by default (`brain.enabled`). While it is off, `GET /api/v1/brain` returns `{"enabled": false}` and every other route returns 409. Assessments are advisory: no route here changes alerts, rules, the site config, devices or household membership. See [brain.md](brain.md).

| Method | Path | Body / notes |
| --- | --- | --- |
| GET | `/api/v1/brain` | `enabled`, `state`/`detail` (health), `processed`, `dropped`, `errors`, `queue`, `routine_baselines`, `days_observed`, `paired_devices`, `preferences`, `topics`, `layers` |
| GET | `/api/v1/brain/assessments` | `?since_ms&until_ms&classification&zone_id&q&limit`: assessments, newest first. Each has `incident_id`, `classification`, `level`, `summary`, `observed[]`, `context[]` (`basis`, `text`), `reasons[]`, `confidence` (`detection`, `cross_camera_link`, `routine_basis`, `calibrated: false`), `recommended_action`, `recommended_text`, `subjects`, `zones`, `rule_ids`, `peak_rule_severity`, `expected_visit_id`, `identities` (per site track: `status`, `member_id`, `confidence`, `evidence`, `caveats`, `grants: "none"`), `alert`, `question_id`, `owner_correction`, `inspection`, `revision` |
| GET | `/api/v1/brain/incidents/{id}` | `incident`, `events`, `assessment`, `questions`, `conversation`, `feedback`, `expected_visits` |
| GET | `/api/v1/brain/incidents/{id}/context` | compact context for a conversational client, with `guardrails` |
| POST | `/api/v1/brain/incidents/{id}/feedback` | `{"label": "expected_activity\|false_alarm\|real_concern\|unclear\|not_expected\|wrong_classification", "corrected_classification", "note"}`; the first four also set the incident outcome |
| GET | `/api/v1/brain/questions` | `?status=open\|answered\|expired`. Each question has `question_id`, `kind` (`visit_expected`), `incident_id`, `text`, `quick_replies[]` (`id`, `label`), `created_ms`, `deliver_after_ms`, `expires_ms`, `status`, `about`, `answer` |
| POST | `/api/v1/brain/questions/{id}/answer` | `{"reply_id"}` or `{"text"}`; returns `understood`, `reply_id`, `acknowledgement`, `changes[]`, `trust_request`, `household_members_changed: false`; 409 if already answered or expired |
| POST | `/api/v1/brain/messages` | `{"text", "incident_id"?}`: an answer to the incident's open question, or an `expected_visit_proposal` (`proposal` to confirm), `explanation`, or `not_understood` |
| GET | `/api/v1/brain/conversation` | `?incident_id&limit`: messages, oldest first (`role` guardian/owner, `kind`, `text`) |
| GET / POST | `/api/v1/brain/expected-visits` | GET `?include_past`. POST `{"start_ms", "end_ms", "people"?, "categories"?, "zone_ids"?, "note"?}`: at most 24 h, at most 7 days ahead; other fields are refused (422) |
| DELETE | `/api/v1/brain/expected-visits/{id}` | cancel |
| GET | `/api/v1/brain/routine` | `baselines[]` (zone, category, weighted visits, common hours per weekday/weekend), `days_observed` |
| GET / PUT | `/api/v1/brain/preferences` | `personality` (`quiet_security`, `standard_guardian`, `companion_guardian`), `questions_per_day`, `quiet_hours`, `language` (`en`), `interaction_style`, `notification_frequency`, `remember_conversations` |
| GET / POST | `/api/v1/brain/devices` | paired household phones. POST `{"label", "member_id"?}` (an enrolled member, or empty) returns the `secret` once |
| DELETE | `/api/v1/brain/devices/{id}` | revoke: the secret and presence are deleted |
| POST | `/api/v1/brain/presence` | `{"device_id", "sent_ms", "state": "home\|away"}` with header `X-Sentinel-Signature: hex(HMAC-SHA256(secret, "{device_id}\|{sent_ms}\|{state}"))`; 403 if the signature is bad, the report is stale or it was already seen |
| DELETE | `/api/v1/brain/memory/{layer}` | `short_term`, `assessments`, `conversation`, `feedback`, `routine`, `expected_visits` or `all` (audited) |

Server-sent events add the topics `brain.observation`, `brain.incident`, `brain.question`, `brain.owner_response`, `brain.feedback`, `brain.memory_updated` and `brain.action_recommended` while the brain is on.

## Optional accessories and FLAME Mode

All routes below require the same authentication as other data endpoints.
Accessory registration/removal uses the existing `/api/v1/config/devices` routes
with category `accessory` and its `drone_id`. See [FLAME Mode](flame.md) for scope,
simulation labels, persistence and hardware limitations.

| Method | Path under `/api/v1/flame` | Purpose |
| --- | --- | --- |
| GET | (root), `/compatibility` | Overview, accessory compatibility profiles and matrix |
| GET | `/accessories/{id}` | Received/simulated health, attachment, compatibility and records |
| POST | `/accessories/{id}/records`, `/accessories/{id}/simulate` | Record inspection/maintenance/commissioning; inject a simulated fault only |
| PUT | `/drones/{id}/configuration` | Ground-only switch after configuration checks |
| GET | `/drones/{id}/position` | Current usable position for recording a field corner |
| POST | `/qualifications`, `/authorizations` | Record entered qualifications/authorization information |
| DELETE | `/records/{id}` | Withdraw a record while retaining history |
| POST | `/fields` | Save a field and its boundary |
| GET, PUT, DELETE | `/fields/{id}` | Read, edit or remove a field (operation constraints apply) |
| GET, POST | `/operations` | List or create operations |
| GET, PUT | `/operations/{id}` | Operation, checklist, crew, equipment and recorded observations |
| POST | `/operations/{id}/weather`, `/observations` | Record weather or crew observations |
| POST | `/operations/{id}/start`, `/watch`, `/post-burn`, `/stand-down`, `/close` | Monitoring workflow; watch creates an inspection request requiring separate approval |
| POST | `/operations/{id}/ignition` | Record the crew's report; does not control ignition |
| POST | `/operations/{id}/alert`, `/simulate` | Operator message to configured people; simulated faults only |
| GET | `/operations/{id}/report?format=json\|html` | Fingerprinted report with observation and simulation limits |

## AI Test Lab

Recorded clips through Sentinel's real AI (docs/test-lab.md). All endpoints need auth. Clip file paths are never returned.

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/api/v1/lab/catalog` | Clips (licence, split, labels, available), detector profiles (built-in + registered candidates), drop folder, limits, `scenes` (Lab zone types with `ordinary` flag; presets with zones and rules) |
| GET | `/api/v1/lab/clips/{clip_id}/scene` | The clip's Lab scene: `preset`, `zones` (Lab types, incl. `public`), `rules` (saved changes), `rule_list` (with plain-language `what`/`when`), `source` (`saved`, `preset`, or `bench` for benchmark clips still using `config/bench/site.json`) |
| PUT | `/api/v1/lab/clips/{clip_id}/scene` | Save `{preset, zones: [{name, type, polygon}], rules: {rule_id: {enabled, severity, min_dwell_s, active_hours}}}` for this video only (validated, audited). Never changes the site config or live cameras |
| DELETE | `/api/v1/lab/clips/{clip_id}/scene` | Back to the default scene (audited) |
| GET | `/api/v1/lab/clips/{clip_id}/still.jpg?t=` | One frame of the clip for drawing zones, at most 960 px wide |
| GET | `/api/v1/lab/runs` | Runs, newest first |
| POST | `/api/v1/lab/runs` | Start `{clip_id, profile, fps (1-10), arm_mode, species, max_seconds (2-600), start_time (HH:MM, optional: the clip's virtual clock for rule hours)}`; the clip's scene is copied into the run. One run at a time, others queue |
| GET | `/api/v1/lab/runs/{id}` | Settings, `scene`, progress, zones, rules, events, simulated alerts, incidents, summary. Each event has `explain`: `zone`, `zone_type`, `ordinary_area`, `rule`, `rule_what`, `rule_when`, `duration_s`, `tracked_s`, `confidence`, `observations`, `alert` (`alerted`/`logged`) and `alert_reason` |
| GET | `/api/v1/lab/runs/{id}/frames?start=&limit=` | Per-frame records: detections (verdict tp/fp against labels), tracks, Guardian tracks (trail, level, species), labels, presence verdict, timings |
| GET | `/api/v1/lab/runs/{id}/frame/{n}.jpg` | Analysed frame (privacy masks applied), at most 960 px wide |
| POST | `/api/v1/lab/runs/{id}/cancel` | Stop a run; frames so far are kept |
| DELETE | `/api/v1/lab/runs/{id}` | Delete a finished run (audited) |
| GET/POST | `/api/v1/lab/runs/{id}/corrections` | Owner's marks: `kind` in false_positive, missed (with `bbox` + `label`), wrong_label, correct, event_correct, event_false_alarm, note |
| DELETE | `/api/v1/lab/runs/{id}/corrections/{cid}` | Undo a mark |
| GET | `/api/v1/lab/training` | Training workflow status: corrections, model registry, personalization, commands |

## Object shapes

`SecurityEvent`: `event_id`, `event_type` (`activity|zone_entry|dwell|repeated_presence|sequence|multi_camera`, plus health events `camera_offline|camera_frozen|camera_ai_failed|camera_stalled|camera_restarting|camera_failed|camera_online|system_health`, which never belong to an incident), `severity`, `camera_id`, `zone_id`, `rule_id`, `timestamp_ms`, `started_ms`, `confidence`, `summary`, `label`, `track_ids`, `site_track_id`, `reason_codes`, `details`, `incident_id`, `snapshot_path`, `clip_path`.

`SecurityEvent.event_type` also includes `scene_condition` (environmental info events). Events from categories with alerts off carry `reason_codes: ["category_alerts_off"]` and `details.original_severity`.

`Incident`: `incident_id`, `opened_ms`, `updated_ms`, `closed_ms`, `status`, `severity`, `title`, `cameras`, `zones`, `site_track_ids`, `event_ids`, `event_types`, `notified_severity`, `acknowledged_ms`, `acknowledged_by`, `resolution`, `resolved_by`, `clip_paths`, `snapshot_path`, `protected`.

`SecurityEvent.event_type` `sensor_test` is a simulated sensor's test press (`info`, `camera_id` empty, `details.device_id`).

`Notification.kind` is `incident`, `escalation`, `health` (coverage problems and recoveries; `incident_id` then holds the outage id), or `system` (for example the installer's test notification).

## Interactive Guardian app

The additive `payload.notify: false` field in `/sync` keeps an item visible without generating a phone-local notification. Sync sets it for old items too while the global push switch is off. Voice/push-token updates that lose a race with revocation return 401; they cannot restore the deleted device. Alert-setting persistence failures return 503 with arm mode and sensitivity unchanged.

Optional, off by default (`interactive.enabled`, which needs `brain.enabled`). While it is off, every route answers 409. See [interactive.md](interactive.md).

The first three routes use the hub's normal authentication (the owner on the hub). `pair` needs only a valid one-time code. Every other route needs `Authorization: Bearer <device token>` from pairing, and answers 401 for an unknown or revoked phone. A phone token is not the hub token: it works only here.

| Method | Path | Body / notes |
| --- | --- | --- |
| POST | `/api/v1/app/pairing-codes` | Hub auth. Returns `{"code": "ABCD-EFGH", "expires_ms"}`: one use, `pairing_code_minutes` |
| GET / DELETE | `/api/v1/app/devices`, `/api/v1/app/devices/{id}` | Hub auth. Paired phones (`device_id`, `name`, `platform`, `paired_ms`, `last_seen_ms`, `push_enabled`); DELETE revokes at once |
| GET | `/api/v1/app/status` | Hub auth. `enabled`, `devices`, `outbox_head`, `push` (provider, content, submitted, sent/accepted, provider_received, pending_receipts, failed, last_error, delivery: `unconfirmed`), `dropped`, `errors`. Accepted tickets and receipts never claim display on a phone. |
| POST | `/api/v1/app/pair` | `{"code", "name", "platform"}`. Returns `{"device_id", "token"}` (shown once). 403 for a wrong, used or expired code; at most 5 failures per 10 minutes |
| GET / DELETE | `/api/v1/app/me` | This phone (`voice` preferences included); DELETE unpairs it |
| PUT | `/api/v1/app/me/push-token` | `{"push_token": "ExponentPushToken[...]"}`. Returns whether push is on at the hub |
| PUT | `/api/v1/app/me/voice` | `{"speak_replies", "language", "voice", "rate", "on_device_recognition_only"}` |
| GET | `/api/v1/app/sync` | `?after=<seq>&wait=<s ≤ 25>`. Returns `items[]` (`seq`, `kind`: question / alert / incident / chat / coverage / watch / answered / system, `created_ms`, `dedupe_key`, `payload`), `last_seq`, `gap` (reload your lists), `head`. A long poll: waits until something arrives after `after` |
| GET | `/api/v1/app/home` | `confirmed_at_ms` (hub response time), `status_text`, `coverage`, `open_incidents[]` and `recent_incidents[]` (each with `assessment`), `questions[]`, `expected_visits[]`, `watches[]`, `outbox_head`, `settings`. Cached coverage must be labelled last confirmed, not current while offline or stale. |
| GET | `/api/v1/app/incidents`, `/api/v1/app/incidents/{id}` | The list (with assessments), and one incident as `brain.recall` (incident, events, assessment, questions, conversation, feedback) |
| POST | `/api/v1/app/incidents/{id}/actions` | `{"action": "expected\|friends_family\|false_alarm\|not_sure\|not_expected\|investigate\|real_concern", "note"}`. Answers the incident's open question when there is one, otherwise records feedback; `investigate` acknowledges; `real_concern` also protects the recordings. Returns `text`, `incident` and `household_members_changed: false` |
| GET / POST | `/api/v1/app/questions`, `/api/v1/app/questions/{id}/answer` | As `/api/v1/brain/questions` |
| GET / POST | `/api/v1/app/chat` | GET: the conversation (oldest first, guardian questions included). POST `{"text"}`: the Guardian's reply `{"intent", "text", "cards[]", "suggestions[]", "sources[]", "source"}`. `source` is `local` (the hub's deterministic conversation) or `ai` (with `provider`, `model` and `tools`, the tools the model called); `ai_note` explains a fallback (provider unavailable, over a limit, answer refused by the checks); `cached` marks a repeated read-only answer. Stored messages keep `source` and `provider`. Card types: coverage, camera, incident, expected_visit (with `undo`), watch (with `cancel`), proposal (a weekly visit or a note to remember), question (quick replies the owner taps), note. Passwords typed into the chat are removed first |
| POST | `/api/v1/app/proposals/{id}/confirm\|cancel` | Confirms a proposal from the chat (a weekly visit preference or a note to remember). A "yes" typed in the chat does the same, on the hub, never through the AI |
| GET | `/api/v1/app/ai` | For the phone: `configured_provider` (`none` or `deepseek`), `mode` (`ai` or `local`), `provider`, `model`, `reason` (why answers come from the hub), `setup[]` (how the owner turns it on, on the hub), `privacy[]`, `usage_today` (`turns`, `requests`, `input_tokens`, `cached_input_tokens`, `output_tokens`, `estimated_cost`, `fallbacks`), `limits`, `stats` |
| GET / PUT | `/api/v1/app/ai/settings` | Hub auth. GET: the above plus `settings` (`interactive.ai`). PUT `{"provider": "none"\|"deepseek", "model", "api_key", "forget_api_key", "daily_token_limit", "daily_spend_limit", "prices_per_million_tokens", "max_requests_per_hour", "confirm_external"}`. Turning DeepSeek on needs `"confirm_external": true` (otherwise 428). The key goes to the credential store as `assistant.deepseek_api_key` (shared with the Guide) and is never returned; saved through the validated config editor |
| GET / DELETE | `/api/v1/app/notes[/{id}]` | Notes the owner confirmed in the chat ("Your brother visits regularly"): conversation context only, sealed at rest |
| GET | `/api/v1/app/cameras`, `/api/v1/app/cameras/{id}/snapshot.jpg` | Camera states and the latest privacy-masked picture (`X-Frame-Age-Ms`, `X-Sentinel-Monitoring`) |
| GET | `/api/v1/app/media/{path}` | Snapshots and clips under the media folder |
| GET / DELETE | `/api/v1/app/expected-visits[/{id}]`, `/api/v1/app/watches[/{id}]`, `/api/v1/app/weekly-visits[/{id}]` | Temporary instructions and owner-confirmed preferences |
| GET / PUT | `/api/v1/app/settings` | `preferences` (brain), `sensitivity`, `arm_mode`, `push`, `voice`. PUT accepts the brain preference fields; `sensitivity` or `arm_mode` need `"confirm": true` (otherwise 428) |
| GET | `/api/v1/app/memory` | By category: `temporary_instructions`, `owner_confirmed_preferences` (weekly visits, notes, interaction), `verified_identity` (household members, names only), `learned_routines`, `owner_feedback`, `uncertain`, `retention_days` |
| DELETE | `/api/v1/app/memory/{layer}` | `conversation`, `feedback`, `routine`, `expected_visits`, `assessments`, `watches`, `weekly_visits`, `notes` |
| GET / DELETE | `/api/v1/app/household[/{member_id}]` | Household members. DELETE withdraws consent (`{"confirm": true}`, otherwise 428). Enrollment stays on the hub |

## Mobile app notes

- The Sentinel app (`mobile/`) uses `/api/v1/app` above. Other clients can use the same endpoints with the hub token. Live updates come from SSE, or from MQTT where a broker is reachable.
- Push: the app registers an Expo push token. Push through Expo is off unless `interactive.push.provider` is `expo`, and its content is minimal by default (only a sequence number and a generic line). The app fetches details over the authenticated API. ntfy remains the hub-wide notification channel.
- Treat `summary` and `title` as display text. Do not parse them; use `event_type`, `reason_codes`, and `details`.
