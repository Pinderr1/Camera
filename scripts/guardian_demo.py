"""Interactive Guardian demo: simulated visitors through the real Sentinel stack, and a
simulated phone talking to Sentinel over the app API (/api/v1/app), in-process.

  python scripts/guardian_demo.py            # prints the conversation; storage in a temporary folder
  python scripts/guardian_demo.py --keep DIR # keep the storage (open it later with `sentinel serve`)

What happens (all simulated, nothing leaves this computer, no push is sent):
 1. The owner pairs a phone and tells Sentinel two friends are coming.
 2. Two people arrive at the front porch: expected, so Sentinel stays quiet.
 3. A third person arrives: Sentinel asks a follow-up question on the phone.
 4. The owner answers in plain words; Sentinel records it (no one is enrolled or trusted).
 5. Later a person enters the shed (restricted): Sentinel alerts; the owner asks why.
 6. The owner asks what happened, sets a temporary watch and checks memory.

Detections are scripted boxes fed through the real tracker, rules engine,
incidents, alert policy and Sentinel Brain; the camera pictures are not real."""

from __future__ import annotations

import argparse
import sys
import tempfile
import textwrap
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from sentinel.config import load_config  # noqa: E402
from sentinel.interactive.routes import add_routes  # noqa: E402
from sentinel.models import Detection  # noqa: E402
from sentinel.service import SentinelService  # noqa: E402
from sentinel.tracker import IoUTracker, TrackerConfig  # noqa: E402

PORCH_ENTRY = {"id": "demo_porch_entry", "name": "Someone at the porch", "type": "zone_entry", "zones": ["front_porch"],
               "classes": ["person"], "severity": "low"}


def person(x: float, y: float) -> Detection:
    return Detection("person", 0.9, (x - 0.03, y - 0.2, 0.06, 0.2))


class Simulation:
    def __init__(self, runtime) -> None:
        self.runtime = runtime
        self.now = int(time.time() * 1000)
        self.trackers = {camera_id: IoUTracker(camera_id, TrackerConfig(min_hits=2)) for camera_id in runtime.camera_configs}

    def run(self, seconds: float, people: dict[str, list[Detection]] | None = None) -> None:
        for _ in range(int(seconds * 5)):
            self.now += 200
            for camera_id, tracker in self.trackers.items():
                active, ended = tracker.update((people or {}).get(camera_id, []), self.now)
                self.runtime.update_camera_status(camera_id, connected=True, last_frame_ms=self.now)
                self.runtime.process_camera_update(camera_id, self.now, active, ended)
            if self.now % 1000 < 200:
                self.runtime.housekeeping(self.now)


def say(who: str, text: str) -> None:
    prefix = {"owner": "Owner    > ", "sentinel": "Sentinel > ", "phone": "Phone    * ", "camera": "Cameras  ~ "}[who]
    lines = text.splitlines() or [""]
    print(textwrap.fill(lines[0], 110, initial_indent=prefix, subsequent_indent=" " * len(prefix)))
    for line in lines[1:]:
        print(textwrap.fill(line, 110, initial_indent=" " * len(prefix), subsequent_indent=" " * (len(prefix) + 2)))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--keep", help="storage folder to keep (default: a temporary folder)")
    args = parser.parse_args()
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # Windows consoles default to a legacy code page
    folder = Path(args.keep) if args.keep else Path(tempfile.mkdtemp(prefix="sentinel-guardian-demo-"))
    config = load_config(ROOT / "config" / "sentinel.example.json", resolve_secrets=False)
    config["storage"] = {"dir": str(folder)}
    config["rules"] = config["rules"] + [PORCH_ENTRY]
    config["brain"] = {"enabled": True}
    config["interactive"] = {"enabled": True}
    for channel in config.get("alerts", {}).get("channels", []):
        channel["enabled"] = False
    service = SentinelService(config, start_cameras=False)
    runtime = service.runtime
    runtime.update_settings({"arm_mode": "away"}, "demo")
    runtime.brain.update_preferences({"quiet_hours": None}, "demo")  # the demo runs at any hour
    app = FastAPI()
    add_routes(app, service, lambda: "owner")
    phone = TestClient(app)
    holder = app.state.interactive
    sim = Simulation(runtime)
    seq = 0

    def settle() -> None:
        runtime.brain.flush(10)
        holder.instance.flush(10)

    def notifications() -> None:
        nonlocal seq
        settle()
        feed = phone.get(f"/api/v1/app/sync?after={seq}", headers=auth).json()
        seq = feed["last_seq"]
        for item in feed["items"]:
            if item["kind"] in ("question", "alert", "watch"):
                payload = item["payload"]
                say("phone", f"[{item['kind']}] " + (payload.get("text") or payload.get("title", "")).split("\n")[0]
                    + ("   buttons: " + " | ".join(r["label"] for r in payload.get("quick_replies", [])) if payload.get("quick_replies") else ""))

    def chat(text: str) -> dict:
        say("owner", text)
        reply = phone.post("/api/v1/app/chat", json={"text": text}, headers=auth).json()["reply"]
        say("sentinel", reply["text"])
        return reply

    try:
        print(f"Sentinel Interactive Guardian demo (storage: {folder})\n")
        code = phone.post("/api/v1/app/pairing-codes").json()["code"]
        token = phone.post("/api/v1/app/pair", json={"code": code, "name": "Demo phone", "platform": "demo"}).json()["token"]
        auth = {"Authorization": f"Bearer {token}"}
        say("phone", f"Paired with code {code}.")
        chat("What's happening outside?")
        chat("Two friends are coming over for the next 3 hours")

        say("camera", "Two people walk up to the front porch.")
        sim.run(6, {"cam_front": [person(0.40, 0.85), person(0.60, 0.85)]})
        notifications()
        say("camera", "A third person joins them.")
        sim.run(6, {"cam_front": [person(0.35, 0.85), person(0.50, 0.85), person(0.65, 0.85)]})
        notifications()
        chat("Yes, that's my brother. Remember him from now on.")
        sim.run(130)  # everyone goes inside; the incident closes
        notifications()

        say("camera", "Later, a person walks into the shed (a restricted area).")
        sim.run(6, {"cam_backyard": [person(0.88, 0.8)]})
        notifications()
        chat("Why did you alert me?")
        chat("Show me that camera")
        chat("Did anyone come by today?")
        chat("Has that person been here before?")
        chat("Let me know if anyone approaches the backyard tonight")
        chat("Remember that my sister usually visits on Sundays")
        chat("Yes, save it")
        chat("Fly the drone to the shed")
        memory = phone.get("/api/v1/app/memory", headers=auth).json()
        print("\nWhat Sentinel now keeps (Settings > Memory on the phone):")
        print(f"  temporary expected visits: {len(memory['temporary_instructions']['expected_visits'])}, "
              f"temporary watches: {len(memory['temporary_instructions']['watches'])}")
        print(f"  owner-confirmed weekly visits: {len(memory['owner_confirmed_preferences']['weekly_visits'])}")
        print(f"  household members (enrolled with consent only): {len(memory['verified_identity']['household_members'])}")
        print(f"  owner feedback records: {len(memory['owner_feedback'])}")
    finally:
        if holder.instance is not None:
            holder.instance.stop()
        service.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
