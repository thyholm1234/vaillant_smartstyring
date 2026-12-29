"""Afledte målinger (COP, SCOP, flow, pumpemodel …). Ren Python.

``x`` er rå ebusd-værdier (float | str | None) med korte nøgler, se coordinator.RAW.
"""
from __future__ import annotations

# Timer pr. 1 °C udetemperatur-bin for et dansk normalår (Open-Meteo 2014-2024, Midtjylland).
SCOP_BINS = {-12: 1, -11: 0, -10: 2, -9: 3, -8: 6, -7: 5, -6: 16, -5: 23, -4: 54, -3: 76, -2: 138, -1: 167,
             0: 276, 1: 317, 2: 400, 3: 383, 4: 529, 5: 449, 6: 533, 7: 420, 8: 480, 9: 365, 10: 452,
             11: 368, 12: 468, 13: 402, 14: 484, 15: 380}
# Anlægsspecifikke konstanter til SCOP-beregningen (kan ændres i en fork): rumtemp, ΔTm ved Q0, spredning, Q0 [kW]
SCOP_TR, SCOP_DTM0, SCOP_SPR0, SCOP_Q0 = 21.0, 15.9, 3.8, 3.62


def f(v, d=None):
    try:
        return float(v)
    except (TypeError, ValueError):
        return d


def r(v, n=2):
    return None if v is None else round(v, n)


def basic(x: dict, price: float | None, price_mean: float | None) -> dict:
    y, c = f(x.get("yield"), 0), f(x.get("power"), 0)
    out = {
        "varmeeffekt": round(y + c, 2),
        "cop": round((y + c) / c, 2) if c > 0.1 else 0,
        "kompressor": c > 0.2,
        "elomkostningsrate": round(c * (price or 0), 3),
        "referenceomkostningsrate": round(c * (price_mean or 0), 3),
    }
    out["maalt"] = f(x.get("yield")) is not None and f(x.get("power")) is not None   # False: 0 betyder "ukendt"
    out["varmeeffekt_rum"] = out["varmeeffekt"] if x.get("pumpstate") == "on" else 0
    return out


def pump_fit(card: dict[int, float]):
    """Lineær fit l/h = a + b·% over pumpekortet. Returnerer (a, b, n, fit)."""
    pts = sorted(card.items())
    n = len(pts)
    if n == 0:
        return 0.0, 0.0, 0, False
    sx = sum(p for p, _ in pts); sy = sum(q for _, q in pts)
    sxx = sum(p * p for p, _ in pts); sxy = sum(p * q for p, q in pts)
    lo, hi = pts[0][0], pts[-1][0]
    fit = n >= 2 and (hi - lo) >= 10
    if fit:
        b = (n * sxy - sx * sy) / (n * sxx - sx * sx)
        a = (sy - b * sx) / n
    else:
        lp, lf = pts[-1]
        b, a = (lf / lp if lp > 0 else 0.0), 0.0
    return a, b, n, fit


def pump_card_update(card: dict[int, float], pct: int, flow: float) -> dict[int, float]:
    old = card.get(pct)
    card = dict(card)
    card[pct] = flow if old is None else 0.85 * old + 0.15 * flow
    return {k: round(v) for k, v in sorted(card.items())}


def derived(x: dict, b: dict, m: dict, p: dict, ctx: dict) -> dict:
    """Alle øvrige målinger. ``m`` = tællere, ``ctx`` = tilstand (scop-start, kurve, pumpekort …)."""
    o: dict = {}
    flow, ret = f(x.get("flowtemp")), f(x.get("ret"))
    ude = f(x.get("outside"))
    yhc, yhw = f(x.get("yieldhc")), f(x.get("yieldhwc"))
    ehc, ehw = f(x.get("prhc")), f(x.get("prhwc"))
    tot = f(x.get("totalenergy"))
    q = b["varmeeffekt"]
    o["varmeproduktion_opvarmning"] = yhc
    o["varmeproduktion_vand"] = yhw
    o["varmeproduktion_total"] = yhc + yhw if None not in (yhc, yhw) else None
    o["varme_opvarmning"] = yhc + ehc if None not in (yhc, ehc) else None
    o["varme_vand"] = yhw + ehw if None not in (yhw, ehw) else None
    o["varme_total"] = yhc + yhw + tot if None not in (yhc, yhw, tot) else None
    o["temperaturloft"] = r(f(x.get("temp1")) - f(x.get("temp2")), 1) if None not in (f(x.get("temp1")), f(x.get("temp2"))) else None
    o["delta_t"] = r(flow - ret, 1) if None not in (flow, ret) else None
    o["vf1_afvigelse"] = r(f(x.get("flowtemp"), 0) - f(x.get("systemflow"), 0), 1)
    o["kappe_varmezone"] = r(f(x.get("flowtemp"), 0) if x.get("pumpstate") == "on" else f(x.get("systemflow"), 0), 1)
    o["loft_fremlob_ude"] = None
    u = ude if ude is not None else f(x.get("airinlet"))
    if flow is not None and u is not None:
        o["loft_fremlob_ude"] = r(flow - u, 1)
    cop = b["cop"]
    o["carnot"] = (round(cop / ((flow + 273.15) / (flow - u)) * 100, 1)
                   if b["kompressor"] and cop > 0 and flow is not None and u is not None and (flow - u) > 5 else None)

    # forventet COP
    air = f(x.get("airinlet"))
    t = flow if b["kompressor"] else f(x.get("hc1_desired"))
    if t is None or air is None:
        o["forventet_cop_ude"] = None
    else:
        carnot = (t + 273.15) / max(t - air, 5)
        o["forventet_cop_ude"] = round(4.1 * carnot / ((45 + 273.15) / (45 - 7)), 2)
    t2 = f(x.get("hc1_desired")) if not b["kompressor"] else flow
    if t2 is None:
        o["forventet_cop_typeskilt"] = None
    else:
        pts = [[35, 5.3], [45, 4.1], [55, 3.1], [65, 2.3]]
        t2 = min(max(t2, 35), 65)
        c = 5.3
        for i in range(3):
            if pts[i][0] <= t2 <= pts[i + 1][0]:
                c = pts[i][1] + (pts[i + 1][1] - pts[i][1]) * (t2 - pts[i][0]) / 10
        o["forventet_cop_typeskilt"] = round(c, 2)
    o["cop_vs_typeskilt"] = round(100 * cop / (o["forventet_cop_ude"] or 1)) if o["forventet_cop_ude"] is not None else round(100 * cop)

    # tællere
    el_d, el_m = m.get("el_i_dag", 0) or 0, m.get("el_maned", 0) or 0
    va_d, va_m = m.get("varme_i_dag", 0) or 0, m.get("varme_maned", 0) or 0
    om_d, om_m = m.get("omkostning_i_dag", 0) or 0, m.get("omkostning_maned", 0) or 0
    rf_d, rf_m = m.get("reference_i_dag", 0) or 0, m.get("reference_maned", 0) or 0
    o["cop_i_dag"] = round(va_d / el_d, 2) if el_d > 0.05 else None
    o["cop_maned"] = round(va_m / el_m, 2) if el_m > 0.5 else None
    o["besparelse_i_dag"] = round(rf_d - om_d, 2)
    o["besparelse_maned"] = round(rf_m - om_m, 2)
    o["betalt_elpris_i_dag"] = round(om_d / el_d, 3) if el_d > 0.05 else None
    o["varmepris_i_dag"] = round(om_d / va_d, 3) if va_d > 0.05 else None
    starts = f(x.get("starts"), 0)
    o["kwh_pr_start"] = round(f(x.get("totalenergy"), 0) / starts, 2) if starts > 0 else None
    o["timer_pr_start"] = round(f(x.get("comp_hours"), 0) / starts, 2) if starts > 0 else None

    # målt SCOP siden nulstilling
    s = ctx.get("scop_start") or {}
    d = {k: (a - s.get(k, 0) if a is not None else None) for k, a in
         (("yh", yhc), ("eh", ehc), ("yw", yhw), ("ew", ehw))}
    dyh, deh, dyw, dew = d["yh"], d["eh"], d["yw"], d["ew"]
    o["scop_livstid"] = (round((dyh + deh + dyw + dew) / (deh + dew), 2)
                         if None not in (dyh, deh, dyw, dew) and deh + dew > 0 else None)
    o["scop_livstid_rum"] = round((dyh + deh) / deh, 2) if None not in (dyh, deh) and deh > 0 else None
    o["scop_livstid_vand"] = round((dyw + dew) / dew, 2) if None not in (dyw, dew) and dew > 0 else None

    # varmetab
    cov = m.get("rumvarme_24t_cov") or 0
    rv24 = m.get("rumvarme_24t")
    ude24 = m.get("udetemp_24t")
    bal = p["balancetemperatur"]
    o["malt_rumvarme_pr_doegn"] = round(rv24 / cov, 1) if rv24 is not None and cov > 0 else None
    o["malt_varmetab_pr_grad"] = None
    if rv24 is not None and cov > 0 and ude24 is not None and bal - ude24 >= 3:   # tæt på balancepunktet siger tallet intet
        o["malt_varmetab_pr_grad"] = round((rv24 / (24 * cov)) * 1000 / (bal - ude24))

    # flow
    flow_ude = f(x.get("buildingflow"), 0)
    typ = ctx.get("flow_type", "")
    tgt = (q / (p["delta_t_maal"] * 1.163) * 1000) if typ.startswith("Efter") else p["flow_maal"]
    tgt = max(tgt, p["flow_minimum"])
    o["flow_maal_aktuelt"] = round(tgt, -1)
    o["flow_afvigelse"] = round(flow_ude - o["flow_maal_aktuelt"])
    o["dt_ved_flow_maal"] = round(q * 1000 / (1.163 * (o["flow_maal_aktuelt"] or 1)), 1)
    o["flow_fra_varme_dt"] = round(q * 1000 / (1.163 * (o["delta_t"] or 1)), -1)
    a, bb, n, fit = pump_fit(ctx.get("pump_card") or {})
    o["anbefalet_pumpe"] = int(round(min(max((o["flow_maal_aktuelt"] - a) / bb if bb > 0 else 100, 30), 100) / 5) * 5)
    o["flow_ved_konf_pumpe"] = round(a + bb * p["konf_pumpe_varme"], -1)
    o["pumpe_flow_model"] = (f"{n} punkter · " + (f"l/h = {a:.0f} + {bb:.1f} × %" if fit else f"proportional {bb:.1f} l/h pr. %"))

    # radiatorkreds flow målt (valgfri effektmåler)
    o["radiatorkreds_flow"] = radiator_flow(ctx.get("radiator_power"), ctx.get("radiator_on"), ctx.get("radiator_card"))

    # abonnement pr. dag
    md = p["netabonnement"] + p["elaftale_abonnement"]
    fo = ctx.get("abon_fordeling", "")
    andel = p["abonnement_fast_andel"] if fo.startswith("Fast") else (100 if fo.startswith("Hele") else 0)
    o["abonnement_pr_dag"] = round(md * 12 / 365 * andel / 100, 3)

    # kurvelog
    ks = ctx.get("kurve_sidst")
    o["dage_siden_kurve"] = round((ctx["now"] - ks).total_seconds() / 86400, 1) if ks else None

    ctx = {**ctx, "varmetab_wk": o["malt_varmetab_pr_grad"]}
    o.update(scop_calc(x, p, ctx))
    return o


def radiator_flow(power, on, card_text) -> float | None:
    if power is None and on is None:
        return None
    if on is False or (power is not None and 0 <= power < 1):
        return 0
    if power is None or power < 0:
        return None
    pts = []
    for it in (card_text or "").split(","):
        a = it.split(":")
        if len(a) == 2:
            try:
                pts.append((float(a[0]), float(a[1])))
            except ValueError:
                pass
    pts.sort()
    if len(pts) < 2:
        return None
    seg = 0
    for i in range(len(pts) - 1):
        if power >= pts[i][0]:
            seg = i
    (x0, y0), (x1, y1) = pts[seg], pts[seg + 1]
    return round(max(y0 + (power - x0) * (y1 - y0) / (x1 - x0), 0), -1)


def scop_calc(x: dict, p: dict, ctx: dict) -> dict:
    """Beregnet SCOP (bin-metoden, EN 14825-princip) for et dansk normalår."""
    ua = (ctx.get("varmetab_wk") or 302) / 1000
    tb = p["balancetemperatur"]
    eta, skala = p["scop_eta"], p["scop_radiatorskala"]
    fmin, fmax = f(x.get("hc1min"), 25), f(x.get("hc1max"), 55)
    sq = sum_e = 0.0
    for to, h in SCOP_BINS.items():
        if to >= tb:
            continue
        q = ua * (tb - to)
        rr = q / SCOP_Q0
        tf = min(fmax, max(fmin, SCOP_TR + SCOP_DTM0 / (skala ** (1 / 1.3)) * (rr ** (1 / 1.3)) + SCOP_SPR0 / 2 * rr))
        qmin = max(3.5, 5.4 * (1 + 0.025 * (to - 7)))
        cr = min(1, q / qmin)
        cyc = cr / (0.9 * cr + 0.1)
        dl = 0 if (to <= -10 or to >= 9) else (0.04 if -3 <= to <= 5 else (0.04 * (to + 10) / 7 if to < -3 else 0.04 * (9 - to) / 4))
        c = min(8, eta * (1 - dl) * cyc * (tf + 273.15) / max(tf - to, 8))
        sq += q * h
        sum_e += q / c * h
    out = {"scop_beregnet_rum": round(sq / sum_e, 2) if sum_e > 0 else None, "scop_beregnet_samlet": None}
    if sum_e > 0:
        aar = ctx.get("install_years")
        hwq = f(x.get("yieldhwc"), 0) + f(x.get("prhwc"), 0)
        hwe = f(x.get("prhwc"), 0)
        hwq_aar = hwq / aar if aar else 0
        hwcop = hwq / hwe if hwe > 0 else 2.9
        out["scop_beregnet_samlet"] = round((sq + hwq_aar) / (sum_e + hwq_aar / hwcop), 2)
    return out
