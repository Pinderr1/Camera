from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from senior_safety.pose_events import point_in_polygon


@dataclass
class Geofence:
    """Inclusion polygon plus optional exclusions, in [lat, lon] pairs. Sentinel
    checks every target before sending it; the flight controller's own fence
    (ArduPilot FENCE_*) must be configured too and is the authoritative one."""

    polygon: list[list[float]]
    max_altitude_m: float = 30.0
    min_altitude_m: float = 5.0
    exclusions: list[list[list[float]]] = field(default_factory=list)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Geofence":
        return cls(
            polygon=data["polygon"],
            max_altitude_m=float(data.get("max_altitude_m", 30)),
            min_altitude_m=float(data.get("min_altitude_m", 5)),
            exclusions=data.get("exclusions", []),
        )

    def violations(self, lat: float, lon: float, altitude_m: float | None = None) -> list[str]:
        problems = []
        if not point_in_polygon(lon, lat, [[point[1], point[0]] for point in self.polygon]):
            problems.append("outside_geofence")
        for index, zone in enumerate(self.exclusions):
            if point_in_polygon(lon, lat, [[point[1], point[0]] for point in zone]):
                problems.append(f"inside_exclusion_{index}")
        if altitude_m is not None:
            if altitude_m > self.max_altitude_m:
                problems.append("above_max_altitude")
            if altitude_m < self.min_altitude_m:
                problems.append("below_min_altitude")
        return problems

    def path_violations(self, start: tuple[float, float], end: tuple[float, float]) -> list[str]:
        """The straight path between two points, checked exactly (not sampled): it must start
        inside the inclusion fence, never cross its edge (a concave fence can bulge inward
        between two allowed points), and never touch an exclusion zone. Touching an edge
        counts as crossing it. Altitude and the end point itself are checked by `violations`."""
        problems = []
        if "outside_geofence" in self.violations(*start):
            problems.append("path_starts_outside_geofence")
        if _crosses(start, end, self.polygon):
            problems.append("path_leaves_geofence")
        for index, zone in enumerate(self.exclusions):
            if _crosses(start, end, zone) or f"inside_exclusion_{index}" in self.violations(*start) + self.violations(*end):
                problems.append(f"path_crosses_exclusion_{index}")
        return problems


def _crosses(start: tuple[float, float], end: tuple[float, float], polygon: list[list[float]]) -> bool:
    """Whether segment start-end meets any edge of `polygon` ([lat, lon] pairs). Orientation
    tests are unchanged by the small-area scaling between degrees and metres."""
    a, b = (start[1], start[0]), (end[1], end[0])
    for index in range(len(polygon)):
        p, q = polygon[index], polygon[(index + 1) % len(polygon)]
        if segments_meet(a, b, (p[1], p[0]), (q[1], q[0])):
            return True
    return False


def segments_meet(a, b, c, d) -> bool:
    def orient(p, q, r) -> float:
        return (q[0] - p[0]) * (r[1] - p[1]) - (q[1] - p[1]) * (r[0] - p[0])

    def on(p, q, r) -> bool:  # r on segment p-q, given collinear
        return min(p[0], q[0]) <= r[0] <= max(p[0], q[0]) and min(p[1], q[1]) <= r[1] <= max(p[1], q[1])

    o1, o2, o3, o4 = orient(a, b, c), orient(a, b, d), orient(c, d, a), orient(c, d, b)
    if (o1 > 0 > o2 or o1 < 0 < o2) and (o3 > 0 > o4 or o3 < 0 < o4):
        return True
    return (o1 == 0 and on(a, b, c)) or (o2 == 0 and on(a, b, d)) or (o3 == 0 and on(c, d, a)) or (o4 == 0 and on(c, d, b))
