from __future__ import annotations

import dataclasses
import json
import logging
import os
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Callable

from .config import ARM_MODES, SENSITIVITIES, cameras, zone_index
from .correlation import SiteIds
from .engine import TemporalEventEngine
from .explain import notification_reason
from .guardian import GuardianMonitor
from .identity import IdentityMonitor
from .health import HealthMonitor, HealthSettings
from .incidents import DISCLAIMER, AlertPolicy, AlertPolicyConfig, IncidentConfig, IncidentManager
from .models import Incident, Notification, SecurityEvent, Track, effective_categories, severity_at_least
from .notify import NotificationDispatcher, Notifier, build_notifiers
from .credentials import SecretStore
from .store import EventStore

log = logging.getLogger("sentinel.runtime")
DAY_MS = 86_400_000


class EventBus:
    """In-process pub/sub. The API's live stream and the MQTT publisher are just subscribers."""

    def __init__(self) -> None:
        self._subscribers: list[Callable[[str, dict[str, Any]], None]] = []
        self._lock = threading.Lock()

    def subscribe(self, callback: Callable[[str, dict[str, Any]], None]) -> Callable[[], None]:
        with self._lock:
            self._subscribers.append(callback)

        def unsubscribe() -> None:
            with self._lock:
                if callback in self._subscribers:
                    self._subscribers.remove(callback)

        return unsubscribe

    def publish(self, topic: str, payload: dict[str, Any]) -> None:
        with self._lock:
            subscribers = list(self._subscribers)
        for callback in subscribers:
            try:
                callback(topic, payload)
            except Exception:  # a broken subscriber must not take down detection
                log.exception("bus subscriber failed on %s", topic)


class SentinelRuntime:
    def __init__(
        self,
        config: dict[str, Any],
        *,
        storage_dir: str | Path | None = None,
        notifiers: list[Notifier] | None = None,
        mqtt_publish: Callable[[str, dict], None] | None = None,
        store: EventStore | None = None,
    ) -> None:
        self.config = config
        self.storage_dir = Path(storage_dir or config.get("storage", {}).get("dir", "data/sentinel"))
        self.media_root = self.storage_dir / "media"
        self.media_root.mkdir(parents=True, exist_ok=True)
        self.settings_path = self.storage_dir / "settings.json"
        self.settings = self._load_settings()
        self.bus = EventBus()
        self.store = store if store is not None else EventStore(self.storage_dir / "sentinel.db")
        # Site-track ids are never reused: one allocator for the runtime's lifetime, carried into every
        # engine a config edit builds, namespaced by session so stored history and brain memory never collide.
        self.site_ids = SiteIds(_session_namespace())
        self.engine = TemporalEventEngine(config, arm_mode=self.settings["arm_mode"], sensitivity=self.settings["sensitivity"], site_ids=self.site_ids)
        self.incidents = IncidentManager(IncidentConfig.from_dict(config.get("incidents")))
        self.policy = AlertPolicy(AlertPolicyConfig.from_dict(config.get("alerts")))
        self.guardian = GuardianMonitor(config)
        self.secrets = SecretStore(self.storage_dir / "credentials.json")
        self._mqtt_publish = mqtt_publish
        self._fixed_notifiers = notifiers is not None
        self.dispatcher = NotificationDispatcher(
            notifiers if notifiers is not None else build_notifiers(config, self.media_root, mqtt_publish, self.secrets.get)
        )
        self.zones = zone_index(config)
        self.camera_configs = {camera["id"]: camera for camera in cameras(config)}
        self.camera_status: dict[str, dict[str, Any]] = {camera_id: _initial_status(camera_id) for camera_id in self.camera_configs}
        self.recorders: dict[str, Any] = {}
        self.latest_jpeg: dict[str, bytes] = {}  # annotated live view
        self.latest_frame: dict[str, bytes] = {}  # clean (privacy-masked, unannotated) frame for the setup editor
        self.drone = None
        self.started_ms = int(time.time() * 1000)
        self._lock = threading.RLock()
        self._last_purge_ms = 0
        self._scene_logged: dict[tuple[str, str], int] = {}
        self.health = HealthMonitor(
            HealthSettings.from_dict(config.get("health")),
            save_outage=lambda outage: self.store.upsert_outage(outage.as_dict()),
            record_event=self._health_event,
            notify=self._notify,
            camera_name=self._camera_name,
        )
        self.storage_status: dict[str, Any] = {}
        self._recording_error_ms = 0
        self._health_seq = 0
        self.species = None  # optional Guardian species classifier (guardian/species_service.py)
        self._configure_species()
        # Optional household-member recognition (identity/): off by default; the gallery holds consented members only.
        from .identity.gallery import FaceGallery

        self.identity = IdentityMonitor(config)
        self.identity_gallery = FaceGallery(self.storage_dir / "identity" / "gallery.dat")
        self.identity_service = None
        self._identity_seq = 0
        self._configure_identity()
        self.brain = None  # optional Sentinel Brain (brain/): advisory assessments, memory, owner questions
        self._configure_brain()

    def reconfigure(self, config: dict[str, Any]) -> None:
        """Apply an edited site config. Zones, rules, topology, and alert policy
        take effect immediately; open incidents, settings, and history are kept.
        In-flight tracks restart, since zone geometry may have changed."""
        with self._lock:
            self.config = config
            self.engine = TemporalEventEngine(config, arm_mode=self.settings["arm_mode"], sensitivity=self.settings["sensitivity"], site_ids=self.site_ids)
            self.incidents.config = IncidentConfig.from_dict(config.get("incidents"))
            self.policy.config = AlertPolicyConfig.from_dict(config.get("alerts"))
            self.guardian = GuardianMonitor(config, next_id=self.guardian.next_id)  # never reuse a guardian id
            self._configure_species()
            self.identity = IdentityMonitor(config)
            self._configure_identity()
            self._configure_brain()
            if not self._fixed_notifiers:  # channels edited in the dashboard apply without a restart
                self.dispatcher.notifiers = build_notifiers(config, self.media_root, self._mqtt_publish, self.secrets.get)
            self.zones = zone_index(config)
            self.health.settings = HealthSettings.from_dict(config.get("health"))
            self.camera_configs = {camera["id"]: camera for camera in cameras(config)}
            for camera_id in list(self.camera_status):
                if camera_id not in self.camera_configs:
                    del self.camera_status[camera_id]
                    self.latest_jpeg.pop(camera_id, None)
                    self.latest_frame.pop(camera_id, None)
                    self.recorders.pop(camera_id, None)
            for camera_id in self.camera_configs:
                self.camera_status.setdefault(camera_id, _initial_status(camera_id))

    # ---- settings --------------------------------------------------------

    def _load_settings(self) -> dict[str, Any]:
        defaults = {"arm_mode": "home", "sensitivity": "normal", "notifications_enabled": True} | self.config.get("settings_defaults", {})
        if self.settings_path.exists():
            try:
                defaults |= json.loads(self.settings_path.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                log.error("ignoring corrupt %s", self.settings_path)
        return defaults

    def update_settings(self, changes: dict[str, Any], actor: str) -> dict[str, Any]:
        allowed = {"arm_mode": ARM_MODES, "sensitivity": tuple(SENSITIVITIES), "notifications_enabled": (True, False)}
        with self._lock:
            for key, value in changes.items():
                if key not in allowed or value not in allowed[key]:
                    raise ValueError(f"invalid setting {key}={value!r}")
            candidate = self.settings | changes
            temporary = self.settings_path.with_suffix(".tmp")
            try:
                with temporary.open("w", encoding="utf-8") as handle:
                    handle.write(json.dumps(candidate, indent=2))
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(temporary, self.settings_path)
            finally:
                temporary.unlink(missing_ok=True)
            self.settings = candidate
            self.engine.arm_mode = candidate["arm_mode"]
            self.engine.set_sensitivity(candidate["sensitivity"])
        self.store.audit(actor, "settings_changed", changes)
        self.bus.publish("settings", dict(self.settings))
        return dict(self.settings)

    # ---- detection path --------------------------------------------------

    def process_camera_update(
        self,
        camera_id: str,
        timestamp_ms: int,
        active: list[Track],
        ended: list[Track],
        image: Any = None,
    ) -> list[SecurityEvent]:
        with self._lock:
            events = self.engine.process(camera_id, timestamp_ms, active, ended)
            if self.identity.settings.enabled:
                self.identity.observe(camera_id, timestamp_ms, active, ended, self.engine.correlator.track_to_site)
            events += self._guardian_events(camera_id, timestamp_ms, active, ended)
            site_ids = {self.engine.correlator.track_to_site.get(track.track_id, "") for track in active} - {""}
            if self.drone is not None:
                self._refresh_person_areas()
            self.incidents.touch(site_ids, timestamp_ms)
            self._extend_recordings(camera_id, site_ids, timestamp_ms)
            self._handle_events(events, timestamp_ms, image=image, active=active)
            return events

    def _guardian_events(self, camera_id: str, timestamp_ms: int, active: list[Track], ended: list[Track]) -> list[SecurityEvent]:
        """Wildlife movement intelligence runs beside the security engine; a fault
        in it is reported as a health component and never stops security detection."""
        if not self.guardian.settings.enabled:
            return []
        try:
            events = self.guardian.process(camera_id, timestamp_ms, active, ended, self.engine.correlator.track_to_site)
        except Exception as error:
            log.exception("guardian failed on %s", camera_id)
            # Notified like any outage (after the usual delay), so a persistent failure is not silent coverage loss.
            self.health.set_component("guardian", "degraded", f"wildlife movement analysis failed: {str(error)[:160]}", timestamp_ms)
            return []
        if self.health.components.get("guardian", {}).get("state", "ok") != "ok":
            self.health.set_component("guardian", "ok", "", timestamp_ms)
        return events

    def guardian_set_aside_boxes(self, camera_id: str) -> list[tuple[float, float, float, float]]:
        """Boxes Guardian has set aside on this camera (the species classifier agrees
        they hold no animal): the animal detector's schedule ignores them."""
        with self._lock:
            if not self.guardian.settings.enabled:
                return []
            return [g.bbox for g in self.guardian.tracks.values() if g.camera_id == camera_id and g.aside and not g.lost]

    def guardian_overlays(self, camera_id: str) -> list[dict[str, Any]]:
        with self._lock:
            return self.guardian.overlays(camera_id) if self.guardian.settings.enabled else []

    def _configure_species(self) -> None:
        """Start, keep, restart or stop the optional species classifier to match the
        config. It never blocks: a missing model or library only degrades the
        `guardian_species` component, and Guardian keeps its detector labels."""
        settings = self.guardian.species_settings
        wanted = self.guardian.settings.enabled and settings.enabled
        if self.species is not None and (not wanted or self.species.settings != settings):
            self.species.stop(wait=False)
            self.species = None
        if not wanted:
            self.health.components.pop("guardian_species", None)
            return
        if self.species is not None:
            self.species.attach()  # same classifier, new monitor
            return
        try:
            from .guardian.species_service import SpeciesService

            self.species = SpeciesService(settings, self._lock, lambda: self.guardian, self._species_health)
        except Exception as error:  # e.g. numpy/OpenCV/onnxruntime missing
            log.warning("species classifier not started: %s", error)
            self._species_health("degraded", f"species classifier not started ({str(error)[:160]}); detector labels are used")

    def _species_health(self, state: str, detail: str) -> None:
        with self._lock:
            self.health.set_component("guardian_species", state, detail, int(time.time() * 1000), notify=False)

    def animal_detector_health(self, camera_id: str, state: str, detail: str) -> None:
        """Optional camera-trap animal detector (detectors.AnimalAugmentedDetector): its
        failures never stop the camera, so they are a component, not a camera state."""
        with self._lock:
            self.health.set_component(f"animal_detector:{camera_id}", state, detail, int(time.time() * 1000), notify=False)

    def guardian_species_frame(self, camera_id: str, now_ms: int, image: Any) -> None:
        """Called by camera workers after each processed frame; never raises."""
        species = self.species
        if species is None:
            return
        try:
            species.frame(camera_id, now_ms, image)
        except Exception as error:
            log.warning("species classification skipped on %s: %s", camera_id, error)
            self._species_health("degraded", f"species classification failed: {str(error)[:160]}")

    # ---- household-member recognition (identity/) ----------------------------

    def _configure_identity(self) -> None:
        """Start, keep, restart or stop the face worker to match the config. The engine
        sees identity statuses only while recognition is on; a missing model only
        degrades the `identity` component and everyone stays "unverified"."""
        settings = self.identity.settings
        self.engine.identity_lookup = self.identity.site_identity if settings.enabled else None
        if self.identity_service is not None and (not settings.enabled or self.identity_service.settings != settings):
            self.identity_service.stop(wait=False)
            self.identity_service = None
        if not settings.enabled:
            self.health.components.pop("identity", None)
            return
        if self.identity_service is not None:
            self.identity_service.attach()
            return
        try:
            from .identity.service import IdentityService

            self.identity_service = IdentityService(settings, self.identity_gallery, self._lock, lambda: self.identity,
                                                    self._identity_changes, self._identity_health, on_removed=self._identity_removed_elsewhere)
        except Exception as error:  # numpy/OpenCV missing
            log.warning("household-member recognition not started: %s", error)
            self._identity_health("degraded", f"recognition not started ({str(error)[:160]}); everyone is shown as unverified")

    def _identity_health(self, state: str, detail: str) -> None:
        with self._lock:
            self.health.set_component("identity", state, detail, int(time.time() * 1000), notify=False)

    def identity_frame(self, camera_id: str, now_ms: int, image: Any) -> None:
        """Called by camera workers after each processed frame; never raises, never waits on the model."""
        service = self.identity_service
        if service is None:
            return
        try:
            service.frame(camera_id, now_ms, image)
        except Exception as error:
            log.warning("face check skipped on %s: %s", camera_id, error)
            self._identity_health("degraded", f"face checks failed: {str(error)[:160]}")

    # ---- Sentinel Brain (brain/) ------------------------------------------------------

    def _configure_brain(self) -> None:
        """Start, keep, restart or stop the brain to match the config. Called with the runtime
        lock held during reconfigure, so a stopping brain is never waited for here."""
        from .brain.settings import BrainSettings

        settings = BrainSettings.from_dict(self.config.get("brain"))
        if self.brain is not None and (not settings.enabled or self.brain.settings != settings):
            self.brain.stop(wait=False)
            self.brain = None
        if not settings.enabled:
            self.health.components.pop("brain", None)
            return
        if self.brain is None:
            from .brain.service import BrainService

            self.brain = BrainService(self, settings)
            self.brain.start()

    IDENTITY_TEXT = {
        "known": "{who} in {where} recognized as a household member",
        "unknown": "{who} in {where} did not match any enrolled household member",
        "unverified": "{who} in {where}: household-member recognition is no longer certain",
    }

    def _identity_changes(self, changes: list[dict[str, Any]], now_ms: int) -> None:
        """Status changes of a subject become `identity` info events: they never open an
        incident or alert on their own, and join an incident that already covers the subject.
        Event text never names anyone (boundary 1): the member id and name are in the details only."""
        events = []
        for change in changes:
            identity = change["identity"]
            self._identity_seq += 1
            zone = self.zones.get(change["zone_id"], {}).get("name", change["zone_id"]) if change["zone_id"] else self._camera_name(change["camera_id"])
            events.append(SecurityEvent(
                event_id=f"evt_{now_ms}_identity_{self._identity_seq}", event_type="identity", severity="info",
                camera_id=change["camera_id"], timestamp_ms=now_ms, started_ms=now_ms, confidence=1.0,
                summary=self.IDENTITY_TEXT[identity["status"]].format(who="Person", where=zone),
                label="person", zone_id=change["zone_id"], track_ids=[change["track_id"]], site_track_id=change["site_track_id"],
                reason_codes=[f"identity_{identity['status']}", identity["reason"]],
                details={"identity": {key: identity[key] for key in ("status", "member_id", "display_name", "reason", "evidence")},
                         "previous_status": change["previous"],
                         "identity_note": "recognition compares faces with enrolled household members only; "
                                          "not recognized does not mean unwelcome"},
            ))
        self._handle_events(events, now_ms, request_drone=False)  # recognition never sends the drone anywhere

    def identity_member_removed(self, member_id: str, actor: str) -> dict[str, Any]:
        """Consent withdrawn: delete the templates, forget live matches, scrub stored events."""
        removed = self.identity_gallery.remove_member(member_id)
        with self._lock:
            # Same lock as the face worker's scoring and hand-off: nothing matches this member afterwards.
            if self.identity_service is not None:
                removed["cached_templates_dropped"] = self.identity_service.revoke(member_id)
            changes = self.identity.forget_member(member_id)
            if changes:
                self._identity_changes(changes, int(time.time() * 1000))
        removed["events_scrubbed"] = self.store.scrub_identity(member_id)
        if self.brain is not None:
            removed["brain"] = self.brain.forget_member(member_id)
        else:  # assessments kept from when the brain was on still name the member
            from .brain.memory import scrub_member_records

            try:
                removed["brain"] = {"assessments_scrubbed": scrub_member_records(self.store, member_id)}
            except sqlite3.Error as error:
                removed["brain"] = {"assessments_scrubbed": None, "scrub_pending": f"retried when the brain starts ({error})"}
        self.store.audit(actor, "identity_member_removed", {"member_id": member_id, "templates_deleted": removed["templates_deleted"],
                                                             "events_scrubbed": removed["events_scrubbed"]})
        return removed

    def _identity_removed_elsewhere(self, member_id: str) -> None:
        """A member left the gallery file outside this process (the `sentinel.identity remove`
        command, which scrubs stored events itself). Called by the face worker without the
        runtime lock; the worker has already revoked the templates and live evidence."""
        if self.brain is not None:
            self.brain.forget_member(member_id)

    def subject_presence(self, site_ids: list[str]) -> dict[str, tuple[int, int]]:
        """(first, last) sighting of each subject the correlator still holds, for the brain's
        head count (events alone miss people who stay in a zone without a new event)."""
        with self._lock:
            sites = self.engine.correlator.site_tracks
            return {site_id: (sites[site_id].first_seen_ms, sites[site_id].last_seen_ms) for site_id in site_ids if site_id in sites}

    def identity_overlays(self, camera_id: str) -> dict[str, str]:
        with self._lock:
            return self.identity.overlays(camera_id) if self.identity.settings.enabled else {}

    def _handle_events(self, events: list[SecurityEvent], now_ms: int, *, image: Any = None, active: list[Track] | None = None,
                       request_drone: bool = True) -> None:
        changed: dict[str, tuple[Incident, list[SecurityEvent]]] = {}
        for event in events:
            self._apply_category_policy(event)
            incident, is_new = self.incidents.add_event(event)
            if image is not None and incident is not None:
                self._capture_media(event, incident, image, active or [], is_new)
            self.store.add_event(event)
            self.bus.publish("event", event.as_dict())
            if incident is not None:
                changed.setdefault(incident.incident_id, (incident, []))[1].append(event)
        for incident, incident_events in changed.values():
            self.store.upsert_incident(incident)
            self.bus.publish("incident", incident.as_dict())
            notification = self.policy.evaluate(incident, incident_events, self.settings["arm_mode"], now_ms)
            if notification:
                reason = notification_reason(incident_events, {rule["id"]: rule for rule in self.config.get("rules", [])})
                if reason and notification.message.endswith(DISCLAIMER):
                    notification = dataclasses.replace(notification, message=notification.message[: -len(DISCLAIMER)] + reason + "\n" + DISCLAIMER)
                self._notify(notification)
            if request_drone:
                self._maybe_request_drone(incident)

    SCENE_LABELS = {
        "lighting_change": "Lighting change",
        "ir_mode": "Camera switched to night (IR) mode",
        "precipitation_or_noise": "Rain, snow, or image noise",
        "moving_shadows": "Moving shadows",
        "recurring_motion": "Recurring background motion (vegetation, flags)",
        "near_camera_object": "Something close to the lens (insect, web, debris)",
    }

    def scene_update(self, camera_id: str, conditions: dict[str, bool], now_ms: int) -> None:
        """Record environmental conditions on the camera and log their onset as
        info events (at most once per condition per camera per 10 minutes).
        Environmental motion never opens an incident."""
        with self._lock:
            status = self.camera_status.get(camera_id)
            if status is None:
                return
            active = sorted(name for name, on in conditions.items() if on)
            previous = set(status.get("scene", []))
            status["scene"] = active
            for name in set(active) - previous:
                key = (camera_id, name)
                if now_ms - self._scene_logged.get(key, -10**12) < 600_000:
                    continue
                self._scene_logged[key] = now_ms
                event = SecurityEvent(
                    event_id=f"evt_{now_ms}_scene_{camera_id}_{name}", event_type="scene_condition", severity="info",
                    camera_id=camera_id, timestamp_ms=now_ms, started_ms=now_ms, confidence=0.5,
                    summary=f"{self.SCENE_LABELS.get(name, name)} on {self._camera_name(camera_id)}", reason_codes=[name],
                )
                self.store.add_event(event)
                self.bus.publish("event", event.as_dict())

    def _apply_category_policy(self, event: SecurityEvent) -> None:
        """Categories with alerts off (animals by default) are recorded as info:
        info events never open incidents or send notifications."""
        if not event.label or event.severity == "info" or event.details.get("guardian"):
            return  # wildlife movement events follow the guardian settings, not the category switch
        categories = effective_categories(self.config, self.camera_configs.get(event.camera_id))
        if not categories.get(event.label, {}).get("alerts", False):
            event.details["original_severity"] = event.severity
            event.severity = "info"
            event.reason_codes.append("category_alerts_off")

    def _capture_media(self, event: SecurityEvent, incident: Incident, image: Any, active: list[Track], is_new: bool) -> None:
        recorder = self.recorders.get(event.camera_id)
        privacy = self.config.get("privacy", {})
        if recorder is None:
            return
        try:
            if privacy.get("store_snapshots", True) and (is_new or severity_at_least(event.severity, "medium")):
                from .vision import annotate

                camera_zones = self.camera_configs.get(event.camera_id, {}).get("zones", [])
                overlays = self.guardian.overlays(event.camera_id) if self.guardian.settings.enabled else None
                event.snapshot_path = recorder.snapshot(annotate(image, active, camera_zones, guardian=overlays), event.timestamp_ms, event.event_id)
                if event.snapshot_path:
                    self.record_evidence(event.snapshot_path)
                if event.snapshot_path and not incident.snapshot_path:
                    incident.snapshot_path = event.snapshot_path
            if privacy.get("store_clips", True):
                clip = recorder.trigger(incident.incident_id, event.timestamp_ms)
                if clip:
                    event.clip_path = clip
                    if clip not in incident.clip_paths:
                        incident.clip_paths.append(clip)
                    if clip not in incident.clip_starts and recorder.clip_started_ms():
                        incident.clip_starts[clip] = {"camera_id": event.camera_id, "started_ms": recorder.clip_started_ms()}
        except Exception as error:  # a failed recording must never lose the event or its alert
            self.recording_failed(event.camera_id, error)

    def _extend_recordings(self, camera_id: str, site_ids: set[str], now_ms: int) -> None:
        recorder = self.recorders.get(camera_id)
        if recorder is None or not site_ids or not self.config.get("privacy", {}).get("store_clips", True):
            return
        for incident in self.incidents.open.values():
            if camera_id in incident.cameras and site_ids & set(incident.site_track_ids):
                try:
                    clip = recorder.trigger(incident.incident_id, now_ms)
                except Exception as error:
                    self.recording_failed(camera_id, error)
                    return
                if clip and clip not in incident.clip_paths:
                    incident.clip_paths.append(clip)
                if clip and clip not in incident.clip_starts and recorder.clip_started_ms():
                    incident.clip_starts[clip] = {"camera_id": camera_id, "started_ms": recorder.clip_started_ms()}

    def _notify(self, notification: Notification) -> None:
        enabled = self.settings.get("notifications_enabled", True)
        self.bus.publish("notification", notification.as_dict() | {"delivery_enabled": enabled})
        self.store.audit("system", "notification", notification.as_dict())
        if enabled:
            self.dispatcher.submit(notification)

    def _refresh_person_areas(self) -> None:
        """Zones (with a site-map outline) where a person is present now, for the drone's
        person standoff. Replaced as a whole, so person_map_areas() needs no lock."""
        areas = []
        for site in self.engine.site_tracks():
            if site.label != "person" or not site.active_members:
                continue
            for zone_id, presence in site.zones.items():
                zone = self.zones.get(zone_id, {})
                if presence.left_ms is None and "map_polygon" in zone:
                    areas.append({"source": "camera", "label": zone.get("name", zone_id), "map_polygon": zone["map_polygon"]})
        self._person_areas = areas

    def person_map_areas(self) -> list[dict[str, Any]]:
        """Read by drone managers while they hold their own lock: never takes the runtime lock."""
        return list(getattr(self, "_person_areas", []))

    def _maybe_request_drone(self, incident: Incident) -> None:
        """Queue (never approve) an inspection request for serious incidents."""
        drone_config = self.config.get("drone", {})
        threshold = drone_config.get("auto_request_min_severity")
        if self.drone is None or not threshold or not severity_at_least(incident.severity, threshold):
            return
        zone = next(
            (self.zones[zone_id] for zone_id in reversed(incident.zones) if "map_polygon" in self.zones.get(zone_id, {})),
            None,
        )
        if zone is None:
            return
        polygon = zone["map_polygon"]
        centroid = (sum(p[0] for p in polygon) / len(polygon), sum(p[1] for p in polygon) / len(polygon))
        # A person was part of the incident: the aircraft keeps the person standoff from the area being inspected (where
        # they were last seen). Where people are now comes live from the cameras (person_map_areas).
        person_polygons = [polygon] if "person" in incident.labels else []
        try:
            self.drone.request_inspection(
                requested_by="sentinel", map_point=centroid, label=zone.get("name", zone["id"]), source="incident", incident_id=incident.incident_id,
                reason=f"{incident.title} (incident severity {incident.severity})", person_map_polygons=person_polygons,
            )
        except Exception as error:
            log.warning("drone inspection request not created: %s", error)

    # ---- operator actions ------------------------------------------------

    def acknowledge(self, incident_id: str, actor: str) -> dict[str, Any]:
        def apply(incident: Incident) -> None:
            if incident.acknowledged_ms is None:
                incident.acknowledged_ms = int(time.time() * 1000)
                incident.acknowledged_by = actor

        return self._update_incident(incident_id, actor, "incident_acknowledged", apply)

    def resolve(self, incident_id: str, actor: str, outcome: str) -> dict[str, Any]:
        allowed = {"expected_activity", "false_alarm", "real_concern", "unclear"}
        if outcome not in allowed:
            raise ValueError(f"outcome must be one of {sorted(allowed)}")

        def apply(incident: Incident) -> None:
            incident.resolution = outcome
            incident.resolved_by = actor
            if incident.acknowledged_ms is None:
                incident.acknowledged_ms = int(time.time() * 1000)
                incident.acknowledged_by = actor

        return self._update_incident(incident_id, actor, "incident_resolved", apply, outcome=outcome)

    def add_note(self, incident_id: str, actor: str, text: str) -> dict[str, Any]:
        """Operator annotation. Notes are appended, never edited, and audited."""
        text = text.strip()[:2000]
        if not text:
            raise ValueError("note is empty")

        def apply(incident: Incident) -> None:
            incident.notes.append({"by": actor, "ms": int(time.time() * 1000), "text": text})

        return self._update_incident(incident_id, actor, "incident_note_added", apply)

    def report_missed(self, actor: str, *, occurred_ms: int, camera_id: str, zone_id: str = "", category: str = "", description: str = "") -> dict[str, Any]:
        """The owner saw something Sentinel did not report. Stored for evaluation,
        together with what Sentinel did record on that camera around that time."""
        if camera_id not in self.camera_configs:
            raise KeyError(camera_id)
        window = 300_000
        nearby = self.store.list_events(since_ms=occurred_ms - window, until_ms=occurred_ms + window, camera_id=camera_id, limit=50)
        status = self.camera_status.get(camera_id, {}).get("health", {})
        now = int(time.time() * 1000)
        report = {
            "report_id": f"miss_{now}", "created_ms": now, "reported_by": actor, "occurred_ms": int(occurred_ms), "camera_id": camera_id,
            "zone_id": zone_id, "category": category, "description": description.strip()[:1000],
            "sentinel_recorded": [{"event_id": e["event_id"], "event_type": e["event_type"], "summary": e["summary"], "timestamp_ms": e["timestamp_ms"]} for e in nearby],
            "camera_state_now": status.get("state"),
        }
        self.store.add_missed_report(report)
        self.store.audit(actor, "missed_event_reported", {"report_id": report["report_id"], "camera_id": camera_id})
        return report

    def record_evidence(self, relative_path: str) -> None:
        """Fingerprint a finished clip or snapshot (SHA-256) so exports can show it is unchanged."""
        import hashlib

        path = self.media_root / relative_path
        try:
            digest = hashlib.sha256()
            with open(path, "rb") as handle:
                for chunk in iter(lambda: handle.read(1 << 20), b""):
                    digest.update(chunk)
            self.store.record_evidence(relative_path, digest.hexdigest(), path.stat().st_size)
        except OSError as error:
            log.warning("could not fingerprint %s: %s", relative_path, error)

    def protect(self, incident_id: str, actor: str, protected: bool = True) -> dict[str, Any]:
        """Keep an incident's recordings past normal retention and out of disk-space purges."""

        def apply(incident: Incident) -> None:
            incident.protected = protected

        return self._update_incident(incident_id, actor, "incident_protected" if protected else "incident_unprotected", apply)

    def _update_incident(self, incident_id: str, actor: str, action: str, mutate: Callable[[Incident], Any], **extra: Any) -> dict[str, Any]:
        with self._lock:
            incident = self.incidents.open.get(incident_id)
            if incident is None:
                stored = self.store.get_incident(incident_id)
                if stored is None:
                    raise KeyError(incident_id)
                incident = Incident(**stored)
            mutate(incident)
            self.store.upsert_incident(incident)
        self.store.audit(actor, action, {"incident_id": incident_id} | extra)
        self.bus.publish("incident", incident.as_dict())
        return incident.as_dict()

    # ---- health and housekeeping -----------------------------------------

    def update_camera_status(self, camera_id: str, **fields: Any) -> None:
        with self._lock:
            status = self.camera_status.get(camera_id)
            if status is None:  # camera removed while its worker was stopping
                return
            status.update(fields)

    def recording_failed(self, camera_id: str, error: BaseException) -> None:
        """Clip or snapshot write failed (disk full, permissions): detection and
        alerts continue; the storage component is reported degraded."""
        now_ms = int(time.time() * 1000)
        reason = str(error) or type(error).__name__  # some exceptions have an empty message
        if now_ms - self._recording_error_ms > 60_000:
            log.error("recording failed on %s: %s", camera_id, reason, exc_info=(type(error), error, error.__traceback__))
        self._recording_error_ms = now_ms
        with self._lock:
            self.health.set_component("storage", "degraded", f"recording failed on {self._camera_name(camera_id)}: {reason[:160]}", now_ms)

    def apply_storage_status(self, status: dict[str, Any], now_ms: int | None = None) -> None:
        """From the service's StorageGuard: pause or resume recording and report it."""
        now_ms = now_ms or int(time.time() * 1000)
        self.storage_status = status
        for recorder in list(self.recorders.values()):
            recorder.set_paused(status.get("recording_paused", False))
        with self._lock:
            if status.get("recording_paused"):
                self.health.set_component(
                    "storage", "failed", f"disk nearly full ({status['free_mb']} MB free): recording paused, detection and alerts continue", now_ms
                )
            elif status.get("low"):
                self.health.set_component(
                    "storage", "degraded", f"disk space low ({status['free_mb']} MB free); oldest recordings are being deleted", now_ms, notify=False
                )
            elif now_ms - self._recording_error_ms > 300_000:
                self.health.set_component("storage", "ok", "", now_ms)

    def housekeeping(self, now_ms: int | None = None) -> None:
        now_ms = now_ms or int(time.time() * 1000)
        with self._lock:
            self.engine.tick(now_ms)
            if self.drone is not None:
                self._refresh_person_areas()
            visits, trips = self.engine.drain_activity()
            if (visits or trips) and self.config.get("activity", {}).get("enabled", True):
                self.store.add_activity(visits, trips)
            if self.brain is not None:  # queued for the brain worker; never waits
                monitoring = any(status.get("health", {}).get("state") in ("monitoring", "unverified") or status.get("connected")
                                 for status in self.camera_status.values())
                self.brain.activity(visits, now_ms, monitoring)
                state, detail = self.brain.health_report()
                if state != self.health.components.get("brain", {}).get("state", "ok"):
                    self.health.set_component("brain", state, detail, now_ms, notify=False)
            self.health.evaluate(self.camera_status, now_ms)
            if self.store.last_write_ok:
                self.health.set_component("database", "ok", "", now_ms)
            else:
                self.health.set_component("database", "degraded", f"events cannot be saved ({self.store.last_error[:160]}); alerts still go out", now_ms)
            for incident in self.incidents.close_stale(now_ms):
                self.store.upsert_incident(incident)
                self.bus.publish("incident", incident.as_dict())
            for notification in self.policy.due_escalations(list(self.incidents.open.values()), now_ms):
                self._notify(notification)
        if now_ms - self._last_purge_ms > 3_600_000:
            self._last_purge_ms = now_ms
            retention = self.config.get("privacy", {}).get("retention_days", {})
            purged = self.store.purge(
                events_before_ms=now_ms - int(retention.get("events", 30) * DAY_MS),
                media_before_ms=now_ms - int(retention.get("media", 7) * DAY_MS),
                media_root=self.media_root,
                protected_before_ms=now_ms - int(retention.get("protected", 90) * DAY_MS),
            )
            purged["activity"] = self.store.purge_activity(now_ms - int(self.config.get("activity", {}).get("retention_days", 90) * DAY_MS))
            if any(purged.values()):
                log.info("retention purge: %s", purged)

    def _health_event(self, camera_id: str, event_type: str, severity: str, summary: str, now_ms: int) -> None:
        """Health events go to the timeline and live stream but never open
        incidents: coverage problems are notified by the health monitor."""
        self._health_seq += 1
        event = SecurityEvent(
            event_id=f"evt_{now_ms}_{event_type}_{camera_id or 'system'}_{self._health_seq}", event_type=event_type, severity=severity,
            camera_id=camera_id, timestamp_ms=now_ms, started_ms=now_ms, confidence=1.0, summary=summary, reason_codes=[event_type],
        )
        self.store.add_event(event)
        self.bus.publish("event", event.as_dict())
        self.bus.publish("health", self.health.coverage(self.camera_status))

    def _camera_name(self, camera_id: str) -> str:
        return self.camera_configs.get(camera_id, {}).get("name", camera_id)

    def snapshot_state(self) -> dict[str, Any]:
        with self._lock:
            return {
                "settings": dict(self.settings),
                "cameras": [dict(status) for status in self.camera_status.values()],
                "open_incidents": [incident.as_dict() for incident in self.incidents.open.values()],
                "site_tracks": [site.summary() for site in self.engine.site_tracks() if site.active_members],
                "ambiguous_links": self.engine.correlator.ambiguous_count,
                "coverage": self.health.coverage(self.camera_status),
                "guardian": {"enabled": self.guardian.settings.enabled, "tracks": self.guardian.snapshot(),
                             "species_classifier": self.species.status() if self.species else {"enabled": False}},
                "identity": {"enabled": self.identity.settings.enabled, "subjects": self.identity.snapshot() if self.identity.settings.enabled else [],
                             "worker": self.identity_service.status() if self.identity_service else {"state": "off"}},
            }

    def close(self) -> None:
        if self.brain is not None:
            self.brain.stop()
        if self.species is not None:
            self.species.stop()
        if self.identity_service is not None:
            self.identity_service.stop()
        for recorder in self.recorders.values():
            recorder.finish()
        self.dispatcher.stop()
        self.store.close()


def _session_namespace() -> str:
    """Base-36 milliseconds since the epoch at runtime start plus two random digits (two
    runtimes in one millisecond, e.g. a Test Lab run beside the live one), e.g. "mgu3x0k1q7"."""
    import secrets

    digits = "0123456789abcdefghijklmnopqrstuvwxyz"
    value = int(time.time() * 1000) * 1296 + secrets.randbelow(1296)
    text = ""
    while value:
        value, rest = divmod(value, 36)
        text = digits[rest] + text
    return text


def _initial_status(camera_id: str) -> dict[str, Any]:
    return {"camera_id": camera_id, "connected": False, "last_frame_ms": 0, "fps": 0.0, "error": "", "offline_reported": False}
