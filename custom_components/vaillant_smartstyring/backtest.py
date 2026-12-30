"""Efterbetragtning ("backtest"): hvad kunne rumvarmen have kostet, og hvad blev opnået? Ren Python.

For et døgn med timeposter ``{q, need, cop, price}`` (q = faktisk rumvarme kWh, need = varme der skulle
til for at holde basistemperaturen, cop = forventet COP den time, price = kr/kWh el) beregnes
varmen pr. kWh ens for tre scenarier, alle med samme COP-model så kun *timingen* tæller:

* ``base``   – varme præcis når huset har brug for den (ingen flytning)
* ``actual`` – det der faktisk skete (efter styringens flytning)
* ``ideal``  – bedste flytning med fuld forudsigelse af dagen (planlæggerens loft)

Alle tre skaleres til døgnets samlede behov, så manglende/ekstra varme (model- og målefejl)
ikke forveksles med besparelse.
"""
from __future__ import annotations

from . import plan as P


def day_backtest(rows: list[dict], *, cap: float, a: float, qmax: float, lo: float, hi: float,
                 comfort: float = 0.4, kwh_pen: float = 0.0, load_slope: float = P.LOAD_SLOPE,
                 rc: dict | None = None, act: P.Actuator | None = None) -> dict | None:
    """``rc`` = {ca, h, cm} (se ``house.py``): det ideelle loft regnes da med 2-knude-modellen som planlæggeren bruger.

    ``act``: loftet er da det, der kan nås ved at flytte VRC700's rummål, ikke en frit valgt varme.
    """
    rows = [r for r in rows if None not in (r.get("q"), r.get("need"), r.get("cop"), r.get("price"))]
    need = sum(r["need"] for r in rows)
    q_act = sum(r["q"] for r in rows)
    if len(rows) < 20 or need < 2.0 or q_act < 1.0:
        return None
    c = [r["price"] / max(r["cop"], 1.0) for r in rows]

    def lf(q: float, need_h: float, out: float | None) -> float:                  # samme COP-fald ved høj ydelse som planen bruger
        return act.cop_factor(q, need_h, out) if act else P.load_factor(q, qmax, load_slope)

    base_cpk = sum(r["need"] * ci / lf(r["need"], r["need"], r.get("to")) for r, ci in zip(rows, c)) / need
    act_cpk = sum(r["q"] * ci / lf(r["q"], r["need"], r.get("to")) for r, ci in zip(rows, c)) / q_act
    hours = [P.PlanHour(r.get("start"), r["price"], r["cop"], r["need"], r.get("to")) for r in rows]
    drops = [r.get("drop") or 0.0 for r in rows]
    if rc:
        steps = P.plan_rc(hours, 0.0, 0.0, lo=lo, hi=hi, a=a, ca=rc["ca"], cm=rc["cm"], h=rc["h"], qmax=qmax,
                          comfort=comfort, kwh_pen=kwh_pen, load_slope=load_slope, act=act, drops=drops)
    else:
        steps = P.plan(hours, 0.0, lo=lo, hi=hi, cap=cap, a=a, qmax=qmax, comfort=comfort, kwh_pen=kwh_pen,
                       load_slope=load_slope, act=act, drops=drops)
    q_ideal = sum(s.q for s in steps)
    ideal_cpk = (sum(s.q * ci / lf(s.q, s.need, r.get("to")) for s, ci, r in zip(steps, c, rows)) / q_ideal) if q_ideal > 0.5 else base_cpk
    ideal_cpk = min(ideal_cpk, base_cpk)    # planen kan aldrig være dårligere end ingen flytning
    return {"need_kwh": round(need, 2), "base_kr": round(base_cpk * need, 3),
            "actual_kr": round(act_cpk * need, 3), "ideal_kr": round(ideal_cpk * need, 3)}


def summarize(days: list[dict]) -> dict:
    """Sum over døgn: opnået og mulig besparelse (kr), effektivitet og procent af varmeregningen."""
    d = [x for x in days if x]
    if not d:
        return {"days": 0, "achieved_kr": None, "potential_kr": None, "efficiency": None,
                "achieved_pct": None, "base_kr": None}
    base = sum(x["base_kr"] for x in d)
    ach = sum(x["base_kr"] - x["actual_kr"] for x in d)
    pot = sum(x["base_kr"] - x["ideal_kr"] for x in d)
    return {"days": len(d), "base_kr": round(base, 2), "achieved_kr": round(ach, 2),
            "potential_kr": round(pot, 2),
            "efficiency": round(100 * ach / pot) if pot > 0.05 else None,
            "achieved_pct": round(100 * ach / base, 1) if base > 0 else None}
