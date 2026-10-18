"""Pair and manage phones for the Interactive Guardian from the command line.

  python -m sentinel.interactive pair    --config C   # one-time code for the app (valid 10 minutes)
  python -m sentinel.interactive list    --config C
  python -m sentinel.interactive revoke  --config C --device app_1234abcd

Works whether or not Sentinel is running: codes and devices live in the event
database, which the running service reads on every request."""

from __future__ import annotations

import argparse
import sys
from datetime import datetime
from pathlib import Path

from ..config import load_config
from ..store import EventStore
from .devices import AppDevices
from .settings import InteractiveSettings


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m sentinel.interactive", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=["pair", "list", "revoke"])
    parser.add_argument("--config", default="config/sentinel.example.json")
    parser.add_argument("--device", default="")
    args = parser.parse_args(argv)
    config = load_config(args.config, resolve_secrets=False)
    settings = InteractiveSettings.from_dict(config.get("interactive"))
    store = EventStore(Path(config.get("storage", {}).get("dir", "data/sentinel")) / "sentinel.db")
    devices = AppDevices(store, code_minutes=settings.pairing_code_minutes, max_devices=settings.max_devices)
    try:
        if not settings.enabled:
            print("Note: interactive.enabled is false in this config; the app cannot connect until it is turned on.", file=sys.stderr)
        if args.command == "pair":
            code = devices.create_code("cli")
            print(f"Pairing code: {code['code']}  (valid until {datetime.fromtimestamp(code['expires_ms'] / 1000):%H:%M}, one use)")
        elif args.command == "list":
            for device in devices.list():
                print(f"{device['device_id']}  {device['name']}  {device['platform']}  paired {datetime.fromtimestamp(device['paired_ms'] / 1000):%Y-%m-%d %H:%M}"
                      f"  last seen {datetime.fromtimestamp(device['last_seen_ms'] / 1000):%Y-%m-%d %H:%M}  push {'on' if device['push_enabled'] else 'off'}")
        else:
            if not args.device:
                parser.error("revoke needs --device")
            devices.revoke(args.device, "cli")
            print(f"Revoked {args.device}: it can no longer connect.")
    except KeyError:
        print("No such device.", file=sys.stderr)
        return 2
    finally:
        store.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
