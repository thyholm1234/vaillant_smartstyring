"""Målere uden HA-afhængigheder: Riemann-integration, periodetællere og glidende vindue.

Erstatter de tidligere helpere ``integration``, ``utility_meter`` og ``statistics``.
"""
from __future__ import annotations

from collections import deque
from datetime import datetime, timedelta


class Integrator:
    """Venstre Riemann-sum (som HA's ``integration`` med method=left). Værdi i enhed·time."""

    def __init__(self) -> None:
        self.total = 0.0
        self.last_ts: float | None = None
        self.last_val: float | None = None

    def update(self, ts: float, val: float | None) -> float:
        if self.last_ts is not None and self.last_val is not None and ts > self.last_ts:
            self.total += self.last_val * (ts - self.last_ts) / 3600
        if val is not None or self.last_ts is None:
            self.last_val = val
        self.last_ts = ts
        return self.total

    def dump(self) -> dict:
        return {"t": self.total, "ts": self.last_ts, "v": self.last_val}

    def load(self, d: dict) -> None:
        self.total, self.last_ts, self.last_val = d.get("t", 0.0), d.get("ts"), d.get("v")


class HourCounter:
    """Samlet tæller ud fra en kilde der nulstilles hver time (fx NIBEs 'energy … current hour').

    Lægger positive spring til; når kilden falder (ny time), lægges den nye værdi til. Samme
    grænseflade som ``Integrator`` (``total``, ``update``, ``dump``/``load``).
    """

    def __init__(self) -> None:
        self.total = 0.0
        self.last_ts: float | None = None
        self.last_val: float | None = None

    def update(self, ts: float, val: float | None) -> float:
        if val is None:
            return self.total
        prev = self.last_val
        if prev is not None:
            self.total += (val - prev) if val >= prev else val     # fald = nulstillet (ny time)
        self.last_val, self.last_ts = val, ts
        return self.total

    def dump(self) -> dict:
        return {"t": self.total, "ts": self.last_ts, "v": self.last_val}

    def load(self, d: dict) -> None:
        self.total, self.last_ts, self.last_val = d.get("t", 0.0), d.get("ts"), d.get("v")


def period_key(now: datetime, cycle: str) -> str:
    if cycle == "daily":
        return now.strftime("%Y-%m-%d")
    if cycle == "monthly":
        return now.strftime("%Y-%m")
    return now.strftime("%Y")


class PeriodMeter:
    """Forbrug i indeværende dag/måned/år ud fra en stigende kildetæller (som ``utility_meter``)."""

    def __init__(self, cycle: str) -> None:
        self.cycle, self.key, self.base = cycle, None, None
        self.value: float | None = None
        self.carry: float | None = None   # overtaget fra en tidligere måler i samme periode

    def continue_from(self, now: datetime, value: float) -> None:
        """Fortsæt en anden målers værdi for indeværende periode (fx efter migrering)."""
        self.key, self.base, self.value, self.carry = period_key(now, self.cycle), None, value, value

    def update(self, now: datetime, source: float | None) -> float | None:
        if source is None:
            return self.value
        k = period_key(now, self.cycle)
        if self.base is None and self.carry is not None and self.key == k:
            self.base = source - self.carry          # fortsæt den overtagne værdi
        self.carry = None
        if self.base is None or self.key != k or source < self.base:  # ny periode eller nulstillet kilde
            self.key, self.base = k, source
        self.value = round(source - self.base, 4)
        return self.value

    def dump(self) -> dict:
        return {"k": self.key, "b": self.base, "v": self.value, "c": self.carry}

    def load(self, d: dict) -> None:
        self.key, self.base, self.value, self.carry = d.get("k"), d.get("b"), d.get("v"), d.get("c")


class Window:
    """Glidende vindue som HA's ``statistics`` (change / average_step)."""

    def __init__(self, hours: float) -> None:
        self.span = hours * 3600
        self.pts: deque[tuple[float, float]] = deque()

    def add(self, ts: float, val: float | None) -> None:
        if val is None:
            return
        self.pts.append((ts, val))
        # behold ét punkt før vinduet, så ændring/gennemsnit dækker hele vinduet
        while len(self.pts) > 2 and self.pts[1][0] <= ts - self.span:
            self.pts.popleft()

    def change(self) -> float | None:
        return round(self.pts[-1][1] - self.pts[0][1], 2) if len(self.pts) >= 2 else None

    def max(self) -> float | None:
        return round(max(v for _t, v in self.pts), 2) if self.pts else None

    def coverage(self, now: float) -> float | None:
        if len(self.pts) < 2:
            return None
        return min(1.0, max(0.0, (now - max(self.pts[0][0], now - self.span)) / self.span))

    def mean_step(self, now: float) -> float | None:
        if not self.pts:
            return None
        lo = now - self.span
        tot = dur = 0.0
        for (t0, v), nxt in zip(self.pts, list(self.pts)[1:] + [(now, 0)]):
            a, b = max(t0, lo), min(nxt[0], now)
            if b > a:
                tot += v * (b - a)
                dur += b - a
        return round(tot / dur, 2) if dur else round(self.pts[-1][1], 2)

    def dump(self) -> list:
        return [list(p) for p in self.pts]

    def load(self, d: list) -> None:
        self.pts = deque((float(a), float(b)) for a, b in d)
