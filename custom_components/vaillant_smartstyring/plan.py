"""Rullende optimering (MPC) af rumvarmen over de kommende timer. Ren Python.

Tilstanden er rumtemperaturens *afvigelse* ``x`` fra basis-temperaturen (°C). Hver time vælger
planlæggeren en varmeproduktion ``Q`` (kWh varme i timen) ved dynamisk programmering:

    x' = x + (Q − behov − a·x) / C            behov = varme der holder x = 0 i timens vejr
    pris pr. time = (elpris + kWh-straf) · Q / COP  +  komfortstraf · x²

``x`` holdes inden for [lo, hi] (komfortbåndet). Planlæggeren er ligeglad med hvor varmen kommer
fra; COP og behov leveres af de lærte modeller (se ``learning.py``).

Med en ``Actuator`` vælger planen ikke varmen frit, men den *forskydning af VRC700's rummål* der giver den.
VRC700 styrer fremløbet efter udetemperatur og mål; et ændret mål flytter altså varme, ikke rumtemperatur
direkte. Uden ``Actuator`` (NIBE, eller ingen rumføler) er resultatet den planlagte rumtemperatur.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from math import exp

try:
    from . import house, logic
except ImportError:      # køres uden for pakken (tests/værktøj)
    import house
    import logic

VIOLATION_PENALTY = 50.0   # kr pr. K uden for båndet (blød grænse så planen altid findes)
LOAD_SLOPE = 0.2           # relativt COP-tab pr. enhed last over knækket (a priori; læres pr. anlæg)
LOAD_KNEE = 0.45           # last (Q/qmax) hvor COP er højest; derover stiger fremløb og COP falder


def shift_factor(q: float, need: float, cop_per_kw: float) -> float:
    """Faktor på COP når der leveres ``q`` i stedet for ``need``: mere varme kræver højere fremløb."""
    return exp(-cop_per_kw * (q - need))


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
class Radiator:
    """Radiatorernes profil: varme = k · (vand − rum)^1,3 (lært, se ``house.fit_radiators``)."""
    k: float                    # kW pr. K^1,3
    water: float                # °C varmere vand pr. K højere rummål
    base: float                 # husets basistemperatur [°C]
    fmin: float = 25.0          # VRC700's mindste fremløb: et lavere mål giver ikke koldere vand
    lift: float = 0.0           # K, som pumpens fremløb ligger over vandet i radiatorerne

    def over(self, q: float) -> float:
        """K, vandet skal være varmere end rummet for at give ``q`` kW."""
        return (max(q, 0.0) / self.k) ** (1 / house.RAD_EXP)

    def heat(self, need: float, shift: float, x: float = 0.0) -> float:
        """kW, når rummålet er flyttet ``shift`` K, og huset er ``x`` K over basis."""
        d0 = self.over(need)
        d = d0 + self.water * shift
        if shift < 0:
            d = max(d, min(d0, self.fmin - self.base))
        return self.k * max(d - x, 0.0) ** house.RAD_EXP

    def flow(self, q: float, x: float = 0.0) -> float:
        """Pumpens fremløb [°C], når radiatorerne skal give ``q`` kW."""
        return self.base + x + self.over(q) + self.lift


@dataclass(frozen=True)
class PlanHour:
    start: datetime
    price: float   # kr/kWh el
    cop: float
    need: float    # kWh varme i timen for at holde x = 0
    out: float | None = None     # udetemperatur; bruges med radiatorernes profil


@dataclass(frozen=True)
class Actuator:
    """Hvad en forskydning af VRC700's rummål gør ved varmen (målt på anlægget, se ``house.fit_gain``)."""
    gain: float                 # kW varme pr. K højere mål
    max_shift: float            # største forskydning op/ned [K]
    step: float = 0.5           # VRC700's opløsning; giver ikke flere ændringer af rummålet end hele K
    cop_per_kw: float = 0.075   # relativt COP-tab pr. ekstra kW (højere fremløb)
    up: float | None = None     # største forskydning op, når den ikke er den samme som ned (fravær)
    room: float = 0.0           # kW mindre varme pr. K varmere hus ved samme mål (radiatorerne); tæller ved fravær
    rad: Radiator | None = None  # radiatorernes lærte profil; erstatter de rette linjer (gain, cop_per_kw)

    def heat(self, need: float, shift: float, x: float = 0.0) -> float:
        """kW varme ved en forskydning; ``x`` tæller kun ved fravær, hvor huset er langt fra basis."""
        if self.rad:
            return self.rad.heat(need, shift, x if self.room else 0.0)
        return need + self.gain * shift - self.room * x

    def cop_factor(self, q: float, need: float, out: float | None, x: float = 0.0) -> float:
        """COP ved ``q`` kW i forhold til COP ved behovet: mere varme kræver varmere vand."""
        x = x if self.room else 0.0
        if self.rad and out is not None:
            return logic.cop_at(out, self.rad.flow(q, x)) / logic.cop_at(out, self.rad.flow(need))
        return shift_factor(q + self.room * x, need, self.cop_per_kw)

    def shifts(self) -> list[float]:
        """0 først og derefter voksende, så den mindste forskydning vinder, når prisen er ens."""
        down, up = (int(v / self.step + 1e-9) for v in (self.max_shift, self.max_shift if self.up is None else self.up))
        return [0.0] + [sign * i * self.step for i in range(1, max(down, up) + 1)
                        for sign, n in ((-1, down), (1, up)) if i <= n]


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
    shift: float | None = None   # kun med ``Actuator``: forskydning af VRC700's rummål [K]


def _discomfort(x: float, act: Actuator | None) -> float:
    """Straf for afvigelse fra basis. Når planen flytter rummålet, er hele komfortbåndet frit rum: ingen straf
    mellem min og max. Uden for båndet gælder ``VIOLATION_PENALTY``."""
    return 0.0 if act is not None else x * x


def _night(N: int, drops: list[float] | None) -> list[float]:
    """Sænkning af bunden ved hver times slut. Den gælder kun, når både timen og den næste er nat, så huset ikke er
    under dagens grænse, før natten begynder, og er oppe igen, når den slutter."""
    d = [max(v, 0.0) for v in drops[:N]] if drops and len(drops) >= N else [0.0] * N
    return [min(p) for p in zip(d, d[1:] + d[-1:])]


def _interp(v: list[float], pos: float) -> float:
    n = len(v)
    if pos <= 0:
        return v[0]
    if pos >= n - 1:
        return v[-1]
    i = int(pos)
    f = pos - i
    return v[i] * (1 - f) + v[i + 1] * f


KEEP_GAIN = 0.02            # kr: så meget skal et skift af rummålet mindst spare


Option = tuple[float, float, "float | None"]     # (varme kWh, el kWh, forskydning af målet K)


def _options(h: PlanHour, qmin: float, qmax: float, nq: int, slope: float, knee: float,
             act: Actuator | None, hold: float, x: float = 0.0) -> list[Option]:
    """De valg planen har i en time. ``hold`` = varme der holder den nuværende temperatur (kun uden ``act``)."""
    cop = max(h.cop, 1.0)
    if act is not None:
        out: list[Option] = []
        seen: set[float] = set()
        for s in act.shifts():
            q = min(max(act.heat(h.need, s, x), 0.0), qmax)
            if q not in seen:             # klemt til 0 eller qmax: større forskydning gør ingen forskel
                seen.add(q)
                out.append((q, q / (cop * act.cop_factor(q, h.need, h.out, x)), s))
        return out
    qs = {0.0} | {qmin + (qmax - qmin) * i / nq for i in range(nq + 1)}
    if hold > 0:
        qs.add(min(max(hold, qmin), qmax))
    return [(q, q / (cop * load_factor(q, qmax, slope, knee)), None) for q in sorted(qs)]


def _hour_bounds(N: int, lo: float, hi: float, comfort: float,
                 bounds: list[tuple[float, float, float]] | None) -> list[tuple[float, float, float]]:
    """(lo, hi, komfortvægt) pr. time; ``bounds`` (fx fravær før hjemkomst) erstatter de faste værdier."""
    if bounds and len(bounds) >= N:
        return [(min(b[0], b[1]), max(b[0], b[1]), b[2]) for b in bounds[:N]]
    return [(lo, hi, comfort)] * N


def plan(hours: list[PlanHour], x0: float, *, lo: float, hi: float, cap: float, a: float,
         qmax: float, qmin: float = 1.0, comfort: float = 0.4, kwh_pen: float = 0.0,
         step: float = 0.1, nq: int = 10, load_slope: float = LOAD_SLOPE,
         load_knee: float = LOAD_KNEE, bounds: list[tuple[float, float, float]] | None = None,
         act: Actuator | None = None, drops: list[float] | None = None,
         prev: float | None = None, keep: float = KEEP_GAIN) -> list[PlanStep]:
    """Optimal plan for de givne timer. ``cap`` kWh/K, ``a`` kW/K, ``qmax``/``qmin`` kWh varme/time.

    ``bounds``: valgfri (lo, hi, komfortvægt) pr. time. Grænsen gælder temperaturen ved timens slut,
    komfortvægten afvigelsen ved timens start. Bruges til fravær: lav bund og ingen komfortstraf
    indtil hjemkomst, derefter det normale bånd.
    ``drops``: valgfri natsænkning pr. time [K]; kun den nedre grænse sænkes, ``hi`` er uændret.
    ``prev``: forskydningen lige nu. Den beholdes, også fra time til time, når et skift sparer mindre end ``keep`` kr.
    """
    if not hours:
        return []
    hb = _hour_bounds(len(hours), lo, hi, comfort, bounds)
    lo = min(min(b[0] for b in hb), lo, -step)
    hi = max(max(b[1] for b in hb), hi, step)
    hb = [(min(b[0], -step) if not bounds else b[0], max(b[1], step) if not bounds else b[1], b[2]) for b in hb]
    low = _night(len(hours), drops)
    hb = [(b[0] - d, b[1], b[2]) for b, d in zip(hb, low)]
    lo -= max(low)
    n = int(round((hi - lo) / step)) + 1
    xs = [lo + i * step for i in range(n)]
    N = len(hours)
    avg = max(sum((h.price + kwh_pen) / max(h.cop, 1.0) for h in hours) / N, 0.0)
    cap = max(cap, 0.5)
    V = [[0.0] * n for _ in range(N + 1)]
    V[N] = [-cap * x * avg for x in xs]          # lagret varme er værd gns. varmepris
    # med ``act`` afhænger valgene normalt ikke af x og kan regnes ud én gang pr. time
    fixed = [_options(h, qmin, qmax, nq, load_slope, load_knee, act, 0.0) for h in hours] if act and not act.room else None

    def choose(k: int, x: float, held: float | None = None) -> tuple[float, Option]:
        h = hours[k]
        lk, hk, ck = hb[k]
        opts = fixed[k] if fixed else _options(h, qmin, qmax, nq, load_slope, load_knee, act, h.need + a * x, x)
        base = ck * _discomfort(x, act)
        best, bo = float("inf"), opts[0]
        same: tuple[float, Option] | None = None
        for o in opts:
            q = o[0]
            xn = x + (q - h.need - a * x) / cap
            pen = 0.0
            if xn > hk:
                # med timegrænser (fravær): kun den del varmen skyldes tæller; frit afkølende hus over loftet straffes ikke
                pen = (min(xn - hk, q / cap) if bounds else (xn - hk)) * VIOLATION_PENALTY
            elif xn < lk:
                pen = (lk - xn) * VIOLATION_PENALTY
            xn = min(max(xn, lo), hi)
            c = (h.price + kwh_pen) * o[1] + base + pen + _interp(V[k + 1], (xn - lo) / step)
            if c < best:
                best, bo = c, o
            if held is not None and o[2] == held:
                same = c, o
        return same if same and same[0] <= best + keep else (best, bo)

    for k in range(N - 1, -1, -1):
        V[k] = [choose(k, x)[0] for x in xs]

    out: list[PlanStep] = []
    x = min(max(x0, lo), hi)
    for k, h in enumerate(hours):
        q, el, shift = choose(k, x, prev)[1]
        prev = shift
        xn = min(max(x + (q - h.need - a * x) / cap, lo), hi)
        out.append(PlanStep(h.start, round(x, 3), round(xn, 3), round(q, 3), round(el, 3),
                            round(el * h.price, 3), h.price, h.cop, h.need, shift=shift))
        x = xn
    return out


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
            step: float = 0.25, nq: int = 8, load_slope: float = LOAD_SLOPE, load_knee: float = LOAD_KNEE,
            act: Actuator | None = None, drops: list[float] | None = None,
            prev: float | None = None, keep: float = KEEP_GAIN) -> list[PlanStep]:
    """Som ``plan`` men med to tilstande (luft ``xa`` og masse ``xm``, se ``house.py``). Dynamisk programmering på 2D-gitter."""
    if not hours:
        return []
    lo, hi = min(lo, -step), max(hi, step)
    low = _night(len(hours), drops)
    floor = [lo - d for d in low]
    lo -= max(low)
    na = int(round((hi - lo) / step)) + 1
    mlo, mhi = lo - 1.0, hi + 1.0
    nm = int(round((mhi - mlo) / step)) + 1
    xa_g = [lo + i * step for i in range(na)]
    xm_g = [mlo + j * step for j in range(nm)]
    (p00, p01, p10, p11), (g0, g1) = house.matrices(ca, cm, h, a)
    N = len(hours)
    avg = max(sum((hh.price + kwh_pen) / max(hh.cop, 1.0) for hh in hours) / N, 0.0)
    opts = [_options(hh, qmin, qmax, nq, load_slope, load_knee, act, hh.need) for hh in hours]
    cost = [[(o, (hh.price + kwh_pen) * o[1]) for o in opts[k]] for k, hh in enumerate(hours)]
    V = [[0.0] * (na * nm) for _ in range(N + 1)]
    V[N] = [-(ca * xa + cm * xm) * avg for xa in xa_g for xm in xm_g]

    def choose(k: int, xa: float, xm: float, held: float | None = None) -> tuple[float, Option, float, float]:
        need, vn = hours[k].need, V[k + 1]
        fa, fm = p00 * xa + p01 * xm - g0 * need, p10 * xa + p11 * xm - g1 * need
        best, bo, ba, bm = float("inf"), opts[k][0], 0.0, 0.0
        same: tuple[float, Option, float, float] | None = None
        for o, c in cost[k]:
            a1, m1 = fa + g0 * o[0], fm + g1 * o[0]
            if a1 > hi:
                c, a1 = c + (a1 - hi) * VIOLATION_PENALTY, hi
            elif a1 < floor[k]:
                c, a1 = c + (floor[k] - a1) * VIOLATION_PENALTY, max(a1, lo)
            if m1 > mhi:
                c, m1 = c + (m1 - mhi) * 5.0, mhi
            elif m1 < mlo:
                c, m1 = c + (mlo - m1) * 5.0, mlo
            c += _bilinear(vn, nm, na, (a1 - lo) / step, (m1 - mlo) / step)
            if c < best:
                best, bo, ba, bm = c, o, a1, m1
            if held is not None and o[2] == held:
                same = c, o, a1, m1
        if same and same[0] <= best + keep:
            best, bo, ba, bm = same
        return best + comfort * _discomfort(xa, act), bo, ba, bm

    for k in range(N - 1, -1, -1):
        V[k] = [choose(k, xa, xm)[0] for xa in xa_g for xm in xm_g]

    out: list[PlanStep] = []
    xa, xm = min(max(x0, lo), hi), min(max(xm0, mlo), mhi)
    for k, hh in enumerate(hours):
        _c, (q, el, shift), a1, m1 = choose(k, xa, xm, prev)
        prev = shift
        out.append(PlanStep(hh.start, round(xa, 3), round(a1, 3), round(q, 3), round(el, 3),
                            round(el * hh.price, 3), hh.price, hh.cop, hh.need, round(m1, 3), shift))
        xa, xm = a1, m1
    return out
