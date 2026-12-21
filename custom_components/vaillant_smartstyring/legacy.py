"""Import fra det gamle YAML/hjælper-setup (input_number.vp_… osv.) ved første start."""
from __future__ import annotations

from datetime import datetime
from typing import Callable

from .const import LOCAL_SELECTS, NUMBERS, SWITCHES, TEXTS, TIMES

# gamle navne der hedder noget andet nu
RENAMED = {"netabonnement_dinel": "netabonnement"}


def _f(v: str | None) -> float | None:
    try:
        return float(v)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def _dt(v: str | None, parse: Callable[[str], datetime | None]) -> datetime | None:
    if not v or v in ("unknown", "unavailable") or v.startswith(("1970", "2000")):
        return None
    try:
        return parse(v)
    except ValueError:
        return None


def collect(get: Callable[[str], str | None], parse: Callable[[str], datetime | None]) -> dict:
    """Læs gamle hjælpere via ``get(entity_id) -> state``. Returnerer kun det der findes og er gyldigt."""
    out: dict = {"p": {}, "sw": {}, "times": {}, "sel": {}, "texts": {}, "state": {}}
    for key, _n, lo, hi, _s, _u, _d in NUMBERS:
        old = next((o for o, n in RENAMED.items() if n == key), key)
        v = _f(get(f"input_number.vp_{old}"))
        if v is None:
            v = _f(get(f"input_number.vp_{key}"))
        if v is not None and lo <= v <= hi:
            out["p"][key] = v
    for key, _n, _d in SWITCHES:
        v = get(f"input_boolean.vp_{key}")
        if v in ("on", "off"):
            out["sw"][key] = v == "on"
    for key, _n, _d in TIMES:
        v = get(f"input_datetime.vp_{key}")
        if v and len(v) == 8 and v[2] == ":" and v[5] == ":":
            out["times"][key] = v
    for key, _n, opts, _d in LOCAL_SELECTS:
        v = get(f"input_select.vp_{key}")
        if v in opts:
            out["sel"][key] = v
    for t in TEXTS:
        v = get(f"input_text.vp_{t[0]}")
        if v not in (None, "unknown", "unavailable"):
            out["texts"][t[0]] = v

    st = out["state"]
    for new, old in (("leg_last", "legionella_sidst"), ("leg_attempt", "legionella_sidste_forsoeg"),
                     ("last_charged", "vand_sidst_opladet"), ("curve_at", "kurve_sidst_aendret"),
                     ("scop_start_ts", "scop_start")):
        if (d := _dt(get(f"input_datetime.vp_{old}"), parse)) is not None:
            st[new] = d
    if (c := _f(get("input_number.vp_kurve_sidste_vaerdi"))) is not None:
        st["curve_last"] = c
    sc = {k: _f(get(f"input_number.vp_scop_start_{o}")) for k, o in
          (("yh", "varme_rum"), ("eh", "el_rum"), ("yw", "varme_vand"), ("ew", "el_vand"))}
    if all(v is not None for v in sc.values()):
        st["scop_start"] = sc
    card: dict[int, float] = {}
    for part in (get("input_text.vp_pumpe_flow_kort") or "").split(","):
        a, _, b = part.partition(":")
        if (x := _f(a)) is not None and (y := _f(b)) is not None:
            card[int(x)] = y
    if card:
        st["pump_card"] = card
    return out


def adapt_nibe(got: dict, get: Callable[[str], str | None], p: dict) -> None:
    """Det gamle NIBE-setup regnede rummet i varmeforskydning (trin). Omregn til °C omkring dagbasis.

    ``input_number.vp_rum_dag_basis`` (trin) bliver basisforskydningen; nat, tillæg/fradrag og veto
    omregnes med 'K pr. trin'. SCOP-start kommer fra NIBEs 10-års tællere (varme/el).
    """
    k = got["p"].get("k_pr_trin", p.get("k_pr_trin", 0.4))
    base = got["p"].get("rum_dag_basis", p.get("rum_dag_basis", 21))
    half = lambda v: round(v * 2) / 2  # noqa: E731
    day = _f(get("input_number.vp_rum_dag_basis"))
    night = _f(get("input_number.vp_rum_nat_basis"))
    for key in ("rum_dag_basis", "rum_nat_basis"):
        got["p"].pop(key, None)          # trin, ikke °C
    if day is not None and -10 <= day <= 10:
        got["p"]["basis_forskydning"] = float(round(day))
        if night is not None and -10 <= night <= 10:
            got["p"]["rum_nat_basis"] = min(max(half(base + (night - day) * k), 10), 24)
        if (v := _f(get("input_number.vp_veto_forskydning"))) is not None:
            got["p"]["veto_temp"] = min(max(half(base + (v - day) * k), 5), 30)
    for key in ("rum_billig_tillaeg", "rum_dyr_fradrag", "forvarm_rumtillaeg"):
        v = _f(get(f"input_number.vp_{key}"))
        if v is not None:
            got["p"][key] = min(max(half(v * k), 0), 3 if key != "forvarm_rumtillaeg" else 2)
    yh, eh = _f(get("input_number.vp_scop_start_varme")), _f(get("input_number.vp_scop_start_el"))
    if yh is not None and eh is not None and eh > 0:
        got["state"]["scop_start"] = {"yh": yh - eh, "eh": eh, "yw": 0.0, "ew": 0.0}
