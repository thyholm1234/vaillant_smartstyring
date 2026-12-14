"""Tidsprogrammer til VRC700 (Z1Timer, HwcTimer, CcTimer, NoiseReductionTimer, TariffTimer)."""
from __future__ import annotations

import re

DAYS_EN = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
DAYS_DA = ["Mandag", "Tirsdag", "Onsdag", "Torsdag", "Fredag", "Lørdag", "Søndag"]
DAY_KEYS = ["mandag", "tirsdag", "onsdag", "torsdag", "fredag", "lordag", "sondag"]
DA_TO_EN = dict(zip(DAYS_DA, DAYS_EN))
PROGRAMS = {
    "Rum (Z1Timer)": "Z1Timer",
    "Varmt vand (HwcTimer)": "HwcTimer",
    "Støjreduktion (NoiseReductionTimer)": "NoiseReductionTimer",
}
SAVE_TO = ["Kun valgt dag", "Hverdage (man–fre)", "Weekend (lør–søn)", "Alle dage"]
_HM = re.compile(r"^\d{1,2}:\d{2}$")


def _mins(hm: str) -> int:
    h, m = hm.split(":")
    return int(h) * 60 + int(m)


def encode(periods: list[tuple[int, int]]) -> str | None:
    """[(fra_min, til_min)] → 'HH:MM;HH:MM;…' (3 perioder, '-:-' = tom). None hvis ugyldigt.

    Minutter rundes ned til 10 (VRC700-opløsning); til=0 betyder midnat (24:00).
    """
    s = sorted(((f // 10 * 10, (1440 if t // 10 * 10 == 0 else t // 10 * 10)) for f, t in periods))
    if len(s) > 3:
        return None
    prev, out = 0, []
    for f, t in s:
        if f >= 1440 or t > 1440 or t <= f or f < prev:
            return None
        prev = t
        out += [f"{f // 60:02d}:{f % 60:02d}", "-:-" if t == 1440 else f"{t // 60:02d}:{t % 60:02d}"]
    out += ["-:-", "-:-"] * (3 - len(s))
    return ";".join(out)


def parse_week_text(txt: str | None) -> list[tuple[int, int]] | None:
    """'06:00-16:00, 22:00-24:00' → perioder. Tomt = ingen perioder. None = syntaksfejl."""
    if txt in (None, "", "unknown", "unavailable"):
        return []
    t = txt.replace(" ", "").replace("–", "-").replace(".", ":")
    parts = [p for p in t.split(",") if p]
    if len(parts) > 3:
        return None
    out = []
    for p in parts:
        ft = p.split("-")
        if len(ft) != 2 or not _HM.match(ft[0]) or not _HM.match(ft[1]):
            return None
        out.append((_mins(ft[0]), _mins(ft[1])))
    return out


def format_periods(frm_to: list[tuple[str, str]]) -> str:
    """[('06:00','16:00'),…] → '06:00-16:00, …' (til '00:00'/ukendt = 24:00)."""
    o = []
    for f, t in frm_to:
        if _HM.match(f or ""):
            o.append(f"{f}-" + (t if _HM.match(t or "") and t != "00:00" else "24:00"))
    return ", ".join(o)


def target_days(save_to: str, day_en: str) -> list[str]:
    if save_to.startswith("Hverdage"):
        return DAYS_EN[:5]
    if save_to.startswith("Weekend"):
        return DAYS_EN[5:]
    if save_to.startswith("Alle"):
        return list(DAYS_EN)
    return [day_en]
