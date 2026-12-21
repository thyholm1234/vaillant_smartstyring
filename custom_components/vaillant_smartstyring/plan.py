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

try:
    from . import house
except ImportError:      # køres uden for pakken (tests/værktøj)
    import house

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
    xm_end: float = 0.0   # kun 2-knude-modellen: massens afvigelse ved timens slut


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


def _hour_bounds(N: int, lo: float, hi: float, comfort: float,
                 bounds: list[tuple[float, float, float]] | None) -> list[tuple[float, float, float]]:
    """(lo, hi, komfortvægt) pr. time; ``bounds`` (fx fravær før hjemkomst) erstatter de faste værdier."""
    if bounds and len(bounds) >= N:
        return [(min(b[0], b[1]), max(b[0], b[1]), b[2]) for b in bounds[:N]]
    return [(lo, hi, comfort)] * N


def plan(hours: list[PlanHour], x0: float, *, lo: float, hi: float, cap: float, a: float,
         qmax: float, qmin: float = 1.0, comfort: float = 0.4, kwh_pen: float = 0.0,
         step: float = 0.1, nq: int = 10, load_slope: float = LOAD_SLOPE,
         load_knee: float = LOAD_KNEE, bounds: list[tuple[float, float, float]] | None = None) -> list[PlanStep]:
    """Optimal plan for de givne timer. ``cap`` kWh/K, ``a`` kW/K, ``qmax``/``qmin`` kWh varme/time.

    ``bounds``: valgfri (lo, hi, komfortvægt) pr. time. Grænsen gælder temperaturen ved timens slut,
    komfortvægten afvigelsen ved timens start. Bruges til fravær: lav bund og ingen komfortstraf
    indtil hjemkomst, derefter det normale bånd.
    """
    if not hours:
        return []
    hb = _hour_bounds(len(hours), lo, hi, comfort, bounds)
    lo = min(min(b[0] for b in hb), lo, -step)
    hi = max(max(b[1] for b in hb), hi, step)
    hb = [(min(b[0], -step) if not bounds else b[0], max(b[1], step) if not bounds else b[1], b[2]) for b in hb]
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
        lk, hk, ck = hb[k]
        xn = x + (q - h.need - a * x) / cap
        pen = 0.0
        if xn > hk:
            # med timegrænser (fravær): kun den del varmen skyldes tæller; frit afkølende hus over loftet straffes ikke
            pen = (min(xn - hk, q / cap) if bounds else (xn - hk)) * VIOLATION_PENALTY
        elif xn < lk:
            pen = (lk - xn) * VIOLATION_PENALTY
        xn = min(max(xn, lo), hi)
        return cost_kwh[k] * q / load_factor(q, qmax, load_slope, load_knee) + ck * x * x + pen + _interp(vnext, (xn - lo) / step)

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


def _bilinear(v: list[float], nm: int, na: int, fa: float, fm: float) -> float:
    """Bilineær interpolation i v[i*nm + j] ved (fa, fm) i gitterindeks (klemt)."""
    fa = 0.0 if fa < 0 else (na - 1 if fa > na - 1 else fa)
    fm = 0.0 if fm < 0 else (nm - 1 if fm > nm - 1 else fm)
    i, j = int(fa), int(fm)
    i1, j1 = min(i + 1, na - 1), min(j + 1, nm - 1)
    ta, tm = fa - i, fm - j
    r0, r1 = i * nm, i1 * nm
    return ((v[r0 + j] * (1 - tm) + v[r0 + j1] * tm) * (1 - ta) + (v[r1 + j] * (1 - tm) + v[r1 + j1] * tm) * ta)


def plan_rc(hours: list[PlanHour], x0: float, xm0: float, *, lo: float, hi: float, a: float, ca: float, cm: float,
            h: float, qmax: float, qmin: float = 1.0, comfort: float = 0.4, kwh_pen: float = 0.0,
            step: float = 0.25, nq: int = 8, load_slope: float = LOAD_SLOPE, load_knee: float = LOAD_KNEE) -> list[PlanStep]:
    """Som ``plan`` men med to tilstande (luft ``xa`` og masse ``xm``, se ``house.py``). Dynamisk programmering på 2D-gitter."""
    if not hours:
        return []
    lo, hi = min(lo, -step), max(hi, step)
    na = int(round((hi - lo) / step)) + 1
    mlo, mhi = lo - 1.0, hi + 1.0
    nm = int(round((mhi - mlo) / step)) + 1
    xa_g = [lo + i * step for i in range(na)]
    xm_g = [mlo + j * step for j in range(nm)]
    (p00, p01, p10, p11), (g0, g1) = house.matrices(ca, cm, h, a)
    cost_kwh = [(hh.price + kwh_pen) / max(hh.cop, 1.0) for hh in hours]
    avg = max(sum(cost_kwh) / len(cost_kwh), 0.0)
    N = len(hours)
    V = [[0.0] * (na * nm) for _ in range(N + 1)]
    V[N] = [-(ca * xa + cm * xm) * avg for xa in xa_g for xm in xm_g]
    cands = []
    for k in range(N):
        qs = {0.0, min(max(hours[k].need, 0.0), qmax)}
        qs.update(qmin + (qmax - qmin) * i / nq for i in range(nq + 1))
        cands.append(sorted(qs))
    qcost = [{q: cost_kwh[k] * q / load_factor(q, qmax, load_slope, load_knee) for q in cands[k]} for k in range(N)]

    def nxt(k: int, xa: float, xm: float, q: float):
        u = q - hours[k].need
        na_, nm_ = p00 * xa + p01 * xm + g0 * u, p10 * xa + p11 * xm + g1 * u
        pen = 0.0
        if na_ > hi:
            pen, na_ = (na_ - hi) * VIOLATION_PENALTY, hi
        elif na_ < lo:
            pen, na_ = (lo - na_) * VIOLATION_PENALTY, lo
        if nm_ > mhi:
            pen, nm_ = pen + (nm_ - mhi) * 5.0, mhi
        elif nm_ < mlo:
            pen, nm_ = pen + (mlo - nm_) * 5.0, mlo
        return na_, nm_, pen

    for k in range(N - 1, -1, -1):
        vn, vk = V[k + 1], V[k]
        need_k = hours[k].need
        for i, xa in enumerate(xa_g):
            base = comfort * xa * xa
            for j, xm in enumerate(xm_g):
                fa0, fm0 = p00 * xa + p01 * xm - g0 * need_k, p10 * xa + p11 * xm - g1 * need_k
                best = float("inf")
                for q in cands[k]:
                    na_, nm_, pen = fa0 + g0 * q, fm0 + g1 * q, 0.0
                    if na_ > hi:
                        pen, na_ = (na_ - hi) * VIOLATION_PENALTY, hi
                    elif na_ < lo:
                        pen, na_ = (lo - na_) * VIOLATION_PENALTY, lo
                    if nm_ > mhi:
                        pen, nm_ = pen + (nm_ - mhi) * 5.0, mhi
                    elif nm_ < mlo:
                        pen, nm_ = pen + (mlo - nm_) * 5.0, mlo
                    c = qcost[k][q] + pen + _bilinear(vn, nm, na, (na_ - lo) / step, (nm_ - mlo) / step)
                    if c < best:
                        best = c
                vk[i * nm + j] = base + best

    out: list[PlanStep] = []
    xa, xm = min(max(x0, lo), hi), min(max(xm0, mlo), mhi)
    for k, hh in enumerate(hours):
        best, bq = float("inf"), 0.0
        for q in cands[k]:
            na_, nm_, pen = nxt(k, xa, xm, q)
            c = qcost[k][q] + pen + _bilinear(V[k + 1], nm, na, (na_ - lo) / step, (nm_ - mlo) / step)
            if c < best:
                best, bq = c, q
        na_, nm_, _ = nxt(k, xa, xm, bq)
        el = bq / (max(hh.cop, 1.0) * load_factor(bq, qmax, load_slope, load_knee))
        out.append(PlanStep(hh.start, round(xa, 3), round(na_, 3), round(bq, 3), round(el, 3),
                            round(el * hh.price, 3), hh.price, hh.cop, hh.need, round(nm_, 3)))
        xa, xm = na_, nm_
    return out
