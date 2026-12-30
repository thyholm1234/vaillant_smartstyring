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


# --------------------------------------------------------------------------
# Radiatorer: hvad vandet, de får, gør ved husets temperatur
# --------------------------------------------------------------------------
RAD_EXP = 1.3                             # varmen vokser med (vand − rum)^1,3 (normal for radiatorer, EN 442)
RAD_SPAN, RAD_STRIDE = 6, 2               # timer pr. måling, og timer mellem dem
RAD_MIN = 30                              # færre målinger (ca. 3 døgn): profilen bruges ikke


def water_push(water: float, room: float) -> float:
    """Hvor hårdt vandet trækker: (vand − rum)^1,3."""
    return max(water - room, 0.0) ** RAD_EXP


def _two(rows: list[tuple[float, float, float]]) -> tuple[float, float, float, float]:
    """Mindste kvadrater y = a·u − b·v af (y, u, v): (a, b, typisk fejl, usikkerhed på a)."""
    uu, vv, uv = (sum(r[i] * r[j] for r in rows) for i, j in ((1, 1), (2, 2), (1, 2)))
    yu, yv = sum(r[0] * r[1] for r in rows), sum(r[0] * r[2] for r in rows)
    det = uu * vv - uv * uv
    if det <= 1e-9 * uu * vv or uu <= 0:
        return 0.0, 0.0, float("inf"), float("inf")
    a, b = (yu * vv - yv * uv) / det, (yu * uv - yv * uu) / det
    s2 = sum((y - a * u + b * v) ** 2 for y, u, v in rows) / max(len(rows) - 2, 1)
    return a, b, s2 ** 0.5, (s2 * vv / det) ** 0.5


def fit_radiators(rows: list[dict], prior: float) -> dict | None:
    """Radiatorernes styrke og husets varmelager, lært af vandet ind i radiatorerne og rummets ændring.

        rummets ændring pr. time = A · (vand − rum)^1,3 − B · (inde − ude)

    Vandet måles efter beholderen, så pumpens start og stop forstyrrer ikke, som de gør i pumpens egen varme.
    Over hele perioden er radiatorernes varme lig pumpens: det giver ``k`` [kW/K^1,3], og varmelageret er k / A.
    ``use`` er sand, når vandet forklarer rummets ændring mindst lige så godt som pumpens varme.
    ``rows`` skal have ``rad`` (timens middel af ``water_push``, 0 når radiatorpumpen står), ``t``, ``to`` og ``q``.
    """
    ok = {r["i"]: r for r in rows if None not in (r.get("rad"), r.get("t"), r.get("to"), r.get("q"))}
    water, pump, lift = [], [], []
    for i0 in sorted(ok):
        seq = [ok.get(i0 + k) for k in range(RAD_SPAN + 1)]
        if i0 % RAD_STRIDE or any(s is None or s.get("air") for s in seq):
            continue
        run = seq[:-1]
        push, q, t = (sum(r[k] for r in run) / RAD_SPAN for k in ("rad", "q", "t"))
        dt = (seq[-1]["t"] - seq[0]["t"]) / RAD_SPAN
        loss = sum(r["t"] - r["to"] for r in run) / RAD_SPAN
        water.append((dt, push, loss))
        pump.append((dt, q, loss))
        hot = [(r["q"], r["ft"]) for r in run if r.get("ft") is not None and r["q"] > 0]
        if hot and all(r["rad"] > 0 for r in run):
            w = sum(h[0] for h in hot)
            lift.append((w, sum(h[0] * h[1] for h in hot) / w - t - push ** (1 / RAD_EXP)))
    n, total = len(water), sum(r["rad"] for r in ok.values())
    if n < RAD_MIN or total <= 0:
        return None
    k = sum(r["q"] for r in ok.values()) / total
    a, b, err, sd = _two(water)
    err_pump = _two(pump)[2]
    if a <= 0 or b <= 0 or k <= 0:
        return {"use": False, "n": n, "k": round(k, 4)}
    cap = k / a
    var = (cap * sd / a) ** 2 * RAD_SPAN / RAD_STRIDE          # målingerne overlapper
    cap = min(max(_blend(1.0, cap, var, prior, 0.5 * prior), 0.5 * prior), 3 * prior)
    up = sum(w * v for w, v in lift) / sum(w for w, _v in lift) if lift else 0.0
    return {"use": err <= err_pump, "n": n, "k": round(k, 4), "cap": round(cap, 2), "loss": round(k / a * b, 3),
            "lift": round(min(max(up, 0.0), 10.0), 1), "err": round(err, 4), "err_pump": round(err_pump, 4)}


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
