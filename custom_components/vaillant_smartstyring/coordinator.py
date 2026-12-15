"""Koordinator: beregner styringen og skriver måltemperaturer til VRC700 via ebusd/MQTT."""
from __future__ import annotations

import asyncio
import logging
import re
from datetime import datetime, timedelta
from typing import Any

from homeassistant.components import mqtt
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers.event import async_track_state_change_event, async_track_time_interval
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from . import derived as drv
from . import logic, metrics, schedule
from .const import (CONF_CIRCUIT, CONF_ENTITY_PREFIX, CONF_FORECAST, CONF_INSTALL, CONF_MQTT_PREFIX,
                    CONF_POLL, CONF_PRICE, CONF_RAD_POWER, CONF_RAD_SWITCH, CONF_TOMORROW, CONF_WEATHER,
                    DOMAIN, INTEGRATORS, LOCAL_SELECTS, NUMBERS, PARAM_LIMITS, PERIODS, RAW, STR_RAW,
                    SWITCHES, TEXTS, TIMES, WINDOWS)
from .poll_lists import POLL_ALL, POLL_FAST, POLL_MID, POLL_SLOW, POLL_TIMERS

_LOGGER = logging.getLogger(__name__)
STORE_VERSION = 1


def _num(hass: HomeAssistant, entity_id: str, default: float | None = None) -> float | None:
    st = hass.states.get(entity_id)
    if st is None:
        return default
    try:
        return float(st.state)
    except (TypeError, ValueError):
        return default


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
        # indstillinger (genskabes af number/switch/time-entiteter via RestoreEntity)
        self.p: dict[str, float] = {k: d for k, _n, _a, _b, _s, _u, d in NUMBERS}
        self.sw: dict[str, bool] = {k: d for k, _n, d in SWITCHES}
        self.times: dict[str, str] = {k: d for k, _n, d in TIMES}
        # intern tilstand
        self.pause_until: datetime | None = None
        self.lock_target: float = 50
        self.lock_until: datetime | None = None
        self.last_charged: datetime | None = None
        self.forecast_min: float | None = None
        self.forecast_temps: list[tuple[datetime, float]] = []
        self._forecast_at: datetime | None = None
        self._state: str | None = None
        self._state_since: datetime = dt_util.utcnow()
        self._prot: str = "ok"
        self._last_written: dict[str, float] = {}
        self._charging = False
        # valg/tekster/målere/tilstand der ikke er HA-entiteter
        self.sel: dict[str, str] = {k: d for k, _n, _o, d in LOCAL_SELECTS}
        self.texts: dict[str, str] = {k: d for k, _n, _m, d in TEXTS}
        self.integrators = {k: metrics.Integrator() for k, *_ in INTEGRATORS}
        self.periods = {k: metrics.PeriodMeter(cyc) for k, _n, cyc, *_ in PERIODS}
        self.windows = {k: metrics.Window(h) for k, _n, h, *_ in WINDOWS}
        self.pump_card: dict[int, float] = {}
        self.scop_start: dict[str, float] = {}
        self.scop_start_ts: datetime | None = None
        self.curve_last: float = 0.0
        self.curve_at: datetime | None = None
        self.leg_last: datetime | None = None
        self.leg_attempt: datetime | None = None
        self._leg_running = False
        self._pump_off_at: datetime | None = None
        self._hwc_end_at: datetime | None = None
        self._lost_at: datetime | None = None
        self._el_at: datetime | None = None
        self._el_notified = False
        self._poll_lock = asyncio.Lock()
        self._update_lock = asyncio.Lock()
        self._saved_at = dt_util.utcnow()
        self._unsubs: list = []
        self._store: Store = Store(hass, STORE_VERSION, f"{DOMAIN}.{entry.entry_id}")
        self._unsub = None

    # ---- entitets-id'er -------------------------------------------------
    def e(self, name: str, hmu: bool = False) -> str:
        return f"sensor.{self.ep}_{'hmu' if hmu else self.circuit}_{name}"

    @property
    def signal_entity(self) -> str:
        return f"binary_sensor.{self.ep}_global_signal"

    def raw_entity(self, key: str) -> str:
        kind, name = RAW[key]
        return self.e(name, kind == "hmu")

    def watched(self) -> list[str]:
        ids = [self.price_entity, self.tomorrow_entity, self.signal_entity,
               *(self.raw_entity(k) for k in ("outside", "room", "energyintegral", "power", "status", "storage",
                                              "hwcdesired", "curve"))]
        return ids

    # ---- livscyklus ------------------------------------------------------
    async def async_setup(self) -> None:
        sv = await self._store.async_load() or {}
        for k in ("pause_until", "lock_until", "last_charged", "scop_start_ts", "curve_at", "leg_last", "leg_attempt"):
            if sv.get(k):
                setattr(self, k, dt_util.parse_datetime(sv[k]))
        self.lock_target = sv.get("lock_target", self.lock_target)
        self.pump_card = {int(k): float(v) for k, v in (sv.get("pump_card") or {}).items()}
        self.scop_start = sv.get("scop_start", {})
        self.curve_last = sv.get("curve_last", 0.0)
        for grp, objs in (("integrators", self.integrators), ("periods", self.periods)):
            for k, o in objs.items():
                if k in sv.get(grp, {}):
                    o.load(sv[grp][k])
        for k, w in self.windows.items():
            if k in sv.get("windows", {}):
                w.load(sv["windows"][k])
        self._unsubs.append(async_track_state_change_event(self.hass, self.watched(), self._changed))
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
        await self._save()
        await super().async_shutdown()

    @callback
    def _changed(self, _event: Event) -> None:
        self.hass.async_create_task(self.async_request_refresh())

    async def _save(self) -> None:
        iso = lambda d: d.isoformat() if d else None  # noqa: E731
        await self._store.async_save({
            "pause_until": iso(self.pause_until), "lock_until": iso(self.lock_until),
            "last_charged": iso(self.last_charged), "lock_target": self.lock_target,
            "scop_start_ts": iso(self.scop_start_ts), "scop_start": self.scop_start,
            "curve_at": iso(self.curve_at), "curve_last": self.curve_last,
            "leg_last": iso(self.leg_last), "leg_attempt": iso(self.leg_attempt),
            "pump_card": {str(k): v for k, v in self.pump_card.items()},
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

    def _room_flow_fn(self):
        p = self.p
        fmin = _num(self.hass, self.raw_entity("hc1min"), 25) or 25
        fmax = _num(self.hass, self.raw_entity("hc1max"), 55) or 55
        return lambda t: logic.flow_temp_for(t, fmin, fmax, p["balancetemperatur"])

    def _heat_slots(self, slots, now, outside, flow_fn, p):
        """Elpriser omregnet til varmepris via forventet COP pr. kvarter (prognose + varmekurve)."""
        temps = self.forecast_temps or ([(now, outside)] if outside is not None else [])
        return logic.heat_adjust(slots, temps, now, flow_fn, p["cop_vaegt"] / 100)

    def _raw(self) -> dict[str, Any]:
        x: dict[str, Any] = {}
        for k in RAW:
            st = self.hass.states.get(self.raw_entity(k))
            if k in STR_RAW:
                x[k] = st.state if st else ""
            else:
                x[k] = _num(self.hass, self.raw_entity(k))
        return x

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
            fc = full[: int(self.p["vejr_horisont"])]
            temps = [f["temperature"] for f in fc if f.get("temperature") is not None]
            if temps:
                self.forecast_min = min(temps)
            series = []
            for f in full:
                t, v = dt_util.parse_datetime(str(f.get("datetime"))), f.get("temperature")
                if t is not None and v is not None:
                    series.append((t, float(v)))
            self.forecast_temps = series
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Vejrprognose kunne ikke hentes: %s", err)

    async def _async_update_data(self) -> dict[str, Any]:
        async with self._update_lock:
            return await self._compute()

    async def _compute(self) -> dict[str, Any]:
        hass, p, now = self.hass, self.p, dt_util.now()
        await self._refresh_forecast()
        raw_slots = self._slots()
        cur_price = _num(hass, self.price_entity)
        ebus_ok = (st := hass.states.get(self.signal_entity)) is not None and st.state == "on"
        outside = _num(hass, self.e("displayedoutsidetemp"))
        outside_b = _num(hass, f"sensor.{self.ep}_broadcast_outsidetemp", outside)
        room = _num(hass, self.e("z1roomtemp")) if self.sw["brug_vrc_rumfoeler"] else None
        status = (hass.states.get(self.e("rundatastatuscode", True)) or _Dummy).state or ""

        outside_now = _num(hass, self.e("displayedoutsidetemp"))
        slots = self._heat_slots(raw_slots, now, outside_now, self._room_flow_fn(), p)
        dhw_slots = self._heat_slots(raw_slots, now, outside_now, lambda _t: p["varmt_vand_basis"] + 5, p)
        heat_now = logic.price_now(slots, now)
        cur_price = heat_now if heat_now is not None else cur_price

        level = logic.price_level(slots, now, p)
        rank = logic.price_rank(slots, now, cur_price)
        nd = logic.next_expensive(slots, now, p)
        ratio = round(nd[1] / cur_price, 2) if nd and cur_price and cur_price > 0 else 0.0

        prot = logic.protection(
            self._prot, ebus_ok=ebus_ok, price_ok=cur_price is not None and bool(slots),
            energyintegral=_num(hass, self.e("energyintegral", True), 0) or 0,
            outside=outside, status=status,
            power=_num(hass, self.e("currentconsumedpower", True), 0) or 0, p=p)
        self._prot = prot

        paused = self.pause_until is not None and self.pause_until > now
        wanted = logic.wanted_state(
            level=level, prot=prot, ude=self.sw["ude"], smart=self.sw["smart_prisstyring"], paused=paused,
            outside=outside_b, forecast_min=self.forecast_min, next_dear=nd[0] if nd else None,
            forvarm_ratio=ratio, now=now, p=p, price_forvarm=self.sw["prisforvarmning"],
            weather_forvarm=self.sw["vejr_forvarmning"])
        age = (dt_util.utcnow() - self._state_since).total_seconds()
        state = logic.effective_state(wanted, self._state, age, p["min_tid_i_tilstand"] * 60, prot)
        if state != self._state:
            self._state, self._state_since = state, dt_util.utcnow()
            age = 0

        t_dag = logic.room_target(state, p["rum_dag_basis"], room, p)
        t_nat = logic.room_target(state, p["rum_nat_basis"], room, p)
        t_vand = logic.water_target(state, self.sw["vand_plan"], self.lock_until, self.lock_target, now, p)

        deadlines = []
        for key, tk in (("vand_frist_1", "vand_frist_1_temp"), ("vand_frist_2", "vand_frist_2_temp")):
            hh, mm = (int(x) for x in self.times[key].split(":")[:2])
            deadlines.append((hh, mm, p[tk]))
        plan = logic.water_plan(dhw_slots, now, _num(hass, self.e("hwcstoragetemp"), 45) or 45, deadlines, p)
        block_start = logic.cheapest_block(dhw_slots, now, p["vand_blok_timer"])

        left = int(p["min_tid_i_tilstand"] - age / 60)
        data = {
            "level": level, "rank": rank, "wanted": wanted, "state": state, "protection": prot,
            "reason": logic.reason(state, wanted, prot, pause_until=self.pause_until,
                                   energyintegral=_num(hass, self.e("energyintegral", True), 0) or 0,
                                   outside=outside, power=_num(hass, self.e("currentconsumedpower", True), 0) or 0,
                                   room=room, left_min=left, p=p),
            "target_day": t_dag, "target_night": t_nat, "target_water": t_vand,
            "next_dear": nd[0] if nd else None, "next_dear_avg": round(nd[1], 3) if nd else None,
            "forvarm_ratio": ratio or None, "forecast_min": self.forecast_min,
            "water_plan": ";".join(b.encode() for b in plan), "cheapest_block": block_start,
            "pause_until": self.pause_until,
        }

        x = self._raw()
        data.update(self._measure(x, raw_slots, _num(hass, self.price_entity), now))
        data["legionella_plan"] = self._legionella_plan(raw_slots, now)
        await self._small_automations(x, now, ebus_ok, data)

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
        p, out = self.p, _num(self.hass, self.e("displayedoutsidetemp"))
        lf = lambda _t: p["legionella_temp"]  # noqa: E731
        adj = lambda s: self._heat_slots(s, now, out, lf, p)  # noqa: E731
        return logic.legionella_plan(
            adj(self._slots_of(self.price_entity)), adj(self._slots_of(self.tomorrow_entity)), adj(self._slots_of(self.forecast_entity)),
            tom is not None and tom.state == "on", now, self.leg_last, self.p, enabled=self.sw["legionella"])

    def _legionella_start(self, plan: datetime | None, state: str, now: datetime) -> None:
        if (self._charging or not (self.sw["legionella"] and self.sw["vand_plan"]) or state not in logic.LEVELS
                or plan is None or not (plan <= now < plan + timedelta(minutes=15))):
            return
        if self.leg_attempt and (now - self.leg_attempt) <= timedelta(hours=20):
            return
        self._charging = True
        self.hass.async_create_task(self._legionella_run(now))

    async def _legionella_run(self, now: datetime) -> None:
        maal, maxtid = float(self.p["legionella_temp"]), int(self.p["legionella_max_tid"])
        try:
            self.leg_attempt = now
            self.lock_target, self.lock_until = maal, now + timedelta(minutes=maxtid + 30)
            await self._save()
            await self.async_request_refresh()
            for _ in range(36):
                if _num(self.hass, self.e("hwctempdesired"), 0) == maal:
                    break
                await asyncio.sleep(5)
            await self._publish("HwcSFMode", "load")
            self.last_charged = dt_util.now()
            await asyncio.sleep(120)
            reached = False
            for _ in range(maxtid * 2):
                if (_num(self.hass, self.e("hwcstoragetemp"), 0) or 0) >= maal - 0.5:
                    reached = True
                    break
                await asyncio.sleep(30)
            if reached:
                self.leg_last = dt_util.now()
            else:
                await self._notify("Legionella ikke gennemført", f"Beholderen nåede kun {self.hass.states.get(self.e('hwcstoragetemp')).state} °C af "
                               f"{maal:g} °C på {maxtid} min. Der prøves igen tidligst om 20 timer.", "vp_legionella")
        finally:
            self.lock_until = dt_util.now()
            self._charging = False
            await self._save()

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

    async def _write_targets(self, day: float, night: float, water: float) -> None:
        """Skriv kun ved ændring, og kun når smart prisstyring er tændt (ellers røres VRC700 ikke)."""
        if self._state == "fra":  # styring slukket: VRC700 røres ikke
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
                self.hass.async_create_task(self._start_charge(
                    float(blk.target), datetime.fromtimestamp(blk.end, now.tzinfo) + timedelta(hours=1)))
        elif self.sw["vand_billigste_blok"] and state in ("billig", "normal", "forvarm"):
            if block_start and block_start <= now < block_start + timedelta(minutes=15) and (
                    self.last_charged is None
                    or now - self.last_charged > timedelta(hours=self.p["vand_min_interval"])):
                await self._publish("HwcSFMode", "load")
                self.last_charged = now
                await self._save()

    async def _start_charge(self, target: float, until: datetime) -> None:
        try:
            self.lock_target, self.lock_until = target, until
            await self._save()
            await self.async_request_refresh()
            for _ in range(36):  # vent op til 3 min på at VRC700 har fået det nye mål
                if _num(self.hass, self.e("hwctempdesired"), 0) == float(target):
                    break
                await asyncio.sleep(5)
            await self._publish("HwcSFMode", "load")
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
        await self.async_poll([f"{{c}}/{p}_{d}" for p in ("Z1Timer", "HwcTimer", "CcTimer", "NoiseReductionTimer", "TariffTimer")
                               for d in schedule.DAYS_EN])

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
        await self._publish("Z1QuickVetoTemp", f"{(temp if temp is not None else self.p['veto_temp']):g}", get=False)
        await asyncio.sleep(2)
        await self._publish("Z1SFMode", "veto", get=False)
        await asyncio.sleep(2)
        for prm in ("Z1SFMode", "Z1QuickVetoTemp"):
            await mqtt.async_publish(self.hass, f"{self.mqtt_prefix}/{self.circuit}/{prm}/get", "")

    async def async_stop_special(self) -> None:
        for prm in ("Z1SFMode", "HwcSFMode"):
            await mqtt.async_publish(self.hass, f"{self.mqtt_prefix}/{self.circuit}/{prm}/set", "auto")
            await asyncio.sleep(2)
        for prm in ("Z1SFMode", "HwcSFMode"):
            await mqtt.async_publish(self.hass, f"{self.mqtt_prefix}/{self.circuit}/{prm}/get", "")

    async def async_hot_water_now(self) -> None:
        """Oplad nu: sæt varmt vand til 'day' til SP1 nås (maks 90 min), sæt derefter tilbage."""
        if self._charging:
            return
        self._charging = True
        try:
            cur = (self.hass.states.get(self.e("hwcopmode")) or _Dummy).state
            prev = cur if cur in ("auto", "night", "off") else "auto"
            await self._publish("HwcOpMode", "day")
            self.last_charged = dt_util.now()
            await self._save()
            await asyncio.sleep(120)
            for _ in range(88):
                if (_num(self.hass, self.e("hwcstoragetemp"), 0) or 0) >= (
                        _num(self.hass, self.e("hwctempdesired"), 50) or 50) - 0.5:
                    break
                await asyncio.sleep(60)
            await asyncio.sleep(120)
            await self._publish("HwcOpMode", prev)
        finally:
            self._charging = False


class _Dummy:
    state = ""
