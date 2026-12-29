"""Ren logik for Vaillant smartstyring (ingen Home Assistant-afhængigheder): prisniveau, beskyttelse,
styringstilstand, måltemperaturer, varmtvandsplan, legionella og fravær."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from math import ceil, exp, log

LEVELS = ("billig", "forvarm", "normal", "dyr")


@dataclass(frozen=True)
class Slot:
    start: datetime
    end: datetime
    price: float


# --------------------------------------------------------------------------
# COP-model og varmepris
# --------------------------------------------------------------------------
# Kalibreret til typeskiltet: COP 4,1 ved A7/W45 (se derived.forventet_cop_ude).
COP_K = 4.1 / ((45 + 273.15) / (45 - 7))


def cop_at(t_out: float, t_flow: float) -> float:
    """Forventet COP ved udetemperatur ``t_out`` og fremløbstemperatur ``t_flow`` (Carnot × virkningsgrad).

    Afrimning koster op til ~4 % omkring 0-5 °C (samme model som SCOP-beregningen).
    """
    carnot = (t_flow + 273.15) / max(t_flow - t_out, 5)
    if -3 <= t_out <= 5:
        defrost = 0.04
    elif -10 < t_out < -3:
        defrost = 0.04 * (t_out + 10) / 7
    elif 5 < t_out < 9:
        defrost = 0.04 * (9 - t_out) / 4
    else:
        defrost = 0.0
    return min(8.0, max(1.0, COP_K * carnot * (1 - defrost)))


def flow_temp_for(t_out: float, fmin: float, fmax: float, balance: float, design: float = -12.0) -> float:
    """Fremløbstemperatur efter varmekurve: fmin ved balancetemperatur, fmax ved dimensionerende udetemp."""
    if balance <= design:
        return fmax
    frac = (balance - t_out) / (balance - design)
    return fmin + (fmax - fmin) * min(max(frac, 0.0), 1.0)


def temp_at(temps: list[tuple[datetime, float]], t: datetime) -> float | None:
    """Lineært interpoleret prognosetemperatur (klemt til yderpunkterne)."""
    if not temps:
        return None
    temps = sorted(temps, key=lambda x: x[0])
    if t <= temps[0][0]:
        return temps[0][1]
    for (t0, v0), (t1, v1) in zip(temps, temps[1:]):
        if t0 <= t <= t1:
            span = (t1 - t0).total_seconds()
            return v0 if span <= 0 else v0 + (v1 - v0) * (t - t0).total_seconds() / span
    return temps[-1][1]


def heat_adjust(slots: list[Slot], temps: list[tuple[datetime, float]], now: datetime,
                flow_fn, weight: float = 1.0, cop_fn=None) -> list[Slot]:
    """Omregn elpris til varmepris (pr. kWh varme, skaleret til gennemsnits-COP).

    ``flow_fn(t_out)`` giver fremløbstemperaturen ved udetemperaturen. En time med COP 4 og en
    med COP 3 til samme elpris har så 33 % forskel i pris. Priser ≤ 0 røres ikke (der er
    intet at vinde ved at "dividere" en negativ pris). ``weight`` 0..1 skalerer effekten.
    ``cop_fn(t_out, t_flow)`` kan erstatte typeskilts-modellen med den lærte COP.
    """
    if not slots or not temps or weight <= 0:
        return list(slots)
    cops = []
    for s in slots:
        t_out = temp_at(temps, s.start + (s.end - s.start) / 2)
        cops.append((cop_fn or cop_at)(t_out, flow_fn(t_out)))
    near = [c for s, c in zip(slots, cops) if abs((s.start - now).total_seconds()) <= 12 * 3600]
    pool = near or cops
    ref = sum(pool) / len(pool)
    return [Slot(s.start, s.end, s.price * (ref / c) ** weight if s.price > 0 else s.price)
            for s, c in zip(slots, cops)]


def price_now(slots: list[Slot], now: datetime) -> float | None:
    for s in slots:
        if s.start <= now < s.end:
            return s.price
    return None


# --------------------------------------------------------------------------
# Prisniveauer
# --------------------------------------------------------------------------
def _window(slots: list[Slot], now: datetime) -> tuple[list[Slot], int]:
    """Slots med start inden for ±12 t og indeks for det aktuelle."""
    w, cur = [], -1
    for s in sorted(slots, key=lambda x: x.start):
        if now - timedelta(hours=12) < s.start < now + timedelta(hours=12):
            if s.start <= now < s.end:
                cur = len(w)
            w.append(s)
    return w, cur


def _classify(prices: list[float], p: dict) -> list[str]:
    n = len(prices)
    out = []
    for x in prices:
        rank = sum(1 for y in prices if y < x) / n * 100
        if x <= p["pris_altid_billig"] or rank < p["billigste_andel"]:
            out.append("billig")
        elif x >= p["pris_altid_dyr"] or rank >= 100 - p["dyreste_andel"]:
            out.append("dyr")
        else:
            out.append("normal")
    return out


def _min_slots(p: dict) -> int:
    return int(ceil(p["min_varighed"] / 15))


def price_level(slots: list[Slot], now: datetime, p: dict) -> str:
    w, cur = _window(slots, now)
    if not w or cur < 0:
        return "normal"
    lv = _classify([s.price for s in w], p)
    c = lv[cur]
    a = b = cur
    for i in range(cur - 1, -1, -1):
        if lv[i] == c and a == i + 1:
            a = i
    for i in range(cur + 1, len(w)):
        if lv[i] == c and b == i - 1:
            b = i
    return c if (b - a + 1) >= _min_slots(p) else "normal"


def price_rank(slots: list[Slot], now: datetime, current: float | None) -> float | None:
    w, _ = _window(slots, now)
    if not w or current is None or current < 0:
        return None
    return round(sum(1 for s in w if s.price < current) / len(w) * 100)


def next_expensive(slots: list[Slot], now: datetime, p: dict) -> tuple[datetime, float] | None:
    """Start og snitpris for næste sammenhængende dyre periode (mindst min. varighed)."""
    w, cur = _window(slots, now)
    if cur < 0:
        return None
    lv = _classify([s.price for s in w], p)
    n = len(w)
    for i in range(cur + 1, n):
        if lv[i] == "dyr" and lv[i - 1] != "dyr":
            j = i
            while j + 1 < n and lv[j + 1] == "dyr":
                j += 1
            if j - i + 1 >= _min_slots(p):
                run = [s.price for s in w[i : j + 1]]
                return w[i].start, sum(run) / len(run)
    return None


def cheapest_block(slots: list[Slot], now: datetime, hours: float) -> datetime | None:
    k = max(int(hours * 4), 1)
    f = [s for s in sorted(slots, key=lambda x: x.start)
         if s.end > now and s.start < now + timedelta(hours=24)]
    best, bi = float("inf"), -1
    for i in range(0, len(f) - k + 1):
        if any(f[j + 1].start != f[j].end for j in range(i, i + k - 1)):
            continue  # blokken skal være sammenhængende
        a = sum(s.price for s in f[i : i + k]) / k
        if a < best:
            best, bi = a, i
    return f[bi].start if bi >= 0 else None


# --------------------------------------------------------------------------
# Beskyttelse og tilstand
# --------------------------------------------------------------------------
def protection(prev: str, *, ebus_ok: bool, price_ok: bool, energyintegral: float,
               outside: float | None, status: str, power: float, p: dict) -> str:
    ei_lim = p["bagud_graense"]
    bagud = energyintegral < (ei_lim / 2 if prev == "bagud" else ei_lim)
    ude_lim = p["boost_min_udetemp"]
    kulde = outside is not None and outside < (ude_lim + 1 if prev == "kulde" else ude_lim)
    el_lim = p["boost_max_el"]
    hoej = status.startswith("heat_") and power > (el_lim - 0.3 if prev == "hoej_last" else el_lim)
    if not ebus_ok or not price_ok:
        return "failsafe"
    if bagud:
        return "bagud"
    if kulde:
        return "kulde"
    if hoej:
        return "hoej_last"
    return "ok"


def wanted_state(*, level: str, prot: str, ude: bool, smart: bool, paused: bool,
                 outside: float | None, forecast_min: float | None,
                 next_dear: datetime | None, forvarm_ratio: float, now: datetime,
                 p: dict, price_forvarm: bool, weather_forvarm: bool) -> str:
    if ude:
        return "ude"
    if not smart:
        return "fra"
    if paused:
        return "pause"
    if prot == "failsafe":
        return "failsafe"
    m = "normal"
    if level == "normal" and price_forvarm and next_dear is not None \
            and next_dear > now and next_dear - now <= timedelta(hours=p["forvarm_timer_for_dyr_periode"]) \
            and forvarm_ratio >= p["forvarm_min_prisforhold"]:
        m = "forvarm"
    elif level == "normal" and weather_forvarm and outside is not None and forecast_min is not None \
            and (outside - forecast_min) >= p["vejr_fald"]:
        m = "forvarm"
    elif level in ("billig", "normal", "dyr"):
        m = level
    if m in ("billig", "forvarm") and prot != "ok":
        return "normal"
    if m == "dyr" and prot == "bagud":
        return "normal"
    return m


def effective_state(wanted: str, prev: str | None, age_s: float, hold_s: float, prot: str) -> str:
    beskyt = wanted == "normal" and prot != "ok"
    if wanted in ("unknown", "unavailable"):
        return "normal"
    if (wanted in LEVELS and prev in LEVELS and wanted != prev and not beskyt and age_s < hold_s):
        return prev
    return wanted


# --------------------------------------------------------------------------
# Måltemperaturer
# --------------------------------------------------------------------------
def _half(x: float) -> float:
    return round(x * 2) / 2


def room_target(state: str, base: float, room: float | None, p: dict) -> float:
    if state == "ude":
        t = min(p["ude_min_rumtemp"], base)          # fast fraværstemperatur (aldrig over basis)
    elif state == "billig" and (room is None or room < p["max_rumtemp"]):
        t = base + p["rum_billig_tillaeg"]
    elif state == "forvarm" and (room is None or room < p["max_rumtemp"]):
        t = base + p["forvarm_rumtillaeg"]
    elif state == "dyr" and (room is None or room > p["min_rumtemp"]):
        t = base - p["rum_dyr_fradrag"]
    else:
        t = base
    return _half(t)


def shifted_target(base: float, shift: float, room: float | None, p: dict) -> float:
    """Rummål til VRC700 = basis + planens forskydning.

    Målet er et håndtag på fremløbet, ikke den ønskede temperatur, og må derfor ligge uden for
    min/max rumtemp. Grænserne gælder den *målte* temperatur: under min sænkes der ikke, over max hæves der ikke.
    """
    if room is not None and room <= p["min_rumtemp"]:
        shift = max(shift, 0.0)
    if room is not None and room >= p["max_rumtemp"]:
        shift = min(shift, 0.0)
    return _half(base + shift)


CORR_BAND = 0.3                 # K: inden for dette røres korrektionen ikke
CORR_STEP = 0.5                 # K pr. trin (VRC700's opløsning)
CORR_WAIT = timedelta(hours=2)  # huset reagerer langsomt: højst ét trin pr. periode
CORR_LIMITS = (-4.0, 1.0)


def room_correction(corr: float, room: float, target: float, base: float) -> float:
    """Ny korrektion af rummålet til anlægget ud fra den målte rumtemperatur (lukket sløjfe).

    ``target`` er periodens rummål inkl. prisflytning. Mellem ``base`` og ``target`` er der ingen justering,
    så forvarmning ikke regnes som "for varmt" og en sænkning ikke som "for koldt".
    """
    if room > max(target, base) + CORR_BAND:
        corr -= CORR_STEP
    elif room < min(target, base) - CORR_BAND:
        corr += CORR_STEP
    return min(max(corr, CORR_LIMITS[0]), CORR_LIMITS[1])


class Airing:
    """Genkender en udluftning og holder temperaturen fra før, mens luften i huset bliver varm igen.

    Åbne vinduer køler luften hurtigt, men vægge og møbler er stadig varme, og en god del af faldet kommer af sig
    selv. Falder huset ``DROP`` under det seneste kvarters midterværdi (som en enkelt skæv måling ikke flytter),
    regnes der videre med den værdi i højst ``HOLD``. Kommer huset under ``floor``, bruges målingen straks.
    """
    DROP = 0.5                      # K; opvarmning og afkøling flytter huset højst ca. 0,1 K på et kvarter
    WINDOW = 15 * 60
    HOLD = 45 * 60
    REST = 60 * 60                  # efter en udluftning: så længe går der, før en ny kan begynde
    SPACING = 30                    # s mellem gemte målinger, så hyppige opdateringer ikke fylder kvarteret

    def __init__(self) -> None:
        self.samples: list[tuple[float, float]] = []
        self.held: float | None = None
        self.since = float("-inf")

    @property
    def active(self) -> bool:
        return self.held is not None

    def observe(self, ts: float, temp: float | None, floor: float) -> float | None:
        """Temperaturen, der skal styres efter."""
        if temp is None:
            self.held = None        # ingen måling: heller ingen gammel værdi
            self.samples = []
            return None
        if self.held is not None:
            if ts - self.since < self.HOLD and temp >= floor and temp < self.held - 0.1:
                return self.held
            self.held, self.samples = None, []
        self.samples = [s for s in self.samples if ts - s[0] <= self.WINDOW]
        if self.samples and self.samples[-1][0] - self.samples[0][0] >= self.WINDOW / 3 \
                and ts - self.since >= self.HOLD + self.REST and temp >= floor:
            mid = sorted(t for _ts, t in self.samples)[len(self.samples) // 2]
            if mid - temp >= self.DROP:
                self.held, self.since = mid, ts
                return mid
        if not self.samples or ts - self.samples[-1][0] >= self.SPACING:
            self.samples.append((ts, temp))
        return temp


BIAS_HOURS = 24.0               # midlingstid for planens fejl
BIAS_TRIGGER = 0.6              # K rummål: lidt over ét trin, så korrektionen ikke pendler


def correct_by_plan(corr: float, bias: float, k_per_error: float) -> tuple[float, float]:
    """(ny korrektion, resterende fejl) når planen flytter målet.

    ``bias`` er middel af (målt − planlagt temperatur) pr. time, ``k_per_error`` = kapacitet / kW pr. K:
    det rummål, der ville fjerne fejlen. Bliver huset ved med at blive varmere end planlagt, giver anlægget
    for meget varme ved det mål; korrektionen sænkes. Forvarmning og sænkning efter planen tæller ikke som fejl.
    """
    k = bias * k_per_error
    if abs(k) < BIAS_TRIGGER:
        return corr, bias
    new = min(max(corr - (CORR_STEP if k > 0 else -CORR_STEP), CORR_LIMITS[0]), CORR_LIMITS[1])
    return new, bias + (new - corr) / k_per_error


def ramp_factor(days_active: float, confidence: float, ramp_days: float) -> float:
    """Indkøring: hvor stor en del af de ønskede afvigelser fra basis der bruges (0,25..1).

    Starter med en fjerdedel og når fuld styrke efter ``ramp_days`` dages styring, eller før,
    når varmebehovsmodellen er sikker (tillid 0,75). ``ramp_days`` = 0 slår indkøring fra.
    """
    if ramp_days <= 0:
        return 1.0
    prog = max(min(1.0, max(days_active, 0.0) / ramp_days), min(1.0, max(confidence, 0.0) / 0.75))
    return round(0.25 + 0.75 * prog, 2)


def soften(target: float, base: float, factor: float, step: float, nearest: bool = False) -> float:
    """Skalér afvigelsen fra basis og afrund til ``step`` (mod basis, eller til nærmeste trin).

    Planens trin er 1 K. Rundes 0,92 K mod basis, bliver det til 0,5 K, og halvdelen af planen går tabt.
    """
    d = (target - base) * factor
    n = int(abs(d) / step + (0.5 if nearest else 1e-9))
    return base + (n * step if d >= 0 else -n * step)


def recover_to_base(state: str, target: float, base: float, prev: float | None) -> float | None:
    """Ved normal eller billig pris springes rummet straks op til basis (normal måltemp).

    Bruges efter fravær, pause eller en dyr periode, hvor den skrevne værdi ligger under basis:
    i stedet for at kravle 0,5 K pr. 30 min sættes den med det samme til ``min(target, base)``.
    Returnerer den nye startværdi, eller ``None`` når den almindelige dæmpning skal bruges.
    Tillæg over basis (fx billig +1) og alle sænkninger dæmpes stadig.
    """
    if state not in ("normal", "billig") or prev is None:
        return None
    floor = min(target, base)
    return floor if prev < floor else None


def limit_step(target: float, prev: float | None, last_change: datetime | None, now: datetime,
               max_k: float, every: timedelta) -> float:
    """Flyt højst ``max_k`` pr. ``every`` fra forrige værdi (små ændringer løbende)."""
    if prev is None or target == prev:
        return target if prev is None else prev
    if last_change is not None and now - last_change < every:
        return prev
    return prev + max(-max_k, min(max_k, target - prev))


def water_target(state: str, plan_on: bool, locked_until: datetime | None,
                 locked_target: float, now: datetime, p: dict) -> int:
    b = p["varmt_vand_basis"]
    plan = plan_on and state in LEVELS
    if state == "ude":
        # brugsvandet er slukket under fravær (HwcOpMode off); målet røres kun ved opladning før hjemkomst
        t = locked_target if (locked_until and locked_until > now) else b
    elif plan:
        t = locked_target if (locked_until and locked_until > now) else p["vand_hold_temp"]
    elif state in ("billig", "forvarm"):
        t = b + p["vand_billig_tillaeg"]
    elif state == "dyr":
        t = b - p["vand_dyr_fradrag"]
    else:
        t = b
    return int(ceil(min(max(t, 35), 65)))


def reason(state: str, wanted: str, prot: str, *, pause_until, energyintegral, outside,
           power, room, left_min: int, p: dict) -> str:
    txt = {
        "fra": "Smart prisstyring er slukket – VRC700 røres ikke",
        "pause": f"Pauset til {pause_until}",
        "ude": "Fravær – fraværstemperatur, brugsvand slukket",
        "billig": "Billig strøm – lagrer varme",
        "dyr": "Dyr strøm – sparer",
        "forvarm": "Forvarmer før dyr periode eller kulde",
        "normal": "Normal pris – basisværdier",
        "failsafe": "Fejlsikring – mangler eBUS- eller prisdata, basisværdier bruges",
    }
    btxt = {
        "bagud": f"varmepumpen er bagud ({energyintegral:g} °min) – ingen sænkning eller ekstra varme",
        "kulde": f"for koldt til ekstra varme ({(outside or 0):.1f} °C)",
        "hoej_last": f"kompressoren kører hårdt ({power:g} kW) – ingen ekstra varme",
    }
    out = txt.get(state, state)
    if state in LEVELS and prot in btxt:
        out += " · " + btxt[prot]
    if wanted != state and wanted in LEVELS:
        out += f" · skifter til {wanted} om {max(left_min, 1)} min (minimumstid)"
    if state == "dyr" and room is not None and room <= p["min_rumtemp"]:
        out += " (rum under min – rum sænkes ikke)"
    if state in ("billig", "forvarm") and room is not None and room >= p["max_rumtemp"]:
        out += " (rum over max – rum hæves ikke)"
    return out


# --------------------------------------------------------------------------
# Varmt vand – plan efter frister
# --------------------------------------------------------------------------
@dataclass(frozen=True)
class WaterBlock:
    deadline: int
    start: int
    end: int
    target: float
    cost: float
    status: str  # plan | ok | nu | udskudt

    def encode(self) -> str:
        return f"{self.deadline}|{self.start}|{self.end}|{self.target:g}|{self.cost:g}|{self.status}"


def water_plan(slots: list[Slot], now: datetime, storage_temp: float,
               deadlines: list[tuple[int, int, float]], p: dict) -> list[WaterBlock]:
    """deadlines: [(time h, min, krævet temp)]. Billigste samlede plan efter pris, vejr/COP og beholderens lærte tab."""
    nowts = now.timestamp()
    q = _price_queue(slots, nowts)
    dl = []
    for hh, mm, tk in deadlines:
        for off in (0, 1, 2):
            D = (now.replace(hour=hh, minute=mm, second=0, microsecond=0) + timedelta(days=off)).timestamp()
            if nowts < D <= nowts + 30 * 3600:
                dl.append((D, tk))
    if not q or not dl:
        return _plan_deadlines(q, nowts, storage_temp, dl, p)
    return _optimal_charges(q, nowts, storage_temp, dl, p, dear_slots(slots, p))


def dear_slots(slots: list[Slot], p: dict) -> set[float]:
    """Starttider for dyre kvarterer: klart over gennemsnittet af døgnet omkring dem (±12 t).

    Dyrt er 15 % over snittet, eller blandt de ``dyreste_andel`` % og mindst 5 % over snittet."""
    ts = [(s.start.timestamp(), s.price) for s in slots]
    top = 100 - p.get("dyreste_andel", 25)
    out = set()
    for t, x in ts:
        near = [y for u, y in ts if abs(u - t) < 12 * 3600]
        mean = sum(near) / len(near)
        over = x - mean
        rank = sum(1 for y in near if y < x) / len(near) * 100
        if over > 0.15 * abs(mean) or (rank >= top and over > 0.05 * abs(mean)):
            out.add(t)
    return out


def _price_queue(slots: list[Slot], nowts: float) -> list[tuple[float, float]]:
    seen, q = set(), []
    for s in sorted(slots, key=lambda x: x.start):
        t0 = s.start.timestamp()
        if t0 not in seen and s.end.timestamp() > nowts:
            seen.add(t0)
            q.append((t0, s.price))
    return q


def water_plan_until(slots: list[Slot], now: datetime, storage_temp: float, deadline: datetime,
                     required: float, p: dict) -> list[WaterBlock]:
    """Én opvarmning til ``required`` °C senest ``deadline`` (fx hjemkomst), i billigste kvarterer.

    Tom liste, så længe fristen ligger længere ude end søgevinduet (+1 t): så er der intet at planlægge endnu.
    ``vand_max_temp`` hæves om nødvendigt, så fx legionella kan nås.
    """
    nowts, D = now.timestamp(), deadline.timestamp()
    if D <= nowts or D - nowts > (p["vand_soegevindue"] + 1) * 3600:
        return []
    pw = {**p, "vand_max_temp": max(p["vand_max_temp"], required + 3)}
    return _plan_deadlines(_price_queue(slots, nowts), nowts, storage_temp, [(D, required)], pw)


def water_lift(hysteresis: float) -> float:
    """Mindste løft (K) af beholderen, der får anlægget til at lade: hysteresen + ét målertrin (0,5 K)."""
    return hysteresis + 0.5 if hysteresis > 0 else 0.0


_charge_table: dict = {}      # senest beregnede tabel (se _optimal_charges)


def _optimal_charges(q: list[tuple[float, float]], nowts: float, storage_temp: float,
                     dl: list[tuple[float, float]], p: dict, dear: set[float]) -> list[WaterBlock]:
    """Billigste samlede plan for beholderen frem til sidste frist (dynamisk programmering pr. kvarter).

    Prisen er elpris / forventet COP ved timens udetemperatur (se ``heat_adjust``); dertil kommer, at COP falder
    ca. 2 % pr. K beholderen bliver varmere, at en varm beholder taber mere, og at anlægget kun lader ved et løft
    over ladehysteresen. Derfor kan det betale sig at lade højt i en billig time og lade temperaturen falde mod
    fristen. Fristerne er bløde: at mangle 1 K koster som at lave 2 K til døgnets gennemsnitspris, og under
    ``vand_hold_temp`` koster hver K pr. time en kvart K. Dyre kvarterer (``dear``) bruges aldrig.
    """
    rate, kwhk = p["vand_opvarmning"], p["vand_kwh_pr_k"]
    hold, Tmax = p["vand_hold_temp"], int(p["vand_max_temp"])
    lift = max(water_lift(p.get("vand_ladehysterese", 0)), 1.0)
    t0 = nowts // 900 * 900
    price = {t // 900 * 900: x for t, x in q}
    N = int((max(D for D, _ in dl) - t0) // 900) + 1
    due: dict[int, float] = {}
    for D, Treq in dl:
        k = max(int((D - t0) // 900), 1)
        due[k] = max(due.get(k, 0), Treq)
    mean = max(sum(abs(x) for x in price.values()) / len(price), 0.01)
    room, ref = 20.0, p["varmt_vand_basis"] + 2           # tabet er lært omkring basis + 2 °C

    def cool(T: float) -> float:
        return T - p["vand_afkoling"] / 4 * max(T - room, 0) / (ref - room)

    def short(k: int, T: float) -> float:
        """Straf ved kvarter k: mangler til en frist og koldt vand."""
        return mean * (2 * max(due.get(k, 0) - T, 0) + 0.06 * max(hold - T, 0))

    def charge(i: int, T: float, target: int) -> tuple[int, float] | None:
        """(kvarterer, pris) for at lade fra T til target fra kvarter i; None hvis det er umuligt eller dyrt."""
        n = max(int(ceil((target - T) / rate * 4)), 1)
        if i + n > N or free[i] < n:
            return None
        avg = (cum[i + n] - cum[i]) / n
        c = avg * (target - T) * (1 + 0.02 * ((target + T) / 2 - 45)) + mean      # + en kompressorstart
        for j in range(1, n + 1):
            t = T + (target - T) * j / n
            if t < hold or i + j in due:
                c += short(i + j, t)
        return n, c

    # løbende prissum, og hvor mange kvarterer i træk der må lades fra hvert kvarter
    cum, free = [0.0], [0] * (N + 1)
    for i in range(N):
        cum.append(cum[-1] + price.get(t0 + i * 900, 0.0))
    for i in range(N - 1, -1, -1):
        t = t0 + i * 900
        free[i] = free[i + 1] + 1 if t in price and t not in dear else 0

    G0, GN = 15, 2 * (75 - 15) + 1               # ½ K-gitter, 15-75 °C

    def value(i: int, T: float) -> float:
        x = min(max((T - G0) * 2, 0), GN - 1)
        g = min(int(x), GN - 2)
        return V[i][g] + (V[i][g + 1] - V[i][g]) * (x - g)

    def best(i: int, T: float) -> tuple[float, int, int]:
        """(samlet pris, mål, kvarterer) for det bedste valg i kvarter i; mål 0 = vent."""
        Tn = cool(T)
        out = (short(i + 1, Tn) + value(i + 1, Tn), 0, 1)
        if free[i]:
            for target in range(int(ceil(T + lift)), Tmax + 1):
                r = charge(i, T, target)
                if r and r[1] + value(i + r[0], target) < out[0] - 1e-9:
                    out = (r[1] + value(i + r[0], target), target, r[0])
        return out

    # tabellen afhænger ikke af beholderen lige nu: genbrug den, til kvarter, priser eller indstillinger skifter
    key = (t0, N, rate, lift, hold, Tmax, ref, p["vand_afkoling"], tuple(sorted(due.items())),
           tuple(sorted((t, round(x, 3), t in dear) for t, x in price.items())))
    if _charge_table.get("key") == key:
        V = _charge_table["V"]
    else:
        V = [[0.0] * GN for _ in range(N + 1)]
        for i in range(N - 1, -1, -1):
            V[i] = [best(i, G0 + g / 2)[0] for g in range(GN)]
        _charge_table.update(key=key, V=V)

    # spil planen igennem fra beholderens faktiske temperatur
    blocks, temps, i, T = [], {}, 0, storage_temp
    while i < N:
        _, target, n = best(i, T)
        if target:
            ts = [t0 + (i + j) * 900 for j in range(n)]
            cost = sum(price[t] for t in ts) / n * (target - T) * kwhk
            blocks.append((i, max(ts[0], nowts), ts[-1] + 900, target, round(cost, 2)))
            temps.update({i + j: T + (target - T) * j / n for j in range(1, n + 1)})
            T = float(target)
        else:
            T = cool(T)
            temps[i + 1] = T
        i += n
    out, prev = [], -1
    for D, Treq in sorted(dl):
        k = max(int((D - t0) // 900), 1)
        mine = [x for x in blocks if prev <= x[0] < k]
        for _, s0, e, target, cost in mine:
            out.append(WaterBlock(int(D), int(s0), int(e), target, cost, "nu" if s0 <= nowts else "plan"))
        if not mine:
            out.append(WaterBlock(int(D), 0, 0, Treq, 0, "ok" if temps.get(k, T) >= Treq - 0.5 else "udskudt"))
        prev = k
    return out


def _plan_deadlines(q: list[tuple[float, float]], nowts: float, storage_temp: float,
                    dl: list[tuple[float, float]], p: dict) -> list[WaterBlock]:
    loss, rate, kwhk = p["vand_afkoling"], p["vand_opvarmning"], p["vand_kwh_pr_k"]
    W, Tmax = p["vand_soegevindue"] * 3600, p["vand_max_temp"]
    # VRC700 lader først, når beholderen er en hysterese under målet: mindre løft bliver aldrig til noget
    lift = water_lift(p.get("vand_ladehysterese", 0))
    tc, Tc, out = nowts, storage_temp, []
    for D, Treq in sorted(dl):
        Tpred = Tc - loss * (D - tc) / 3600
        if Tpred >= Treq:
            out.append(WaterBlock(int(D), 0, 0, Treq, 0, "ok"))
            continue
        best = None  # (cost, i, n, Tset, avg, Ts)
        too_warm = False
        for i, (qt, _) in enumerate(q):
            s0 = max(qt, nowts)
            if s0 >= D - W and s0 >= tc - 60:
                Ts = Tc - loss * (s0 - tc) / 3600
                need = max(Treq + loss * (D - s0) / 3600 - Ts, lift)
                n = max(int(ceil(need / rate * 4)), 1)
                e = qt + n * 900
                Tset = max(Treq + loss * (D - e) / 3600, Ts + lift)
                too_warm |= Ts + lift > Tmax
                if e <= D and i + n <= len(q) and Tset <= Tmax:
                    a = sum(pr for _, pr in q[i : i + n]) / n
                    c = a * (Tset - Ts) * (1 + 0.02 * (Tset - 45))
                    if best is None or c < best[0]:
                        best = (c, i, n, Tset, a, Ts)
        if best:
            _, i, n, Tset, a, Ts = best
            s0 = max(q[i][0], nowts)
            e = q[i][0] + n * 900
            T = max(int(ceil(Tset)), int(ceil(Treq)))
            out.append(WaterBlock(int(D), int(s0), int(e), T, round(a * (T - Ts) * kwhk, 2), "plan"))
            tc, Tc = e, T
        elif too_warm and Tc + lift > Tmax:
            # beholderen er så varm, at anlægget ikke kan lade uden at overskride vand_max_temp
            out.append(WaterBlock(int(D), 0, 0, Treq, 0, "ok"))
        else:
            T = min(int(ceil(max(Treq + 1, Tc + lift))), int(Tmax))
            e = nowts + max((T - Tpred) / rate, 0.25) * 3600
            out.append(WaterBlock(int(D), int(nowts), int(e), T, 0, "nu"))
            tc, Tc = e, T
    return out


def active_water_block(plan: list[WaterBlock], now: datetime) -> WaterBlock | None:
    ts = now.timestamp()
    for b in plan:
        if b.status in ("plan", "nu") and b.start <= ts < b.start + 900:
            return b
    return None


# --------------------------------------------------------------------------
# Legionella
# --------------------------------------------------------------------------
def legionella_plan(known: list[Slot], tomorrow: list[Slot], forecast: list[Slot], tomorrow_ok: bool,
                    now: datetime, last: datetime | None, p: dict, enabled: bool = True) -> datetime | None:
    """Billigste blok i vinduet [sidst+(interval-vindue), sidst+(interval+vindue)] dage.

    Kendte priser bruges direkte, prognoser med 5 % tillæg. Er vinduet udløbet, bruges
    billigste blok i det næste døgn (nu, hvis der ingen priser er).
    """
    if not enabled or last is None:
        return None
    nowts = now.timestamp()
    lts = last.timestamp()
    n = max(int(ceil(p["legionella_blok_timer"] * 4)), 1)
    aab = lts + (p["legionella_interval"] - p["legionella_vindue"]) * 86400
    senest = lts + (p["legionella_interval"] + p["legionella_vindue"]) * 86400 - n * 900
    if nowts < aab:
        return None
    q: dict[float, float] = {}
    for src, prog in ((known, False), (tomorrow, not tomorrow_ok), (forecast, True)):
        for s in src:
            t0 = s.start.timestamp()
            for k in range(4 if prog else 1):
                t = t0 + k * 900
                if t not in q and t + 900 > nowts:
                    q[t] = s.price * (1.05 if prog else 1)
    ts = sorted(q)
    best = None
    for i in range(len(ts) - n + 1):
        s0 = max(ts[i], nowts)
        if aab <= s0 <= senest and ts[i + n - 1] == ts[i] + (n - 1) * 900:
            a = sum(q[t] for t in ts[i:i + n]) / n
            if best is None or a < best[0]:
                best = (a, s0)
    if best:
        return datetime.fromtimestamp(best[1], now.tzinfo)
    if nowts <= senest:
        return None
    # vinduet er udløbet: billigste blok i det næste døgn, så den ikke havner i den dyreste time
    late = [(sum(q[t] for t in ts[i:i + n]) / n, max(ts[i], nowts)) for i in range(len(ts) - n + 1)
            if ts[i] < nowts + 86400 and ts[i + n - 1] == ts[i] + (n - 1) * 900]
    return datetime.fromtimestamp(min(late)[1], now.tzinfo) if late else now


# --------------------------------------------------------------------------
# Fravær med hjemkomsttidspunkt
# --------------------------------------------------------------------------
ARRIVAL_LEAD = timedelta(hours=1)   # huset skal være varmt en time før ankomst (timeopløsning i planen)
ARRIVAL_HOLD = timedelta(hours=2)   # og blive ved basis de første timer efter
ARRIVAL_LO = -0.5                   # højst 0,5 K under basis ved hjemkomst


def away_bounds(starts: list[datetime], bases: list[float], home_at: datetime, away_temp: float,
                lo: float, hi: float, comfort: float,
                reheat_window: timedelta | None = None,
                arrival_drop: float = -ARRIVAL_LO) -> list[tuple[float, float, float]]:
    """(lo, hi, komfortvægt) pr. plantime under fravær. ``bases`` er timens basis (dag/nat).

    Før hjemkomst må rummet falde til fraværstemperaturen uden komfortstraf og ikke varmes over
    basis (huset er tomt); planen vælger selv, hvornår og i hvilke billige timer der genopvarmes.
    Timer der slutter efter ``home_at`` − 1 t skal være højst 0,5 K under basis; derefter gælder
    det normale bånd.
    ``reheat_window``: før dette vindue op til ankomst må der ikke varmes over fraværstemperaturen
    (ingen lagring af billig varme i det tomme hus; gevinsten er få øre og under modellens usikkerhed).
    ``arrival_drop``: hvor meget under basis huset må være ved ankomst (og de første timer efter).
    """
    out = []
    for t, base in zip(starts, bases):
        end = t + timedelta(hours=1)
        floor = min(away_temp - base, 0.0)
        if reheat_window is not None and end <= home_at - ARRIVAL_LEAD - reheat_window:
            out.append((floor, floor, 0.0))                      # hold fraværstemperaturen
        elif end <= home_at - ARRIVAL_LEAD:
            out.append((floor, min(hi, 0.0), 0.0))               # tomt hus: aldrig over basis
        elif t < home_at + ARRIVAL_HOLD:
            out.append((max(lo, -abs(arrival_drop), floor), hi, comfort))
        else:
            out.append((lo, hi, comfort))
    return out


def away_room_target(planned: float, q: float, away_temp: float, max_temp: float, q_min: float = 0.3) -> float:
    """Mål til VRC700 under fravær ud fra planens time.

    Giver planen ingen varme i timen (huset køler frit af), skrives fraværstemperaturen, så VRC700
    ikke varmer for at holde planens forventede temperatur. Ellers den planlagte temperatur ved timens slut.
    """
    if q < q_min:
        return away_temp
    return min(max(_half(planned), away_temp), max_temp)


AWAY_UP = 5.0          # K: så meget må rummålet hæves over basis for at varme et koldt, tomt hus op


def away_low(target: float, corr: float, room: float | None, away_temp: float) -> float:
    """Rummål der holder fraværstemperaturen: med rumkorrektionen, ellers bliver huset for varmt.

    Kun når rumføleren viser, at huset ikke er for koldt; ellers skrives fraværstemperaturen selv.
    """
    if room is None or corr >= 0 or room < away_temp - 0.3:
        return target
    return _half(target + corr)


def reheat_by_target(x0: float, x1: float, up: float, cap: float, gain: float) -> float:
    """Timer til at hæve huset fra ``x0`` til ``x1`` (K fra basis) med rummålet ``up`` K over basis, +25 %.

    Huset nærmer sig målet eksponentielt: jo varmere det bliver, jo mindre varme giver radiatorerne ekstra.
    """
    if x1 <= x0:
        return 0.0
    return round(cap / gain * log((up - x0) / max(up - x1, 0.25)) * 1.25 + 0.5, 1)


def reheat_hours(delta_k: float, cap: float, a: float, qmax: float, t_in: float, t_out: float) -> float:
    """Skøn over timer til at hæve huset ``delta_k`` K (uden plan): ekstra varme / overskudseffekt, +25 %."""
    if delta_k <= 0:
        return 0.0
    hold = max(a * (t_in - t_out), 0.0)
    spare = max(qmax - hold, 0.5)
    return round(cap * delta_k / spare * 1.25 + 0.5, 1)


@dataclass(frozen=True)
class SavingHour:
    base: float      # basis-rumtemperatur i timen (dag/nat) ved normal drift
    t_out: float     # udetemperatur
    need: float      # kWh varme der holder basis i timen (lært behov inkl. sol og vind)
    cop: float
    price: float     # kr/kWh el


def away_savings(hours: list[SavingHour], *, away_temp: float, a: float, cap: float, qmax: float,
                 tank_temp: float, tank_target: float, tank_loss_kh: float, tank_kwh_k: float,
                 tank_ambient: float = 18.0, arrival_drop: float = 0.0) -> dict | None:
    """Skøn over hvad fravær sparer i forhold til normal drift over ``hours`` (inkl. genopvarmning til sidst).

    Rum (1-knude): ved fravær gives der ingen varme, mens huset køler af mod fraværstemperaturen
    (tab = behov − a·(basis − T)), derefter holdes den; til sidst genopvarmes huset (kapacitet × ΔT
    plus tabet imens) i de sidste timer. Normal drift holder basis hele vejen.
    Brugsvand: normal drift dækker beholderens stilstandstab (afkøling × kWh el pr. K); ved fravær
    køler den eksponentielt mod rummet og opvarmes én gang til målet før hjemkomst.
    COP ved fraværstemperatur sættes som ved basis (lavere fremløb ville give lidt mere), så skønnet er forsigtigt.
    """
    if not hours or cap <= 0 or a <= 0:
        return None
    base_el = base_kr = away_el = away_kr = 0.0
    heat_base = heat_away = 0.0
    T = hours[0].base
    for h in hours:
        base_el += h.need / max(h.cop, 1.0)
        base_kr += h.need / max(h.cop, 1.0) * h.price
        heat_base += h.need
        floor = min(away_temp, h.base)
        need_T = max(h.need - a * (h.base - T), 0.0)        # varme der ville holde den aktuelle temperatur
        if T > floor + 1e-6:
            raw = T - need_T / cap                           # ingen varme: køler af
            q = cap * (floor - raw) if raw < floor else 0.0  # den del af timen der skal holde bunden
            T = max(raw, floor)
        else:
            q = max(h.need - a * (h.base - floor), 0.0)      # holder fraværstemperaturen
        heat_away += q
        away_el += q / max(h.cop, 1.0)
        away_kr += q / max(h.cop, 1.0) * h.price
    # genopvarmning til basis − ankomst-fald: kapacitet × ΔT, fordelt over de sidste timer (højst qmax ud over behovet)
    last = hours[-1]
    dT = max(last.base - max(arrival_drop, 0.0) - T, 0.0)
    reheat = cap * dT
    n = max(1, min(len(hours), int(-(-reheat // max(qmax - last.need, 0.5)))))
    tail = hours[-n:]
    p_tail = sum(h.price for h in tail) / len(tail)
    cop_tail = sum(h.cop for h in tail) / len(tail)
    reheat += sum(a * dT / 2 for _ in tail)                  # ekstra tab mens den stiger (gns. halv ΔT)
    heat_away += reheat
    away_el += reheat / max(cop_tail, 1.0)
    away_kr += reheat / max(cop_tail, 1.0) * p_tail
    # brugsvand
    hrs = len(hours)
    p_all = sum(h.price for h in hours) / hrs
    span = max(tank_target - tank_ambient, 1.0)
    k = tank_loss_kh / span                                   # 1/h
    standby = tank_loss_kh * hrs * tank_kwh_k
    t_end = tank_ambient + (max(tank_temp, tank_ambient) - tank_ambient) * exp(-k * hrs)
    recharge = max(tank_target - t_end, 0.0) * tank_kwh_k
    dhw_el = standby - recharge
    room_el = base_el - away_el
    return {
        "timer": hrs,
        "rum_kwh_el": round(room_el, 1), "rum_kr": round(base_kr - away_kr, 2),
        "vand_kwh_el": round(dhw_el, 1), "vand_kr": round(dhw_el * p_all, 2),
        "kwh_el": round(room_el + dhw_el, 1), "kr": round(base_kr - away_kr + dhw_el * p_all, 2),
        "varme_kwh": round(heat_base - heat_away, 1),
        "laveste_temp": round(T, 1), "beholder_slut": round(t_end, 1),
        "pct": round(100 * (room_el + dhw_el) / (base_el + standby), 0) if base_el + standby > 0 else None,
    }
