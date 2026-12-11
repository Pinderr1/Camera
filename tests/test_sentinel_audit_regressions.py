"""2026-10-27 audit: revocation races, failed settings commits, phone lifecycle,
muting, push acknowledgements and Windows smoke cleanup. No real network/hardware."""

import importlib.util
import json
import queue
import sqlite3
import tempfile
import threading
import time
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

from sentinel.interactive.devices import AppDevices, PairingError
from sentinel.interactive.push import PushSender
from sentinel.interactive.service import InteractiveService
from sentinel.interactive.settings import InteractiveSettings
from sentinel.models import Notification
from sentinel.runtime import SentinelRuntime
from sentinel.service import SentinelService
from sentinel.store import EventStore
from sentinel_helpers import make_config


def notification(tag="synthetic", kind="incident"):
    return Notification(incident_id=tag, severity="medium", title="Synthetic test", message="Synthetic test",
                        priority=3, camera_ids=("cam_a",), timestamp_ms=int(time.time() * 1000), kind=kind)


class DeviceRaceTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.store = EventStore(Path(self.folder.name) / "sentinel.db")
        self.other = EventStore(Path(self.folder.name) / "sentinel.db")
        self.devices = AppDevices(self.store)
        self.remote = AppDevices(self.other)
        self.paired = self.devices.pair(self.devices.create_code("owner")["code"], "Synthetic phone", "android")

    def tearDown(self):
        self.other.close()
        self.store.close()
        self.folder.cleanup()

    def test_revocation_survives_inflight_voice_and_push_updates(self):
        stale = self.devices.authenticate(self.paired["token"])
        self.remote.revoke(self.paired["device_id"], "other-process")
        for update in (lambda: self.devices.set_voice(stale, {"speak_replies": True}),
                       lambda: self.devices.set_push_token(stale, "ExponentPushToken[synthetic]")):
            with self.assertRaises(PairingError):
                update()
            self.assertIsNone(self.devices.authenticate(self.paired["token"]))
        self.assertIsNone(self.store.get_brain_record(self.paired["device_id"]))

    def test_revocation_between_auth_read_and_last_seen_touch(self):
        read = self.store.get_brain_record

        def interleave(record_id):
            device = read(record_id)
            self.remote.revoke(record_id, "other-process")
            return device

        with mock.patch.object(self.store, "get_brain_record", side_effect=interleave):
            self.assertIsNone(self.devices.authenticate(self.paired["token"], int(time.time() * 1000) + 61_000))
        self.assertIsNone(self.devices.authenticate(self.paired["token"]))

    def test_updates_merge_current_record_instead_of_overwriting_other_fields(self):
        first = self.devices.authenticate(self.paired["token"])
        second = self.remote.authenticate(self.paired["token"])
        self.devices.set_voice(first, {"speak_replies": True})
        self.remote.set_push_token(second, "ExponentPushToken[new]")
        current = self.devices.authenticate(self.paired["token"])
        self.assertEqual(current["voice"], {"speak_replies": True})
        self.assertEqual(current["push_token"], "ExponentPushToken[new]")

    def test_revocation_does_not_claim_success_on_storage_failure(self):
        with mock.patch.object(self.store, "delete_brain_records", side_effect=sqlite3.OperationalError("database is locked")):
            with self.assertRaises(sqlite3.Error):
                self.devices.revoke(self.paired["device_id"], "owner")
        self.assertIsNotNone(self.devices.authenticate(self.paired["token"]))

    def test_late_rejection_does_not_clear_replaced_token_or_restore_phone(self):
        device = self.devices.authenticate(self.paired["token"])
        self.devices.set_push_token(device, "ExponentPushToken[new]")
        self.devices.clear_push_token(device["device_id"], "ExponentPushToken[old]")
        self.assertEqual(self.devices.authenticate(self.paired["token"])["push_token"], "ExponentPushToken[new]")
        self.remote.revoke(device["device_id"], "owner")
        self.devices.clear_push_token(device["device_id"], "ExponentPushToken[new]")
        self.assertIsNone(self.devices.authenticate(self.paired["token"]))


class SettingsCommitTests(unittest.TestCase):
    def test_dashboard_reports_unavailable_storage_without_disarming(self):
        from fastapi.testclient import TestClient
        from sentinel.api import create_app

        with tempfile.TemporaryDirectory() as folder:
            service = SentinelService(make_config(storage={"dir": folder}), start_cameras=False)
            try:
                with TestClient(create_app(service, api_token="synthetic")) as client:
                    headers = {"Authorization": "Bearer synthetic"}
                    with mock.patch("sentinel.runtime.os.replace", side_effect=OSError("simulated disk full")):
                        response = client.patch("/api/v1/settings", json={"arm_mode": "disarmed"}, headers=headers)
                    self.assertEqual(response.status_code, 503)
                    self.assertIn("previous settings remain active", response.json()["detail"])
                    self.assertEqual(client.get("/api/v1/settings", headers=headers).json()["arm_mode"], "home")
            finally:
                service.stop()

    def test_write_and_replace_failures_leave_saved_and_running_settings_unchanged(self):
        for failure in ("write", "replace"):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as folder:
                runtime = SentinelRuntime(make_config(storage={"dir": folder}))
                try:
                    runtime.update_settings({"arm_mode": "away"}, "owner")
                    original = dict(runtime.settings)
                    saved = runtime.settings_path.read_bytes()
                    changes = []
                    runtime.bus.subscribe(lambda topic, payload: changes.append(topic))
                    patch = (mock.patch.object(Path, "open", side_effect=OSError("simulated disk full")) if failure == "write"
                             else mock.patch("sentinel.runtime.os.replace", side_effect=PermissionError("simulated held file")))
                    with patch, self.assertRaises(OSError):
                        runtime.update_settings({"arm_mode": "disarmed", "sensitivity": "high", "notifications_enabled": False}, "owner")
                    self.assertEqual(runtime.settings, original)
                    self.assertEqual(runtime.engine.arm_mode, "away")
                    self.assertEqual(runtime.settings_path.read_bytes(), saved)
                    self.assertFalse(runtime.settings_path.with_suffix(".tmp").exists())
                    self.assertEqual(changes, [], "a failed commit publishes no settings change")
                    runtime.update_settings({"arm_mode": "night"}, "owner")
                    self.assertEqual(json.loads(runtime.settings_path.read_text())["arm_mode"], "night")
                finally:
                    runtime.close()


class PhoneServiceTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.config = make_config(storage={"dir": self.folder.name}, brain={"enabled": True},
                                  interactive={"enabled": True, "push": {"provider": "expo"}})
        self.service = SentinelService(self.config, start_cameras=False)
        self.runtime = self.service.runtime
        self.batches = []
        self.service.interactive.configure(push_send=self.send)
        devices = self.service.interactive.instance.devices
        self.paired = devices.pair(devices.create_code("owner")["code"], "Synthetic phone", "android")
        devices.set_push_token(devices.authenticate(self.paired["token"]), "ExponentPushToken[synthetic]")

    def send(self, batch):
        self.batches.append(batch)
        return [{"status": "ok", "id": f"ticket_{len(self.batches)}_{i}"} for i in range(len(batch))]

    def tearDown(self):
        self.service.stop()
        self.folder.cleanup()

    def change(self, **changes):
        config = self.service.site.config
        config.update(changes)
        self.service.site.replace(config, "owner", "audit regression")

    def test_disable_and_enable_take_effect_without_any_http_request(self):
        old = self.service.interactive.instance
        self.change(interactive={"enabled": False})
        self.assertIsNone(self.service.interactive.get())
        self.assertFalse(old.alive)
        self.runtime._notify(notification())
        self.assertEqual(self.batches, [])
        self.change(interactive={"enabled": True, "push": {"provider": "expo"}})
        current = self.service.interactive.get()
        self.assertTrue(current.alive)
        self.runtime._notify(notification("after-enable"))
        self.assertTrue(current.flush())
        self.assertEqual(len(self.batches), 1)

    def test_push_configuration_changes_without_any_http_request(self):
        old = self.service.interactive.instance
        self.change(interactive={"enabled": True, "push": {"provider": "none"}})
        self.assertFalse(old.alive)
        self.runtime._notify(notification())
        self.assertTrue(self.service.interactive.instance.flush())
        self.assertEqual(self.batches, [])
        self.change(interactive={"enabled": True, "push": {"provider": "expo", "content": "summary"}})
        self.runtime._notify(notification("summary"))
        self.assertTrue(self.service.interactive.instance.flush())
        self.assertEqual(self.batches[0][0]["body"], "Synthetic test")

    def test_process_shutdown_stops_phone_worker_and_is_idempotent(self):
        ix = self.service.interactive.instance
        self.service.stop()
        self.assertFalse(ix.alive)
        self.assertIsNone(self.service.interactive.instance)
        self.service.stop()
        self.service.interactive.configure()
        self.assertIsNone(self.service.interactive.instance)

    def test_concurrent_configuration_keeps_one_subscription_and_worker(self):
        threads = [threading.Thread(target=self.service.interactive.configure) for _ in range(10)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(2)
            self.assertFalse(thread.is_alive())
        callbacks = [callback for callback in self.runtime.bus._subscribers if isinstance(getattr(callback, "__self__", None), InteractiveService)]
        self.assertEqual(len(callbacks), 1)
        self.assertIs(callbacks[0].__self__, self.service.interactive.instance)

    def test_global_mute_suppresses_push_and_marks_feed_for_no_local_notification(self):
        ix = self.service.interactive.instance
        self.runtime.update_settings({"notifications_enabled": False}, "owner")
        self.runtime._notify(notification())
        self.runtime._notify(notification("coverage", "system"))
        ix._on_bus("brain.question", {"question_id": "synthetic", "incident_id": "synthetic", "text": "Synthetic question",
                                      "quick_replies": [], "expires_ms": int(time.time() * 1000) + 1000})
        self.assertTrue(ix.flush())
        self.assertEqual(self.batches, [])
        items = [item for item in ix.outbox.since(0)["items"] if item["kind"] in ("alert", "system", "question")]
        self.assertEqual(len(items), 3)
        self.assertTrue(all(item["payload"]["notify"] is False for item in items))
        self.runtime.update_settings({"notifications_enabled": True, "arm_mode": "disarmed"}, "owner")
        self.runtime._notify(notification("coverage-recovery", "system"))
        self.assertTrue(ix.flush())
        self.assertEqual(len(self.batches), 1, "coverage notifications remain independent of arm mode")

    def test_queued_notification_muted_at_publication_stays_muted_after_unmute(self):
        ix = self.service.interactive.instance
        payload = notification().as_dict() | {"delivery_enabled": False}
        ix._handle("notification", payload)
        self.assertEqual(self.batches, [])
        self.assertFalse(ix.outbox.since(0)["items"][0]["payload"]["notify"])

    def test_full_queue_and_blocked_handler_stop_without_late_writes(self):
        self.service.interactive.suspend()
        ix = InteractiveService(self.runtime, InteractiveSettings(push={"provider": "expo"}), push_send=self.send)
        ix._queue = queue.Queue(maxsize=1)
        entered, release = threading.Event(), threading.Event()
        original = ix._handle

        def blocked(topic, payload):
            entered.set()
            release.wait(5)
            original(topic, payload)

        ix._handle = blocked
        ix.start()
        try:
            ix._on_bus("notification", notification().as_dict())
            self.assertTrue(entered.wait(2))
            ix._on_bus("notification", notification("queued").as_dict())
            ix.stop(wait=False)
            release.set()
            ix._thread.join(2)
            self.assertFalse(ix.alive)
            self.assertTrue(ix.flush(1))
            self.assertEqual(ix.outbox.since(0)["items"], [])
            self.assertEqual(self.batches, [])
            ix.stop()
            ix._on_bus("notification", notification("late").as_dict())
            self.assertTrue(ix.flush(1))
        finally:
            release.set()
            ix.stop()

    def test_push_returning_after_stop_cannot_save_tickets_or_followup_messages(self):
        self.service.interactive.suspend()
        entered, release = threading.Event(), threading.Event()

        def blocked_send(batch):
            entered.set()
            release.wait(5)
            return [{"status": "ok", "id": "late-ticket"}]

        ix = InteractiveService(self.runtime, InteractiveSettings(push={"provider": "expo"}), push_send=blocked_send)
        ix.start()
        try:
            ix._on_bus("notification", notification("coverage", "system").as_dict())
            self.assertTrue(entered.wait(2))
            ix.stop(wait=False)
            with mock.patch.object(self.runtime.store, "put_brain_record") as write:
                release.set()
                ix._thread.join(2)
                self.assertFalse(ix.alive)
                write.assert_not_called()
        finally:
            release.set()
            ix.stop()

    def test_push_rejection_appears_as_a_health_component(self):
        ix = self.service.interactive.instance
        ix.push.send = lambda batch: [{"status": "error", "details": {"error": "InvalidCredentials"}}]
        self.runtime._notify(notification())
        self.assertTrue(ix.flush())
        self.service._check_interactive_health()
        self.assertEqual(self.runtime.health.components["interactive"]["state"], "degraded")

    def test_api_does_not_locally_notify_old_items_after_global_mute(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from sentinel.interactive.routes import add_routes

        ix = self.service.interactive.instance
        self.runtime._notify(notification())
        self.assertTrue(ix.flush())
        self.runtime.update_settings({"notifications_enabled": False}, "owner")
        app = FastAPI()
        add_routes(app, self.service, lambda: "owner")
        with TestClient(app) as client:
            response = client.get("/api/v1/app/sync", headers={"Authorization": f"Bearer {self.paired['token']}"})
            self.assertEqual(response.status_code, 200)
            self.assertFalse(response.json()["items"][0]["payload"]["notify"])
            # A request authenticated before revocation receives 401 when its update loses the race.
            devices = ix.devices
            update = devices.set_voice

            def revoke_first(device, voice):
                devices.revoke(device["device_id"], "owner")
                return update(device, voice)

            with mock.patch.object(devices, "set_voice", side_effect=revoke_first):
                response = client.put("/api/v1/app/me/voice", json={"speak_replies": True},
                                      headers={"Authorization": f"Bearer {self.paired['token']}"})
            self.assertEqual(response.status_code, 401)


class PushTicketTests(unittest.TestCase):
    devices = [{"device_id": "synthetic", "push_token": "ExponentPushToken[synthetic]"}]
    item = {"seq": 1, "payload": {"incident_id": "synthetic"}}

    def test_mixed_tickets_count_only_accepted_and_clear_rejected_token(self):
        clear = mock.Mock()
        sender = PushSender({"provider": "expo"}, send=lambda batch: [
            {"status": "ok", "id": "accepted"},
            {"status": "error", "message": "private token must never enter logs", "details": {"error": "DeviceNotRegistered"}}], clear_token=clear)
        self.assertEqual(sender.push(self.devices * 2, "alert", self.item), 1)
        self.assertEqual((sender.submitted, sender.sent, sender.failed), (2, 1, 1))
        clear.assert_called_once_with("synthetic", "ExponentPushToken[synthetic]")
        self.assertNotIn("private token", sender.last_error)

    def test_malformed_responses_never_claim_success(self):
        for response in (None, {}, [], [{}], [{"status": "ok"}], [{"status": "error", "details": "invalid"}]):
            with self.subTest(response=response):
                sender = PushSender({"provider": "expo"}, send=lambda batch: response)
                self.assertEqual(sender.push(self.devices, "alert", self.item), 0)
                self.assertEqual((sender.sent, sender.failed), (0, 1))

    def test_only_rate_limited_ticket_is_retried(self):
        send = mock.Mock(side_effect=[[{"status": "ok", "id": "first"}, {"status": "error", "details": {"error": "MessageRateExceeded"}}],
                                     [{"status": "ok", "id": "second"}]])
        stopping = threading.Event()
        with mock.patch.object(stopping, "wait", return_value=False):
            sender = PushSender({"provider": "expo"}, send=send, stopping=stopping)
            self.assertEqual(sender.push(self.devices * 2, "alert", self.item), 2)
        self.assertEqual([len(call.args[0]) for call in send.call_args_list], [2, 1])
        self.assertEqual(sender.failed, 0)

    def test_network_retry_is_bounded_and_http_400_is_not_retried(self):
        for error, calls in ((OSError("network down"), 3), (urllib.error.HTTPError("https://example.invalid", 400, "bad request", {}, None), 1)):
            with self.subTest(error=type(error).__name__):
                send = mock.Mock(side_effect=error)
                stopping = threading.Event()
                with mock.patch.object(stopping, "wait", return_value=False):
                    sender = PushSender({"provider": "expo"}, send=send, stopping=stopping)
                    self.assertEqual(sender.push(self.devices, "alert", self.item), 0)
                self.assertEqual(send.call_count, calls)
                self.assertEqual(sender.failed, 1)
                if isinstance(error, urllib.error.HTTPError):
                    error.close()

    def test_transient_network_failure_recovers_on_retry(self):
        send = mock.Mock(side_effect=[OSError("network unavailable"), [{"status": "ok", "id": "accepted"}]])
        stopping = threading.Event()
        with mock.patch.object(stopping, "wait", return_value=False):
            sender = PushSender({"provider": "expo"}, send=send, stopping=stopping)
            self.assertEqual(sender.push(self.devices, "alert", self.item), 1)
        self.assertEqual((sender.submitted, sender.sent, sender.failed), (2, 1, 0))

    def test_successful_receipt_records_provider_handoff_only(self):
        sender = PushSender({"provider": "expo"}, send=lambda batch: [{"status": "ok", "id": "ticket"}],
                            receipts=lambda ids: {"ticket": {"status": "ok"}})
        sender.push(self.devices, "alert", self.item)
        sender.poll_receipts(int(time.time() * 1000) + 900_001)
        self.assertEqual(sender.provider_received, 1)
        self.assertEqual(sender.failed, 0)
        self.assertEqual(sender._pending, {})

    def test_receipts_survive_restart_and_report_provider_rejection(self):
        with tempfile.TemporaryDirectory() as folder:
            store = EventStore(Path(folder) / "sentinel.db")
            try:
                sender = PushSender({"provider": "expo"}, send=lambda batch: [{"status": "ok", "id": "ticket"}], store=store)
                self.assertEqual(sender.push(self.devices, "alert", self.item), 1)
                clear = mock.Mock()
                restarted = PushSender({"provider": "expo"}, send=lambda batch: [], store=store, clear_token=clear,
                                       receipts=lambda ids: {"ticket": {"status": "error", "details": {"error": "DeviceNotRegistered"}}})
                restarted.poll_receipts(int(time.time() * 1000) + 900_001)
                self.assertEqual(restarted.failed, 1)
                self.assertEqual(restarted._pending, {})
                self.assertEqual(store.list_brain_records("app_push_receipt"), [])
                clear.assert_called_once_with("synthetic", "ExponentPushToken[synthetic]")
            finally:
                store.close()

    def test_missing_receipt_stays_unconfirmed_then_expires(self):
        sender = PushSender({"provider": "expo"}, send=lambda batch: [{"status": "ok", "id": "ticket"}], receipts=lambda ids: {})
        sender.push(self.devices, "alert", self.item)
        now = int(time.time() * 1000)
        sender.poll_receipts(now + 900_001)
        self.assertIn("ticket", sender._pending)
        self.assertEqual(sender.provider_received, 0)
        sender.poll_receipts(now + 86_400_001)
        self.assertEqual(sender._pending, {})
        self.assertEqual(sender.failed, 1)


class SmokeCleanupTests(unittest.TestCase):
    def test_startup_error_releases_service_lock_before_temporary_folder_cleanup(self):
        path = Path(__file__).resolve().parents[1] / "scripts" / "reliability_smoke.py"
        spec = importlib.util.spec_from_file_location("audit_smoke", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        services = []

        def construct(config, **kwargs):
            service = SentinelService(config, start_cameras=False, **kwargs)
            services.append(service)
            service.start = mock.Mock(side_effect=RuntimeError("injected startup failure"))
            return service

        with mock.patch.object(module, "SentinelService", side_effect=construct), self.assertRaisesRegex(RuntimeError, "injected startup failure"):
            module.main()
        self.assertEqual(len(services), 1)
        self.assertTrue(services[0]._released)
        self.assertFalse(services[0].storage_dir.exists())
