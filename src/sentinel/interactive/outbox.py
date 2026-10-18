"""The app outbox: one ordered, deduplicated feed of what phones need to know
(guardian questions, alerts, incident updates, conversation messages, coverage
changes, watch matches). Standard library only.

Each item gets a sequence number. A phone remembers the last number it has and
asks for what came after (`since`), waiting up to ~25 s for new items
(`wait`), so an app that was offline or lost its connection catches up without
gaps or duplicates. Items with the same `dedupe_key` are stored once. Items are
kept `outbox_days` in the `brain_records` table, so a restart keeps the feed."""

from __future__ import annotations

import threading
import time
from collections import OrderedDict
from typing import Any

PAGE = 500


def _now() -> int:
    return int(time.time() * 1000)


class AppOutbox:
    def __init__(self, store: Any, *, keep_days: float = 30.0) -> None:
        self.store = store
        self.keep_days = keep_days
        self._changed = threading.Condition()
        recent = self.store.list_brain_records("app_outbox", limit=2000)
        self.seq = max((item["seq"] for item in recent), default=0)
        self._keys: OrderedDict[str, int] = OrderedDict((item["dedupe_key"], item["seq"]) for item in sorted(recent, key=lambda i: i["seq"])
                                                        if item.get("dedupe_key"))

    def append(self, kind: str, payload: dict[str, Any], dedupe_key: str = "") -> tuple[dict[str, Any], bool]:
        """(item, created). An item whose dedupe_key was seen before is not added again."""
        with self._changed:
            if dedupe_key and dedupe_key in self._keys:
                return {"seq": self._keys[dedupe_key], "kind": kind, "dedupe_key": dedupe_key, "payload": payload}, False
            self.seq += 1
            item = {"seq": self.seq, "kind": kind, "created_ms": _now(), "dedupe_key": dedupe_key, "payload": payload}
            self.store.put_brain_record(f"out_{self.seq:012d}", "app_outbox", kind, item["created_ms"], item)
            if dedupe_key:
                self._keys[dedupe_key] = self.seq
                while len(self._keys) > 5000:
                    self._keys.popitem(last=False)
            self._changed.notify_all()
            return item, True

    def since(self, after: int, limit: int = PAGE) -> dict[str, Any]:
        """Items after `after`, oldest first. `gap` is true when the phone is so far behind that
        older items were purged or not listed: it should reload its lists (home, incidents)."""
        rows = self.store.list_brain_records("app_outbox", limit=PAGE)
        newer = sorted((row for row in rows if row["seq"] > after), key=lambda row: row["seq"])
        oldest = min((row["seq"] for row in rows), default=self.seq + 1)
        gap = after > 0 and after < oldest - 1 and bool(rows)
        page = newer[:limit]
        # A phone ahead of the hub (e.g. after a restore from backup) starts again from the hub's head.
        last = page[-1]["seq"] if page else min(max(after, 0), self.seq)
        return {"items": page, "last_seq": last, "gap": gap or after > self.seq, "head": self.seq}

    def wait(self, after: int, timeout: float) -> bool:
        """Block until an item after `after` exists or the timeout passes."""
        deadline = time.monotonic() + max(0.0, timeout)
        with self._changed:
            while self.seq <= after:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._changed.wait(remaining)
        return True

    def purge(self, now_ms: int | None = None) -> int:
        return self.store.delete_brain_records("app_outbox", before_ms=(now_ms or _now()) - int(self.keep_days * 86_400_000))
