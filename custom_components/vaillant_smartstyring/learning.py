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

    def __init__(self) -> None:
        self.bins: dict[str, list[float]] = {}   # nøgle → [el, varme, modelvarme]
        self.glob: list[float] = [0.0, 0.0, 0.0]

    @classmethod
    def key(cls, t_out: float, t_flow: float) -> str:
        return f"{round(t_out / cls.BIN_T) * cls.BIN_T:g}|{round(t_flow / cls.BIN_F) * cls.BIN_F:g}"

    def observe(self, dt_s: float, el_kw: float | None, heat_kw: float | None, t_out: float | None,
                t_flow: float | None, model_cop: float) -> bool:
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
        return True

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
                "glob": [round(v, 4) for v in self.glob]}

    def load(self, d: dict) -> None:
        self.bins = {k: [float(x) for x in a] for k, a in (d.get("bins") or {}).items() if len(a) == 3}
        g = d.get("glob")
        if g and len(g) == 3:
            self.glob = [float(x) for x in g]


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


class DemandLearner:
    """Bayesiansk lineær regression på timemiddelværdier.

    Q [kW] = a·ΔT + b·vind·ΔT − c·sol + C·dT_rum/dt,  ΔT = max(T_inde − T_ude, 0)
        a  [kW/K]       husets varmetab (≈ 0,3)
        b  [kW/(m/s·K)] ekstra tab pr. m/s vind (utætheder)
        c  [kW]         solvarme ved fuld indstråling (vinduesareal)
        C  [kWh/K]      varmekapacitet (kun lærbar med rumføler, ellers a priori)
    """

    NAMES = ("a", "b", "c", "C")
    PRIOR = (0.30, 0.004, 1.0, 5.0)
    PRIOR_SD = (0.15, 0.004, 1.0, 5.0)
    LIMITS = ((0.05, 1.5), (0.0, 0.05), (0.0, 6.0), (0.0, 40.0))
    NOISE_SD = 0.7        # kW pr. timemåling
    FORGET = 0.998        # pr. time (halveringstid ≈ 14 dage)

    def __init__(self, prior_a: float | None = None) -> None:
        self.prior = list(self.PRIOR)
        if prior_a:
            self.prior[0] = min(max(prior_a, 0.1), 1.0)
        self.lam = [[0.0] * 4 for _ in range(4)]   # data-præcision (Σ x xᵀ / σ²)
        self.eta = [0.0] * 4                       # Σ x y / σ²
        self.n = 0.0
        self.err = None                            # glidende gns. absolut fejl [kW]

    @staticmethod
    def features(t_in: float, t_out: float, wind: float, sun: float, droom: float) -> list[float]:
        dt = max(t_in - t_out, 0.0)
        return [dt, wind * dt, -sun, droom]

    def theta(self) -> list[float]:
        L = [[(1 / self.PRIOR_SD[i] ** 2 if i == j else 0.0) + self.lam[i][j] for j in range(4)] for i in range(4)]
        e = [self.prior[i] / self.PRIOR_SD[i] ** 2 + self.eta[i] for i in range(4)]
        th = _solve(L, e) or list(self.prior)
        return [min(max(v, lo), hi) for v, (lo, hi) in zip(th, self.LIMITS)]

    def predict(self, t_in: float, t_out: float, wind: float, sun: float, droom: float = 0.0) -> float:
        x = self.features(t_in, t_out, wind, sun, droom)
        return max(sum(t * v for t, v in zip(self.theta(), x)), 0.0)

    def observe(self, q_kw: float, t_in: float, t_out: float, wind: float, sun: float, droom: float = 0.0,
                weight: float = 1.0) -> bool:
        """Én timemåling. Ignorerer perioder uden varmebehov (ellers bias fra afskåret Q ≥ 0)."""
        if t_in - t_out < 3 or q_kw < 0.2 or weight <= 0:
            return False
        before = self.predict(t_in, t_out, wind, sun, droom)
        x = self.features(t_in, t_out, wind, sun, droom)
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
        return t_in - q / a

    def confidence(self) -> float:
        return round(self.n / (self.n + 100), 2)

    def dump(self) -> dict:
        return {"lam": self.lam, "eta": self.eta, "n": self.n, "err": self.err, "prior_a": self.prior[0]}

    def load(self, d: dict) -> None:
        try:
            lam, eta = d["lam"], d["eta"]
            if len(lam) == 4 and len(eta) == 4:
                self.lam, self.eta = [[float(v) for v in r] for r in lam], [float(v) for v in eta]
                self.n, self.err = float(d.get("n", 0)), d.get("err")
        except (KeyError, TypeError, ValueError):
            pass


# --------------------------------------------------------------------------
# Timemiddelværdier
# --------------------------------------------------------------------------
class HourAccumulator:
    """Tidsvægtet middel pr. kalendertime. ``add`` returnerer en afsluttet time (dict) ved timeskift."""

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
        if self.dur >= 2400:   # mindst 40 min af timen målt
            out = {k: self.sums[k] / self.wsum[k] for k in self.sums if self.wsum[k] > 0}
            out["coverage"] = min(self.dur / 3600, 1.0)
        self.sums, self.wsum, self.dur = {}, {}, 0.0
        return out
