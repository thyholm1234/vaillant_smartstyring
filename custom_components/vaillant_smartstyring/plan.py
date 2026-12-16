"""Rullende optimering (MPC) af rumvarmen over de kommende timer. Ren Python.

Tilstanden er rumtemperaturens *afvigelse* ``x`` fra basis-temperaturen (°C). Hver time vælger
planlæggeren en varmeproduktion ``Q`` (kWh varme i timen) ved dynamisk programmering:

    x' = x + (Q − behov − a·x) / C            behov = varme der holder x = 0 i timens vejr
    pris pr. time = (elpris + kWh-straf) · Q / COP  +  komfortstraf · x²

``x`` holdes inden for [lo, hi] (komfortbåndet). Planlæggeren er ligeglad med hvor varmen kommer
fra; COP og behov leveres af de lærte modeller (se ``learning.py``). Resultatet er den planlagte
rumtemperatur-afvigelse time for time, som styringen skriver som måltemperatur til VRC700.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

VIOLATION_PENALTY = 50.0   # kr pr. K uden for båndet (blød grænse så planen altid findes)
LOAD_SLOPE = 0.2           # relativt COP-tab pr. enhed last over knækket (a priori; læres pr. anlæg)
LOAD_KNEE = 0.45           # last (Q/qmax) hvor COP er højest; derover stiger fremløb og COP falder


def load_factor(q: float, qmax: float, slope: float = LOAD_SLOPE, knee: float = LOAD_KNEE) -> float:
    """Faktor på COP som funktion af belastning (1 ved og under knækket).

    Feltdata fra 7 Vaillant aroTHERM+ med radiatorer (HeatpumpMonitor, ca. 13.000 timer, okt-mar):
    sammenlignet i samme ude-/fremløbs-bin topper COP ved 35-55 % last og falder derefter med i snit
    ca. 0,17 pr. enhed last (0,0-0,40 mellem anlæg), dvs. ca. −10 % ved fuld last. Under 35 % falder COP
    igen (cykling). Hældningen læres pr. anlæg af ``CopLearner.load_slope``. Planen skal undgå at
    samle varmen i få timer, hvor pumpen kører for hårdt.
    """
    if slope <= 0 or qmax <= 0:
        return 1.0
    return max(0.5, 1.0 - slope * max(0.0, q / qmax - knee))


@dataclass(frozen=True)
class PlanHour:
    start: datetime
    price: float   # kr/kWh el
    cop: float
    need: float    # kWh varme i timen for at holde x = 0


@dataclass(frozen=True)
class PlanStep:
    start: datetime
    x_start: float
    x_end: float
    q: float       # kWh varme
    el: float      # kWh el
    cost: float    # kr (kun varmeudgift, uden komfortstraf)
    price: float
    cop: float
    need: float


def _interp(v: list[float], pos: float) -> float:
    n = len(v)
    if pos <= 0:
        return v[0]
    if pos >= n - 1:
        return v[-1]
    i = int(pos)
    f = pos - i
    return v[i] * (1 - f) + v[i + 1] * f


def _candidates(need: float, x: float, a: float, qmin: float, qmax: float, nq: int) -> list[float]:
    qs = {0.0}
    for i in range(nq + 1):
        qs.add(qmin + (qmax - qmin) * i / nq)
    hold = need + a * x
    if hold > 0:
        qs.add(min(max(hold, qmin), qmax))
    return sorted(qs)


def plan(hours: list[PlanHour], x0: float, *, lo: float, hi: float, cap: float, a: float,
         qmax: float, qmin: float = 1.0, comfort: float = 0.4, kwh_pen: float = 0.0,
         step: float = 0.1, nq: int = 10, load_slope: float = LOAD_SLOPE,
         load_knee: float = LOAD_KNEE) -> list[PlanStep]:
    """Optimal plan for de givne timer. ``cap`` kWh/K, ``a`` kW/K, ``qmax``/``qmin`` kWh varme/time."""
    if not hours:
        return []
    lo, hi = min(lo, -step), max(hi, step)
    n = int(round((hi - lo) / step)) + 1
    xs = [lo + i * step for i in range(n)]
    cost_kwh = [(h.price + kwh_pen) / max(h.cop, 1.0) for h in hours]
    avg = sum(c for c in cost_kwh) / len(cost_kwh)
    avg = max(avg, 0.0)
    N = len(hours)
    V = [[0.0] * n for _ in range(N + 1)]
    V[N] = [-cap * x * avg for x in xs]          # lagret varme er værd gns. varmepris
    cap = max(cap, 0.5)

    def evaluate(k: int, x: float, q: float, vnext: list[float]) -> float:
        h = hours[k]
        xn = x + (q - h.need - a * x) / cap
        pen = 0.0
        if xn > hi:
            pen, xn = (xn - hi) * VIOLATION_PENALTY, hi
        elif xn < lo:
            pen, xn = (lo - xn) * VIOLATION_PENALTY, lo
        return cost_kwh[k] * q / load_factor(q, qmax, load_slope, load_knee) + comfort * x * x + pen + _interp(vnext, (xn - lo) / step)

    for k in range(N - 1, -1, -1):
        h = hours[k]
        vn, vk = V[k + 1], V[k]
        for i, x in enumerate(xs):
            best = float("inf")
            for q in _candidates(h.need, x, a, qmin, qmax, nq):
                c = evaluate(k, x, q, vn)
                if c < best:
                    best = c
            vk[i] = best

    out: list[PlanStep] = []
    x = min(max(x0, lo), hi)
    for k, h in enumerate(hours):
        best, bq = float("inf"), 0.0
        for q in _candidates(h.need, x, a, qmin, qmax, nq):
            c = evaluate(k, x, q, V[k + 1])
            if c < best:
                best, bq = c, q
        xn = min(max(x + (bq - h.need - a * x) / cap, lo), hi)
        el = bq / (max(h.cop, 1.0) * load_factor(bq, qmax, load_slope, load_knee))
        out.append(PlanStep(h.start, round(x, 3), round(xn, 3), round(bq, 3), round(el, 3),
                            round(el * h.price, 3), h.price, h.cop, h.need))
        x = xn
    return out


def total_cost(steps: list[PlanStep]) -> float:
    return sum(s.cost for s in steps)
