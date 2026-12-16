"""Kurve-rådgiver: er varmekurven højere end huset behøver? Ren Python.

Fremløbstemperaturen er den stærkeste enkeltfaktor for varmepumpens ydelse (HeatpumpMonitor.org; ca. 24 % af
3.995 pumper i en undersøgelse fra 2025 havde fejlindstillet kurve). Rådgiveren beregner det *mindste* fremløb
radiatorerne skal bruge for at afgive husets varmebehov ved hver udetemperatur, og sammenligner med den
indstillede kurve:

    Q(T)  = a · (T_inde − T_ude)                       husets varmetab (lært, ``DemandLearner``)
    Q/Q_d = radiatoreffekt ift. dimensionerende effekt, Q_d = a · (T_inde − T_dim)
    T_middel = T_inde + (T_middel_dim − T_inde) · (Q/Q_d)^(1/n)    radiator-eksponent n ≈ 1,3 (EN 442)
    T_fremløb = T_middel + spredning/2 + margin        spredning (fremløb−retur) ∝ Q

Besparelsen er elbesparelsen ved at sænke fremløbet til kravet, regnet med den lærte COP-model, over en typisk
dansk fyringssæson (``DK_HOURS``: gns. timer pr. år i 2 K-bin, Open-Meteo 2015-25, midtjysk punkt).
Rådgiveren foreslår kun at *sænke*, og kun hvis kravet er under kurven.
"""
from __future__ import annotations

from typing import Callable

N_RADIATOR = 1.3
DESIGN_OUT = -12.0
DESIGN_SPREAD = 5.0
MARGIN = 1.0
# Gennemsnitligt antal timer pr. år i 2 K-bin (centrum), kun < 16 °C. Open-Meteo 2015-2025, midtjysk punkt.
DK_HOURS = {-10: 3, -8: 10, -6: 31, -4: 96, -2: 234, 0: 500, 2: 679, 4: 959, 6: 914, 8: 923, 10: 780,
            12: 866, 14: 821}


def required_flow(t_out: float, t_in: float, a: float, design_flow: float, *, design_out: float = DESIGN_OUT,
                  spread: float = DESIGN_SPREAD, n: float = N_RADIATOR, margin: float = MARGIN) -> float:
    """Mindste fremløb [°C] der afgiver husets varmebehov ved udetemperaturen ``t_out``."""
    q = a * max(t_in - t_out, 0.0)
    qd = a * (t_in - design_out)
    r = min(max(q / qd, 0.02), 1.3) if qd > 0 else 0.02
    t_mid_d = design_flow - spread / 2
    t_mid = t_in + max(t_mid_d - t_in, 1.0) * r ** (1 / n)
    return t_mid + spread * r / 2 + margin


def advise(*, a: float, t_in: float, design_flow: float, curve: Callable[[float], float],
           cop: Callable[[float, float], float], price: float, fmin: float, fmax: float,
           balance: float) -> dict | None:
    """Sammenlign kurven med kravet. ``curve(t_out)`` → fremløb, ``cop(t_out, flow)`` → COP, ``price`` kr/kWh el."""
    if a <= 0 or design_flow <= t_in:
        return None
    heat = el_now = el_req = 0.0
    gap_w = 0.0
    for t, hours in DK_HOURS.items():
        q = a * max(t_in - t, 0.0) * hours          # kWh varme i binnet
        if q <= 0:
            continue
        cur = min(max(curve(t), 20.0), 60.0)
        req = min(required_flow(t, t_in, a, design_flow), cur)    # kun sænkning
        el_now += q / cop(t, cur)
        el_req += q / cop(t, req)
        gap_w += q * (cur - req)
        heat += q
    if heat <= 0:
        return None
    saved = el_now - el_req
    rec_max = round(required_flow(DESIGN_OUT, t_in, a, design_flow))
    rec_min = round(required_flow(balance, t_in, a, design_flow))
    return {"overskud_k": round(gap_w / heat, 1), "besparelse_kwh": round(saved), "besparelse_kr": round(saved * price),
            "besparelse_pct": round(100 * saved / el_now, 1) if el_now > 0 else None,
            "anbefalet_fmax": max(min(rec_max, round(fmax)), 20), "anbefalet_fmin": max(min(rec_min, round(fmin)), 20),
            "varmebehov_aar_kwh": round(heat)}
