"""Koordinator: beregner styringen og skriver måltemperaturer til VRC700 via ebusd/MQTT."""
from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Coroutine
from dataclasses import replace
from datetime import datetime, timedelta
from math import isfinite
from typing import Any

from homeassistant.components import mqtt
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers.event import async_track_state_change_event, async_track_time_interval
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from . import derived as drv
from . import backtest as bt
from . import advisor, house, learning, logic, metrics, schedule
from . import nibe
from . import plan as mpc
from .const import (CONF_BACKEND, CONF_NIBE_DEVICE, CONF_NIBE_ENERGY, CONF_SOLAR_COLLECTOR, CONF_SOLAR_TANK,
                    NIBE_DEFAULTS, CONF_CIRCUIT, CONF_ENTITY_PREFIX, CONF_FORECAST, CONF_INSTALL, CONF_MQTT_PREFIX,
                    CONF_POLL, CONF_PRICE, CONF_RAD_POWER, CONF_RAD_SWITCH, CONF_ROOM_SENSOR, CONF_TOMORROW,
                    CONF_WEATHER, DATETIMES,
                    DOMAIN, INTEGRATORS, LOCAL_SELECTS, NUMBERS, PARAM_LIMITS, PERIODS, RAW, STR_RAW,
                    SWITCHES, TEXTS, TIMES, WINDOWS)
from .poll_lists import POLL_ALL, POLL_FAST, POLL_MID, POLL_SLOW, POLL_TIMERS

_LOGGER = logging.getLogger(__name__)
STORE_VERSION = 1
HISTORY_HOURS = 24 * 90   # timer gemt til husmodel og efterbetragtning (matcher glemsel på ca. 30 dages halveringstid)
NIGHT_FIT_HOUR = 3         # huset læres hver nat efter dette klokkeslæt (eller ved næste mulighed)
BT_DAYS = 100             # skal dække HISTORY_HOURS, ellers regnes de ældste døgn igen og igen og fortrænger de nyeste
CHARGE_HYST = 5.0         # K: VRC700's ladehysterese (CylinderChargeHyst), når den ikke er læst endnu
STARTUP_WAIT = timedelta(minutes=5)   # så længe ventes der efter opstart på rumføler og plan, før rummålet røres
ROOM_STALE = timedelta(hours=6)   # rumføler uden livstegn så længe bruges ikke
# NIBE: integratorer der i stedet følger NIBEs timetællere (rå nøgle i _raw)
NIBE_COUNTERS = {"elforbrug_malt": "el_h", "varme_malt": "heat_h", "rumvarme_malt": "heat_hc_h"}
# input_boolean-hjælpere der spejles begge veje til integrationens kontakter (hvis de findes),
# så dashboards/kort der peger på dem virker uændret
MIRROR_KEYS = ("smart_prisstyring", "ude", "natsaenkning", "vand_plan", "legionella", "prisforvarmning",
               "vejr_forvarmning", "vand_billigste_blok")
AWAY_DEFAULT = {"active": False, "hwc_prev": None, "hwc_off": False, "water_done_for": None,
                "reheat_notified_for": None, "recover_until": None, "since": None}


def _num(hass: HomeAssistant, entity_id: str, default: float | None = None) -> float | None:
    st = hass.states.get(entity_id)
    if st is None:
        return default
    try:
        v = float(st.state)
    except (TypeError, ValueError):
        return default
    return v if isfinite(v) else default


def _hours_from(start: datetime, n: int) -> list[datetime]:
    """``n`` hele timer fra ``start``. Regnes i UTC, så skift til og fra sommertid ikke forskyder planen."""
    t0 = dt_util.as_utc(start)
    return [(t0 + timedelta(hours=k)).astimezone(start.tzinfo) for k in range(n)]


class VaillantCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Henter data, beregner tilstand og skriver ændringer."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        super().__init__(hass, _LOGGER, name=DOMAIN, update_interval=timedelta(minutes=1))
        c = {**entry.data, **entry.options}
        self.entry = entry
        self.mqtt_prefix: str = c[CONF_MQTT_PREFIX]
        self.circuit: str = c[CONF_CIRCUIT]
        self.ep: str = c[CONF_ENTITY_PREFIX]
        self.price_entity: str = c[CONF_PRICE]
        self.tomorrow_entity: str = c[CONF_TOMORROW]
        self.weather_entity: str = c.get(CONF_WEATHER) or ""
        self.forecast_entity: str = c.get(CONF_FORECAST) or ""
        self.rad_switch: str = c.get(CONF_RAD_SWITCH) or ""
        self.rad_power: str = c.get(CONF_RAD_POWER) or ""
        self.install_date: str = c.get(CONF_INSTALL) or ""
        self.do_poll: bool = c.get(CONF_POLL, True)
        self.room_sensor: str = c.get(CONF_ROOM_SENSOR) or ""
        # anlæg: Vaillant via ebusd (standard) eller NIBE via myUplink
        self.nibe: bool = c.get(CONF_BACKEND, "ebusd") == "nibe"
        self.ids: dict[str, str] = {}
        if self.nibe:
            self.ids = nibe.entity_ids(c.get(CONF_NIBE_DEVICE) or NIBE_DEFAULTS[CONF_NIBE_DEVICE],
                                       c.get(CONF_NIBE_ENERGY) or NIBE_DEFAULTS[CONF_NIBE_ENERGY])
            self.do_poll = False
        self.solar_collector: str = c.get(CONF_SOLAR_COLLECTOR) or (self.ids.get("bt53", "") if self.nibe else "")
        self.solar_tank: str = c.get(CONF_SOLAR_TANK) or (self.ids.get("bt54", "") if self.nibe else "")
        # indstillinger (genskabes af number/switch/time-entiteter via RestoreEntity)
        self.p: dict[str, float] = {k: d for k, _n, _a, _b, _s, _u, d in NUMBERS}
        self.sw: dict[str, bool] = {k: d for k, _n, d in SWITCHES}
        self.times: dict[str, str] = {k: d for k, _n, d in TIMES}
        self.datetimes: dict[str, datetime | None] = {k: None for k, _n in DATETIMES}
        # fravær: aktiv, varmtvandets driftsform før fravær, og hvad der er gjort for en given hjemkomst (ts)
        self.away: dict[str, Any] = dict(AWAY_DEFAULT)
        # intern tilstand
        self.pause_until: datetime | None = None
        self.lock_target: float = 50
        self.lock_until: datetime | None = None
        self.last_charged: datetime | None = None
        self.forecast_min: float | None = None
        self.forecast_temps: list[tuple[datetime, float]] = []
        # (tid, temp °C, vind m/s, skydække %)
        self.forecast_wx: list[tuple[datetime, float, float | None, float | None]] = []
        # selvlæring
        self.cop_learner = learning.CopLearner()
        self.price_profile = learning.PriceProfile()
        self.demand = learning.DemandLearner()
        self._hour = learning.HourAccumulator()
        self._learn_ts: float | None = None
        self._prev_room: tuple[int, float] | None = None
        # MPC-plan og løbende backtest
        self.plan_steps: list[mpc.PlanStep] = []
        self._plan_key: tuple | None = None
        self._started_at = dt_util.utcnow()
        self._plan_x0: float = 0.0
        self._plan_xm0: float | None = None      # massens afvigelse (2-knude-modellen)
        self.tank = learning.TankLearner()
        self.rc: dict | None = None               # senest tilpassede husmodel (house.fit)
        self.room_corr = 0.0                      # K lagt til rummålet, så den målte temperatur rammer det ønskede
        self.room_corr_at: datetime | None = None
        self._rc_idx = 0
        # varmekapacitet og varme pr. K rummål, tilpasset dagligt af historikken (house.fit_capacity/fit_gain)
        self.fit: dict[str, float] = {}
        self._shift_on = False                    # planen flytter lige nu rummålet (og ikke kun den ønskede temperatur)
        self._pred: dict | None = None            # planens forventning til timens slut …
        self._pred_prev: dict | None = None       # … og til den netop afsluttede time
        self.plan_bias = 0.0                      # middel af målt − planlagt temperatur pr. time [K]
        self._air = logic.Airing()                # udluftning: hold temperaturen fra før, mens luften bliver varm igen
        self._hour_done = False                   # en time er afsluttet: efterbetragtning og tilpasning venter
        self._was_hwc = False
        self._off_now: float = 0.0
        self.history: list[dict] = []     # afsluttede timer (til backtest)
        self.bt_days: list[dict] = []
        self._forecast_at: datetime | None = None
        self._state: str | None = None
        self._state_since: datetime = dt_util.utcnow()
        self._prot: str = "ok"
        self._last_written: dict[str, float] = {}
        self._charging = False
        # første start: basisværdier hentes fra VRC700 (nøgle -> ebusd-entitet), så intet ændres brat
        self._seed: dict[str, str] = ({"basis_forskydning": self.ids["offset"],
                                       "varmt_vand_basis": self.ids["stop_normal"]} if self.nibe else
                                      {"rum_dag_basis": self.e("z1daytemp"), "rum_nat_basis": self.e("z1nighttemp"),
                                       "varmt_vand_basis": self.e("hwctempdesired")})
        self.ctrl_since: datetime | None = None      # første gang styringen var aktiv (indkøring)
        self._slew: dict[str, tuple[float, datetime | None]] = {}
        # valg/tekster/målere/tilstand der ikke er HA-entiteter
        self.sel: dict[str, str] = {k: d for k, _n, _o, d in LOCAL_SELECTS}
        self.texts: dict[str, str] = {k: d for k, _n, _m, d in TEXTS}
        self.integrators = {k: metrics.Integrator() for k, *_ in INTEGRATORS}
        if self.nibe:      # NIBEs egne timetællere (kWh i indeværende time) i stedet for integreret effekt
            for k in NIBE_COUNTERS:
                self.integrators[k] = metrics.HourCounter()
        # NIBE: tvungen opladning, quick veto, skyggedrift/spejling og solvarme
        self.veto_until: datetime | None = None
        self._force_until: datetime | None = None
        self._nibe_active = False          # integrationen har skrevet til NIBE (basis skal skrives tilbage ved 'fra')
        self._nibe_prev_demand: str | None = None   # NIBEs eget varmtvandsniveau før styringen tog over
        self._sent: dict[str, tuple[Any, float]] = {}
        self._sol_on = False
        self.sol_hours = metrics.Integrator()
        self.sol_day = metrics.PeriodMeter("daily")
        self.sol_max = metrics.Window(24)
        self.periods = {k: metrics.PeriodMeter(cyc) for k, _n, cyc, *_ in PERIODS}
        self.windows = {k: metrics.Window(h) for k, _n, h, *_ in WINDOWS}
        self.pump_card: dict[int, float] = {}
        self.scop_start: dict[str, float] = {}
        self.scop_start_ts: datetime | None = None
        self.curve_last: float = 0.0
        self.curve_at: datetime | None = None
        self.leg_last: datetime | None = None
        self.leg_attempt: datetime | None = None
        self._pump_off_at: datetime | None = None
        self._hwc_end_at: datetime | None = None
        self._lost_at: datetime | None = None
        self._el_at: datetime | None = None
        self._el_notified = False
        self._poll_lock = asyncio.Lock()
        self._update_lock = asyncio.Lock()
        self._saved_at = dt_util.utcnow()
        self._unsubs: list = []
        self._tasks: set[asyncio.Task] = set()       # opladning, legionella m.m.: afbrydes ved genindlæsning
        self.hwc_day_prev: str | None = None         # varmt vands driftsform før "varmt vand nu"
        self._store: Store = Store(hass, STORE_VERSION, f"{DOMAIN}.{entry.entry_id}")

    # ---- entitets-id'er -------------------------------------------------
    def e(self, name: str, hmu: bool = False) -> str:
        return f"sensor.{self.ep}_{'hmu' if hmu else self.circuit}_{name}"

    @property
    def signal_entity(self) -> str:
        if self.nibe:
            return self.ids["connected"]
        return f"binary_sensor.{self.ep}_global_signal"

    def raw_entity(self, key: str) -> str:
        """Entitet for en rå værdi (fælles nøgler for begge anlæg; tom streng hvis anlægget ikke har den)."""
        if self.nibe:
            return self.ids.get(key, "")
        if key == "hwcopmode":
            return self.e("hwcopmode")
        if key not in RAW:
            return ""
        kind, name = RAW[key]
        return self.e(name, kind == "hmu")

    def watched(self) -> list[str]:
        keys = ("outside", "energyintegral", "power", "storage", "hwcdesired", "curve") + (
            ("priority", "freq", "offset", "boost") if self.nibe else ("room", "status"))
        return [e for e in (self.price_entity, self.tomorrow_entity, self.signal_entity,
                            *(self.raw_entity(k) for k in keys)) if e]

    # ---- livscyklus ------------------------------------------------------
    async def async_setup(self) -> None:
        sv = await self._store.async_load() or {}
        self.room_corr = float(sv.get("room_corr") or 0.0)
        for k in ("room_corr_at", "pause_until", "lock_until", "last_charged", "scop_start_ts", "curve_at", "leg_last", "leg_attempt"):
            if sv.get(k):
                setattr(self, k, dt_util.parse_datetime(sv[k]))
        self.lock_target = sv.get("lock_target", self.lock_target)
        # en opladning/legionella der blev afbrudt af en genstart: slip låsen, og lad en afbrudt
        # legionella starte forfra i næste vindue (i stedet for at vente 20 t på et nyt forsøg)
        now = dt_util.now()
        if self.lock_until and self.lock_until > now:
            if self.leg_attempt and (self.leg_last is None or self.leg_last < self.leg_attempt) \
                    and now - self.leg_attempt < timedelta(hours=6):
                self.leg_attempt = None
            self.lock_until = now
        for k, v in (sv.get("datetimes") or {}).items():
            if k in self.datetimes and v:
                self.datetimes[k] = dt_util.parse_datetime(v)
        self.away.update({k: v for k, v in (sv.get("away") or {}).items() if k in AWAY_DEFAULT})
        nb = sv.get("nibe") or {}
        if nb.get("veto_until"):
            self.veto_until = dt_util.parse_datetime(nb["veto_until"])
        self._nibe_active = bool(nb.get("active"))
        self._nibe_prev_demand = nb.get("prev_demand")
        self._sol_on = bool(nb.get("sol_on"))
        self.sol_hours.load(nb.get("sol_hours") or {})
        self.sol_day.load(nb.get("sol_day") or {})
        self.sol_max.load(nb.get("sol_max") or [])
        if sv.get("seeded"):
            self._seed.clear()
        if sv.get("ctrl_since"):
            self.ctrl_since = dt_util.parse_datetime(sv["ctrl_since"])
        self.pump_card = {int(k): float(v) for k, v in (sv.get("pump_card") or {}).items()}
        self.scop_start = sv.get("scop_start", {})
        self.curve_last = sv.get("curve_last", 0.0)
        self.cop_learner.load(sv.get("cop_learner") or {})
        self.demand.load(sv.get("demand") or {})
        self.price_profile.load(sv.get("price_profile") or {})
        self.tank.load(sv.get("tank") or {})
        self.rc = sv.get("rc") or None
        self._rc_idx = int(sv.get("rc_idx") or 0)
        self.fit = dict(sv.get("fit") or {})
        self.plan_bias = float(sv.get("plan_bias") or 0.0)
        self.hwc_day_prev = sv.get("hwc_day_prev")
        self.history = list(sv.get("history") or [])
        if not sv.get("x_mod_setpunkt"):
            # ældre versioner målte rumafvigelsen mod rumtemperaturen selv (altid 0): kassér den og husmodellen
            self.history = [{**r, "x": None} for r in self.history]
            self.rc, self._rc_idx = None, 0
        if self.room_sensor and sv.get("room_sensor") != self.room_sensor:
            # målt med en anden (eller ukendt) føler: husets temperatur og varmelager læres forfra af den valgte
            self.history = [{**r, "x": None, "t": None} for r in self.history]
            self.rc, self.demand.day = None, None
            self.fit = {k: v for k, v in self.fit.items() if k in ("gain", "gain_n")}
        self.bt_days = list(sv.get("bt_days") or [])
        for grp, objs in (("integrators", self.integrators), ("periods", self.periods)):
            for k, o in objs.items():
                if k in sv.get(grp, {}):
                    o.load(sv[grp][k])
        for k, w in self.windows.items():
            if k in sv.get("windows", {}):
                w.load(sv["windows"][k])
        self._unsubs.append(async_track_state_change_event(self.hass, self.watched(), self._changed))
        if self.nibe:          # kun NIBE: dér peger hydraulik-kortet stadig på de gamle hjælpere
            self._unsubs.append(async_track_state_change_event(
                self.hass, [f"input_boolean.vp_{k}" for k in MIRROR_KEYS], self._mirror_in))
        if self.do_poll:
            for every, lst in ((1, POLL_FAST), (5, POLL_MID), (15, POLL_SLOW), (60, POLL_TIMERS)):
                self._unsubs.append(async_track_time_interval(
                    self.hass, self._poll_cb(lst), timedelta(minutes=every)))
            handle = self.hass.loop.call_later(
                45, lambda: self.hass.async_create_task(self.async_poll(POLL_ALL)))
            self._unsubs.append(handle.cancel)

    def _poll_cb(self, lst: list[str]):
        @callback
        def _run(_now) -> None:
            self.hass.async_create_task(self.async_poll(lst))
        return _run

    async def async_shutdown(self) -> None:
        for u in self._unsubs:
            u()
        self._unsubs.clear()
        # ellers kører de videre på den gamle koordinator og overskriver det, den nye gemmer
        tasks = [t for t in self._tasks if t is not asyncio.current_task()]
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await self._save()
        await super().async_shutdown()

    @callback
    def spawn(self, coro: Coroutine) -> None:
        """Kør noget langvarigt i baggrunden, og afbryd det, når integrationen lukkes eller genindlæses."""
        task = self.hass.async_create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    @callback
    def _changed(self, _event: Event) -> None:
        self.hass.async_create_task(self.async_request_refresh())

    @callback
    def _mirror_in(self, event: Event) -> None:
        """En spejlet input_boolean blev ændret (fx fra et kort): overtag værdien."""
        new, old = event.data.get("new_state"), event.data.get("old_state")
        key = event.data.get("entity_id", "").removeprefix("input_boolean.vp_")
        # old_state None = hjælperen oprettes/gendannes (fx ved opstart): integrationens værdi vinder
        if new is None or old is None or new.state not in ("on", "off") or key not in self.sw:
            return
        val = new.state == "on"
        if self.sw[key] != val:
            self.sw[key] = val
            self.hass.async_create_task(self.async_refresh())

    async def _mirror_out(self) -> None:
        """Integrationens kontakter → spejlede input_boolean-hjælpere (kun NIBE)."""
        if not self.nibe:
            return
        for key in MIRROR_KEYS:
            eid = f"input_boolean.vp_{key}"
            st = self.hass.states.get(eid)
            if st is None or st.state not in ("on", "off") or (st.state == "on") == self.sw.get(key):
                continue
            await self.hass.services.async_call("input_boolean", "turn_on" if self.sw[key] else "turn_off",
                                                {"entity_id": eid})

    async def _save(self) -> None:
        iso = lambda d: d.isoformat() if d else None  # noqa: E731
        await self._store.async_save({
            "pause_until": iso(self.pause_until), "lock_until": iso(self.lock_until),
            "last_charged": iso(self.last_charged), "lock_target": self.lock_target,
            "scop_start_ts": iso(self.scop_start_ts), "scop_start": self.scop_start,
            "curve_at": iso(self.curve_at), "curve_last": self.curve_last,
            "leg_last": iso(self.leg_last), "leg_attempt": iso(self.leg_attempt),
            "pump_card": {str(k): v for k, v in self.pump_card.items()},
            "datetimes": {k: iso(v) for k, v in self.datetimes.items()}, "away": self.away,
            "nibe": {"veto_until": iso(self.veto_until), "active": self._nibe_active, "sol_on": self._sol_on,
                     "prev_demand": self._nibe_prev_demand,
                     "sol_hours": self.sol_hours.dump(), "sol_day": self.sol_day.dump(), "sol_max": self.sol_max.dump()},
            "seeded": not self._seed, "ctrl_since": iso(self.ctrl_since),
            "cop_learner": self.cop_learner.dump(), "demand": self.demand.dump(), "price_profile": self.price_profile.dump(),
            "tank": self.tank.dump(), "rc": self.rc, "rc_idx": self._rc_idx,
            "fit": self.fit, "plan_bias": self.plan_bias, "hwc_day_prev": self.hwc_day_prev,
            "history": self.history[-HISTORY_HOURS:], "bt_days": self.bt_days[-BT_DAYS:], "x_mod_setpunkt": True,
            "room_sensor": self.room_sensor,
            "room_corr": self.room_corr, "room_corr_at": iso(self.room_corr_at),
            "integrators": {k: o.dump() for k, o in self.integrators.items()},
            "periods": {k: o.dump() for k, o in self.periods.items()},
            "windows": {k: w.dump() for k, w in self.windows.items()},
        })
        self._saved_at = dt_util.utcnow()

    # ---- ebusd-poll ------------------------------------------------------------
    async def async_poll(self, params: list[str]) -> None:
        """Bed ebusd læse parametre (``hmu/…`` og ``<kreds>/…``)."""
        if not self.do_poll:
            return
        async with self._poll_lock:
            for p in params:
                await mqtt.async_publish(self.hass, f"{self.mqtt_prefix}/{p.format(c=self.circuit)}/get", "")
                await asyncio.sleep(0.25)

    # ---- data -------------------------------------------------------------
    def _slots_of(self, ent: str) -> list[logic.Slot]:
        out: list[logic.Slot] = []
        st = self.hass.states.get(ent) if ent else None
        for s in (st.attributes.get("prices") if st else None) or []:
            a, b = dt_util.parse_datetime(str(s.get("start"))), dt_util.parse_datetime(str(s.get("end")))
            if a and b:
                out.append(logic.Slot(a, b, float(s.get("price", 0))))
        return out

    def _slots(self) -> list[logic.Slot]:
        seen: set[datetime] = set()
        out: list[logic.Slot] = []
        for ent in (self.price_entity, self.tomorrow_entity):
            for sl in self._slots_of(ent):
                if sl.start not in seen:
                    seen.add(sl.start)
                    out.append(sl)
        return out

    # ---- selvlæring -------------------------------------------------------------------
    def _wx_now(self, now: datetime) -> tuple[float, float | None]:
        """(vind m/s, skydække %) lige nu: vejr-entitetens attributter, ellers nærmeste prognosetime."""
        st = self.hass.states.get(self.weather_entity) if self.weather_entity else None
        wind = cloud = None
        if st is not None:
            wind = learning.wind_ms(st.attributes.get("wind_speed"), st.attributes.get("wind_speed_unit"))
            cloud = st.attributes.get("cloud_coverage")
            if cloud is None:
                cloud = learning.CONDITION_CLOUD.get(st.state)
        if self.forecast_wx and (wind is None or cloud is None):
            near = min(self.forecast_wx, key=lambda w: abs((w[0] - now).total_seconds()))
            wind = near[2] if wind is None else wind
            cloud = near[3] if cloud is None else cloud
        return (wind if wind is not None else 0.0), (float(cloud) if cloud is not None else None)

    def _is_day(self, now: datetime) -> bool:
        """Dagperiode. NIBE: efter ugeplanen (VP uge …) når natsænkning er slået til, ellers altid dag.
        Vaillant: VRC700's egen tidsplan antages som 06–22."""
        if not self.nibe:
            return 6 <= now.hour < 22
        if not self.sw["natsaenkning"]:
            return True
        lt = dt_util.as_local(now)
        return nibe.in_schedule(self.texts.get(f"uge_{schedule.DAY_KEYS[lt.weekday()]}", ""), lt)

    def _tin_set(self, now: datetime) -> float:
        return self.p["rum_dag_basis"] if self._is_day(now) else self.p["rum_nat_basis"]

    def _night_drop(self, when: datetime) -> float:
        """Så meget lavere må rummet blive mellem ``VP nat fra`` og ``VP nat til`` (K). Kun den nedre grænse."""
        t, (fr, to) = dt_util.as_local(when).strftime("%H:%M:%S"), (self.times["nat_fra"], self.times["nat_til"])
        night = fr <= t < to if fr <= to else (t >= fr or t < to)
        return self.p["nat_min_fald"] if night else 0.0

    def _night_drop_hour(self, start: datetime) -> float:
        """Som ``_night_drop`` for en hel plantime: kun nat, når hele timen er det."""
        return min(self._night_drop(start), self._night_drop(start + timedelta(minutes=59)))

    def _room_measured(self) -> float | None:
        if self.room_sensor:
            st = self.hass.states.get(self.room_sensor)
            if st is None or dt_util.utcnow() - st.last_reported > ROOM_STALE:
                return None                 # hellere uden føler end styring efter en død måling
            return _num(self.hass, self.room_sensor)
        if self.nibe:
            return None
        return _num(self.hass, self.e("z1roomtemp")) if self.sw["brug_vrc_rumfoeler"] else None

    def _room_control(self, now: datetime) -> float | None:
        """Husets temperatur til styringen; under en udluftning den fra før (se ``logic.Airing``)."""
        room = self._room_measured()
        if not self.room_sensor:
            return room
        p, was = self.p, self._air.active
        floor = p["ude_min_rumtemp"] if self.sw["ude"] else p["min_rumtemp"] - self._night_drop(now)
        used = self._air.observe(now.timestamp(), room, floor)
        if self._air.active and not was:
            _LOGGER.info("Udluftning: huset faldt fra %.2f til %.2f °C; planen regner videre med %.2f", used, room, used)
        return used

    def _effective(self, t_in: float, t_out: float, wind: float, cloud: float | None, when: datetime) -> float:
        """Udetemperatur korrigeret for sol og vind (vægtet efter hvor sikker modellen er)."""
        sun = learning.solar_index(
            learning.solar_elevation(self.hass.config.latitude, self.hass.config.longitude, when), cloud)
        eff = self.demand.effective_outdoor(t_in, t_out, wind, sun)
        return t_out + self.demand.confidence() * (eff - t_out)

    def _learn(self, x: dict, b: dict, now: datetime, outside: float | None, room: float | None,
               extra: dict | None = None) -> None:
        ts = now.timestamp()
        dt_s = ts - self._learn_ts if self._learn_ts else 0.0
        self._learn_ts = ts
        # COP: faktisk varme/el mod model ved faktisk udetemp. og fremløb
        t_air = x.get("airinlet") if x.get("airinlet") is not None else outside
        tf = x.get("flowtemp")
        if b["kompressor"] and b["maalt"] and (x.get("yield") or 0) > 0.05 and t_air is not None and tf is not None:
            qmax = max(self.p["plan_max_varme"], 1.0)
            load = b["varmeeffekt"] / qmax if b["varmeeffekt"] is not None else None
            self.cop_learner.observe(dt_s, x.get("power"), b["varmeeffekt"], t_air, tf, logic.cop_at(t_air, tf), load)
        # Varmtvandsbeholder: afkøling i hvile, hastighed og el pr. K under opvarmning
        status = x.get("status") or ""
        if not status.startswith("deicing"):          # afrimning hører til det, pumpen var i gang med
            self._was_hwc = status.startswith("hwc")
        hwc_heat = bool(b["kompressor"]) and self._was_hwc
        self.tank.observe(ts, x.get("storage"), hwc_heat, x.get("power"))
        # Varmebehov: timemiddel af rumvarme, vejr og indetemperatur
        wind, cloud = self._wx_now(now)
        sun = learning.solar_index(
            learning.solar_elevation(self.hass.config.latitude, self.hass.config.longitude, now), cloud)
        need = cope = None
        if outside is not None:
            need = self.demand.predict(self._tin_set(now), outside, wind, sun)
            cope = self.cop_learner.cop(outside, self._room_flow_fn()(outside), logic.cop_at)
        # vandet ind i radiatorerne (efter beholderen); uden cirkulation får de ingenting
        water, pump = x.get("systemflow"), self.hass.states.get(self.rad_switch) if self.rad_switch else None
        rad = None
        if room is not None and water is not None:
            still = (pump is not None and pump.state == "off") or (pump is None and hwc_heat)
            rad = 0.0 if still else house.water_push(water, room)
        prev_key = self._hour.hour
        done = self._hour.add(str(int(ts // 3600)), dt_s, {
            "q": b["varmeeffekt_rum"] if b["maalt"] else None, "to": outside, "need": need, "cope": cope, "w": wind, "s": sun, "hwc": float(hwc_heat),
            "sp": None if self.nibe else x.get("z1day" if self._is_day(now) else "z1night"),
            # er der valgt en rumføler, er den det eneste mål for husets temperatur: mangler den, læres der ikke
            "tin": room if room is not None or self.room_sensor else self._tin_set(now), "tset": self._tin_set(now), "room": room, "air": float(self._air.active),
            "rad": rad, "ft": tf if b["kompressor"] and not hwc_heat else None, **(extra or {})})
        if not done or prev_key is None:
            return
        idx = int(prev_key)
        self._record_hour(idx, done)
        self._observe_plan_error(idx, done, now, room)
        droom = 0.0
        if done.get("room") is not None:
            if self._prev_room and self._prev_room[0] == idx - 1:
                droom = done["room"] - self._prev_room[1]
            self._prev_room = (idx, done["room"])
        else:
            self._prev_room = None
        if done.get("hwc", 0) > 0.15 or any(k not in done for k in ("to", "q", "tin")):
            return  # timen er forurenet af varmt vand, eller der mangler en måling
        self.demand.observe(done["q"], done["tin"], done["to"], done["w"], done["s"], droom, done["coverage"])

    def _record_hour(self, idx: int, d: dict) -> None:
        """Gem en afsluttet time til efterbetragtning (kun hvis nok data; varmt vand-timer uden varmetal)."""
        if d.get("coverage", 0) < 0.66 or None in (d.get("price"), d.get("need"), d.get("cope")):
            return
        clean = d.get("hwc", 0) <= 0.15 and d.get("q") is not None
        self.history.append({"i": idx, "q": round(d["q"], 3) if clean else None, "need": round(d["need"], 3),
                             "cop": round(d["cope"], 2), "price": round(d["price"], 4),
                             "off": round(d.get("off", 0.0), 2), "drop": round(d.get("drop") or 0.0, 1),
                             "sp": round(d["sp"], 2) if d.get("sp") is not None else None,
                             "to": round(d["to"], 1) if d.get("to") is not None else None,
                             "x": round(d["room"] - d["tset"], 2) if d.get("room") is not None else None,
                             **({"air": 1} if d.get("air") else {}),        # udluftning i timen
                             **{k: round(d[k], v) for k, v in (("rad", 2), ("ft", 1)) if d.get(k) is not None},   # radiatorer
                             # til den natlige læring på hele døgn: al rumvarme (0 under varmt vand), inde, vind og sol
                             **{k: round(d[v], 3) if d.get(v) is not None else None
                                for k, v in (("qr", "q"), ("t", "tin"), ("w", "w"), ("s", "s"))}})
        self.history = self.history[-HISTORY_HOURS:]
        self._hour_done = True

    def _observe_plan_error(self, idx: int, d: dict, now: datetime, room: float | None) -> None:
        """Middel af (målt − planlagt) temperatur efter hver time, hvor planen styrede (se ``logic.correct_by_plan``)."""
        pr, self._pred_prev = self._pred_prev, None
        if not pr or pr["i"] != idx or room is None or d.get("hwc", 0) > 0.15 or d.get("coverage", 0) < 0.9 or d.get("air"):
            return
        # målet kan være flyttet mindre end planlagt (små skridt, indkøring): ret forventningen for det
        expect = pr["temp"] + pr["gain"] * (d.get("off", 0.0) - pr["shift"]) / pr["cap"]
        self.plan_bias += (room - expect - self.plan_bias) / logic.BIAS_HOURS

    async def _evaluate_history(self) -> None:
        """Efter hver time: efterbetragtning af afsluttede døgn, og én gang i døgnet tilpasning af husmodellen.

        Regnes i en arbejdstråd; med 90 døgns historik tager det op til et par sekunder.
        """
        if not self._hour_done:
            return
        self._hour_done = False
        rows, p = [dict(r) for r in self.history], self.p
        idx = rows[-1]["i"]
        prior = p["plan_kapacitet"]
        at, last = (dt_util.as_local(datetime.fromtimestamp(i * 3600, dt_util.UTC)) for i in (idx, self._rc_idx))
        if idx - self._rc_idx >= 24 or (at.hour >= NIGHT_FIT_HOUR and at.date() != last.date()) or self.fit.get("prior") != prior:
            self.demand.day = await self.hass.async_add_executor_job(learning.fit_days, rows, prior)
            a = self.demand.theta()[0]
            for r in rows:               # behovet dengang blev regnet med en ældre model: brug den nyeste til tilpasningen
                if r.get("t") is not None and r.get("x") is not None:
                    r["need"] = self.demand.predict(r["t"] - r["x"], r["to"], r["w"], r["s"])

            # varmt vand giver 0 kW rumvarme; det er en måling og ikke et hul i historikken
            whole = [{**r, "q": r["qr"]} if r.get("qr") is not None else r for r in rows]

            def _fit() -> tuple[dict, dict | None]:
                cap, n = house.fit_capacity(whole, a, prior)
                rad = house.fit_radiators(whole, prior)
                if rad and rad["use"]:           # vandet og rummet viser varmelageret mere direkte end pumpens varme
                    cap = rad["cap"]
                gain, m = house.fit_gain(rows)
                return ({"cap": round(cap, 2), "cap_n": n, "gain": round(gain, 3), "gain_n": m, "prior": prior, "rad": rad},
                        house.fit(whole, a, cap))

            self.fit, rc = await self.hass.async_add_executor_job(_fit)
            self._rc_idx = idx
            self.rc = rc or self.rc
        await self._run_backtests(list(self.history))

    def _tank_params(self) -> dict:
        """Beholderens lærte værdier i stedet for de indstillede (de indstillede er a priori)."""
        p = self.p
        t = p["varmt_vand_basis"] + 2
        return {"vand_afkoling": round(self.tank.loss(p["vand_afkoling"], t), 3),
                "vand_opvarmning": round(self.tank.rate(p["vand_opvarmning"], p["vand_afkoling"]), 2),
                "vand_kwh_pr_k": round(self.tank.kwh_per_k(p["vand_kwh_pr_k"], p["vand_opvarmning"], p["vand_afkoling"]), 3),
                "vand_ladehysterese": self._charge_hyst()}

    def _charge_hyst(self) -> float:
        """VRC700's ladehysterese (K). NIBE lader fra lige under målet og har ingen."""
        if self.nibe:
            return 0.0
        v = _num(self.hass, self.e("cylinderchargehyst"))
        return v if v is not None and 0 < v <= 20 else CHARGE_HYST

    def _cap(self) -> float:
        """Husets varmekapacitet: indstillingen, justeret af målingerne, når der er en rumføler."""
        return self.fit.get("cap", self.p["plan_kapacitet"]) if self.room_sensor else self.p["plan_kapacitet"]

    def _actuator(self) -> mpc.Actuator | None:
        """Planens håndtag: VRC700's rummål. Kræver ebusd og rumføler; uden føler kan resultatet ikke følges."""
        if self.nibe or not self.room_sensor or self.p["plan_max_forskydning"] <= 0:
            return None
        gain = self.fit.get("gain", house.GAIN_PRIOR)
        return mpc.Actuator(gain, self.p["plan_max_forskydning"], rad=self._radiator(gain))

    def _radiator(self, gain: float) -> mpc.Radiator | None:
        """Radiatorernes lærte profil, når den har vist sig bedre end pumpens varme (``house.fit_radiators``)."""
        r = self.fit.get("rad")
        if not r or not r.get("use"):
            return None
        q = [h["qr"] for h in self.history[-168:] if h.get("qr") is not None]
        over = (max(sum(q) / len(q) if q else 0.0, 1.0) / r["k"]) ** (1 / house.RAD_EXP)
        # den målte varme pr. K rummål, omregnet til varmere vand ved ugens middelvarme
        water = gain / (r["k"] * house.RAD_EXP * over ** (house.RAD_EXP - 1))
        return mpc.Radiator(r["k"], round(water, 2), self.p["rum_dag_basis"],
                            _num(self.hass, self.raw_entity("hc1min"), 25) or 25, r["lift"])

    def _rad_output(self) -> float | None:
        """kW fra radiatorerne, når vandet er 15 K varmere end huset."""
        r = self.fit.get("rad")
        return round(r["k"] * 15 ** house.RAD_EXP, 2) if r and r.get("k") else None

    def _plan_params(self) -> dict:
        p = self.p
        slack = 0.0 if self._actuator() else 0.5      # komfortbåndet er præcis min-max, når planen flytter rummålet
        return dict(cap=self._cap(), a=self.demand.theta()[0], qmax=p["plan_max_varme"], qmin=p["plan_min_varme"],
                    lo=min(p["min_rumtemp"] - p["rum_dag_basis"], -slack),
                    hi=max(p["max_rumtemp"] - p["rum_dag_basis"], slack),
                    comfort=p["komfort_straf"], kwh_pen=p["kwh_straf"],
                    load_slope=round(self.cop_learner.load_slope(), 2))

    async def _run_backtests(self, history: list[dict]) -> None:
        """Daglig efterbetragtning af alle afsluttede døgn der endnu ikke er målt."""
        today = dt_util.now().date()
        done = {d["d"] for d in self.bt_days}
        by_day: dict[str, list[dict]] = {}
        for r in history:
            day = dt_util.as_local(datetime.fromtimestamp(r["i"] * 3600, dt_util.UTC)).date()
            if day < today and day.isoformat() not in done:
                by_day.setdefault(day.isoformat(), []).append(r)
        pp = self._plan_params()
        pp.pop("qmin", None)
        if self.rc and self.rc.get("two"):
            pp["rc"] = self.rc
        pp["act"] = self._actuator()
        if not by_day:
            return
        res = await self.hass.async_add_executor_job(
            lambda: {day: bt.day_backtest(sorted(rows, key=lambda r: r["i"]), **pp) for day, rows in by_day.items()})
        self.bt_days += [{"d": day, **v} for day, v in res.items() if v]
        self.bt_days = sorted(self.bt_days, key=lambda d: d["d"])[-BT_DAYS:]

    def _backtest_outputs(self) -> dict[str, Any]:
        last = self.bt_days[-7:]
        s = bt.summarize(last)
        return {"dage": s["days"], "opnaaet_kr": s["achieved_kr"], "potentiale_kr": s["potential_kr"],
                "effektivitet": s["efficiency"], "opnaaet_pct": s["achieved_pct"], "basis_kr": s["base_kr"],
                "alle_dage": [{"d": d["d"], "base": d["base_kr"], "actual": d["actual_kr"], "ideal": d["ideal_kr"]}
                              for d in self.bt_days[-30:]]}

    async def _make_plan(self, now: datetime, slots: list[logic.Slot], outside: float | None,
                         room: float | None, away: tuple[datetime, float] | None = None) -> list[mpc.PlanStep]:
        """Plan for op til 48 t. Genberegnes pr. kvarter (eller ved ændrede forudsætninger)."""
        p = self.p
        if outside is None or not slots:
            return []
        start = now.replace(minute=0, second=0, microsecond=0)
        by_hour: dict[datetime, list[float]] = {}
        days: dict = {}
        for s in slots:
            ls = s.start.astimezone(now.tzinfo)
            by_hour.setdefault(ls.replace(minute=0, second=0, microsecond=0), []).append(s.price)
            days.setdefault(ls.date(), []).append((ls.hour, s.price))
        self.price_profile.observe(days)
        known = [sum(v) / len(v) for t, v in sorted(by_hour.items()) if t >= start]
        level = sum(known) / len(known) if known else 0.0
        n_known = 0
        temps = self.forecast_temps or [(now, outside)]
        wx = self.forecast_wx
        fmin = _num(self.hass, self.raw_entity("hc1min"), 25) or 25
        fmax = _num(self.hass, self.raw_entity("hc1max"), 55) or 55
        wind_now, cloud_now = self._wx_now(now)
        # under fravær regnes alt mod dagbasis (én fast reference, så dag/nat-skift ikke ligner et temperaturspring)
        tin = (lambda _t: p["rum_dag_basis"]) if away is not None else self._tin_set
        lever = self._actuator() if room is not None else None
        rad = lever.rad if lever else None
        hours: list[mpc.PlanHour] = []
        for k, t in enumerate(_hours_from(start, 48)):
            pr = by_hour.get(t)
            if not pr:
                if n_known == 0 or k >= 36:
                    break
                pr = [self.price_profile.predict(t.date(), t.hour, level, k - n_known)]   # forventet, ikke kendt
            else:
                n_known = k + 1
            mid = t + timedelta(minutes=30)
            to = logic.temp_at(temps, mid)
            near = min(wx, key=lambda w: abs((w[0] - mid).total_seconds())) if wx else None
            wind = (near[2] if near and near[2] is not None else wind_now)
            cloud = near[3] if near else cloud_now
            sun = learning.solar_index(learning.solar_elevation(
                self.hass.config.latitude, self.hass.config.longitude, mid), cloud)
            need = self.demand.predict(tin(mid), to, wind, sun)
            tf = rad.flow(need) if rad else logic.flow_temp_for(to, fmin, fmax, p["balancetemperatur"])
            hours.append(mpc.PlanHour(t, sum(pr) / len(pr), self.cop_learner.cop(to, tf, logic.cop_at), need, to))
        if len(hours) < 6:
            return []
        pp = self._plan_params()
        bounds = None
        if away is not None:      # fravær: lav bund og ingen komfortstraf indtil hjemkomst (1-knude-planen)
            hrs = logic.reheat_hours(
                p["rum_dag_basis"] - p["fravaer_ankomst_under"] - away[1], pp["cap"], pp["a"], pp["qmax"], p["rum_dag_basis"],
                min((logic.temp_at(temps, h.start) for h in hours), default=outside))
            if room is not None and (lever := self._actuator()):     # rummålet kan ikke give al pumpens varme
                hrs = max(hrs, logic.reheat_by_target(away[1] - p["rum_dag_basis"], -p["fravaer_ankomst_under"],
                                                      logic.AWAY_UP, pp["cap"], lever.gain))
            win = timedelta(hours=max(6.0, 2 * hrs))
            bounds = logic.away_bounds([h.start for h in hours], [p["rum_dag_basis"]] * len(hours),
                                       away[0], away[1], pp["lo"], pp["hi"], pp["comfort"], reheat_window=win,
                                       arrival_drop=p["fravaer_ankomst_under"])
        x0 = (room - tin(now)) if room is not None else self._plan_x0
        rc = self.rc if (self.rc and self.rc.get("two") and room is not None and bounds is None) else None
        xm0 = x0
        if rc and self._plan_xm0 is not None:
            xm0 = self._plan_xm0 + 0.5 * (x0 - self._plan_x0)
        act = self._actuator() if room is not None else None
        if act and bounds is not None:
            act = replace(act, max_shift=max(p["rum_dag_basis"] - away[1], 0.0), up=logic.AWAY_UP,
                          room=round(max(act.gain - pp["a"], 0.0), 3))
        drops = [self._night_drop_hour(h.start) for h in hours] if bounds is None else None
        # forskydningen, der gælder nu: planen skifter kun, når det er pengene værd
        last = self.plan_steps[0] if self.plan_steps else None
        prev = last.shift if last and start - last.start <= timedelta(hours=1) else None
        key = (now.timestamp() // 900, round(x0, 1), round(xm0, 1), tuple(sorted(pp.items())), act, len(hours),
               drops and tuple(drops),
               hours[0].price, rc and (rc["ca"], rc["h"], rc["cm"]), away and (away[0].timestamp(), away[1]))
        if key == self._plan_key and self.plan_steps:
            return self.plan_steps
        if rc:
            kw = {k: v for k, v in pp.items() if k != "cap"}
            self.plan_steps = await self.hass.async_add_executor_job(
                lambda: mpc.plan_rc(hours, x0, xm0, ca=rc["ca"], cm=rc["cm"], h=rc["h"], act=act, drops=drops, prev=prev, **kw))
        else:
            self.plan_steps = await self.hass.async_add_executor_job(
                lambda: mpc.plan(hours, x0, bounds=bounds, act=act, drops=drops, prev=prev, **pp))
        self._plan_key = key
        return self.plan_steps

    def _plan_outputs(self, steps: list[mpc.PlanStep], off: float | None, now: datetime) -> dict[str, Any]:
        base = self.p["rum_dag_basis"]
        tl = []
        for s in steps:
            hold = s.need / max(s.cop, 1.0) * s.price
            tl.append({"t": s.start.isoformat(), "temp": round(base + s.x_end, 2), "forskydning": s.shift, "q": s.q, "el": s.el,
                       "cost": s.cost, "hold_cost": round(hold, 3), "price": round(s.price, 3),
                       "cop": round(s.cop, 2), "need": round(s.need, 2),
                       "heat_price": round(s.price / max(s.cop, 1.0), 3),
                       "min": self.p["min_rumtemp"] - self._night_drop_hour(s.start)})
        plan_cost = sum(s.cost for s in steps[:24])
        hold_cost = sum(t["hold_cost"] for t in tl[:24])
        return {"offset": off, "aktiv": off is not None, "timeline": tl,
                "plan_kr_24t": round(plan_cost, 2) if steps else None,
                "hold_kr_24t": round(hold_cost, 2) if steps else None,
                "besparelse_24t": round(hold_cost - plan_cost, 2) if steps else None}

    def _plan_status(self, now: datetime, steps: list[mpc.PlanStep], off: float | None, room: float | None,
                     ebus_ok: bool, slots: list[logic.Slot]) -> str:
        """Kort svar på, om planen styrer, og hvad der eventuelt mangler."""
        if not self.sw["mpc_planlaegning"]:
            return "slået fra"
        missing = []
        if not ebus_ok:
            missing.append("forbindelse til anlægget")
        if not any(s.end > now for s in slots):
            missing.append("elpriser")
        if self.room_sensor and room is None:
            missing.append("rumføler")
        if self.weather_entity and not self.forecast_temps:
            missing.append("vejrprognose")
        lack = f" (mangler {', '.join(missing)})" if missing else ""
        if not steps:
            return "ingen plan" + lack
        if off is None:
            return "planen styrer ikke lige nu" + lack
        return ("begrænset" + lack) if missing else "ok"

    def _plan_offset(self, now: datetime) -> tuple[float, mpc.PlanStep] | None:
        start = now.replace(minute=0, second=0, microsecond=0)
        for s in self.plan_steps:
            if s.start == start:
                return s.x_end, s
        return None

    def _learn_outputs(self, now: datetime, outside: float | None) -> dict[str, Any]:
        th = self.demand.theta()
        wind, cloud = self._wx_now(now)
        tin = self._tin_set(now)
        eff = self._effective(tin, outside, wind, cloud, now) if outside is not None else None
        sun_now = learning.solar_index(
            learning.solar_elevation(self.hass.config.latitude, self.hass.config.longitude, now), cloud)
        need_now = self.demand.predict(tin, outside, wind, sun_now) if outside is not None else None
        need24 = None
        fut = [w for w in self.forecast_wx if now <= w[0] < now + timedelta(hours=24)]
        if len(fut) >= 12:
            tot = 0.0
            for t, temp, w, c in fut:
                s = learning.solar_index(learning.solar_elevation(
                    self.hass.config.latitude, self.hass.config.longitude, t), c)
                tot += self.demand.predict(self._tin_set(t), temp, w or 0.0, s)
            need24 = round(tot * 24 / len(fut), 1)
        return {
            "cop_faktor": round(self.cop_learner.global_ratio(), 3),
            "cop_tillid": self.cop_learner.confidence(),
            "cop_kwh": round(self.cop_learner.kwh, 1),
            "cop_bins": len(self.cop_learner.bins),
            "last_haeldning": self.cop_learner.load_slope(),
            "vand_afkoling_l": self._tank_params()["vand_afkoling"],
            "vand_opvarmning_l": self._tank_params()["vand_opvarmning"],
            "vand_kwh_pr_k_l": self._tank_params()["vand_kwh_pr_k"],
            "vand_tillid": self.tank.confidence(),
            "husmodel": ("2-knude" if self.rc and self.rc.get("two") else "1-knude") if self.rc else "ikke tilpasset",
            "husmodel_gevinst": round(100 * self.rc["gain"], 1) if self.rc else None,
            "luft_kapacitet": self.rc["ca"] if self.rc else None,
            "luft_kobling": self.rc["h"] if self.rc else None,
            "varmetab_wk": round(th[0] * 1000),
            "vind_koef": round(th[1] * 1000, 2),
            "sol_koef": round(th[2], 2),
            "kapacitet": round(self._cap(), 1),
            "varme_pr_k": self.fit.get("gain", house.GAIN_PRIOR) if not self.nibe else None,
            "radiatorer": self._rad_output(),
            "behov_nu_kw": round(need_now, 2) if need_now is not None else None,
            "behov_24t_kwh": need24,
            "effektiv_ude": round(eff, 1) if eff is not None else None,
            "model_fejl_kw": round(self.demand.err, 2) if self.demand.err is not None else None,
            "gratis_varme": round(self.demand.gain(), 2),
            "doegn_fejl_kw": (self.demand.day or {}).get("err"), "doegn_fejl_foer_kw": (self.demand.day or {}).get("err_hourly"),
            "doegn_dage": (self.demand.day or {}).get("days", 0),
            "laeringsmetode": self.demand.method(),
            "model_tillid": self.demand.confidence(),
            "timer_laert": round(self.demand.n),
            "indkoering": round(100 * self._ramp(now)),
        }

    def _advice_outputs(self, slots: list[logic.Slot]) -> dict[str, Any]:
        """Kurve-rådgiver: er varmekurven højere end radiatorerne behøver (se ``advisor.py``)?"""
        out: dict[str, Any] = {k: None for k in ("overskud_k", "besparelse_kr", "besparelse_kwh", "besparelse_pct",
                                                 "anbefalet_fmax", "anbefalet_fmin")}
        if self.demand.confidence() < 0.3:
            return {**out, "tekst": "Lærer husets varmebehov (mangler data)"}
        p = self.p
        fmin = _num(self.hass, self.raw_entity("hc1min"), 25) or 25
        fmax = _num(self.hass, self.raw_entity("hc1max"), 55) or 55
        prices = [s.price for s in slots]
        res = advisor.advise(
            a=self.demand.theta()[0], t_in=p["rum_dag_basis"], design_flow=p["radiator_design_flow"],
            curve=self._room_flow_fn(), cop=self._cop_fn(), price=sum(prices) / len(prices) if prices else 1.0,
            fmin=fmin, fmax=fmax, balance=p["balancetemperatur"])
        if res is None:
            return {**out, "tekst": "Sæt radiatorernes dimensionerende fremløb højere end rumtemperaturen"}
        if res["besparelse_pct"] is None or res["besparelse_pct"] < 1.0:
            text = "Kurven ligger tæt på det radiatorerne kræver"
        else:
            text = (f"Kurven kan sænkes ca. {res['overskud_k']} K i snit: max fremløb {fmax:.0f} → "
                    f"{res['anbefalet_fmax']}, min {fmin:.0f} → {res['anbefalet_fmin']}. Forventet "
                    f"besparelse ca. {res['besparelse_kr']} kr/år ({res['besparelse_pct']} % af el til varme)")
        return {k: res[k] for k in out} | {"tekst": text}

    def _cop_fn(self):
        model = logic.cop_at
        return lambda to, tf: self.cop_learner.cop(to, tf, model)

    def _room_flow_fn(self):
        p = self.p
        fmin = _num(self.hass, self.raw_entity("hc1min"), 25) or 25
        fmax = _num(self.hass, self.raw_entity("hc1max"), 55) or 55
        return lambda t: logic.flow_temp_for(t, fmin, fmax, p["balancetemperatur"])

    def _heat_slots(self, slots, now, outside, flow_fn, p):
        """Elpriser omregnet til varmepris via forventet COP pr. kvarter (prognose + varmekurve)."""
        temps = self.forecast_temps or ([(now, outside)] if outside is not None else [])
        return logic.heat_adjust(slots, temps, now, flow_fn, p["cop_vaegt"] / 100, cop_fn=self._cop_fn())

    def _raw(self) -> dict[str, Any]:
        if self.nibe:
            return self._raw_nibe()
        x: dict[str, Any] = {}
        for k in RAW:
            st = self.hass.states.get(self.raw_entity(k))
            if k in STR_RAW:
                x[k] = st.state if st else ""
            else:
                x[k] = _num(self.hass, self.raw_entity(k))
        return x

    def _raw_nibe(self) -> dict[str, Any]:
        """NIBE-værdier oversat til de samme nøgler som ebusd (se derived.py) + NIBE-ekstra."""
        hass, ids = self.hass, self.ids
        v = {k: _num(hass, eid) for k, eid in ids.items() if not eid.startswith(("select.", "binary_sensor."))}
        x: dict[str, Any] = {k: v.get(k) for k in ("power", "flowtemp", "ret", "systemflow", "hc1_desired", "airinlet",
                                                  "outside", "storage", "starts", "comp_hours", "hwchours",
                                                  "energyintegral", "curve", "totalenergy", "freq", "priority",
                                                  "defrost", "addheat", "heatcap", "offset")}
        x["hwcdesired"] = v.get("stop_normal")
        x["connected"] = hass.states.is_state(ids["connected"], "on")
        run = (x["freq"] or 0) > 0
        heat = (x["heatcap"] or 0) if run else 0.0
        x["yield"] = max(heat - (x["power"] or 0), 0.0) if run else 0.0
        pr = int(x["priority"] or 0)
        x["pumpstate"] = "on" if (run and pr in (30, 40)) else "off"
        x["status"] = nibe.status(x)
        x["temp1"], x["temp2"] = x["flowtemp"], x["ret"]          # temperaturløft = BT12 − BT3
        # ingen opdeling på varme/vand i NIBEs lange tællere: alt regnes som opvarmning
        p10, c10 = v.get("prod10y"), v.get("cons10y")
        x["yieldhc"] = (p10 - c10) if None not in (p10, c10) else None
        x["prhc"], x["yieldhwc"], x["prhwc"] = c10, (0.0 if c10 is not None else None), (0.0 if c10 is not None else None)
        x["room"] = _num(hass, self.room_sensor) if self.room_sensor else None
        x["el_h"] = nibe.hour_sum(v.get("el_hc_h"), v.get("el_hw_h"), v.get("el_add_hc_h"), v.get("el_add_hw_h"))
        x["heat_h"] = nibe.hour_sum(v.get("heat_hc_h"), v.get("heat_hw_h"))
        x["heat_hc_h"] = v.get("heat_hc_h")
        for k in ("prod1y", "cons1y", "prod10y", "cons10y", "start_normal", "stop_normal", "storage_low"):
            x[k] = v.get(k)
        bst = hass.states.get(ids["boost"])
        x["boost"] = bst.state if bst else None
        x["boost_options"] = list(bst.attributes.get("options") or []) if bst else []
        dem = hass.states.get(ids["demand"])
        x["demand"] = dem.state if dem else None
        return x

    def _nibe_outputs(self, x: dict, now: datetime, t_dag: float, t_nat: float) -> dict[str, Any]:
        p = self.p
        t = t_dag if self._is_day(now) else t_nat
        if self.veto_until and self.veto_until > now and self._state in logic.LEVELS:
            t = p["veto_temp"]
        p1, c1, p10, c10 = x.get("prod1y"), x.get("cons1y"), x.get("prod10y"), x.get("cons10y")
        return {
            "el_effekt": x.get("power"),
            "varmeeffekt_nibe": round(x["heatcap"], 2) if (x.get("freq") or 0) > 0 and x.get("heatcap") is not None
            else (0.0 if x.get("heatcap") is not None else None),
            "el_time": x.get("el_h"), "varme_time": x.get("heat_h"), "rumvarme_time": x.get("heat_hc_h"),
            "scop_1_aar": round(p1 / c1, 2) if p1 and c1 else None,
            "scop_10_aar": round(p10 / c10, 2) if p10 and c10 else None,
            "kort_tilstand": nibe.card_state(x), "driftsstatus": nibe.operation_text(x),
            "mal_forskydning": nibe.to_offset(t, p["rum_dag_basis"], p["basis_forskydning"], p["k_pr_trin"]),
            "afrimning": (x.get("defrost") or 0) > 0, "ventil_varmt_vand": int(x.get("priority") or 0) == 20,
            "varmt_vand_engangshaevning": nibe.boost_active(x.get("boost"), x.get("boost_options")),
            "dagperiode": self._is_day(now),
        }

    def _solar(self, now: datetime) -> dict[str, Any] | None:
        """Solvarme (skøn ud fra solfanger og solartankens bund)."""
        if not self.solar_collector:
            return None
        hass, ts = self.hass, now.timestamp()
        col, tank = _num(hass, self.solar_collector), _num(hass, self.solar_tank) if self.solar_tank else None
        dt = round(col - tank, 1) if None not in (col, tank) else None
        ids = self.ids
        start = _num(hass, ids.get("sol_start_dt", ""), nibe.SOLAR_START_DT) or nibe.SOLAR_START_DT
        stop = _num(hass, ids.get("sol_stop_dt", ""), nibe.SOLAR_STOP_DT) or nibe.SOLAR_STOP_DT
        maxc = _num(hass, ids.get("max_collector", ""), 125) or 125
        maxt = _num(hass, ids.get("max_tank", ""), 85) or 85
        cooling = (_num(hass, ids.get("solar_cooling", ""), 0) or 0) > 0
        self._sol_on = nibe.solar_active(self._sol_on, dt, col, tank, start, stop, maxc, maxt)
        self.sol_hours.update(ts, 1.0 if self._sol_on else 0.0)
        self.sol_day.update(now, self.sol_hours.total)
        self.sol_max.add(ts, col)
        return {"sol_delta_t": dt, "aktiv": self._sol_on,
                "sol_status": nibe.solar_text(self._sol_on, dt, col, tank, start, maxc, maxt, cooling),
                "solvarme_timer_i_dag": round(self.sol_day.value or 0.0, 2),
                "solfanger_max_24_t": self.sol_max.max()}

    async def _refresh_forecast(self) -> None:
        if not self.weather_entity:
            return
        now = dt_util.utcnow()
        if self._forecast_at and now - self._forecast_at < timedelta(minutes=15):
            return
        self._forecast_at = now
        try:
            resp = await self.hass.services.async_call(
                "weather", "get_forecasts", {"type": "hourly"},
                target={"entity_id": self.weather_entity}, blocking=True, return_response=True)
            full = resp[self.weather_entity]["forecast"]
            wst = self.hass.states.get(self.weather_entity)
            unit = wst.attributes.get("wind_speed_unit") if wst else None
            series, wx = [], []
            for f in full:
                t, v = dt_util.parse_datetime(str(f.get("datetime"))), f.get("temperature")
                if t is not None and v is not None:
                    series.append((t, float(v)))
                    cloud = f.get("cloud_coverage")
                    if cloud is None:
                        cloud = learning.CONDITION_CLOUD.get(f.get("condition"))
                    wx.append((t, float(v), learning.wind_ms(f.get("wind_speed"), unit),
                               float(cloud) if cloud is not None else None))
            self.forecast_temps, self.forecast_wx = series, wx
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Vejrprognose kunne ikke hentes: %s", err)

    def _drop_past_forecast(self, now: datetime) -> None:
        """Fjern overståede timer, så en gammel prognose (vejrtjenesten svarer ikke) løber tør i stedet for at styre."""
        since = now - timedelta(hours=1)
        self.forecast_temps = [f for f in self.forecast_temps if f[0] > since]
        self.forecast_wx = [f for f in self.forecast_wx if f[0] > since]
        near = self.forecast_temps[: int(self.p["vejr_horisont"])]
        self.forecast_min = min(t for _t, t in near) if near else None

    async def _async_update_data(self) -> dict[str, Any]:
        async with self._update_lock:
            return await self._compute()

    async def _compute(self) -> dict[str, Any]:
        hass, p, now = self.hass, self.p, dt_util.now()
        await self._refresh_forecast()
        self._drop_past_forecast(now)
        raw_slots = self._slots()
        cur_price = _num(hass, self.price_entity)
        ebus_ok = (st := hass.states.get(self.signal_entity)) is not None and st.state == "on"
        x = self._raw()
        outside = _num(hass, self.raw_entity("outside"))
        outside_b = outside if self.nibe else _num(hass, f"sensor.{self.ep}_broadcast_outsidetemp", outside)
        room = self._room_control(now)
        status = x.get("status") or ""
        if self._seed and ebus_ok:
            self._seed_basis()

        outside_now = outside
        slots = self._heat_slots(raw_slots, now, outside_now, self._room_flow_fn(), p)
        dhw_slots = self._heat_slots(raw_slots, now, outside_now, lambda _t: p["varmt_vand_basis"] + 5, p)
        heat_now = logic.price_now(slots, now)
        cur_price = heat_now if heat_now is not None else cur_price

        cur_raw_price = _num(hass, self.price_entity)
        level = logic.price_level(slots, now, p)
        rank = logic.price_rank(slots, now, cur_price)
        nd = logic.next_expensive(slots, now, p)
        ratio = round(nd[1] / cur_price, 2) if nd and cur_price and cur_price > 0 else 0.0

        prot = logic.protection(
            self._prot, ebus_ok=ebus_ok, price_ok=cur_price is not None and bool(slots),
            energyintegral=_num(hass, self.raw_entity("energyintegral"), 0) or 0,
            outside=outside, status=status,
            power=_num(hass, self.raw_entity("power"), 0) or 0, p=p)
        self._prot = prot

        wind_now, cloud_now = self._wx_now(now)
        tin_now = self._tin_set(now)
        eff_now = (self._effective(tin_now, outside_b, wind_now, cloud_now, now)
                   if outside_b is not None else None)
        eff_fc = None
        horizon = [w for w in self.forecast_wx[: int(p["vejr_horisont"])]]
        if horizon:
            eff_fc = min(self._effective(self._tin_set(t), temp, w or 0.0, c, t) for t, temp, w, c in horizon)
        paused = self.pause_until is not None and self.pause_until > now
        if self.hwc_day_prev and ebus_ok and not self._charging:      # HA blev genstartet under 'varmt vand nu'
            await self._hwc_day_end()
        home_at = await self._away_lifecycle(now, ebus_ok)
        wanted = logic.wanted_state(
            level=level, prot=prot, ude=self.sw["ude"], smart=self.sw["smart_prisstyring"], paused=paused,
            outside=eff_now, forecast_min=eff_fc if eff_fc is not None else self.forecast_min, next_dear=nd[0] if nd else None,
            forvarm_ratio=ratio, now=now, p=p, price_forvarm=self.sw["prisforvarmning"],
            weather_forvarm=self.sw["vejr_forvarmning"])
        age = (dt_util.utcnow() - self._state_since).total_seconds()
        state = logic.effective_state(wanted, self._state, age, p["min_tid_i_tilstand"] * 60, prot)
        if state != self._state:
            self._state, self._state_since = state, dt_util.utcnow()
            age = 0

        drop = self._night_drop(now)
        pn = {**p, "min_rumtemp": p["min_rumtemp"] - drop}       # natsænkning: kun den nedre grænse
        t_dag = logic.room_target(state, p["rum_dag_basis"], room, pn)
        t_nat = logic.room_target(state, p["rum_nat_basis"], room, pn)

        corr = self.room_corr if self._corr_active() else 0.0
        if state == "ude":
            t_dag, t_nat = (logic.away_low(t, corr, room, p["ude_min_rumtemp"]) for t in (t_dag, t_nat))

        # MPC: planlagt rumtemperatur erstatter de faste tillæg/fradrag (beskyttelser vinder altid)
        steps: list[mpc.PlanStep] = []
        plan_off = None
        self._shift_on = False
        if self.sw["mpc_planlaegning"]:
            hour_key = now.replace(minute=0, second=0, microsecond=0)
            if getattr(self, "_plan_hour", None) != hour_key:
                prev = [s for s in self.plan_steps if s.start == hour_key - timedelta(hours=1)]
                if prev:
                    self._plan_x0 = prev[0].x_end
                    self._plan_xm0 = prev[0].xm_end if self.rc and self.rc.get("two") else None
                self._plan_hour = hour_key
                self._pred_prev, self._pred = self._pred, None
            away_arg = (home_at, p["ude_min_rumtemp"]) if (state == "ude" and home_at) else None
            steps = await self._make_plan(now, raw_slots, outside_now, room, away_arg)
            got = self._plan_offset(now) if steps else None
            if got and away_arg:      # planen er regnet mod dagbasis: samme mål dag og nat
                plan_off = got[0]
                if got[1].shift is not None:      # rummålet, der giver den planlagte varme; aldrig under fraværets
                    t_dag = t_nat = max(logic._half(p["rum_dag_basis"] + got[1].shift + corr), t_dag)
                else:
                    t_dag = t_nat = logic.away_room_target(p["rum_dag_basis"] + plan_off, got[1].q, t_dag,
                                                           p["max_rumtemp"])
            elif got and state in logic.LEVELS and prot == "ok":
                plan_off = got[0]
                pp = self._plan_params()
                shift = got[1].shift
                if shift is not None:          # målet er et håndtag på varmen (se plan.Actuator)
                    self._shift_on = True
                    t_dag = logic.shifted_target(p["rum_dag_basis"], shift, room, pn)
                    t_nat = logic.shifted_target(p["rum_nat_basis"], shift, room, pn)
                    if self._pred is None:
                        act = self._actuator()
                        self._pred = {"i": int(now.timestamp() // 3600), "temp": self._tin_set(now) + plan_off,
                                      "shift": shift, "gain": act.gain, "cap": pp["cap"]}
                else:
                    t_dag = min(max(logic._half(p["rum_dag_basis"] + plan_off), pn["min_rumtemp"]), p["max_rumtemp"])
                    t_nat = min(max(logic._half(p["rum_nat_basis"] + plan_off), p["rum_nat_basis"] + pp["lo"] - drop),
                                p["rum_nat_basis"] + pp["hi"])
        away_info = None
        if state == "ude":
            t_dag, t_nat, away_info = self._away_targets(now, home_at, steps, plan_off, t_dag, t_nat, outside_now)
        t_dag, t_nat = self._recover_cap(now, state, level, t_dag, t_nat)
        t_vand = logic.water_target(state, self.sw["vand_plan"], self.lock_until, self.lock_target, now, p)
        t_dag, t_nat, t_vand = self._gentle(state, t_dag, t_nat, t_vand, now)
        held = self._startup_hold(state, home_at)
        if held:
            t_dag, t_nat = held
            self._slew = {}                    # næste trin regnes fra det, anlægget står på
            self._off_now = t_dag - self.room_corr - p["rum_dag_basis"]
        else:
            self._off_now = (t_dag - p["rum_dag_basis"] - (corr if state == "ude" else 0.0)) if plan_off is not None else 0.0
            t_dag, t_nat = self._correct_room(now, state, prot, room, t_dag, t_nat)

        deadlines = []
        for key, tk in (("vand_frist_1", "vand_frist_1_temp"), ("vand_frist_2", "vand_frist_2_temp")):
            hh, mm = (int(x) for x in self.times[key].split(":")[:2])
            deadlines.append((hh, mm, p[tk]))
        pw = {**p, **self._tank_params()}
        plan = logic.water_plan(dhw_slots, now, _num(hass, self.raw_entity("storage"), 45) or 45, deadlines, pw)
        block_start = logic.cheapest_block(dhw_slots, now, p["vand_blok_timer"])

        left = int(p["min_tid_i_tilstand"] - age / 60)
        data = {
            "level": level, "rank": rank, "wanted": wanted, "state": state, "protection": prot,
            "reason": logic.reason(state, wanted, prot, pause_until=self.pause_until,
                                   energyintegral=_num(hass, self.raw_entity("energyintegral"), 0) or 0,
                                   outside=outside, power=_num(hass, self.raw_entity("power"), 0) or 0,
                                   room=room, left_min=left, p=pn),
            "target_day": t_dag, "target_night": t_nat, "target_water": t_vand,
            "rum_korrektion": self.room_corr if self._corr_active() else 0.0,
            "plan": {**self._plan_outputs(steps, plan_off, now), "udluftning": self._air.active,
                     "status": self._plan_status(now, steps, plan_off, room, ebus_ok, raw_slots)},
            "next_dear": nd[0] if nd else None, "next_dear_avg": round(nd[1], 3) if nd else None,
            "forvarm_ratio": ratio or None, "forecast_min": self.forecast_min,
            "water_plan": ";".join(b.encode() for b in plan), "cheapest_block": block_start,
            "pause_until": self.pause_until,
        }
        data.update(await self._away_outputs(now, state, home_at, away_info, dhw_slots, ebus_ok))
        if self.nibe and isinstance(data.get("reason"), str):
            data["reason"] = data["reason"].replace("VRC700 røres ikke", "NIBE styrer selv (skyggedrift)")
        data["away"].update(self._away_savings(now, home_at if self.away["active"] else None, raw_slots, outside_now))

        self._learn(x, drv.basic(x, None, None), now, outside_now, self._room_measured(),
                    {"price": cur_raw_price, "off": self._off_now, "drop": self._night_drop(now)})
        await self._evaluate_history()
        data["backtest"] = self._backtest_outputs()
        data["learn"] = self._learn_outputs(now, outside_now)
        data["advice"] = self._advice_outputs(raw_slots)
        data.update(self._measure(x, raw_slots, _num(hass, self.price_entity), now))
        data["legionella_plan"] = self._legionella_plan(raw_slots, now)
        if self.nibe:
            data["nibe"] = self._nibe_outputs(x, now, t_dag, t_nat)
        data["solar"] = self._solar(now)
        await self._small_automations(x, now, ebus_ok, data)
        await self._mirror_out()

        if ebus_ok:
            await self._write_targets(t_dag, t_nat, t_vand)
            await self._water_automation(plan, state, block_start, now)
            self._legionella_start(data["legionella_plan"], state, now)
        if (dt_util.utcnow() - self._saved_at).total_seconds() > 300:
            await self._save()
        return data

    # ---- målere, afledte værdier ---------------------------------------------------
    def _measure(self, x: dict, slots: list[logic.Slot], price: float | None, now: datetime) -> dict[str, Any]:
        ts = now.timestamp()
        today = [sl.price for sl in slots if sl.start.astimezone(now.tzinfo).date() == now.date()]
        b = drv.basic(x, price, sum(today) / len(today) if today else None)

        def val(spec: str, ints: dict) -> float | None:
            kind, key = spec.split(":")
            v = {"raw": x, "basic": b, "int": ints}[kind].get(key)
            return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None

        for k, _n, spec, *_ in INTEGRATORS:
            if self.nibe and k in NIBE_COUNTERS:
                spec = f"raw:{NIBE_COUNTERS[k]}"
            self.integrators[k].update(ts, val(spec, {}))
        ints = {k: o.total for k, o in self.integrators.items()}
        for k, _n, _c, spec, *_ in PERIODS:
            self.periods[k].update(now, val(spec, ints))
        for k, _n, _h, spec, *_ in WINDOWS:
            self.windows[k].add(ts, val(spec, ints))
        m = {k: o.value for k, o in self.periods.items()}
        w = self.windows
        m["rumvarme_24t"], m["rumvarme_24t_cov"] = w["rumvarme_24_t"].change(), w["rumvarme_24_t"].coverage(ts)
        m["udetemp_24t"] = w["udetemp_24_t_middel"].mean_step(ts)
        years = None
        if self.install_date:
            try:
                years = (now - dt_util.as_local(datetime.fromisoformat(self.install_date + "T00:00:00+00:00"))).total_seconds() / 31557600
            except ValueError:
                years = None
        rad_p = _num(self.hass, self.rad_power) if self.rad_power else None
        rad_on = None
        if self.rad_switch and (st := self.hass.states.get(self.rad_switch)):
            rad_on = st.state != "off"
        ctx = {"scop_start": self.scop_start, "flow_type": self.sel["flow_maal_type"], "pump_card": self.pump_card,
               "radiator_power": rad_p, "radiator_on": rad_on, "radiator_card": self.texts["radiatorpumpe_effekt_flow_kort"],
               "abon_fordeling": self.sel["abonnement_fordeling"], "kurve_sidst": self.curve_at, "now": now,
               "install_years": years}
        d = drv.derived(x, b, m, self.p, ctx)
        return {"basic": b, "derived": d,
                "integrators": ints, "periods": m,
                "windows": {k: {"change": w[k].change(), "mean": w[k].mean_step(ts), "cov": w[k].coverage(ts)} for k in w},
                "pump_card_text": ",".join(f"{k}:{int(v)}" for k, v in sorted(self.pump_card.items())),
                "scop_start_ts": self.scop_start_ts, "leg_last": self.leg_last,
                "lock_until": self.lock_until, "last_charged": self.last_charged, "curve_at": self.curve_at,
                "curve_last": self.curve_last}

    # ---- legionella ----------------------------------------------------------------
    def _legionella_plan(self, slots: list[logic.Slot], now: datetime) -> datetime | None:
        tom = self.hass.states.get(self.tomorrow_entity)
        p, out = self.p, _num(self.hass, self.raw_entity("outside"))
        lf = lambda _t: p["legionella_temp"]  # noqa: E731
        adj = lambda s: self._heat_slots(s, now, out, lf, p)  # noqa: E731
        return logic.legionella_plan(
            adj(self._slots_of(self.price_entity)), adj(self._slots_of(self.tomorrow_entity)), adj(self._slots_of(self.forecast_entity)),
            tom is not None and tom.state == "on", now,
            self.leg_last or (now - timedelta(days=p["legionella_interval"] - p["legionella_vindue"])),
            self.p, enabled=self.sw["legionella"])

    def _legionella_start(self, plan: datetime | None, state: str, now: datetime) -> None:
        # NIBE: legionella er uafhængig af prisstyringen og kører også i skyggedrift ('fra') og uden vandplan
        allowed = state in logic.LEVELS or (self.nibe and state == "fra")
        if (self._charging or not (self.sw["legionella"] and (self.sw["vand_plan"] or self.nibe)) or not allowed
                or plan is None or not (plan <= now < plan + timedelta(minutes=15))):
            return
        if self.leg_attempt and (now - self.leg_attempt) <= timedelta(hours=20):
            return
        self._charging = True
        self.spawn(self._legionella_run(now))

    async def _legionella_run(self, now: datetime) -> None:
        maal, maxtid = float(self.p["legionella_temp"]), int(self.p["legionella_max_tid"])
        try:
            self.leg_attempt = now
            self.lock_target, self.lock_until = maal, now + timedelta(minutes=maxtid + 30)
            await self._save()
            await self.async_request_refresh()
            for _ in range(36):
                if self._hwc_target_set(maal):
                    break
                await asyncio.sleep(5)
            await self._hw_load()
            self.last_charged = dt_util.now()
            await asyncio.sleep(120)
            reached = False
            for _ in range(maxtid * 2):
                if (_num(self.hass, self.raw_entity("storage"), 0) or 0) >= maal - 0.5:
                    reached = True
                    break
                await asyncio.sleep(30)
            if reached:
                self.leg_last = dt_util.now()
            else:
                await self._notify("Legionella ikke gennemført", f"Beholderen nåede kun {_num(self.hass, self.raw_entity('storage'))} °C af "
                               f"{maal:g} °C på {maxtid} min. Der prøves igen tidligst om 20 timer.", "vp_legionella")
        except asyncio.CancelledError:      # genindlæsning: må prøves igen med det samme, ikke først om 20 timer
            if self.leg_last is None or self.leg_last < now:
                self.leg_attempt = None
            raise
        finally:
            self.lock_until = dt_util.now()
            self._charging = False
            await self._save()

    # ---- fravær med hjemkomst ------------------------------------------------------
    def _home_at(self, now: datetime) -> datetime | None:
        h = self.datetimes.get("hjemkomst")
        return h if (h is not None and h > now) else None

    async def _away_lifecycle(self, now: datetime, ebus_ok: bool) -> datetime | None:
        """Start/slut på fravær. Returnerer hjemkomsttidspunktet, hvis fraværet er aktivt og har et."""
        a = self.away
        home = self.datetimes.get("hjemkomst")
        if self.sw["ude"] and home is not None and home <= now:
            if a["active"]:                       # hjemkomsttidspunktet er nået: normal drift
                self.sw["ude"] = False
                await self._logbook("Varmepumpe", f"Fravær slut ved hjemkomst {dt_util.as_local(home):%d/%m %H:%M}")
            else:                                 # slået til med en gammel dato: glem den
                self.datetimes["hjemkomst"] = None
        if self.sw["ude"] and not a["active"]:
            if not ebus_ok:
                return None                       # prøv igen, når eBUS svarer
            cur = self._hwc_mode()
            a.update(AWAY_DEFAULT, active=True, hwc_prev=cur if cur in ("auto", "day") else "auto",
                     since=now.isoformat())
            await self._hwc_off()
            await self._logbook("Varmepumpe", "Fravær startet – fraværstemperatur, brugsvand slukket")
            await self._save()
        elif not self.sw["ude"] and a["active"]:
            await self._away_end()
            return None
        if not a["active"]:
            return None
        if not a.get("since"):                    # fravær startet før denne version
            a["since"] = now.isoformat()
        home_at = self._home_at(now)
        hts = home_at.timestamp() if home_at else None
        # hjemkomst udsat (eller fjernet), efter at brugsvandet er tændt for den gamle: sluk igen
        if (not a["hwc_off"] and not self._charging and a["water_done_for"] != hts
                and (home_at is None or home_at - now > timedelta(hours=self.p["vand_soegevindue"] + 1))):
            await self._hwc_off()
        return home_at

    def _hwc_mode(self) -> str:
        if self.nibe:
            return "auto"
        return (self.hass.states.get(self.e("hwcopmode")) or _Dummy).state

    async def _hwc_off(self) -> None:
        if not self.nibe:     # NIBE: start-/stoptemperatur sættes lavt af _write_targets
            await self._publish("HwcOpMode", "off")
        self.away["hwc_off"] = True

    async def _hwc_restore(self) -> None:
        if self.away["hwc_off"]:
            if not self.nibe:
                await self._publish("HwcOpMode", self.away.get("hwc_prev") or "auto")
            self.away["hwc_off"] = False

    async def _away_end(self) -> None:
        await self._hwc_restore()
        prev = self.away.get("hwc_prev")
        # efter hjemkomst: hold ankomsttemperaturen, mens strømmen er dyr (højst et døgn)
        rec = (dt_util.now() + timedelta(hours=24)).isoformat() if self.p["fravaer_ankomst_under"] > 0 else None
        self.away = dict(AWAY_DEFAULT, hwc_prev=prev, recover_until=rec)
        self.datetimes["hjemkomst"] = None        # ryd hjemkomsttid efter brug
        await self._save()

    def _recover_cap(self, now: datetime, state: str, level: str, t_dag: float, t_nat: float) -> tuple[float, float]:
        """Efter hjemkomst: hold ankomsttemperaturen (basis − fald), mens prisniveauet er dyrt (højst et døgn).

        Ved normal eller billig pris slippes holdet med det samme.
        """
        until = self.away.get("recover_until")
        if not until or self.away["active"]:
            return t_dag, t_nat
        end = dt_util.parse_datetime(until)
        if end is None or now >= end or level in ("billig", "normal") or state not in logic.LEVELS:
            if state != "ude":
                self.away["recover_until"] = None
            return t_dag, t_nat
        cap = logic._half(self.p["rum_dag_basis"] - self.p["fravaer_ankomst_under"])
        return min(t_dag, cap), min(t_nat, cap)

    def _away_targets(self, now: datetime, home_at: datetime | None, steps: list, plan_off: float | None,
                      t_dag: float, t_nat: float, outside: float | None) -> tuple[float, float, dict]:
        """Rummålet under fravær: fraværstemperatur, og genopvarmning før hjemkomst (MPC eller skøn)."""
        p = self.p
        fr = p["ude_min_rumtemp"]
        info: dict[str, Any] = {"reheat_at": None, "expect": None, "planned": plan_off is not None}
        if home_at is None:
            return t_dag, t_nat, info
        if plan_off is not None and steps:
            ai = next((i for i, s in enumerate(steps)
                       if s.start + timedelta(hours=1) > home_at - logic.ARRIVAL_LEAD), None)
            if ai is not None:
                arr = steps[ai]
                info["expect"] = round(p["rum_dag_basis"] + arr.x_end, 1)
                floor = min(fr - p["rum_dag_basis"], 0.0) + 0.05
                j = ai                            # genopvarmning = fra sidste time på fraværstemperaturen før ankomst
                while j >= 0 and steps[j].x_end > floor:
                    j -= 1
                if j < 0:                         # når ikke ned på fraværstemp.: den sammenhængende stigning
                    j = ai
                    while j >= 0 and steps[j].x_end > steps[j].x_start + 0.02:
                        j -= 1
                if j < ai:
                    info["reheat_at"] = steps[j + 1].start
            return t_dag, t_nat, info
        pp = self._plan_params()
        arrive = p["rum_dag_basis"] - p["fravaer_ankomst_under"]
        hrs = logic.reheat_hours(arrive - fr, pp["cap"], pp["a"], pp["qmax"], p["rum_dag_basis"],
                                 outside if outside is not None else 0.0)
        if (lever := self._actuator()):
            hrs = max(hrs, logic.reheat_by_target(fr - p["rum_dag_basis"], arrive - p["rum_dag_basis"],
                                                  arrive - p["rum_dag_basis"] - self.room_corr, pp["cap"], lever.gain))
        info["reheat_at"] = home_at - logic.ARRIVAL_LEAD - timedelta(hours=hrs)
        if now >= info["reheat_at"]:              # som planen: op på ankomsttemperaturen (også om natten)
            t_dag = max(t_dag, logic._half(arrive))
            t_nat = max(t_nat, logic._half(arrive))
        return t_dag, t_nat, info

    async def _away_outputs(self, now: datetime, state: str, home_at: datetime | None, info: dict | None,
                            dhw_slots: list[logic.Slot], ebus_ok: bool) -> dict[str, Any]:
        """Status for fravær + brugsvand før hjemkomst (opladning og besked)."""
        p, a = self.p, self.away
        out = {"away_status": "fra", "away": {"fravaerstemp": p["ude_min_rumtemp"],
                                              "ankomst_temp": p["rum_dag_basis"] - p["fravaer_ankomst_under"]}}
        if not a["active"]:
            if a.get("recover_until"):
                cap = logic._half(p["rum_dag_basis"] - p["fravaer_ankomst_under"])
                out["away_status"] = f"hjemme · holder {cap:g} °C til billig strøm"
                out["away"]["holder_til"] = a["recover_until"]
            return out
        attrs = out["away"]
        attrs["hjemkomst"] = home_at.isoformat() if home_at else None
        if home_at is None or state != "ude":
            out["away_status"] = "ude"
            return out
        hts = home_at.timestamp()
        # rummet
        if info:
            attrs["genopvarmning_start"] = info["reheat_at"].isoformat() if info.get("reheat_at") else None
            attrs["forventet_temp_ankomst"] = info.get("expect")
            attrs["planlagt_af"] = "MPC-plan" if info.get("planned") else "skøn (uden plan)"
        reheating = bool(info and info.get("reheat_at") and info["reheat_at"] <= now)
        if reheating and a["reheat_notified_for"] != hts:
            a["reheat_notified_for"] = hts
            exp = info.get("expect")
            await self._push("Varmepumpe: genopvarmning startet",
                             f"Huset varmes op til hjemkomst {self._fmt(home_at)}."
                             + (f" Forventet ca. {exp:g} °C ved ankomst." if exp is not None else ""))
            await self._save()
        # brugsvandet
        storage = _num(self.hass, self.raw_entity("storage"), 45) or 45
        since = dt_util.parse_datetime(a.get("since") or "") or now
        leg = bool(self.sw["legionella"]) and (home_at - since) > timedelta(days=p["fravaer_legionella_dage"])
        attrs["fravaer_dage"] = round((home_at - since).total_seconds() / 86400, 1)
        req = float(p["legionella_temp"] if leg else p["varmt_vand_basis"])
        blocks = logic.water_plan_until(dhw_slots, now, storage, home_at, req, {**p, **self._tank_params()})
        blk = blocks[0] if blocks else None
        attrs.update(vand_maal=req, legionella=leg, beholder=storage,
                     vand_start=(datetime.fromtimestamp(blk.start, now.tzinfo).isoformat()
                                 if blk and blk.status in ("plan", "nu") else None))
        done = a["water_done_for"] == hts
        attrs["vand_klar"] = done
        if (not done and blk and blk.status in ("plan", "nu") and ebus_ok and not self._charging
                and blk.start <= now.timestamp() < blk.start + 900):
            self._charging = True
            self.spawn(self._away_water_run(float(blk.target), leg, hts))
        if self._charging and not done:
            out["away_status"] = "varmer brugsvand"
        elif reheating:
            out["away_status"] = "genopvarmer" + (" · vand klar" if done else "")
        else:
            out["away_status"] = "holder fraværstemperatur"
        out["reason"] = (f"Fravær til {self._fmt(home_at)} – {out['away_status']}"
                         + ("" if reheating else f" ({p['ude_min_rumtemp']:g} °C, brugsvand slukket)"))
        return out

    def _away_savings(self, now: datetime, home_at: datetime | None, slots: list[logic.Slot],
                      outside: float | None) -> dict[str, Any]:
        """Skønnet besparelse ved fravær: til hjemkomst, eller for 3 døgn som eksempel. Genberegnes pr. kvarter."""
        p = self.p
        key = (now.timestamp() // 900, home_at and home_at.timestamp(), p["ude_min_rumtemp"], p["rum_dag_basis"],
               p["rum_nat_basis"], p["varmt_vand_basis"], p["fravaer_ankomst_under"])
        if getattr(self, "_sv_key", None) == key:
            return self._sv_val
        n = int(min(max((home_at - now).total_seconds() / 3600, 1), 21 * 24)) if home_at else 72
        by_hour: dict[datetime, list[float]] = {}
        for sl in slots:
            by_hour.setdefault(sl.start.astimezone(now.tzinfo).replace(minute=0, second=0, microsecond=0), []).append(sl.price)
        known = [sum(v) / len(v) for v in by_hour.values()]
        mean_price = sum(known) / len(known) if known else 2.0
        temps = self.forecast_temps or ([(now, outside)] if outside is not None else [])
        wind_now, cloud_now = self._wx_now(now)
        flow = self._room_flow_fn()
        start = now.replace(minute=0, second=0, microsecond=0)
        hours = []
        for t in _hours_from(start, n):
            mid = t + timedelta(minutes=30)
            to = logic.temp_at(temps, mid)
            if to is None:
                return {}
            near = min(self.forecast_wx, key=lambda w: abs((w[0] - mid).total_seconds())) if self.forecast_wx else None
            wind = near[2] if near and near[2] is not None and abs((near[0] - mid).total_seconds()) < 7200 else wind_now
            cloud = near[3] if near and abs((near[0] - mid).total_seconds()) < 7200 else cloud_now
            sun = learning.solar_index(learning.solar_elevation(
                self.hass.config.latitude, self.hass.config.longitude, mid), cloud)
            base = self._tin_set(mid)
            pr = by_hour.get(t)
            hours.append(logic.SavingHour(base, to, self.demand.predict(base, to, wind, sun),
                                          self.cop_learner.cop(to, flow(to), logic.cop_at),
                                          sum(pr) / len(pr) if pr else mean_price))
        pp, tp = self._plan_params(), self._tank_params()
        res = logic.away_savings(
            hours, away_temp=p["ude_min_rumtemp"], a=pp["a"], cap=pp["cap"], qmax=pp["qmax"],
            tank_temp=_num(self.hass, self.raw_entity("storage"), p["varmt_vand_basis"]) or p["varmt_vand_basis"],
            tank_target=p["varmt_vand_basis"], tank_loss_kh=tp["vand_afkoling"], tank_kwh_k=tp["vand_kwh_pr_k"],
            arrival_drop=p["fravaer_ankomst_under"])
        out: dict[str, Any] = {}
        if res:
            out = {f"besparelse_{k}": v for k, v in res.items()}
            out["besparelse_periode"] = "til hjemkomst" if home_at else "3 døgns fravær (eksempel)"
            out["besparelse_kendte_priser_pct"] = round(100 * sum(1 for t in _hours_from(start, n) if t in by_hour) / n)
            out["besparelse_tillid"] = round(min(self.demand.confidence(), self.cop_learner.confidence()), 2)
        self._sv_key, self._sv_val = key, out
        return out

    async def _away_water_run(self, target: float, legionella: bool, hts: float) -> None:
        """Brugsvand før hjemkomst: tænd varmtvandet igen, oplad til målet og giv besked."""
        maxtid = int(self.p["legionella_max_tid"] if legionella else 240)
        now = dt_util.now()
        try:
            await self._hwc_restore()
            if legionella:
                self.leg_attempt = now
            self.lock_target, self.lock_until = target, now + timedelta(minutes=maxtid + 30)
            await self._save()
            await self.async_request_refresh()
            for _ in range(36):
                if self._hwc_target_set(target):
                    break
                await asyncio.sleep(5)
            await self._hw_load()
            self.last_charged = dt_util.now()
            await asyncio.sleep(120)
            reached = False
            for _ in range(maxtid * 2):
                if (_num(self.hass, self.raw_entity("storage"), 0) or 0) >= target - 0.5:
                    reached = True
                    break
                if not self.away["active"]:
                    return
                await asyncio.sleep(30)
            self.away["water_done_for"] = hts
            home = datetime.fromtimestamp(hts, dt_util.get_default_time_zone())
            if reached:
                if legionella:
                    self.leg_last = dt_util.now()
                await self._push("Varmepumpe: varmt vand klar",
                                 f"Beholderen er på {target:g} °C{' (legionella gennemført)' if legionella else ''} "
                                 f"til hjemkomst {self._fmt(home)}.")
            else:
                await self._push("Varmepumpe: varmt vand ikke nået",
                                 f"Beholderen nåede kun {_num(self.hass, self.raw_entity('storage'))} °C af {target:g} °C "
                                 f"på {maxtid} min. Varmtvandet er tændt igen til hjemkomst {self._fmt(home)}.")
        except asyncio.CancelledError:      # genindlæsning: må prøves igen med det samme, ikke først om 20 timer
            if self.leg_last is None or self.leg_last < now:
                self.leg_attempt = None
            raise
        finally:
            self.lock_until = dt_util.now()
            self._charging = False
            await self._save()

    async def async_set_legionella_done(self, when: datetime | None = None) -> None:
        """Registrér en legionella som gennemført (fx en kørsel der blev afbrudt, men nåede tæt på målet)."""
        when = when or dt_util.now()
        if when.tzinfo is None:
            when = when.replace(tzinfo=dt_util.get_default_time_zone())
        self.leg_last = when
        self.leg_attempt = when
        await self._save()
        await self._logbook("Varmepumpe", f"Legionella registreret som gennemført {dt_util.as_local(when):%d/%m %H:%M}")
        await self.async_refresh()

    async def async_set_datetime(self, key: str, value: datetime | None) -> None:
        self.datetimes[key] = value
        await self._save()
        await self.async_refresh()

    async def async_home_now(self) -> None:
        """'Jeg er hjemme': afslut fravær nu, normal drift og varmt vand nu (hvis beholderen er under basis)."""
        was = self.sw["ude"] or self.away["active"]
        self.sw["ude"] = False
        if self.away["active"]:
            await self._away_end()
        await self.async_refresh()
        if not was or self._charging:
            return
        basis = float(self.p["varmt_vand_basis"])
        if (_num(self.hass, self.raw_entity("storage"), 0) or 0) < basis - 2:
            self._charging = True
            await self._start_charge(basis, dt_util.now() + timedelta(hours=2))

    def _fmt(self, t: datetime) -> str:
        lt, today = dt_util.as_local(t), dt_util.now().date()
        day = "i dag" if lt.date() == today else ("i morgen" if lt.date() == today + timedelta(days=1)
                                                 else f"{lt:%d/%m}")
        return f"{day} kl. {lt:%H:%M}"

    async def _push(self, title: str, message: str) -> None:
        """Besked til telefonen via den valgte notify-tjeneste (tekst 'VP besked-tjeneste'), ellers i HA."""
        svc = (self.texts.get("besked_tjeneste") or "").strip()
        if svc.startswith("notify."):
            svc = svc.split(".", 1)[1]
        if svc and self.hass.services.has_service("notify", svc):
            try:
                await self.hass.services.async_call("notify", svc, {"title": title, "message": message})
                return
            except Exception:  # noqa: BLE001 – falder tilbage til HA-notifikation
                _LOGGER.exception("Besked via notify.%s fejlede", svc)
        await self._notify(title, message)

    # ---- små automationer ----------------------------------------------------------
    async def _small_automations(self, x: dict, now: datetime, ebus_ok: bool, data: dict) -> None:
        hass = self.hass
        status = x.get("status") or ""
        # kurvelog
        cv = x.get("curve")
        if cv is not None and abs(cv - self.curve_last) > 0.01:
            if self.curve_at is not None or self.curve_last:
                await self._logbook("Varmekurve", f"ændret fra {self.curve_last:g} til {cv:g}", self.raw_entity("curve"))
            self.curve_last, self.curve_at = cv, now
        # pumpekort (flow pr. 5 %-trin af pumpens effekt)
        fl, pw = x.get("buildingflow"), x.get("pumppower")
        pst = hass.states.get(self.raw_entity("pumppower"))
        if fl and fl > 100 and pw is not None and pst and (dt_util.utcnow() - pst.last_changed).total_seconds() < 900:
            self.pump_card = drv.pump_card_update(self.pump_card, int(round(pw / 5) * 5), fl)
        # elpatron-advarsel
        if "immersion_heater_active" in status:
            self._el_at = self._el_at or now
            if not self._el_notified and (now - self._el_at) >= timedelta(minutes=2):
                self._el_notified = True
                await self._notify("Varmepumpe: elpatron kører", f"Elpatronen er startet ({status}) kl. {now:%H:%M}. Ude {x.get('outside')} °C, "
                               f"EnergyIntegral {x.get('energyintegral')} °min, styring: {data.get('state')}.", "vp_elpatron")
        else:
            self._el_at, self._el_notified = None, False
        # radiatorpumpe: sluk under varmt vand
        if self.rad_switch and (rs := hass.states.get(self.rad_switch)):
            feature = self.sw["stop_radiatorpumpe_under_varmt_vand"]
            hwc = status.startswith("hwc")
            lost = (not ebus_ok) or status in ("", "unknown", "unavailable")
            self._lost_at = (self._lost_at or now) if lost else None
            svc = lambda s: hass.services.async_call("switch", s, {"entity_id": self.rad_switch})  # noqa: E731
            if rs.state == "on" and feature and hwc and not lost:
                await svc("turn_off")
                self._pump_off_at = now
            elif rs.state == "off":
                if not feature:
                    await svc("turn_on")
                else:
                    if not hwc and status != "deicing_active":
                        self._hwc_end_at = self._hwc_end_at or now
                    else:
                        self._hwc_end_at = None
                    off_for = now - (self._pump_off_at or now)
                    if ((self._hwc_end_at and now - self._hwc_end_at >= timedelta(minutes=1))
                            or off_for >= timedelta(minutes=60)
                            or (self._lost_at and now - self._lost_at >= timedelta(minutes=3))):
                        await svc("turn_on")
                        self._pump_off_at = self._hwc_end_at = None
            else:
                self._pump_off_at = self._hwc_end_at = None

    # ---- skrivning til VRC700 ------------------------------------------------
    async def _publish(self, param: str, payload: str, *, get: bool = True) -> None:
        base = f"{self.mqtt_prefix}/{self.circuit}/{param}"
        await mqtt.async_publish(self.hass, f"{base}/set", payload)
        if get:
            await asyncio.sleep(2)
            await mqtt.async_publish(self.hass, f"{base}/get", "")

    def _seed_basis(self) -> None:
        """Første start: basis = det VRC700 står på nu, så styringen tager over uden spring."""
        lims = {k: (lo, hi, st) for k, _n, lo, hi, st, _u, _d in NUMBERS}
        for key, ent in list(self._seed.items()):
            v = _num(self.hass, ent)
            if v is None:
                continue
            lo, hi, st = lims[key]
            self.p[key] = float(min(max(round(v / st) * st, lo), hi))
            del self._seed[key]
            _LOGGER.info("Basis %s sat fra anlægget: %s", key, self.p[key])

    def _ramp(self, now: datetime) -> float:
        days = (now - self.ctrl_since).total_seconds() / 86400 if self.ctrl_since else 0.0
        return logic.ramp_factor(days, self.demand.confidence(), self.p["indkoering_dage"])

    def _gentle(self, state: str, day: float, night: float, water: float,
                now: datetime) -> tuple[float, float, float]:
        """Små ændringer: afvigelser fra basis dæmpes i indkøringen, og rummet flyttes højst 0,5 K pr. 30 min
        (1 K, når planen flytter målet: det er planens mindste trin, og halve skridt gav flere skrivninger).

        Gælder kun prisstyringens niveauer; ude/pause/fejlsikring slår igennem med det samme.
        Ved normal eller billig pris springes rummet dog straks op til basis, hvis det ligger under
        (fx efter fravær eller en dyr periode), se ``logic.recover_to_base``.
        """
        p = self.p
        if state not in logic.LEVELS:
            self._slew = {k: (v, None) for k, v in (("day", day), ("night", night))}
            return day, night, water
        if self.ctrl_since is None:
            self.ctrl_since = now
        ramp = self._ramp(now)
        day = logic.soften(day, p["rum_dag_basis"], ramp, 0.5, self._shift_on)
        night = logic.soften(night, p["rum_nat_basis"], ramp, 0.5, self._shift_on)
        if not self.sw["vand_plan"]:
            water = int(logic.soften(water, p["varmt_vand_basis"], ramp, 1))
        out = []
        for key, ent, t, base in (("day", "z1daytemp", day, p["rum_dag_basis"]),
                                  ("night", "z1nighttemp", night, p["rum_nat_basis"])):
            cur = self._nibe_room_now() if self.nibe else _num(self.hass, self.e(ent))
            if cur is not None and self._corr_active():
                cur -= self.room_corr       # anlæggets værdi indeholder korrektionen
            prev, at = self._slew.get(key, (cur, None))
            jump = logic.recover_to_base(state, t, base, prev)
            if jump is not None:
                self._slew[key] = (jump, now)
                out.append(jump)
                continue
            new = logic.limit_step(t, prev, at, now, 1.0 if self._shift_on else 0.5, timedelta(minutes=30))
            if new != prev:
                at = now
            self._slew[key] = (new, at)
            out.append(new)
        return out[0], out[1], water

    def _startup_hold(self, state: str, home_at: datetime | None) -> tuple[float, float] | None:
        """Anlæggets egne rummål lige efter opstart, til rumføler og plan er klar.

        Forbindelsen til anlægget er tit klar før rumføleren. Uden føler er der ingen plan, og de faste tillæg ville
        kortvarigt flytte rummålet og starte kompressoren uden grund.
        """
        if self._shift_on or home_at or state not in logic.LEVELS or not self.sw["mpc_planlaegning"] \
                or self._actuator() is None or dt_util.utcnow() - self._started_at > STARTUP_WAIT:
            return None
        day, night = (_num(self.hass, self.e(k)) for k in ("z1daytemp", "z1nighttemp"))
        return (day, night) if day is not None and night is not None else None

    def _corr_active(self) -> bool:
        """Selvjustering kræver en valgt rumføler; NIBE styres med forskydning og er ikke omfattet."""
        return bool(self.room_sensor) and not self.nibe and self.sw["rum_selvjustering"]

    def _correct_room(self, now: datetime, state: str, prot: str, room: float | None,
                      day: float, night: float) -> tuple[float, float]:
        """Læg den lærte korrektion på rummålene, og juster den højst hver anden time.

        Kun prisstyringens niveauer: fravær, pause, slukket og fejlsikring røres ikke.
        """
        if not self._corr_active() or state not in logic.LEVELS:
            return day, night
        waited = self.room_corr_at is None or now - self.room_corr_at >= logic.CORR_WAIT
        if room is not None and prot == "ok" and waited:
            if self._shift_on:      # målet er et håndtag: sammenlign med planens temperatur, ikke med målet
                act = self._actuator()
                new, self.plan_bias = logic.correct_by_plan(self.room_corr, self.plan_bias, self._cap() / act.gain)
            else:
                new = logic.room_correction(self.room_corr, room, day if self._is_day(now) else night,
                                            self._tin_set(now))
            if new != self.room_corr:
                self.room_corr, self.room_corr_at = new, now
        return day + self.room_corr, night + self.room_corr

    def _nibe_room_now(self) -> float | None:
        """Det rummål (°C), NIBEs nuværende varmeforskydning svarer til."""
        off = _num(self.hass, self.ids["offset"])
        if off is None:
            return None
        p = self.p
        return nibe.from_offset(off, p["rum_dag_basis"], p["basis_forskydning"], p["k_pr_trin"])

    def _hwc_target_set(self, target: float) -> bool:
        """Har anlægget fået det nye varmtvandsmål?"""
        if self.nibe:
            stop, _start = nibe.water_setpoints(target, self.p["vand_hysterese"])
            return _num(self.hass, self.ids["stop_normal"], 0) == float(stop)
        return _num(self.hass, self.e("hwctempdesired"), 0) == float(target)

    async def _hw_load(self) -> None:
        """Start en opladning af varmtvandsbeholderen nu."""
        if not self.nibe:
            await self._publish("HwcSFMode", "load")
            return
        # NIBE: starttemperaturen lægges lige under stop, til målet er nået (højst 3 t)
        self._force_until = dt_util.now() + timedelta(hours=3)
        self.hass.async_create_task(self.async_request_refresh())

    async def _nibe_set(self, domain: str, entity_id: str, value) -> bool:
        try:
            if domain == "number":
                await self.hass.services.async_call("number", "set_value", {"entity_id": entity_id, "value": value},
                                                    blocking=True)
            else:
                await self.hass.services.async_call("select", "select_option",
                                                    {"entity_id": entity_id, "option": value}, blocking=True)
            self._last_written[entity_id] = value if isinstance(value, (int, float)) else 0.0
            return True
        except Exception as err:  # noqa: BLE001 – myUplink kan afvise kald (fx kvote); prøves igen næste minut
            _LOGGER.warning("NIBE: kunne ikke sætte %s til %s: %s", entity_id, value, err)
            return False

    async def _write_targets_nibe(self, day: float, night: float, water: float) -> None:
        """NIBE: varmeforskydning (rum) og stop-/starttemperatur Normal (varmt vand). Skriver kun ved ændring.

        Skyggedrift: når smart prisstyring er slukket, skrives intet (kun basisværdierne én gang ved
        slukning), og NIBEs egne værdier spejles til basis, så ændringer i myUplink-appen bevares."""
        hass, p, ids, now = self.hass, self.p, self.ids, dt_util.now()
        cur_off = _num(hass, ids["offset"])
        cur_stop, cur_start = _num(hass, ids["stop_normal"]), _num(hass, ids["start_normal"])
        locked = self.lock_until is not None and self.lock_until > now
        if self._state == "fra" and locked and self._charging:
            # legionella i skyggedrift: kun varmt vand (niveau Normal, start lige under stop); rummet røres ikke
            if not self._nibe_active:
                dem = hass.states.get(ids["demand"])
                self._nibe_prev_demand = dem.state if (dem and dem.state not in ("unknown", "unavailable")) else None
                self._nibe_active = True
                await self._save()
            await self._nibe_write(None, *nibe.water_setpoints(self.lock_target, 1), "Normal")
            return
        if self._state == "fra":
            if self._nibe_active:            # slukket: tilbage til basis (og NIBEs eget niveau), til det er sket
                stop, start = nibe.water_setpoints(p["varmt_vand_basis"], p["vand_hysterese"])
                off = int(p["basis_forskydning"])
                ok = await self._nibe_write(off, stop, start, self._nibe_prev_demand)
                dem = hass.states.get(ids["demand"])
                # myUplink viser først nye værdier efter et stykke tid: kun færdig, når intet er sendt i 3 min
                # og NIBE viser basis (ellers kan en netop sendt fraværsværdi dukke op bagefter)
                quiet = self._since_sent() > 180
                if ok and quiet and cur_off == off and cur_stop == stop and cur_start == start and (
                        not self._nibe_prev_demand or (dem and dem.state == self._nibe_prev_demand)):
                    self._nibe_active = False
                    await self._save()
                return                       # ingen spejling, før NIBE står på basis igen
            if (dt_util.utcnow() - self._state_since).total_seconds() > 180 and self._since_sent() > 600:
                if cur_off is not None and nibe.OFFSET_MIN <= cur_off <= nibe.OFFSET_MAX:
                    p["basis_forskydning"] = float(round(cur_off))
                if cur_stop is not None and 35 <= cur_stop <= 60:
                    p["varmt_vand_basis"] = float(round(cur_stop))
                if cur_stop is not None and cur_start is not None and 3 <= cur_stop - cur_start <= 15:
                    p["vand_hysterese"] = float(round(cur_stop - cur_start))
            return
        if self._seed:
            return
        if not self._nibe_active:
            dem = hass.states.get(ids["demand"])
            self._nibe_prev_demand = dem.state if (dem and dem.state not in ("unknown", "unavailable")) else None
            self._nibe_active = True
            await self._save()
        t = day if self._is_day(now) else night
        if self.veto_until and self.veto_until > now and self._state in logic.LEVELS:
            t = p["veto_temp"]
        off = nibe.to_offset(t, p["rum_dag_basis"], p["basis_forskydning"], p["k_pr_trin"])
        if locked and self._charging:        # opladning/legionella: mindst låsemålet (også uden vandplan)
            water = max(water, self.lock_target)
        locked = locked or (
            self._force_until is not None and self._force_until > now)
        if self.away["active"] and self.away["hwc_off"] and not self._charging:
            stop, start = nibe.HWC_OFF
        else:
            stop, start = nibe.water_setpoints(water, 1 if locked else p["vand_hysterese"])
        storage = _num(hass, ids["storage"])
        if self._force_until and (self._force_until <= now or (storage is not None and storage >= stop - 0.5)):
            self._force_until = None
        await self._nibe_write(off, stop, start, "Normal")

    def _since_sent(self) -> float:
        """Sekunder siden integrationen sidst sendte en værdi til NIBE."""
        if not self._sent:
            return 1e9
        return dt_util.utcnow().timestamp() - max(t for _v, t in self._sent.values())

    async def _nibe_send(self, domain: str, entity_id: str, value) -> bool:
        """Send kun, hvis værdien ikke allerede er sendt inden for 3 min (myUplink er lang tid om at vise den)."""
        prev = self._sent.get(entity_id)
        now = dt_util.utcnow().timestamp()
        if prev and prev[0] == value and now - prev[1] < 180:
            return True
        ok = await self._nibe_set(domain, entity_id, value)
        if ok:
            self._sent[entity_id] = (value, now)
        return ok

    async def _nibe_write(self, off: int | None, stop: int, start: int, demand: str | None) -> bool:
        """Skriv de værdier der afviger. Returnerer False, hvis et kald fejlede (prøves igen næste gang)."""
        hass, ids, ok = self.hass, self.ids, True
        if off is not None and _num(hass, ids["offset"], -99) != float(off):
            ok &= await self._nibe_send("number", ids["offset"], off)
        cur_stop = _num(hass, ids["stop_normal"], -99)
        order = (("stop_normal", stop), ("start_normal", start))
        if stop < cur_stop:                  # sænkning: start først, så start altid er under stop
            order = order[::-1]
        for key, val in order:
            if _num(hass, ids[key], -99) != float(val):
                ok &= await self._nibe_send("number", ids[key], val)
        if demand and (st := hass.states.get(ids["demand"])) and st.state != demand \
                and demand in (st.attributes.get("options") or []):
            ok &= await self._nibe_send("select", ids["demand"], demand)
        return ok

    async def _write_targets(self, day: float, night: float, water: float) -> None:
        """Skriv kun ved ændring, og kun når smart prisstyring er tændt (ellers røres VRC700 ikke)."""
        if self.nibe:
            await self._write_targets_nibe(day, night, water)
            return
        if self._state == "fra":  # styring slukket: VRC700 røres ikke
            return
        if self._seed:            # basis endnu ikke hentet fra VRC700: skriv intet
            return
        for param, entity, target in (("Z1DayTemp", "z1daytemp", day), ("Z1NightTemp", "z1nighttemp", night),
                                       ("HwcTempDesired", "hwctempdesired", water)):
            if _num(self.hass, self.e(entity), -99) != float(target):
                await self._publish(param, f"{target:g}")

    async def _water_automation(self, plan: list[logic.WaterBlock], state: str,
                                block_start: datetime | None, now: datetime) -> None:
        if self._charging or state not in logic.LEVELS:
            return
        if self.sw["vand_plan"]:
            blk = logic.active_water_block(plan, now)
            if blk and (self.lock_until is None or self.lock_until <= now):
                self._charging = True
                self.spawn(self._start_charge(
                    float(blk.target), datetime.fromtimestamp(blk.end, now.tzinfo) + timedelta(hours=1)))
        elif self.sw["vand_billigste_blok"] and state in ("billig", "normal", "forvarm"):
            if block_start and block_start <= now < block_start + timedelta(minutes=15) and (
                    self.last_charged is None
                    or now - self.last_charged > timedelta(hours=self.p["vand_min_interval"])):
                await self._hw_load()
                self.last_charged = now
                await self._save()

    async def _charge_started(self, before: float | None) -> bool:
        """Vent op til 20 min på, at varmepumpen laver varmt vand, eller at beholderen er blevet varmere."""
        for _ in range(40):
            st = self.hass.states.get(self.raw_entity("status"))
            now_temp = _num(self.hass, self.raw_entity("storage"))
            if (st and st.state.startswith("hwc")) or (
                    before is not None and now_temp is not None and now_temp >= before + 1):
                return True
            await asyncio.sleep(30)
        return False

    async def _start_charge(self, target: float, until: datetime) -> None:
        try:
            self.lock_target, self.lock_until = target, until
            await self._save()
            await self.async_request_refresh()
            for _ in range(36):  # vent op til 3 min på at VRC700 har fået det nye mål
                if self._hwc_target_set(target):
                    break
                await asyncio.sleep(5)
            before = _num(self.hass, self.raw_entity("storage"))
            await self._hw_load()
            if not self.nibe and not await self._charge_started(before):
                _LOGGER.warning("Varmt vand: anlægget startede ikke opladningen til %s °C (beholder %s °C)",
                                target, before)
                return
            self.last_charged = dt_util.now()
            await self._save()
            _LOGGER.info("Varmt vand: planlagt opladning til %s °C startet", target)
        finally:
            self._charging = False

    # ---- VRC700-parametre ------------------------------------------------------------
    async def async_set_vrc(self, param: str, payload: str) -> None:
        await self._publish(param, payload)

    def vrc_state(self, param: str) -> str | None:
        st = self.hass.states.get(self.e(param.lower()))
        return st.state if st else None

    async def _notify(self, title: str, message: str, notification_id: str | None = None) -> None:
        from homeassistant.components import persistent_notification
        persistent_notification.async_create(self.hass, message, title=title, notification_id=notification_id)

    async def _logbook(self, name: str, message: str, entity_id: str | None = None) -> None:
        if self.hass.services.has_service("logbook", "log"):
            data = {"name": name, "message": message}
            if entity_id:
                data["entity_id"] = entity_id
            await self.hass.services.async_call("logbook", "log", data)

    async def async_parameter_load(self) -> None:
        if self.nibe:          # kun Vaillant/VRC700
            return
        name = self.sel["parameter"].split("(")[1].rstrip(")")
        await mqtt.async_publish(self.hass, f"{self.mqtt_prefix}/{self.circuit}/{name}/get", "")
        await asyncio.sleep(3)
        v = self.vrc_state(name)
        try:
            self.p["parameter_vaerdi"] = float(v)
        except (TypeError, ValueError):
            return
        self.async_set_updated_data(self.data or {})

    async def async_parameter_write(self) -> None:
        if self.nibe:          # kun Vaillant/VRC700
            return
        name = self.sel["parameter"].split("(")[1].rstrip(")")
        v = float(self.p["parameter_vaerdi"])
        lim = PARAM_LIMITS.get(name)
        if not lim or not lim[0] <= v <= lim[1]:
            await self._notify("Varmepumpe", f"{name}: {v:g} er uden for det tilladte område {lim} – ikke skrevet.")
            return
        await self._publish(name, f"{v:g}", get=False)
        await asyncio.sleep(2)
        await self.async_parameter_load()
        await self._logbook("Varmepumpe", f"{name} sat til {v:g}")

    # ---- tidsprogrammer --------------------------------------------------------------
    def _prog(self) -> str:
        return schedule.PROGRAMS[self.sel["tp_program"]]

    def _sched_sensor(self, prog: str, day: str, sfx: str, which: str) -> str:
        return self.hass.states.get(f"sensor.{self.ep}_{self.circuit}_{prog.lower()}_{day.lower()}_{which}{sfx}") and \
            self.hass.states.get(f"sensor.{self.ep}_{self.circuit}_{prog.lower()}_{day.lower()}_{which}{sfx}").state or ""

    async def async_tp_load(self) -> None:
        if self.nibe:          # kun Vaillant/VRC700
            return
        prog, day = self._prog(), schedule.DA_TO_EN[self.sel["tp_dag"]]
        await mqtt.async_publish(self.hass, f"{self.mqtt_prefix}/{self.circuit}/{prog}_{day}/get", "")
        await asyncio.sleep(3)
        hm = re.compile(r"^\d\d:\d\d$")
        for i, sfx in ((1, ""), (2, "_2"), (3, "_3")):
            f, t = self._sched_sensor(prog, day, sfx, "from"), self._sched_sensor(prog, day, sfx, "to")
            ok = bool(hm.match(f))
            self.sw[f"tp_aktiv_{i}"] = ok
            self.times[f"tp_fra_{i}"] = f"{f}:00" if ok else "00:00:00"
            self.times[f"tp_til_{i}"] = f"{t if hm.match(t) else '00:00'}:00" if ok else "00:00:00"
        self.async_set_updated_data(self.data or {})

    async def async_tp_save(self) -> None:
        if self.nibe:          # kun Vaillant/VRC700
            return
        prog, day = self._prog(), schedule.DA_TO_EN[self.sel["tp_dag"]]
        periods = []
        for i in (1, 2, 3):
            if self.sw[f"tp_aktiv_{i}"]:
                fr, to = self.times[f"tp_fra_{i}"], self.times[f"tp_til_{i}"]
                periods.append((int(fr[:2]) * 60 + int(fr[3:5]), int(to[:2]) * 60 + int(to[3:5])))
        payload = schedule.encode(periods)
        if payload is None:
            await self._notify("Varmepumpe tidsplan", "Tidsplanen blev ikke gemt: perioderne overlapper, eller en periode "
                               "slutter før den starter. Tip: 'til 00:00' betyder midnat (24:00).")
            return
        days = schedule.target_days(self.sel["tp_gem_til"], day)
        for d in days:
            await mqtt.async_publish(self.hass, f"{self.mqtt_prefix}/{self.circuit}/{prog}_{d}/set", payload)
            await asyncio.sleep(2)
            await mqtt.async_publish(self.hass, f"{self.mqtt_prefix}/{self.circuit}/{prog}_{d}/get", "")
            await asyncio.sleep(1)
        await self._logbook("Varmepumpe", f"Tidsplan {prog} gemt for {', '.join(days)}: {payload}")
        await self.async_tp_load()

    async def async_week_load(self) -> None:
        if self.nibe:          # kun Vaillant/VRC700
            return
        prog = self._prog()
        for d in schedule.DAYS_EN:
            await mqtt.async_publish(self.hass, f"{self.mqtt_prefix}/{self.circuit}/{prog}_{d}/get", "")
            await asyncio.sleep(0.4)
        await asyncio.sleep(3)
        for key, d in zip(schedule.DAY_KEYS, schedule.DAYS_EN):
            pairs = [(self._sched_sensor(prog, d, sfx, "from"), self._sched_sensor(prog, d, sfx, "to"))
                     for sfx in ("", "_2", "_3")]
            self.texts[f"uge_{key}"] = schedule.format_periods(pairs)
        self.async_set_updated_data(self.data or {})

    async def async_week_save(self) -> None:
        if self.nibe:          # kun Vaillant/VRC700
            return
        prog, res, bad = self._prog(), {}, []
        for key, en, da in zip(schedule.DAY_KEYS, schedule.DAYS_EN, schedule.DAYS_DA):
            per = schedule.parse_week_text(self.texts[f"uge_{key}"])
            enc = schedule.encode(per) if per is not None else None
            (res.__setitem__(en, enc) if enc else bad.append(da))
        if bad:
            await self._notify("Varmepumpe uge-tidsplan", f"Ikke gemt – fejl i: {', '.join(bad)}. Skriv fx "
                               "06:00-16:00, 22:00-24:00 (højst 3 perioder pr. dag, uden overlap; tomt felt = ingen perioder).")
            return
        for en, payload in res.items():
            await mqtt.async_publish(self.hass, f"{self.mqtt_prefix}/{self.circuit}/{prog}_{en}/set", payload)
            await asyncio.sleep(2)
            await mqtt.async_publish(self.hass, f"{self.mqtt_prefix}/{self.circuit}/{prog}_{en}/get", "")
            await asyncio.sleep(1)
        await asyncio.sleep(2)
        await self.async_week_load()
        await self.async_tp_load()

    async def async_week_copy(self, to: str = "hverdage") -> None:
        days = ["tirsdag", "onsdag", "torsdag", "fredag"] + (["lordag", "sondag"] if to == "alle" else [])
        for d in days:
            self.texts[f"uge_{d}"] = self.texts["uge_mandag"]
        self.async_set_updated_data(self.data or {})

    async def async_reload_schedules(self) -> None:
        if self.nibe:          # kun Vaillant/VRC700
            return
        await self.async_poll([f"{{c}}/{p}_{d}" for p in ("Z1Timer", "HwcTimer", "CcTimer", "NoiseReductionTimer", "TariffTimer")
                               for d in schedule.DAYS_EN])

    # ---- selvlæring ---------------------------------------------------------------------
    async def async_learning_reset(self) -> None:
        self.cop_learner, self.demand = learning.CopLearner(), learning.DemandLearner()
        self.tank, self.rc, self._plan_xm0 = learning.TankLearner(), None, None
        self.room_corr, self.room_corr_at, self.plan_bias = 0.0, None, 0.0
        self.fit = {}
        self._hour, self._prev_room = learning.HourAccumulator(), None
        await self._save()
        await self.async_refresh()

    # ---- SCOP -------------------------------------------------------------------------
    async def async_scop_reset(self) -> None:
        x = self._raw()
        self.scop_start = {k: x[s] for k, s in (("yh", "yieldhc"), ("eh", "prhc"), ("yw", "yieldhwc"), ("ew", "prhwc"))
                           if x.get(s) is not None}
        self.scop_start_ts = dt_util.now()
        await self._save()
        await self.async_refresh()

    # ---- tjenester -----------------------------------------------------------
    async def async_pause(self, hours: float) -> None:
        self.pause_until = dt_util.now() + timedelta(hours=hours)
        await self._save()
        await self.async_refresh()

    async def async_resume(self) -> None:
        self.pause_until = None
        await self._save()
        await self.async_refresh()

    async def async_quick_veto(self, temp: float | None = None) -> None:
        if self.nibe:          # NIBE: rummålet sættes til veto-temperaturen i 'VP veto timer' timer
            if temp is not None:
                self.p["veto_temp"] = float(temp)
            self.veto_until = dt_util.now() + timedelta(hours=self.p["veto_timer"])
            await self._save()
            await self.async_refresh()
            return
        await self._publish("Z1QuickVetoTemp", f"{(temp if temp is not None else self.p['veto_temp']):g}", get=False)
        await asyncio.sleep(2)
        await self._publish("Z1SFMode", "veto", get=False)
        await asyncio.sleep(2)
        for prm in ("Z1SFMode", "Z1QuickVetoTemp"):
            await mqtt.async_publish(self.hass, f"{self.mqtt_prefix}/{self.circuit}/{prm}/get", "")

    async def async_stop_special(self) -> None:
        if self.nibe:
            self.veto_until = self._force_until = None
            self.lock_until = dt_util.now() if self.lock_until and self.lock_until > dt_util.now() else self.lock_until
            x = self._raw()
            if nibe.boost_active(x.get("boost"), x.get("boost_options")):
                await self._nibe_set("select", self.ids["boost"], x["boost_options"][0])
            await self._save()
            await self.async_refresh()
            return
        # slip også varmtvandsmålet; ellers lader VRC700 videre mod det låste mål
        now = dt_util.now()
        if self.lock_until and self.lock_until > now:
            self.lock_until = now
            await self._save()
            await self.async_refresh()
        for prm in ("Z1SFMode", "HwcSFMode"):
            await mqtt.async_publish(self.hass, f"{self.mqtt_prefix}/{self.circuit}/{prm}/set", "auto")
            await asyncio.sleep(2)
        for prm in ("Z1SFMode", "HwcSFMode"):
            await mqtt.async_publish(self.hass, f"{self.mqtt_prefix}/{self.circuit}/{prm}/get", "")

    async def async_hot_water_now(self) -> None:
        """Oplad nu: sæt varmt vand til 'day' til SP1 nås (maks 90 min), sæt derefter tilbage."""
        if self._charging:
            return
        if self.nibe:          # NIBE: tvungen opladning til målet (start lige under stop)
            await self._hw_load()
            self.last_charged = dt_util.now()
            await self._save()
            return
        self._charging = True
        try:
            cur = (self.hass.states.get(self.e("hwcopmode")) or _Dummy).state
            self.hwc_day_prev = cur if cur in ("auto", "day", "night", "off") else "auto"
            self.last_charged = dt_util.now()
            await self._save()                   # gemmes før skrivningen, så en genstart kan sætte den tilbage
            await self._publish("HwcOpMode", "day")
            await asyncio.sleep(120)
            for _ in range(88):
                if (_num(self.hass, self.raw_entity("storage"), 0) or 0) >= (
                        _num(self.hass, self.e("hwctempdesired"), 50) or 50) - 0.5:
                    break
                await asyncio.sleep(60)
            await asyncio.sleep(120)
        finally:
            await self._hwc_day_end()
            self._charging = False

    async def _hwc_day_end(self) -> None:
        """Sæt varmt vands driftsform tilbage efter 'varmt vand nu' (også når den blev afbrudt)."""
        prev, self.hwc_day_prev = self.hwc_day_prev, None
        if prev:
            await self._publish("HwcOpMode", prev, get=False)
            await self._save()


class _Dummy:
    state = ""
