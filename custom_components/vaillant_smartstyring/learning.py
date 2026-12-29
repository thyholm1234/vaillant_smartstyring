"""Selvlærende modeller til varmepumpen (ren Python, ingen Home Assistant-afhængigheder).

* ``CopLearner``    – lærer anlæggets faktiske COP pr. (udetemperatur, fremløb) som en korrektion af
                      Carnot-modellen. Få data → modellen (typeskilt); mere data → målingerne.
* ``DemandLearner`` – lærer husets varmebehov: Q = a·ΔT + b·vind·ΔT − c·sol + C·dT_rum/dt.
                      Giver ``effektiv udetemperatur``, dvs. hvilken udetemp. uden sol/vind der
                      ville give samme varmebehov. Rumføler (valgfri) gør modellen skarpere.
* ``HourAccumulator`` – tidsvægtede timemiddelværdier til læring.

Begge lærere er Bayesianske: de starter ved et fornuftigt forhåndsskøn (a priori) og lader kun
data flytte skønnet, i takt med at de er sikre. Gamle data glemmes langsomt (sæsonskift).
"""
from __future__ import annotations

import math
from datetime import datetime, timezone

# --------------------------------------------------------------------------
# Sol og vind
# --------------------------------------------------------------------------
CONDITION_CLOUD = {
    "sunny": 0, "clear-night": 0, "partlycloudy": 45, "windy": 30, "windy-variant": 60, "cloudy": 90,
    "exceptional": 50, "fog": 100, "rainy": 100, "pouring": 100, "snowy": 100, "snowy-rainy": 100,
    "hail": 100, "lightning": 100, "lightning-rainy": 100,
}
_WIND_TO_MS = {"m/s": 1.0, "km/h": 1 / 3.6, "mph": 0.44704, "kn": 0.514444, "ft/s": 0.3048, "in/s": 0.0254}


def wind_ms(value, unit: str | None = None) -> float | None:
    try:
        return float(value) * _WIND_TO_MS.get((unit or "km/h").lower(), 1 / 3.6)
    except (TypeError, ValueError):
        return None


def solar_elevation(lat: float, lon: float, t: datetime) -> float:
    """Solhøjde i grader (NOAA-tilnærmelse, nøjagtig til ~1°)."""
    t = t.astimezone(timezone.utc)
    doy = t.timetuple().tm_yday
    g = 2 * math.pi / 365 * (doy - 1 + (t.hour - 12) / 24)
    eqt = 229.18 * (0.000075 + 0.001868 * math.cos(g) - 0.032077 * math.sin(g)
                    - 0.014615 * math.cos(2 * g) - 0.040849 * math.sin(2 * g))
    decl = (0.006918 - 0.399912 * math.cos(g) + 0.070257 * math.sin(g) - 0.006758 * math.cos(2 * g)
            + 0.000907 * math.sin(2 * g) - 0.002697 * math.cos(3 * g) + 0.00148 * math.sin(3 * g))
    minutes = t.hour * 60 + t.minute + t.second / 60
    ha = math.radians((minutes + eqt + 4 * lon) / 4 - 180)
    la = math.radians(lat)
    sin_el = math.sin(la) * math.sin(decl) + math.cos(la) * math.cos(decl) * math.cos(ha)
    return math.degrees(math.asin(max(-1.0, min(1.0, sin_el))))


def solar_index(elev_deg: float, cloud_pct: float | None) -> float:
    """0..1: relativ indstråling gennem vinduer (klar himmel, sol i zenit = 1). Kasten-Czeplak for skyer."""
    if elev_deg <= 0:
        return 0.0
    cloud = 50.0 if cloud_pct is None else min(max(cloud_pct, 0.0), 100.0)
    return math.sin(math.radians(elev_deg)) * (1 - 0.75 * (cloud / 100) ** 3.4)


# --------------------------------------------------------------------------
# COP
# --------------------------------------------------------------------------
class CopLearner:
    """Lærer faktor mellem målt og modelleret COP pr. bin (udetemp 2 K × fremløb 5 K) og globalt.

    Hver bin lagrer eksponentielt glemte summer: el (kWh), varme (kWh) og "modelvarme"
    (el × modelleret COP). Faktor = (varme + n0·prior) / (modelvarme + n0): jo flere kWh, jo mere
    tæller målingen; bin'ens a priori er den globale faktor, og den globales er 1 (typeskiltet).
    """

    BIN_T, BIN_F = 2.0, 5.0
    PRIOR_KWH = 15.0      # "pseudo-kWh" varme der trækker mod forhåndsskønnet
    FORGET_KWH = 400.0    # glemmetid pr. bin i kWh el
    FORGET_GLOBAL = 2000.0
    LIMITS = (0.5, 1.6)
    # Belastningsafhængig COP: COP falder med last over knækket (se plan.load_factor)
    LOAD_KNEE = 0.45
    REF_BAND = (0.35, 0.55)   # reference: sweet spot (under 35 % cykler pumpen og COP falder igen)
    SLOPE_PRIOR = 0.2     # feltdata (7 aroTHERM+, 13.000 timer): i snit 0,17, spredning 0,0-0,40
    SLOPE_PRIOR_W = 3.0   # a priori-vægt i kWh·last² (≈ 30 kWh el ved last 0,7)
    SLOPE_LIMITS = (0.0, 0.6)
    MIN_LOW_KWH = 2.0     # lavlast-reference (el) før højlast-målinger bruges

    def __init__(self) -> None:
        self.bins: dict[str, list[float]] = {}   # nøgle → [el, varme, modelvarme]
        self.glob: list[float] = [0.0, 0.0, 0.0]
        self.low: dict[str, list[float]] = {}    # som bins, kun timer/målinger ved lav last
        self.slope_acc: list[float] = [0.0, 0.0]   # [Σ el·e², Σ el·e·tab], e = last − knæk

    @classmethod
    def key(cls, t_out: float, t_flow: float) -> str:
        return f"{round(t_out / cls.BIN_T) * cls.BIN_T:g}|{round(t_flow / cls.BIN_F) * cls.BIN_F:g}"

    def observe(self, dt_s: float, el_kw: float | None, heat_kw: float | None, t_out: float | None,
                t_flow: float | None, model_cop: float, load: float | None = None) -> bool:
        """Registrér en måling. Afviser opstart/afrimning/urealistiske værdier. True hvis brugt."""
        if None in (el_kw, heat_kw, t_out, t_flow) or not 0 < dt_s <= 600:
            return False
        if el_kw < 0.4 or heat_kw < 0.3 or not 1.0 <= heat_kw / el_kw <= 8.5:
            return False
        el, heat = el_kw * dt_s / 3600, heat_kw * dt_s / 3600
        for acc, tau in ((self.bins.setdefault(self.key(t_out, t_flow), [0.0, 0.0, 0.0]), self.FORGET_KWH),
                         (self.glob, self.FORGET_GLOBAL)):
            d = math.exp(-el / tau)
            acc[0], acc[1], acc[2] = acc[0] * d + el, acc[1] * d + heat, acc[2] * d + el * model_cop
        if load is not None:
            self._observe_load(self.key(t_out, t_flow), el, heat, model_cop, load)
        return True

    def _observe_load(self, key: str, el: float, heat: float, model_cop: float, load: float) -> None:
        """Lær hvor meget COP falder pr. enhed last over knækket, målt mod samme bin ved lav last."""
        d = math.exp(-el / self.FORGET_GLOBAL)
        self.slope_acc[0] *= d
        self.slope_acc[1] *= d
        if self.REF_BAND[0] <= load <= self.REF_BAND[1]:
            low = self.low.setdefault(key, [0.0, 0.0, 0.0])
            f = math.exp(-el / self.FORGET_KWH)
            low[0], low[1], low[2] = low[0] * f + el, low[1] * f + heat, low[2] * f + el * model_cop
            return
        if load <= self.REF_BAND[1]:
            return
        low = self.low.get(key)
        if low is None or low[0] < self.MIN_LOW_KWH or low[2] <= 0:
            return
        g = low[1] / low[2]                              # målt/model ved lav last i samme bin
        loss = 1 - (heat / (el * model_cop)) / g          # relativt COP-tab ved denne last
        e = min(load, 1.2) - self.LOAD_KNEE
        self.slope_acc[0] += el * e * e
        self.slope_acc[1] += el * e * max(-0.5, min(loss, 0.8))

    def load_slope(self) -> float:
        """Lært relativt COP-tab pr. enhed last over knækket (a priori 0,2 trækkes mod data); lavlast under referencebåndet ignoreres (cykling)."""
        sxx, sxy = self.slope_acc
        w = self.SLOPE_PRIOR_W
        s = (sxy + w * self.SLOPE_PRIOR) / (sxx + w)
        return round(min(max(s, self.SLOPE_LIMITS[0]), self.SLOPE_LIMITS[1]), 3)

    def _ratio(self, acc: list[float], prior: float) -> float:
        return min(max((acc[1] + self.PRIOR_KWH * prior) / (acc[2] + self.PRIOR_KWH), self.LIMITS[0]), self.LIMITS[1])

    def global_ratio(self) -> float:
        return self._ratio(self.glob, 1.0)

    def ratio(self, t_out: float, t_flow: float) -> float:
        acc = self.bins.get(self.key(t_out, t_flow))
        g = self.global_ratio()
        return g if acc is None else self._ratio(acc, g)

    def cop(self, t_out: float, t_flow: float, model) -> float:
        return min(8.0, max(1.0, model(t_out, t_flow) * self.ratio(t_out, t_flow)))

    @property
    def kwh(self) -> float:
        return self.glob[0]

    def confidence(self) -> float:
        """0..1 – andel af skønnet der bygger på data (ikke på typeskiltet)."""
        return round(self.glob[1] / (self.glob[1] + 10 * self.PRIOR_KWH), 2)

    def dump(self) -> dict:
        return {"bins": {k: [round(v, 4) for v in a] for k, a in self.bins.items()},
                "glob": [round(v, 4) for v in self.glob],
                "low": {k: [round(v, 4) for v in a] for k, a in self.low.items()},
                "slope": [round(v, 5) for v in self.slope_acc]}

    def load(self, d: dict) -> None:
        self.bins = {k: [float(x) for x in a] for k, a in (d.get("bins") or {}).items() if len(a) == 3}
        g = d.get("glob")
        if g and len(g) == 3:
            self.glob = [float(x) for x in g]
        self.low = {k: [float(x) for x in a] for k, a in (d.get("low") or {}).items() if len(a) == 3}
        sl = d.get("slope")
        if sl and len(sl) == 2:
            self.slope_acc = [float(x) for x in sl]


# --------------------------------------------------------------------------
# Varmebehov
# --------------------------------------------------------------------------
def _solve(a: list[list[float]], b: list[float]) -> list[float] | None:
    """Gauss-elimination med delvis pivotering."""
    n = len(b)
    m = [row[:] + [b[i]] for i, row in enumerate(a)]
    for c in range(n):
        p = max(range(c, n), key=lambda r: abs(m[r][c]))
        if abs(m[p][c]) < 1e-12:
            return None
        m[c], m[p] = m[p], m[c]
        for r in range(c + 1, n):
            f = m[r][c] / m[c][c]
            for k in range(c, n + 1):
                m[r][k] -= f * m[c][k]
    x = [0.0] * n
    for i in range(n - 1, -1, -1):
        x[i] = (m[i][n] - sum(m[i][j] * x[j] for j in range(i + 1, n))) / m[i][i]
    return x


STOPPED_NEED = 1.0        # kW: først ved dette behov er en time uden varme et pumpestop og ikke mildt vejr


class DemandLearner:
    """Bayesiansk lineær regression på timemiddelværdier.

    Q [kW] = a·ΔT + b·vind·ΔT − c·sol + C·dT_rum/dt,  ΔT = max(T_inde − T_ude, 0)
        a  [kW/K]       husets varmetab (≈ 0,3)
        b  [kW/(m/s·K)] ekstra tab pr. m/s vind (utætheder)
        c  [kW]         solvarme ved fuld indstråling (vinduesareal)
        C  [kWh/K]      varmekapacitet (kun lærbar med rumføler, ellers a priori)
    """

    PRIOR = (0.30, 0.004, 1.0, 5.0)
    PRIOR_SD = (0.15, 0.004, 1.0, 5.0)
    LIMITS = ((0.05, 1.5), (0.0, 0.05), (0.0, 6.0), (0.0, 40.0))
    NOISE_SD = 0.7        # kW pr. timemåling
    FORGET = 0.99904      # pr. time (halveringstid ≈ 30 dage)

    def __init__(self, prior_a: float | None = None) -> None:
        self.prior = list(self.PRIOR)
        if prior_a:
            self.prior[0] = min(max(prior_a, 0.1), 1.0)
        self.lam = [[0.0] * 4 for _ in range(4)]   # data-præcision (Σ x xᵀ / σ²)
        self.eta = [0.0] * 4                       # Σ x y / σ²
        self.n = 0.0
        self.err = None                            # glidende gns. absolut fejl [kW] pr. time (mest start/stop)
        self.day: dict | None = None               # nattens læring på hele døgn, se ``fit_days``

    @staticmethod
    def features(t_in: float, t_out: float, wind: float, sun: float, droom: float) -> list[float]:
        dt = max(t_in - t_out, 0.0)
        return [dt, wind * dt, -sun, droom]

    def theta(self) -> list[float]:
        """Husets tal i brug: nattens læring på hele døgn, når den rammer bedst, ellers den løbende."""
        return list(self.day["theta"]) if self.day and self.day["use"] else self.hourly_theta()

    def gain(self) -> float:
        """Gratis varme fra mennesker, apparater m.m. [kW] (kun kendt af læringen på hele døgn)."""
        return self.day["gain"] if self.day and self.day["use"] else 0.0

    def method(self) -> str:
        if not self.day:
            return "time for time (samler hele døgn)"
        return "hele døgn" if self.day["use"] else "time for time (rammer bedst)"

    def hourly_theta(self) -> list[float]:
        L = [[(1 / self.PRIOR_SD[i] ** 2 if i == j else 0.0) + self.lam[i][j] for j in range(4)] for i in range(4)]
        e = [self.prior[i] / self.PRIOR_SD[i] ** 2 + self.eta[i] for i in range(4)]
        th = _solve(L, e) or list(self.prior)
        return [min(max(v, lo), hi) for v, (lo, hi) in zip(th, self.LIMITS)]

    def predict(self, t_in: float, t_out: float, wind: float, sun: float, droom: float = 0.0) -> float:
        x = self.features(t_in, t_out, wind, sun, droom)
        return max(sum(t * v for t, v in zip(self.theta(), x)) - self.gain(), 0.0)

    def observe(self, q_kw: float, t_in: float, t_out: float, wind: float, sun: float, droom: float = 0.0,
                weight: float = 1.0) -> bool:
        """Én timemåling. Ignorerer perioder uden varmebehov (ellers bias fra afskåret Q ≥ 0).

        En time med stoppet pumpe tæller med, når huset har brug for varme; ellers læres kun af timerne med
        varme på, og behovet bliver gættet for højt."""
        if t_in - t_out < 3 or weight <= 0 or (q_kw < 0.2 and self.predict(t_in, t_out, wind, sun) < STOPPED_NEED):
            return False
        x = self.features(t_in, t_out, wind, sun, droom)
        before = self.predict(t_in, t_out, wind, sun, droom)
        s2 = self.NOISE_SD ** 2 / weight
        f = self.FORGET
        for i in range(4):
            self.eta[i] = f * self.eta[i] + x[i] * q_kw / s2
            for j in range(4):
                self.lam[i][j] = f * self.lam[i][j] + x[i] * x[j] / s2
        self.n = f * self.n + 1
        e = abs(before - q_kw)
        self.err = e if self.err is None else 0.95 * self.err + 0.05 * e
        return True

    def effective_outdoor(self, t_in: float, t_out: float, wind: float, sun: float) -> float:
        """Udetemperatur uden sol/vind der giver samme varmebehov (< ude = koldere, > ude = mildere)."""
        a = self.theta()[0]
        q = self.predict(t_in, t_out, wind, sun)
        return t_in - (q + self.gain()) / a

    def confidence(self) -> float:
        return round(self.n / (self.n + 100), 2)

    def dump(self) -> dict:
        return {"lam": self.lam, "eta": self.eta, "n": self.n, "err": self.err, "prior_a": self.prior[0], "day": self.day}

    def load(self, d: dict) -> None:
        try:
            lam, eta = d["lam"], d["eta"]
            if len(lam) == 4 and len(eta) == 4:
                self.lam, self.eta = [[float(v) for v in r] for r in lam], [float(v) for v in eta]
                self.n, self.err = float(d.get("n", 0)), d.get("err")
                self.day = d.get("day") or None
        except (KeyError, TypeError, ValueError):
            pass


# --------------------------------------------------------------------------
# Natlig læring på hele døgn
# --------------------------------------------------------------------------
DAY = 24
DAY_STEP = 3                              # et vindue starter hver 3. time
DAY_PRIOR = (0.30, 0.004, 1.0, None, 0.3)  # som DemandLearner + gratis varme [kW]; varmekapaciteten gives med
DAY_SD = (0.10, 0.004, 1.0, None, 0.7)
DAY_LIMITS = ((0.05, 1.5), (0.0, 0.05), (0.0, 6.0), (0.5, 60.0), (0.0, 3.0))
DAY_NOISE = 0.5                           # kW på et døgnmiddel
MIN_TESTS = 3                             # usete døgn, der skal være målt på, før metoden kan tages i brug


def _day_window(by: dict[int, dict], i0: int) -> tuple[list[float], float] | None:
    """(forklarende middelværdier, målt middelvarme) for 24 sammenhængende timer fra ``i0``."""
    w = [by.get(i0 + k) for k in range(DAY)]
    if any(r is None for r in w):
        return None
    dt = [max(r["t"] - r["to"], 0.0) for r in w]
    x = [sum(dt) / DAY, sum(d * r["w"] for d, r in zip(dt, w)) / DAY, -sum(r["s"] for r in w) / DAY,
         (w[-1]["t"] - w[0]["t"]) / (DAY - 1), -1.0]
    return x, sum(r["qr"] for r in w) / DAY


def _fit_windows(wins: list[tuple[list[float], float]], cap: float) -> list[float]:
    prior = [cap if v is None else v for v in DAY_PRIOR]
    sd = [0.5 * cap if v is None else v for v in DAY_SD]
    n, s2 = len(prior), DAY_NOISE ** 2 * DAY / DAY_STEP        # vinduerne overlapper: et døgn tæller som én måling
    m = [[1 / sd[i] ** 2 if i == j else 0.0 for j in range(n)] for i in range(n)]
    e = [prior[i] / sd[i] ** 2 for i in range(n)]
    for x, y in wins:
        for i in range(n):
            e[i] += x[i] * y / s2
            for j in range(n):
                m[i][j] += x[i] * x[j] / s2
    th = _solve(m, e) or prior
    return [min(max(v, lo), hi) for v, (lo, hi) in zip(th, DAY_LIMITS)]


def fit_days(rows: list[dict], cap: float, max_days: int = 40) -> dict | None:
    """Lær husets varmebehov af hele døgn, og mål det på døgn, modellen ikke har set.

    Over et døgn udlignes pumpens start og stop, som ellers fylder det meste af fejlen time for time.
    For hvert afsluttet døgn tilpasses modellen kun på tiden før det og forudsiger så døgnets varme.
    Læringen time for time (``DemandLearner``) får samme prøve, og ``use`` er sand, når hele døgn rammer mindst lige så godt.
    """
    by = {r["i"]: r for r in rows if None not in (r.get("qr"), r.get("t"), r.get("to"), r.get("w"), r.get("s"))}
    if len(by) < DAY * (MIN_TESTS + 3):
        return None
    last = max(by)
    first = max(min(by), last - max_days * DAY)
    wins = [(i, w) for i in range(first, last - DAY + 2, DAY_STEP) if (w := _day_window(by, i))]
    tests, new, old = 0, 0.0, 0.0
    hourly, seen = DemandLearner(), first
    for start in range(first + (last + 1 - first) % DAY, last - DAY + 2, DAY):
        for i in range(seen, start):
            if (r := by.get(i)) is not None:
                p = by.get(i - 1)
                hourly.observe(r["qr"], r["t"], r["to"], r["w"], r["s"], r["t"] - p["t"] if p else 0.0)
        seen = start
        before = [w for i, w in wins if i + DAY <= start]
        day = _day_window(by, start)
        if not day or len(before) < 2 * DAY // DAY_STEP:
            continue
        x, y = day
        new += abs(max(sum(t * v for t, v in zip(_fit_windows(before, cap), x)), 0.0) - y)
        old += abs(max(sum(t * v for t, v in zip(hourly.hourly_theta(), x)), 0.0) - y)
        tests += 1
    if tests < MIN_TESTS:
        return None
    th = _fit_windows([w for _i, w in wins], cap)
    return {"theta": [round(v, 5) for v in th[:4]], "gain": round(th[4], 3), "days": tests,
            "err": round(new / tests, 2), "err_hourly": round(old / tests, 2), "use": new <= old}


# --------------------------------------------------------------------------
# Varmtvandsbeholder: afkøling, opvarmningshastighed og el pr. grad
# --------------------------------------------------------------------------
class TankLearner:
    """Lærer beholderens egenskaber af følerens minuttal (kun målinger, ingen indstillinger).

    * afkøling:   ``k`` [1/h] i ``dT/dt = −k·(T − T_rum)`` målt i hvile (ingen opvarmning, ingen tapning);
                  ``loss(T)`` giver K/h ved temperaturen T.
    * hastighed:  opvarmning [K/h] over afkølingen, mens kompressoren varmer vand.
    * el pr. K:   kWh el pr. grad beholderen stiger (inkl. at holde tabet), mens der varmes.
    Alle tre trækkes mod de indstillede værdier (a priori) og ud af dem efterhånden som data kommer.
    """
    T_ROOM = 18.0
    FORGET = 0.995          # pr. målt time
    PRIOR_H = 12.0          # timers a priori-vægt (hvile) / 1,5 time (opvarmning)
    MAX_RATE = 2.5          # K/h: hurtigere fald i hvile er tapning, ikke tab

    def __init__(self) -> None:
        self.idle = [0.0, 0.0]      # Σ(−ΔT) · , Σ(dt·(T−T_rum))  (til k)
        self.heat = [0.0, 0.0, 0.0, 0.0]   # Σ ΔT, Σ dt[h], Σ el[kWh], Σ k·(T−Troom)·dt (tab under opvarmning)
        self.n_idle = 0.0
        self.n_heat = 0.0
        self._prev: tuple[float, float] | None = None   # (ts, T)
        self._anchor: list[float] | None = None         # [ts, T, Σ(T−T_rum)·h] ved start af hvilevindue
        self.cyc = {"el": [0.0] * 5, "dur": [0.0] * 5}   # pr. opvarmning: Σ1, ΣΔT, ΣΔT², Σy, ΣΔT·y (med glemsel)
        self.n_cyc = 0.0
        self._cur: list[float] | None = None            # igangværende opvarmning [T0, Tmax, timer, kWh]

    WINDOW_S = 2700         # hvilemåling over mindst 45 min (følerens opløsning er 0,5 K)

    def observe(self, ts: float, temp: float | None, heating: bool, power_kw: float | None, draw: bool = False) -> None:
        prev = self._prev
        if prev is not None and temp is not None and 0 <= ts - prev[0] < 20:
            # Koordinatoren opdaterer ved hver tilstandsændring (flere gange i minuttet). For tætte
            # kald springes over, så igangværende opvarmning og hvilemåling ikke nulstilles.
            if heating and self._cur is not None:
                self._cur[1] = max(self._cur[1], temp)
            return
        self._prev = (ts, temp) if temp is not None else None
        if prev is None or temp is None:
            self._anchor = None
            self._cur = None
            return
        dt = ts - prev[0]
        if not 20 <= dt <= 900:
            self._anchor = None
            self._cur = None
            return
        h = dt / 3600
        d = temp - prev[1]
        f = self.FORGET ** h
        self.idle = [v * f for v in self.idle]
        self.heat = [v * f for v in self.heat]
        self.n_idle *= f
        self.n_heat *= f
        tm = (temp + prev[1]) / 2 - self.T_ROOM
        if heating:
            self._anchor = None
            if self._cur is None:
                self._cur = [prev[1], temp, 0.0, 0.0]
            self._cur[1] = max(self._cur[1], temp)
            self._cur[2] += h
            self._cur[3] += (power_kw or 0.0) * h
            self.heat[0] += d
            self.heat[1] += h
            self.heat[2] += (power_kw or 0.0) * h
            self.heat[3] += tm * h
            self.n_heat += h
            return
        self._end_cycle()
        if draw or temp < self.T_ROOM + 10:
            self._anchor = None
            return
        if self._anchor is None:
            self._anchor = [prev[0], prev[1], 0.0]
        self._anchor[2] += tm * h
        t0, T0, tmh = self._anchor
        if ts - t0 >= self.WINDOW_S:
            hh = (ts - t0) / 3600
            drop = T0 - temp
            if -0.6 <= drop and drop / hh <= self.MAX_RATE:    # hurtigere fald = tapning, stigning = støj/varme udefra
                self.idle[0] += max(drop, 0.0)
                self.idle[1] += tmh
                self.n_idle += hh
            self._anchor = None

    def k(self, prior_loss: float, t_ref: float = 48.0) -> float:
        """Afkølingskoefficient [1/h]; a priori = indstillet afkøling [K/h] ved ``t_ref``, vægtet som PRIOR_H timer."""
        span = max(t_ref - self.T_ROOM, 5.0)
        return (self.idle[0] + self.PRIOR_H * prior_loss) / (self.idle[1] + self.PRIOR_H * span)

    def loss(self, prior_loss: float, t: float = 48.0, t_ref: float = 48.0) -> float:
        """K/h ved temperaturen ``t``."""
        return min(max(self.k(prior_loss, t_ref) * max(t - self.T_ROOM, 0.0), 0.05), 2.0)

    CYC_FORGET = 0.97       # pr. opvarmning
    CYC_LAMBDA = 3.0        # ridge mod a priori-hældning (≈ 3 opvarmninger)
    DT_REF = 8.0            # typisk opvarmning [K] til at omregne til hastighed og kWh/K

    def _end_cycle(self) -> None:
        c, self._cur = self._cur, None
        if not c:
            return
        dT, dur = c[1] - c[0], c[2] * 60
        if dur < 10 or dT < 2 or c[3] <= 0:
            return                              # for kort/lille til at sige noget (fx cirkulation, afrimning)
        self.n_cyc = self.n_cyc * self.CYC_FORGET + 1
        for key, y in (("el", c[3]), ("dur", dur)):
            a = self.cyc[key]
            a[:] = [v * self.CYC_FORGET for v in a]
            a[0] += 1
            a[1] += dT
            a[2] += dT * dT
            a[3] += y
            a[4] += dT * y

    def _line(self, key: str, prior_b: float) -> tuple[float, float]:
        """y = a + b·ΔT; ridge på b mod a priori (a mod 0)."""
        w, sx, sxx, sy, sxy = self.cyc[key]
        lam = self.CYC_LAMBDA
        det = (w + 0.5) * (sxx + lam) - sx * sx
        if det <= 1e-9:
            return 0.0, prior_b
        b = ((w + 0.5) * (sxy + lam * prior_b) - sx * sy) / det
        return (sy - b * sx) / (w + 0.5), b

    def charge(self, d_t: float, prior_rate: float, prior_loss: float, prior_kwh: float) -> tuple[float, float]:
        """Forventet (minutter, kWh el) for at hæve beholderen ``d_t`` K. A priori: ``prior_rate``, ``prior_kwh``."""
        a_e, b_e = self._line("el", prior_kwh)
        a_d, b_d = self._line("dur", 60.0 / max(prior_rate - prior_loss, 1.0))
        return max(a_d + b_d * d_t, 3.0), max(a_e + b_e * d_t, 0.0)

    def rate(self, prior_rate: float, prior_loss: float) -> float:
        """Opvarmningshastighed [K/h] for en typisk opvarmning (inkl. opstart), til ``water_plan``."""
        minutes, _ = self.charge(self.DT_REF, prior_rate, prior_loss, 0.0)
        return min(max(self.DT_REF / (minutes / 60.0), 2.0), 30.0)

    def kwh_per_k(self, prior: float, prior_rate: float = 8.5, prior_loss: float = 0.4) -> float:
        """kWh el pr. K for en typisk opvarmning (inkl. opstart)."""
        _, kwh = self.charge(self.DT_REF, prior_rate, prior_loss, prior)
        return min(max(kwh / self.DT_REF, 0.1), 2.0)

    def confidence(self) -> float:
        return round(min(self.n_idle / (self.n_idle + self.PRIOR_H), self.n_cyc / (self.n_cyc + 3.0)), 2)

    def dump(self) -> dict:
        return {"idle": self.idle, "heat": self.heat, "ni": self.n_idle, "nh": self.n_heat,
                "cyc": self.cyc, "nc": self.n_cyc}

    def load(self, d: dict) -> None:
        try:
            idle, heat = [float(v) for v in d["idle"]], [float(v) for v in d["heat"]]
            if len(idle) == 2 and len(heat) == 4:
                self.idle, self.heat = idle, heat
                self.n_idle, self.n_heat = float(d.get("ni", 0)), float(d.get("nh", 0))
                cyc = d.get("cyc") or {}
                if all(len(cyc.get(k, [])) == 5 for k in ("el", "dur")):
                    self.cyc = {k: [float(v) for v in cyc[k]] for k in ("el", "dur")}
                    self.n_cyc = float(d.get("nc", 0))
        except (KeyError, TypeError, ValueError):
            pass


# --------------------------------------------------------------------------
# Elprisens døgnprofil (til timer uden kendt pris)
# --------------------------------------------------------------------------
class PriceProfile:
    """Lært døgnform på elprisen: afvigelse fra dagsgennemsnittet pr. klokketime, hverdag og weekend hver for sig.

    Børsprisen er kun kendt til midnat (før kl. ~13) eller til næste midnat (efter). Planlæggeren har brug for et
    forventet prisforløb efter det kendte, ellers ender den med at tømme huset lige før en pris, den ikke kender.
    ``predict`` returnerer niveau + profil, trukket mod niveauet jo længere frem (profilen er kun en middelform).
    """
    ALPHA = 0.12        # glemsel pr. ny dag (≈ 8 dages hukommelse)
    TRUST = 0.7         # andel af profilen der bruges (resten er "ved ikke")

    def __init__(self) -> None:
        self.prof = {"wd": [0.0] * 24, "we": [0.0] * 24}
        self.n = {"wd": 0, "we": 0}
        self.last: str | None = None

    def observe(self, slots_by_day: dict) -> None:
        """``slots_by_day``: {date: [(hour, price), ...]}. Kun hele dage (24 timer) tæller, hver dag kun én gang."""
        for day in sorted(slots_by_day):
            if self.last is not None and day.isoformat() <= self.last:
                continue
            by_h: dict[int, list[float]] = {}
            for h, pr in slots_by_day[day]:
                by_h.setdefault(h, []).append(pr)
            if len(by_h) < 24:
                continue
            hm = [sum(by_h[h]) / len(by_h[h]) for h in range(24)]
            avg = sum(hm) / 24
            k = "we" if day.weekday() >= 5 else "wd"
            w = 1.0 if self.n[k] == 0 else self.ALPHA
            self.prof[k] = [(1 - w) * o + w * (v - avg) for o, v in zip(self.prof[k], hm)]
            self.n[k] += 1
            self.last = day.isoformat()

    def predict(self, day, hour: int, level: float, ahead_h: float) -> float:
        """Forventet pris ``ahead_h`` timer efter sidste kendte time."""
        k = "we" if day.weekday() >= 5 else "wd"
        if self.n[k] == 0:
            return level
        conf = self.TRUST * self.n[k] / (self.n[k] + 2) * (0.5 ** (ahead_h / 36))
        return level + conf * self.prof[k][hour]

    def dump(self) -> dict:
        return {"prof": self.prof, "n": self.n, "last": self.last}

    def load(self, d: dict) -> None:
        try:
            prof = {k: [float(v) for v in d["prof"][k]] for k in ("wd", "we")}
            if all(len(v) == 24 for v in prof.values()):
                self.prof = prof
                self.n = {k: int(d["n"][k]) for k in ("wd", "we")}
                self.last = d.get("last")
        except (KeyError, TypeError, ValueError):
            pass


# --------------------------------------------------------------------------
# Timemiddelværdier
# --------------------------------------------------------------------------
class HourAccumulator:
    """Tidsvægtet middel pr. kalendertime. ``add`` returnerer en afsluttet time (dict) ved timeskift.

    Hver værdi skal selv være målt i mindst 40 min af timen; ellers udelades den, så et udfald på én
    føler ikke giver et timemiddel af få minutter.
    """
    MIN_S = 2400

    def __init__(self) -> None:
        self.hour: str | None = None
        self.sums: dict[str, float] = {}
        self.wsum: dict[str, float] = {}
        self.dur = 0.0

    def add(self, hour_key: str, dt_s: float, values: dict[str, float | None]) -> dict | None:
        done = None
        if self.hour is not None and hour_key != self.hour:
            done = self.finish()
        self.hour = hour_key
        if 0 < dt_s <= 600:
            self.dur += dt_s
            for k, v in values.items():
                if v is not None:
                    self.sums[k] = self.sums.get(k, 0.0) + v * dt_s
                    self.wsum[k] = self.wsum.get(k, 0.0) + dt_s
        return done

    def finish(self) -> dict | None:
        out = None
        if self.dur >= self.MIN_S:
            out = {k: self.sums[k] / self.wsum[k] for k in self.sums if self.wsum[k] >= self.MIN_S}
            out["coverage"] = min(self.dur / 3600, 1.0)
        self.sums, self.wsum, self.dur = {}, {}, 0.0
        return out
