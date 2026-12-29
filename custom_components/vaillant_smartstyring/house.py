"""Husmodel med to tidskonstanter (2R2C) og automatisk tilpasning til målt rumtemperatur. Ren Python.

Tilstanden er afvigelsen fra basis-temperaturen: ``xa`` for rumluften (hurtig, lille kapacitet) og ``xm`` for
huset/gulv/radiatorer (langsom, stor kapacitet). Varmen ``Q`` tilføres massen og når luften via koblingen ``h``:

    ca · dxa/dt = h·(xm − xa) − a·xa
    cm · dxm/dt = (Q − behov) − h·(xm − xa)

Det forklarer forsinkelsen fra at VRC700 hæver fremløbet til rummet mærker det, som en enkelt tidskonstant ikke kan.
Ved ``Q = behov`` er begge afvigelser 0. Modellen tages kun i brug, når den måler sig tydeligt bedre end en enkelt
kapacitet på husets egne timedata (``fit``); ellers bruges den enkle model.
"""
from __future__ import annotations

from math import isfinite

SUB = 8                      # delskridt pr. time (stabilitet ved lille ca og stor h)
CA_GRID = (0.8, 1.5, 3.0, 5.0)           # kWh/K
H_GRID = (0.5, 1.0, 2.0, 4.0)            # kW/K
CM_SCALE = (0.5, 1.0, 2.0)               # gange den lærte/indstillede kapacitet
MIN_WINDOWS = 20
MIN_GAIN = 0.15                           # 2-knude skal reducere kvadratfejlen med mindst 15 %
WINDOW = 8                                # timer pr. vindue
STRIDE = 4


def matrices(ca: float, cm: float, h: float, a: float, dt: float = 1.0, sub: int = SUB):
    """Diskret model for ét tidsskridt: x⁺ = Φ·x + Γ·u,  x = (xa, xm), u = Q − behov [kW]."""
    d = dt / sub
    p00, p01 = 1 - d * (h + a) / ca, d * h / ca
    p10, p11 = d * h / cm, 1 - d * h / cm
    g0, g1 = 0.0, d / cm
    f00, f01, f10, f11, c0, c1 = 1.0, 0.0, 0.0, 1.0, 0.0, 0.0
    for _ in range(sub):
        f00, f01, f10, f11 = (p00 * f00 + p01 * f10, p00 * f01 + p01 * f11,
                              p10 * f00 + p11 * f10, p10 * f01 + p11 * f11)
        c0, c1 = p00 * c0 + p01 * c1 + g0, p10 * c0 + p11 * c1 + g1
    return (f00, f01, f10, f11), (c0, c1)


def simulate(phi, gam, xa: float, xm: float, us: list[float]) -> list[float]:
    f00, f01, f10, f11 = phi
    g0, g1 = gam
    out = []
    for u in us:
        xa, xm = f00 * xa + f01 * xm + g0 * u, f10 * xa + f11 * xm + g1 * u
        out.append(xa)
    return out


def _runs(rows: list[dict], length: int, stride: int) -> list[list[dict]]:
    """Sammenhængende timer (længde+1) med både varmetal og rumtemperatur."""
    ok = {r["i"]: r for r in rows if r.get("q") is not None and r.get("x") is not None and r.get("need") is not None}
    out = []
    for i0 in sorted(ok):
        if (i0 // stride) * stride != i0 and i0 - 1 in ok:
            continue
        seq = [ok.get(i0 + k) for k in range(length + 1)]
        if any(s is None for s in seq):
            continue
        out.append(seq)
    return out


def windows(rows: list[dict], length: int = WINDOW, stride: int = STRIDE) -> list[tuple[list[float], list[float]]]:
    """(målt xa [længde+1], u [længde]) af perioder uden udluftning."""
    return [([s["x"] for s in seq], [r["q"] - r["need"] for r in seq[:-1]])
            for seq in _runs(rows, length, stride) if not any(s.get("air") for s in seq)]


def _sse(wins, step) -> float:
    s = 0.0
    for xs, us in wins:
        pred = step(xs[0], us)
        s += sum((p - m) ** 2 for p, m in zip(pred, xs[1:]))
    return s


def fit(rows: list[dict], a: float, cap: float) -> dict | None:
    """Tilpas (ca, h, cm) og sammenlign med enkelt-kapacitet. Returnerer {two, ca, h, cm, gain, windows}."""
    wins = windows(rows)
    if len(wins) < MIN_WINDOWS:
        return None
    err1 = float("inf")          # bedste enkelt-kapacitet
    for sc in CM_SCALE:
        c = max(cap * sc, 0.5)

        def one(x0, us, c=c):
            x, o = x0, []
            for u in us:
                x = x + (u - a * x) / c
                o.append(x)
            return o
        err1 = min(err1, _sse(wins, one))
    best2 = (float("inf"), None)
    for ca in CA_GRID:
        for h in H_GRID:
            for sc in CM_SCALE:
                cm = max(cap * sc, 1.0)
                phi, gam = matrices(ca, cm, h, a)
                e = _sse(wins, lambda x0, us: simulate(phi, gam, x0, x0, us))
                if e < best2[0]:
                    best2 = (e, (ca, h, cm))
    gain = 1 - best2[0] / err1 if err1 > 0 else 0.0
    ca, h, cm = best2[1]
    return {"two": gain >= MIN_GAIN, "ca": ca, "h": h, "cm": round(cm, 2), "gain": round(gain, 3), "windows": len(wins)}


# --------------------------------------------------------------------------
# Varmekapacitet og VRC700's respons, målt over halve døgn
# --------------------------------------------------------------------------
SPAN = 12                 # timer pr. måling: lang nok til at føleropløsning og træghed ikke dominerer
MIN_SPANS = 8             # færre målinger: brug forhåndsskønnet
CAP_SPAN, CAP_STRIDE = 24, 12   # varmekapacitet: hele døgn, et nyt hver 12. time
CAP_MIN = 5               # færre perioder: brug indstillingen
GAIN_PRIOR = 0.55         # kW varme pr. K højere rummål (målt på anlægget nov-dec 2026: 0,49-0,65)
GAIN_PRIOR_SD = 0.15
GAIN_LIMITS = (0.2, 1.2)


def _blend(info: float, est: float, var: float, prior: float, sd: float) -> float:
    """Bayesiansk vægtet middel af målingen (information ``info``/``var``) og forhåndsskønnet."""
    w = info / max(var, 1e-9)
    w0 = 1 / sd ** 2
    return (w * est + w0 * prior) / (w + w0)


def _detrend(v: list[float]) -> list[float]:
    """Afvigelsen fra den bedste rette linje."""
    n, mk, mv = len(v), (len(v) - 1) / 2, sum(v) / len(v)
    b = sum((k - mk) * (y - mv) for k, y in enumerate(v)) / sum((k - mk) ** 2 for k in range(n))
    return [y - mv - b * (k - mk) for k, y in enumerate(v)]


def fit_capacity(rows: list[dict], a: float, prior: float) -> tuple[float, int]:
    """(varmekapacitet kWh/K, antal perioder): hvor meget temperaturen svinger, når der lagres og hentes varme.

    I hver periode på ``CAP_SPAN`` timer sammenlignes rummets temperatur med den ophobede varme over behovet, begge
    uden deres rette linje. Et varmebehov, der rammer jævnt skævt hele døgnet, bliver til en ret linje og tæller
    derfor ikke med; ellers ville det ligne et for lille varmelager. Skønnet trækkes mod ``prior`` (indstillingen),
    efter hvor enige perioderne er, og holdes inden for 0,5-3 gange den.
    Timer med udluftning (``air``) klippes ud: varmen gik ud ad vinduet og kom ikke fra lageret. Resten af
    døgnet bruges stadig, ellers ville daglig udluftning stoppe læringen.
    """
    pts = []
    for seq in _runs(rows, CAP_SPAN, CAP_STRIDE):
        xs, s = [0.0], [0.0]
        for r, after in zip(seq, seq[1:]):
            air = r.get("air") or after.get("air")
            xs.append(xs[-1] + (0.0 if air else after["x"] - r["x"]))
            s.append(s[-1] + (0.0 if air else r["q"] - r["need"] - a * r["x"]))
        dx, ds = _detrend(xs), _detrend(s)
        pts.append((sum(x * x for x in dx), sum(x * y for x, y in zip(dx, ds))))
    n = len(pts)
    sxx = sum(p[0] for p in pts)
    if n < CAP_MIN or sxx < 1e-3:
        return prior, n
    est = sum(p[1] for p in pts) / sxx
    # perioderne overlapper; få perioder må ikke se sikre ud, blot fordi de tilfældigt er enige
    eff = n * CAP_STRIDE / CAP_SPAN
    var = sum((xy - est * xx) ** 2 for xx, xy in pts) / sxx ** 2 * n / eff + (0.5 * prior) ** 2 / eff
    c = _blend(1.0, est, var, prior, 0.5 * prior)
    return min(max(c, 0.5 * prior), 3 * prior), n


def fit_gain(rows: list[dict], prior: float = GAIN_PRIOR) -> tuple[float, int]:
    """(kW varme pr. K rummål, antal målinger) ud fra middelvarme ~ konstant + udetemperatur + rummål.

    Rækkerne skal have ``sp`` (rummålet VRC700 kørte efter) og ``to`` (udetemperatur).
    """
    blocks: dict[int, list[dict]] = {}
    for r in rows:
        v = [r.get(k) for k in ("q", "sp", "to")]
        if all(x is not None and isfinite(x) for x in v):
            blocks.setdefault(r["i"] // SPAN, []).append(r)
    pts = [tuple(sum(r[k] for r in b) / len(b) for k in ("q", "sp", "to"))
           for b in blocks.values() if len(b) >= SPAN * 2 // 3]
    if len(pts) < MIN_SPANS:
        return prior, len(pts)
    n = len(pts)
    mq, ms, mt = (sum(p[i] for p in pts) / n for i in range(3))
    d = [(q - mq, s - ms, t - mt) for q, s, t in pts]
    stt = sum(t * t for _q, _s, t in d) + 1e-9
    kq, ks = sum(q * t for q, _s, t in d) / stt, sum(s * t for _q, s, t in d) / stt
    res = [(q - kq * t, s - ks * t) for q, s, t in d]            # udetemperaturens andel fjernet
    sss = sum(s * s for _q, s in res)
    if sss < 0.5:                                                # rummålet har næsten ikke været ændret
        return prior, n
    est = sum(q * s for q, s in res) / sss
    var = sum((q - est * s) ** 2 for q, s in res) / max(n - 3, 1)
    g = _blend(sss, est, max(var, 0.04), prior, GAIN_PRIOR_SD)
    return min(max(g, GAIN_LIMITS[0]), GAIN_LIMITS[1]), n
