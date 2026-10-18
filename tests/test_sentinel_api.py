import copy
import tempfile
import unittest

try:
    from fastapi.testclient import TestClient
except ImportError:  # API deps are optional for the core engine
    TestClient = None

from sentinel.config import load_config

CONFIG = load_config("config/sentinel.example.json", resolve_secrets=False)
TOKEN = "test-token-123"


@unittest.skipIf(TestClient is None, "fastapi/httpx not installed")
class ApiTests(unittest.TestCase):
    def setUp(self):
        from sentinel.api import create_app
        from sentinel.service import SentinelService

        self.directory = tempfile.TemporaryDirectory()
        config = copy.deepcopy(CONFIG)
        config["storage"] = {"dir": self.directory.name}
        self.service = SentinelService(config, start_cameras=False)
        self.client = TestClient(create_app(self.service, api_token=TOKEN))
        self.auth = {"Authorization": f"Bearer {TOKEN}", "X-Sentinel-Operator": "tester"}

    def tearDown(self):
        self.service.stop()
        self.directory.cleanup()

    def test_health_is_public_but_data_requires_token(self):
        self.assertEqual(self.client.get("/api/v1/health").status_code, 200)
        self.assertEqual(self.client.get("/api/v1/site").status_code, 401)
        self.assertEqual(self.client.get("/api/v1/site", headers={"Authorization": "Bearer wrong"}).status_code, 401)
        self.assertEqual(self.client.get("/api/v1/site", headers=self.auth).status_code, 200)

    def test_session_cookie_login(self):
        self.assertEqual(self.client.post("/api/v1/session", json={"token": "nope"}).status_code, 401)
        self.assertEqual(self.client.post("/api/v1/session", json={"token": TOKEN}).status_code, 200)
        self.assertEqual(self.client.get("/api/v1/settings").status_code, 200)

    def test_site_never_exposes_camera_sources(self):
        body = self.client.get("/api/v1/site", headers=self.auth).json()
        for camera in body["cameras"]:
            self.assertEqual(camera["source_type"], "simulated")
            self.assertFalse({"url", "sub_url", "path", "sub_path", "password", "credential"} & set(camera["source"]))

    def test_settings_patch_is_validated_and_audited(self):
        response = self.client.patch("/api/v1/settings", headers=self.auth, json={"arm_mode": "away"})
        self.assertEqual(response.json()["arm_mode"], "away")
        self.assertEqual(self.client.patch("/api/v1/settings", headers=self.auth, json={"arm_mode": "party"}).status_code, 422)
        audit = self.client.get("/api/v1/audit", headers=self.auth).json()
        self.assertEqual((audit[0]["actor"], audit[0]["action"]), ("tester", "settings_changed"))

    def test_incident_review_flow(self):
        from sentinel.models import SecurityEvent

        runtime = self.service.runtime
        event = SecurityEvent("evt_1", "zone_entry", "high", "cam_backyard", 1000, 1000, 0.9, "Person entered Shed", zone_id="shed", site_track_id="st_1")
        runtime._handle_events([event], 1000)
        incidents = self.client.get("/api/v1/incidents", headers=self.auth).json()
        self.assertEqual(len(incidents), 1)
        incident_id = incidents[0]["incident_id"]
        detail = self.client.get(f"/api/v1/incidents/{incident_id}", headers=self.auth).json()
        self.assertEqual([e["event_id"] for e in detail["events"]], ["evt_1"])
        acked = self.client.post(f"/api/v1/incidents/{incident_id}/acknowledge", headers=self.auth).json()
        self.assertEqual(acked["acknowledged_by"], "tester")
        self.assertEqual(self.client.post(f"/api/v1/incidents/{incident_id}/resolve", headers=self.auth, json={"outcome": "maybe"}).status_code, 422)
        resolved = self.client.post(f"/api/v1/incidents/{incident_id}/resolve", headers=self.auth, json={"outcome": "false_alarm"}).json()
        self.assertEqual(resolved["resolution"], "false_alarm")
        self.assertEqual(self.client.post("/api/v1/incidents/inc_missing/acknowledge", headers=self.auth).status_code, 404)

    def test_high_incident_queues_but_does_not_approve_drone_inspection(self):
        from sentinel.models import SecurityEvent

        event = SecurityEvent("evt_2", "zone_entry", "high", "cam_backyard", 1000, 1000, 0.9, "Person entered Shed", zone_id="shed", site_track_id="st_2")
        self.service.runtime._handle_events([event], 1000)
        drone = self.client.get("/api/v1/drone", headers=self.auth).json()
        self.assertEqual(drone["requests"][0]["status"], "pending_approval")
        self.assertEqual(drone["requests"][0]["target_label"], "Shed")
        self.assertEqual(drone["telemetry"]["flight_mode"], "docked")

    def test_drone_endpoints(self):
        rejected = self.client.post("/api/v1/drone/inspections", headers=self.auth, json={"lat": 46.0, "lon": -75.0})
        self.assertEqual(rejected.status_code, 422)
        created = self.client.post("/api/v1/drone/inspections", headers=self.auth, json={"zone_id": "backyard"}).json()
        approved = self.client.post(f"/api/v1/drone/inspections/{created['request_id']}/approve", headers=self.auth)
        self.assertEqual(approved.json()["status"], "in_progress")
        again = self.client.post(f"/api/v1/drone/inspections/{created['request_id']}/approve", headers=self.auth)
        self.assertEqual(again.status_code, 409)
        self.assertEqual(self.client.post("/api/v1/drone/commands", headers=self.auth, json={"action": "barrel_roll"}).status_code, 422)
        status = self.client.post("/api/v1/drone/commands", headers=self.auth, json={"action": "hold"}).json()
        self.assertEqual(status["adapter"], "simulated")

    def test_media_path_traversal_is_blocked(self):
        media_root = self.service.runtime.media_root
        (media_root / "snapshots").mkdir(parents=True, exist_ok=True)
        (media_root / "snapshots" / "ok.jpg").write_bytes(b"jpeg")
        self.assertEqual(self.client.get("/api/v1/media/snapshots/ok.jpg", headers=self.auth).status_code, 200)
        self.assertEqual(self.client.get("/api/v1/media/..%2Fsentinel.db", headers=self.auth).status_code, 404)
        self.assertEqual(self.client.get("/api/v1/media/../sentinel.db", headers=self.auth).status_code, 404)

    def test_dashboard_is_served(self):
        page = self.client.get("/")
        self.assertEqual(page.status_code, 200)
        self.assertIn("Sentinel", page.text)

    def test_token_mode_keeps_working_and_still_refuses_cross_site_writes(self):
        lan = TestClient(self.client.app, base_url="http://192.168.1.20:8080")  # a LAN install with a token: any Host, as before
        self.assertEqual(lan.get("/api/v1/site", headers=self.auth).status_code, 200)
        evil = {"Origin": "http://attacker.example", "Sec-Fetch-Site": "cross-site"}
        self.assertEqual(lan.patch("/api/v1/settings", json={"arm_mode": "disarmed"}, headers=self.auth | evil).status_code, 403)
        same = {"Origin": "http://192.168.1.20:8080", "Sec-Fetch-Site": "same-origin"}
        self.assertEqual(lan.patch("/api/v1/settings", json={"arm_mode": "away"}, headers=self.auth | same).status_code, 200)
        self.assertEqual(lan.patch("/api/v1/settings", json={"arm_mode": "away"}, headers={"Origin": "http://192.168.1.20:8080"}).status_code, 401,
                         "the origin check never replaces the token")


@unittest.skipIf(TestClient is None, "fastapi/httpx not installed")
class TokenlessBrowserTests(unittest.TestCase):
    """F11: without a token, only this machine's dashboard can use the API."""

    def setUp(self):
        from sentinel.api import create_app
        from sentinel.service import SentinelService

        self.directory = tempfile.TemporaryDirectory()
        config = copy.deepcopy(CONFIG)
        config["storage"] = {"dir": self.directory.name}
        config["api"] = {"allowed_origins": ["https://sentinel.example.net"], "allowed_hosts": ["sentinel.example.net"]}
        self.service = SentinelService(config, start_cameras=False)
        self.app = create_app(self.service, api_token=None)
        self.local = TestClient(self.app, base_url="http://127.0.0.1:8080")
        self.local.patch("/api/v1/settings", json={"arm_mode": "away"})

    def tearDown(self):
        self.service.stop()
        self.directory.cleanup()

    def arm_mode(self):
        return self.local.get("/api/v1/settings").json()["arm_mode"]

    def test_dns_rebinding_host_is_refused(self):
        rebound = TestClient(self.app, base_url="http://attacker.example:8080")  # attacker.example resolves to 127.0.0.1
        response = rebound.patch("/api/v1/settings", json={"arm_mode": "disarmed"}, headers={"Origin": "http://attacker.example:8080"})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(rebound.get("/api/v1/settings").status_code, 400, "reads too: the page would be same-origin with its own name")
        self.assertEqual(self.arm_mode(), "away")

    def test_cross_site_writes_are_refused(self):
        attacks = ({"Origin": "http://attacker.example"}, {"Origin": "null"}, {"Origin": "http://localhost:3000"},
                   {"Sec-Fetch-Site": "cross-site"})
        for headers in attacks:
            with self.subTest(headers=headers):
                self.assertEqual(self.local.patch("/api/v1/settings", json={"arm_mode": "disarmed"}, headers=headers).status_code, 403)
                self.assertEqual(self.local.post("/api/v1/session", json={"token": ""}, headers=headers).status_code, 403)
        self.assertEqual(self.local.get("/api/v1/cameras", headers={"Sec-Fetch-Site": "cross-site"}).status_code, 403, "no embedding camera data")
        self.assertEqual(self.arm_mode(), "away")

    def test_the_local_dashboard_and_local_tools_keep_working(self):
        for base, origin in (("http://127.0.0.1:8080", "http://127.0.0.1:8080"), ("http://localhost:8080", "http://localhost:8080"),
                             ("http://[::1]:8080", "http://[::1]:8080")):
            with self.subTest(base=base):
                client = TestClient(self.app, base_url=base)
                headers = {"Origin": origin, "Sec-Fetch-Site": "same-origin"}
                self.assertEqual(client.patch("/api/v1/settings", json={"arm_mode": "night"}, headers=headers).status_code, 200)
        self.assertEqual(self.local.patch("/api/v1/settings", json={"arm_mode": "home"}).status_code, 200, "scripts send no Origin")
        self.assertEqual(self.local.get("/", headers={"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "navigate"}).status_code, 200,
                         "following a link to the dashboard still opens it")
        self.assertEqual(self.arm_mode(), "home")

    def test_configured_proxy_name_and_origin_are_accepted(self):
        proxy = TestClient(self.app, base_url="https://sentinel.example.net")
        headers = {"Origin": "https://sentinel.example.net", "Sec-Fetch-Site": "same-origin"}
        self.assertEqual(proxy.patch("/api/v1/settings", json={"arm_mode": "vacation"}, headers=headers).status_code, 200)
        rewritten = {"Origin": "https://sentinel.example.net"}  # a proxy that rewrites Host to the loopback upstream
        self.assertEqual(self.local.patch("/api/v1/settings", json={"arm_mode": "night"}, headers=rewritten).status_code, 200)
        self.assertEqual(self.arm_mode(), "night")

    def test_api_settings_are_validated(self):
        from sentinel.config import validate_config

        config = {key: value for key, value in copy.deepcopy(CONFIG).items() if not key.startswith("_")}
        for bad in ({"allowed_hosts": ["http://x"]}, {"allowed_hosts": "x"}, {"allowed_origins": ["sentinel.example.net"]},
                    {"allowed_origins": ["https://x/path"]}):
            with self.subTest(api=bad), self.assertRaises(ValueError):
                validate_config(config | {"api": bad})
        validate_config(config | {"api": {"allowed_hosts": ["sentinel.home.arpa", "100.64.0.7"], "allowed_origins": ["https://sentinel.home.arpa:8443"]}})


if __name__ == "__main__":
    unittest.main()
