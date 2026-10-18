"""Routine memory: what is normally seen where and when, learned incrementally.

Per (zone, category) the memory keeps, separately for weekdays and weekends,
how many observed days had activity around each hour (that hour ± 1), and a
small histogram of how long visits lasted. Every value decays with a half-life
(`routine_half_life_days`), so baselines follow seasons and changed household
routines without retraining anything. Learning is one dictionary update per
finished visit, and memory is bounded (`routine_max_keys`).

Only aggregates are kept: zone, category, hour and stay length. No subject ids,
no positions, images, appearance or identities (the activity-record rule in
CLAUDE.md), so people passing on the street are counted, never profiled.

**Unusual is not a threat.** A "rare" result is context for an explanation;
it never raises an alert. Standard library only."""

from __future__ import annotations

import math
from datetime import datetime
from typing import Any

from .settings import BrainSettings

DAY_TYPES = ("weekday", "weekend")
# Stay-length histogram edges in seconds (the last bin is open-ended).
DWELL_EDGES = (5, 10, 20, 30, 45, 60, 90, 120, 180, 300, 450, 600, 900, 1200, 1800, 3600, 7200)


def local_day(ms: int) -> tuple[int, str, int]:
    """(day ordinal, day type, hour) in the host's local time zone, as rules use."""
    moment = datetime.fromtimestamp(ms / 1000)
    return moment.date().toordinal(), "weekend" if moment.weekday() >= 5 else "weekday", moment.hour


def _duration(seconds: float) -> str:
    return f"{round(seconds)} s" if seconds < 90 else f"{round(seconds / 60)} min" if seconds < 5400 else f"{seconds / 3600:.1f} h"


class RoutineMemory:
    def __init__(self, settings: BrainSettings, data: dict[str, Any] | None = None) -> None:
        self.settings = settings
        data = data or {}
        self.baselines: dict[str, dict[str, Any]] = data.get("baselines", {})
        self.monitored: dict[str, Any] = data.get("monitored") or {"days": {t: 0.0 for t in DAY_TYPES}, "last_day": 0, "decay_day": 0}
        self.dirty = False

    # ---- persistence -------------------------------------------------------------

    def to_dict(self) -> dict[str, Any]:
        return {"version": 1, "baselines": self.baselines, "monitored": self.monitored}

    # ---- learning ----------------------------------------------------------------

    def _decay(self, record: dict[str, Any], day: int, paths: list[list[float]]) -> float:
        last = record.get("decay_day") or day
        factor = 0.5 ** ((day - last) / self.settings.routine_half_life_days) if day > last else 1.0
        if factor != 1.0:
            for values in paths:
                for index, value in enumerate(values):
                    values[index] = value * factor
        record["decay_day"] = max(day, last)
        return factor

    def mark_monitored(self, ms: int) -> None:
        """A day counts as observed once Sentinel was monitoring during it (quiet days matter:
        without them every hour would look common)."""
        day, day_type, _ = local_day(ms)
        if day <= self.monitored.get("last_day", 0):
            return
        days = self.monitored["days"]
        last = self.monitored.get("decay_day") or day
        if day > last:
            factor = 0.5 ** ((day - last) / self.settings.routine_half_life_days)
            for name in DAY_TYPES:
                days[name] *= factor
        self.monitored["decay_day"] = day
        days[day_type] += 1.0
        self.monitored["last_day"] = day
        self.dirty = True

    def learn_visit(self, visit: dict[str, Any]) -> None:
        """One finished zone visit from the engine's activity log."""
        category, zone_id = visit.get("label", ""), visit.get("zone_id", "")
        if not category or not zone_id:
            return
        start_ms = int(visit["start_ms"])
        self.mark_monitored(start_ms)
        day, day_type, hour = local_day(start_ms)
        key = f"{zone_id}|{category}"
        record = self.baselines.get(key)
        if record is None:
            if len(self.baselines) >= self.settings.routine_max_keys:
                weakest = min(self.baselines, key=lambda name: self.baselines[name]["visits"])
                del self.baselines[weakest]
            record = self.baselines[key] = {
                "zone_id": zone_id, "zone_type": visit.get("zone_type", ""), "category": category, "visits": 0.0, "decay_day": day,
                "hours": {t: [0.0] * 24 for t in DAY_TYPES}, "hour_last_day": {t: [0] * 24 for t in DAY_TYPES},
                "dwell": [0.0] * (len(DWELL_EDGES) + 1),
            }
        decayed = [record["hours"][t] for t in DAY_TYPES] + [record["dwell"]]
        record["visits"] = record["visits"] * self._decay(record, day, decayed) + 1.0
        # Distinct days with activity in hour h ± 1: mark three buckets, once per day each.
        for offset in (-1, 0, 1):
            bucket = (hour + offset) % 24
            if record["hour_last_day"][day_type][bucket] != day:
                record["hour_last_day"][day_type][bucket] = day
                record["hours"][day_type][bucket] += 1.0
        dwell_s = float(visit.get("dwell_s") or 0.0)
        record["dwell"][sum(1 for edge in DWELL_EDGES if dwell_s >= edge)] += 1.0
        self.dirty = True

    def learn(self, visits: list[dict[str, Any]]) -> int:
        for visit in visits:
            self.learn_visit(visit)
        return len(visits)

    # ---- queries -----------------------------------------------------------------

    def _days_observed(self, day_type: str, day: int) -> float:
        last = self.monitored.get("decay_day") or day
        factor = 0.5 ** (max(0, day - last) / self.settings.routine_half_life_days)
        return self.monitored["days"].get(day_type, 0.0) * factor

    def expectation(self, zone_id: str, category: str, ms: int, zone_name: str = "") -> dict[str, Any]:
        """How common activity of this category in this zone is around this hour, on this
        kind of day. `status`: learning | common | occasional | rare."""
        day, day_type, hour = local_day(ms)
        observed = self._days_observed(day_type, day)
        record = self.baselines.get(f"{zone_id}|{category}")
        place = zone_name or zone_id
        base = {"zone_id": zone_id, "category": category, "day_type": day_type, "hour": hour, "days_observed": round(observed, 1)}
        if observed < self.settings.routine_min_days:
            return base | {"status": "learning", "rate": None, "days_with_activity": None,
                           "text": f"Still learning what is usual in {place} on {day_type}s ({observed:.0f} of {self.settings.routine_min_days} days observed)."}
        active = 0.0
        if record is not None:
            factor = 0.5 ** (max(0, day - (record.get("decay_day") or day)) / self.settings.routine_half_life_days)
            active = record["hours"][day_type][hour] * factor
        rate = min(1.0, active / observed) if observed else 0.0
        status = "common" if rate >= self.settings.common_rate else "rare" if rate <= self.settings.rare_rate else "occasional"
        noun = category.capitalize() if category else "Activity"
        text = (f"{noun} activity in {place} around {hour:02d}:00 on {day_type}s: seen on about {active:.0f} of {observed:.0f} observed days "
                f"(recent weeks count more).")
        return base | {"status": status, "rate": round(rate, 3), "days_with_activity": round(active, 1), "text": text}

    def stay_expectation(self, zone_id: str, category: str, dwell_s: float, ms: int) -> dict[str, Any]:
        """Is this stay long compared with earlier stays here? `status`: learning | usual | long."""
        record = self.baselines.get(f"{zone_id}|{category}")
        day = local_day(ms)[0]
        if record is None:
            return {"status": "learning", "samples": 0}
        factor = 0.5 ** (max(0, day - (record.get("decay_day") or day)) / self.settings.routine_half_life_days)
        bins = [value * factor for value in record["dwell"]]
        total = sum(bins)
        if total < 10:
            return {"status": "learning", "samples": round(total, 1)}
        running, index = 0.0, len(bins) - 1
        for position, value in enumerate(bins):
            running += value
            if running >= 0.95 * total:
                index = position
                break
        p95 = DWELL_EDGES[index] if index < len(DWELL_EDGES) else math.inf  # upper edge of the 95th-percentile bin
        long = dwell_s > p95 * 1.5 and dwell_s > p95 + 60
        return {"status": "long" if long else "usual", "samples": round(total, 1), "p95_upper_s": p95 if p95 != math.inf else None,
                "text": f"Stayed {_duration(dwell_s)}; 95% of about {total:.0f} earlier stays here were under {_duration(p95)}."
                        if p95 != math.inf else f"Stayed {_duration(dwell_s)}."}

    def summary(self, zone_names: dict[str, str] | None = None, limit: int = 50) -> list[dict[str, Any]]:
        """Busiest baselines with their common hours, for the API and the future app."""
        zone_names = zone_names or {}
        today = max([self.monitored.get("last_day", 0)] + [record.get("decay_day", 0) for record in self.baselines.values()])
        rows = []
        for record in sorted(self.baselines.values(), key=lambda item: -item["visits"])[:limit]:
            factor = 0.5 ** (max(0, today - (record.get("decay_day") or today)) / self.settings.routine_half_life_days)
            row = {"zone_id": record["zone_id"], "zone": zone_names.get(record["zone_id"], record["zone_id"]), "zone_type": record["zone_type"],
                   "category": record["category"], "weighted_visits": round(record["visits"] * factor, 1)}
            for day_type in DAY_TYPES:
                observed = self._days_observed(day_type, today)
                hours = record["hours"][day_type]
                row[f"{day_type}_common_hours"] = [hour for hour in range(24) if hours[hour] * factor / observed >= self.settings.common_rate] \
                    if observed >= self.settings.routine_min_days else None
            rows.append(row)
        return rows
