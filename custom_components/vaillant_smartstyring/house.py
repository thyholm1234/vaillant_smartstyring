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


def windows(rows: list[dict], length: int = WINDOW, stride: int = STRIDE) -> list[tuple[list[float], list[float]]]:
    """(målt xa [længde+1], u [længde]) af sammenhængende timer med både varmetal og rumtemperatur."""
    ok = {r["i"]: r for r in rows if r.get("q") is not None and r.get("x") is not None and r.get("need") is not None}
    out = []
    for i0 in sorted(ok):
        if (i0 // stride) * stride != i0 and i0 - 1 in ok:
            continue
        seq = [ok.get(i0 + k) for k in range(length + 1)]
        if any(s is None for s in seq):
            continue
        out.append(([s["x"] for s in seq], [seq[k]["q"] - seq[k]["need"] for k in range(length)]))
    return out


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
    best1 = (float("inf"), cap)
    for sc in CM_SCALE:
        c = max(cap * sc, 0.5)

        def one(x0, us, c=c):
            x, o = x0, []
            for u in us:
                x = x + (u - a * x) / c
                o.append(x)
            return o
        e = _sse(wins, one)
        if e < best1[0]:
            best1 = (e, c)
    best2 = (float("inf"), None)
    for ca in CA_GRID:
        for h in H_GRID:
            for sc in CM_SCALE:
                cm = max(cap * sc, 1.0)
                phi, gam = matrices(ca, cm, h, a)
                e = _sse(wins, lambda x0, us: simulate(phi, gam, x0, x0, us))
                if e < best2[0]:
                    best2 = (e, (ca, h, cm))
    gain = 1 - best2[0] / best1[0] if best1[0] > 0 else 0.0
    ca, h, cm = best2[1]
    return {"two": gain >= MIN_GAIN, "ca": ca, "h": h, "cm": round(cm, 2), "cap1": round(best1[1], 2),
            "gain": round(gain, 3), "windows": len(wins)}
