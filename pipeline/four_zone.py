"""Bench-only decisions. Quadrants follow ArUco markers 0,1,2,3."""
import math
import re
from pathlib import Path


def valid_temp(v):
    return type(v) in (float, int) and math.isfinite(v) and -40 <= v <= 85


def probe_ids_valid(ids):
    return len(ids) == 4 and len(set(ids)) == 4 and all(
        re.fullmatch(r"28-[0-9a-fA-F]{12}", probe) for probe in ids)


def read_pi_probes(ids, root=Path("/sys/bus/w1/devices")):
    """Read a fresh CRC-checked conversion from each mapped DS18B20."""
    readings = dict.fromkeys("ABCD")
    for zone, probe in zip("ABCD", ids):
        try:
            lines = (root / probe / "w1_slave").read_text().splitlines()
            if len(lines) == 2 and lines[0].endswith("YES") and "t=" in lines[1]:
                value = int(lines[1].rsplit("t=", 1)[1]) / 1000
                if valid_temp(value) and value != 85:
                    readings[zone] = value
        except (OSError, ValueError):
            pass
    return readings


def heat_request(floors, air, limits):
    if limits is None:
        return "unconfigured"
    if not valid_temp(air) or not all(valid_temp(v) for v in floors):
        return "sensor fault"
    low, high, air_high = limits
    if max(floors) >= high or air >= air_high:
        return "inhibit"
    return "increase" if min(floors) < low else "hold"


class ZoneMonitor:
    def __init__(self, flock, wait, max_gap):
        self.flock, self.wait, self.max_gap = flock, wait, max_gap
        self.since = {}
        self.last = None
        self.previous = None

    def update(self, points, mapped, sample, limits, now):
        sample = sample if sample and sample.get("available") else {}
        floors = [(sample.get("floor_c") or {}).get(z) for z in "ABCD"]
        heat = heat_request(floors, sample.get("ambient_temp_c"), limits)
        visible = None if points is None else len(points)
        counts = None
        issues = set()
        if visible is None:
            issues.add("camera unavailable")
        elif visible > self.flock:
            issues.add("check count")
        else:
            if visible < self.flock:
                issues.add("incomplete count")
            if mapped:
                counts = [0, 0, 0, 0]
                for x, z in points:
                    counts[int(x >= 0) + 2 * int(z >= 0)] += 1
                for zone, count in zip("ABCD", counts):
                    if count / self.flock > .45:
                        issues.add("gathering " + zone)
            else:
                issues.add("mapping unavailable")
        if heat == "increase":
            issues.add("cold floor")
        if self.last is None or now - self.last > self.max_gap or (heat == "increase" and self.previous != heat):
            self.since.clear()
        self.last, self.previous = now, heat
        self.since = {issue: self.since.get(issue, now) for issue in issues}
        alerts = sorted(k for k, start in self.since.items() if now - start >= self.wait)
        if heat in ("sensor fault", "inhibit"):
            alerts.append(heat)
        return dict(counts=counts, floors=floors, visible=visible, flock=self.flock,
                    heat=heat, alerts=alerts, watching=sorted(issues - set(alerts)))
