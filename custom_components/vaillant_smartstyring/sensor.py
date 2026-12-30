from __future__ import annotations

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorStateClass
from homeassistant.util import dt as dt_util

from .const import INTEGRATORS, PERIODS, WINDOWS

from .coordinator import NIBE_COUNTERS
from .entity import VaillantEntity

# key i data, navn, enhed, device_class
SENSORS = [
    ("level", "VP prisniveau", None, None),
    ("rank", "VP prisrang", "%", None),
    ("wanted", "VP tilstand ønsket", None, None),
    ("state", "VP styringstilstand", None, None),
    ("protection", "VP beskyttelse", None, None),
    ("reason", "VP styring årsag", None, None),
    ("target_day", "VP mål rum dag", "°C", SensorDeviceClass.TEMPERATURE),
    ("target_night", "VP mål rum nat", "°C", SensorDeviceClass.TEMPERATURE),
    ("target_water", "VP mål varmt vand", "°C", SensorDeviceClass.TEMPERATURE),
    ("rum_korrektion", "VP rum korrektion", "K", None),
    ("next_dear", "VP næste dyre periode", None, SensorDeviceClass.TIMESTAMP),
    ("next_dear_avg", "VP næste dyre periode snitpris", "DKK/kWh", None),
    ("forvarm_ratio", "VP forvarm prisforhold", "x", None),
    ("forecast_min", "VP prognose min", "°C", SensorDeviceClass.TEMPERATURE),
    ("water_plan", "VP vand plan", None, None),
    ("cheapest_block", "VP billigste vandblok start", None, SensorDeviceClass.TIMESTAMP),
    ("pause_until", "VP pause til", None, SensorDeviceClass.TIMESTAMP),
    ("away_status", "VP fravær status", None, None),
]
# talværdier med langtidsstatistik (som de tidligere skabelonsensorer)
SENSOR_MEASURED = {"rank", "target_day", "target_night", "target_water", "next_dear_avg", "forvarm_ratio",
                   "rum_korrektion",
                   "forecast_min"}


M, TS = SensorStateClass.MEASUREMENT, SensorDeviceClass.TIMESTAMP
# (sektion, nøgle, navn, enhed, device_class, state_class)
MEASURED = [
    ("basic", "varmeeffekt", "VP varmeeffekt", "kW", SensorDeviceClass.POWER, M),
    ("basic", "varmeeffekt_rum", "VP varmeeffekt rum", "kW", SensorDeviceClass.POWER, M),
    ("basic", "cop", "VP COP", None, None, M),
    ("basic", "elomkostningsrate", "VP elomkostningsrate", "DKK/h", None, M),
    ("basic", "referenceomkostningsrate", "VP referenceomkostningsrate", "DKK/h", None, M),
    ("derived", "varmeproduktion_opvarmning", "VP varmeproduktion opvarmning", "kWh", "energy", "total_increasing"),
    ("derived", "varmeproduktion_vand", "VP varmeproduktion varmt vand", "kWh", "energy", "total_increasing"),
    ("derived", "varmeproduktion_total", "VP varmeproduktion total", "kWh", "energy", "total_increasing"),
    ("derived", "varme_opvarmning", "VP varme opvarmning", "kWh", "energy", "total_increasing"),
    ("derived", "varme_vand", "VP varme varmt vand", "kWh", "energy", "total_increasing"),
    ("derived", "varme_total", "VP varme total", "kWh", "energy", "total_increasing"),
    ("derived", "temperaturloft", "VP temperaturløft", "K", None, M),
    ("derived", "delta_t", "VP delta T", "K", None, M),
    ("derived", "vf1_afvigelse", "VP VF1 afvigelse fra fremløb", "K", None, M),
    ("derived", "kappe_varmezone", "VP kappe varmezone", "°C", SensorDeviceClass.TEMPERATURE, M),
    ("derived", "loft_fremlob_ude", "VP løft fremløb-ude", "K", None, M),
    ("derived", "carnot", "VP Carnot-virkningsgrad", "%", None, M),
    ("derived", "forventet_cop_ude", "VP forventet COP ved udetemp", None, None, M),
    ("derived", "forventet_cop_typeskilt", "VP forventet COP typeskilt", None, None, M),
    ("derived", "cop_vs_typeskilt", "VP COP i forhold til typeskilt", "%", None, M),
    ("derived", "cop_i_dag", "VP COP i dag", None, None, M),
    ("derived", "cop_maned", "VP COP måned", None, None, M),
    ("derived", "besparelse_i_dag", "VP besparelse i dag", "DKK", "monetary", "total"),
    ("derived", "besparelse_maned", "VP besparelse måned", "DKK", "monetary", "total"),
    ("derived", "betalt_elpris_i_dag", "VP betalt elpris i dag", "DKK/kWh", None, M),
    ("derived", "varmepris_i_dag", "VP varmepris i dag", "DKK/kWh", None, M),
    ("derived", "kwh_pr_start", "VP kWh pr kompressorstart", "kWh", None, M),
    ("derived", "timer_pr_start", "VP timer pr kompressorstart", "h", None, M),
    ("derived", "scop_livstid", "VP SCOP livstid", None, None, M),
    ("derived", "scop_livstid_rum", "VP SCOP livstid rumvarme", None, None, M),
    ("derived", "scop_livstid_vand", "VP SCOP livstid varmt vand", None, None, M),
    ("derived", "scop_beregnet_rum", "VP SCOP beregnet rumvarme", None, None, M),
    ("derived", "scop_beregnet_samlet", "VP SCOP beregnet samlet", None, None, M),
    ("derived", "malt_rumvarme_pr_doegn", "VP målt rumvarme pr døgn", "kWh", None, M),
    ("derived", "malt_varmetab_pr_grad", "VP målt varmetab pr grad", "W/K", None, M),
    ("derived", "flow_maal_aktuelt", "VP flow mål aktuelt", "L/h", None, M),
    ("derived", "flow_afvigelse", "VP flow afvigelse", "L/h", None, M),
    ("derived", "dt_ved_flow_maal", "VP ΔT ved flow-mål", "K", None, M),
    ("derived", "flow_fra_varme_dt", "VP flow fra varme og ΔT", "L/h", None, M),
    ("derived", "anbefalet_pumpe", "VP anbefalet pumpe", "%", None, M),
    ("derived", "flow_ved_konf_pumpe", "VP flow ved konf pumpe", "L/h", None, M),
    ("derived", "pumpe_flow_model", "VP pumpe flow model", None, None, None),
    ("derived", "radiatorkreds_flow", "VP radiatorkreds flow målt", "l/h", None, M),
    ("derived", "abonnement_pr_dag", "VP abonnement pr dag", "DKK/d", None, M),
    ("derived", "dage_siden_kurve", "VP dage siden kurveaendring", "d", None, M),
    ("learn", "cop_faktor", "VP læring COP-faktor", None, None, M),
    ("learn", "cop_tillid", "VP læring COP tillid", None, None, M),
    ("learn", "cop_kwh", "VP læring COP datamængde", "kWh", None, M),
    ("learn", "last_haeldning", "VP læring COP-tab pr. last", None, None, M),
    ("learn", "vand_afkoling_l", "VP læring vand afkøling", "K/h", None, M),
    ("learn", "vand_opvarmning_l", "VP læring vand opvarmning", "K/h", None, M),
    ("learn", "vand_kwh_pr_k_l", "VP læring vand el pr. K", "kWh/K", None, M),
    ("learn", "vand_tillid", "VP læring vand tillid", None, None, M),
    ("learn", "husmodel", "VP læring husmodel", None, None, None),
    ("learn", "husmodel_gevinst", "VP læring husmodel forbedring", "%", None, M),
    ("learn", "luft_kapacitet", "VP læring luftkapacitet", "kWh/K", None, M),
    ("learn", "luft_kobling", "VP læring luft-masse kobling", "kW/K", None, M),
    ("learn", "varmetab_wk", "VP læring varmetab", "W/K", None, M),
    ("learn", "vind_koef", "VP læring vindfølsomhed", "W/(m/s·K)", None, M),
    ("learn", "sol_koef", "VP læring solvarme ved fuld sol", "kW", None, M),
    ("learn", "kapacitet", "VP læring varmekapacitet", "kWh/K", None, M),
    ("learn", "radiatorer", "VP læring radiatorydelse ved 15 K", "kW", None, M),
    ("learn", "varme_pr_k", "VP læring varme pr. K rummål", "kW/K", None, M),
    ("learn", "behov_nu_kw", "VP varmebehov nu", "kW", None, M),
    ("learn", "behov_24t_kwh", "VP varmebehov næste 24 t", "kWh", None, M),
    ("learn", "effektiv_ude", "VP effektiv udetemperatur", "°C", SensorDeviceClass.TEMPERATURE, M),
    ("learn", "model_fejl_kw", "VP læring modelfejl", "kW", None, M),
    ("learn", "gratis_varme", "VP læring gratis varme", "kW", None, M),
    ("learn", "doegn_fejl_kw", "VP læring døgnfejl", "kW", None, M),
    ("learn", "doegn_fejl_foer_kw", "VP læring døgnfejl time for time", "kW", None, M),
    ("learn", "doegn_dage", "VP læring målte døgn", "d", None, M),
    ("learn", "laeringsmetode", "VP læring metode", None, None, None),
    ("learn", "model_tillid", "VP læring varmebehov tillid", None, None, M),
    ("learn", "timer_laert", "VP læring timer", "h", None, M),
    ("learn", "indkoering", "VP indkøring", "%", None, M),
    ("backtest", "opnaaet_kr", "VP backtest opnået besparelse 7 d", "DKK", None, M),
    ("backtest", "potentiale_kr", "VP backtest mulig besparelse 7 d", "DKK", None, M),
    ("backtest", "effektivitet", "VP backtest effektivitet", "%", None, M),
    ("backtest", "opnaaet_pct", "VP backtest besparelse af varmeregning", "%", None, M),
    ("backtest", "dage", "VP backtest dage", "d", None, M),
    ("advice", "overskud_k", "VP kurve-rådgiver fremløb over krav", "K", None, M),
    ("advice", "besparelse_kr", "VP kurve-rådgiver besparelse pr år", "DKK", None, M),
    ("advice", "besparelse_kwh", "VP kurve-rådgiver besparelse pr år kWh", "kWh", None, M),
    ("advice", "besparelse_pct", "VP kurve-rådgiver besparelse", "%", None, M),
    ("advice", "anbefalet_fmax", "VP kurve-rådgiver anbefalet max fremløb", "°C", SensorDeviceClass.TEMPERATURE, M),
    ("advice", "anbefalet_fmin", "VP kurve-rådgiver anbefalet min fremløb", "°C", SensorDeviceClass.TEMPERATURE, M),
    ("advice", "tekst", "VP kurve-rådgiver", None, None, None),
    ("plan", "status", "VP plan status", None, None, None),
    ("plan", "besparelse_24t", "VP plan forventet besparelse 24 t", "DKK", None, M),
    ("plan", "plan_kr_24t", "VP plan elomkostning 24 t", "DKK", None, M),
    ("top", "legionella_plan", "VP legionella plan", None, TS, None),
    ("top", "leg_last", "VP legionella sidst", None, TS, None),
    ("top", "curve_at", "VP varmekurve sidst ændret", None, TS, None),
    ("top", "lock_until", "VP vand laast til", None, TS, None),
    ("top", "last_charged", "VP vand sidst opladet", None, TS, None),
    ("top", "curve_last", "VP varmekurve sidste værdi", None, None, None),
    ("top", "scop_start_ts", "VP SCOP start", None, TS, None),
    ("top", "pump_card_text", "VP pumpe flow kort", None, None, None),
]


# NIBE: samme entity_id'er som det tidligere NIBE-hjælpersetup (bruges af heatpump-hydraulic-card)
# (sektion, nøgle, navn, enhed, device_class, state_class, object_id)
NIBE_SENSORS = [
    ("nibe", "el_effekt", "VP el effekt", "kW", SensorDeviceClass.POWER, M, None),
    ("nibe", "varmeeffekt_nibe", "VP varmeeffekt NIBE", "kW", SensorDeviceClass.POWER, M, None),
    ("nibe", "el_time", "VP el time", "kWh", SensorDeviceClass.ENERGY, "total_increasing", None),
    ("nibe", "varme_time", "VP varme time", "kWh", SensorDeviceClass.ENERGY, "total_increasing", None),
    ("nibe", "rumvarme_time", "VP rumvarme time", "kWh", SensorDeviceClass.ENERGY, "total_increasing", None),
    ("nibe", "scop_1_aar", "VP SCOP 1 år", None, None, M, "vp_scop_1_aar"),
    ("nibe", "scop_10_aar", "VP SCOP 10 år", None, None, M, "vp_scop_10_aar"),
    ("nibe", "kort_tilstand", "VP kort tilstand", None, None, None, None),
    ("nibe", "driftsstatus", "VP driftsstatus", None, None, None, None),
    ("nibe", "mal_forskydning", "VP mål forskydning", "trin", None, M, None),
]
SOLAR_SENSORS = [
    ("solar", "sol_delta_t", "VP sol ΔT", "K", None, M, "vp_sol_delta_t"),
    ("solar", "sol_status", "VP sol status", None, None, None, None),
    ("solar", "solvarme_timer_i_dag", "VP solvarme timer i dag", "h", SensorDeviceClass.DURATION, M, None),
    ("solar", "solfanger_max_24_t", "VP solfanger max 24 t", "°C", SensorDeviceClass.TEMPERATURE, M, None),
]
# Vaillant-målinger der ikke giver mening på NIBE (ingen flowmåler, pumpe-% eller opdeling på varmt vand)
EBUSD_ONLY = {"vf1_afvigelse", "kappe_varmezone", "flow_maal_aktuelt", "flow_afvigelse", "dt_ved_flow_maal",
              "flow_fra_varme_dt", "anbefalet_pumpe", "flow_ved_konf_pumpe", "pumpe_flow_model", "radiatorkreds_flow",
              "varmeproduktion_vand", "varme_vand", "scop_livstid_vand", "pump_card_text",
              "el_opvarmning_i_dag_vrc", "el_varmt_vand_i_dag_vrc", "varme_pr_k", "radiatorer"}


async def async_setup_entry(hass, entry, async_add_entities):
    from .const import DOMAIN
    c = hass.data[DOMAIN][entry.entry_id]
    skip = EBUSD_ONLY if c.nibe else set()
    ents: list = [VSensor(c, *s) for s in SENSORS]
    ents += [VMeasured(c, sec, k, n, u, dc, sc) for sec, k, n, u, dc, sc in MEASURED if k not in skip]
    extra = (NIBE_SENSORS if c.nibe else []) + (SOLAR_SENSORS if c.solar_collector else [])
    ents += [VMeasured(c, sec, k, n, u, dc, sc, oid) for sec, k, n, u, dc, sc, oid in extra]
    # state_class som de tidligere hjælpere (integration: total; utility_meter: total_increasing,
    # dog total + last_reset for beløb), så langtidsstatistikken fortsætter efter migrering
    # NIBE: el/varme følger NIBEs timetællere og stiger altid (som det tidligere utility_meter-setup)
    ents += [VMeter(c, "integrators", k, n, u, dc,
                    SensorStateClass.TOTAL_INCREASING if (c.nibe and k in NIBE_COUNTERS) else SensorStateClass.TOTAL)
             for k, n, _s, dc, u in INTEGRATORS]
    ents += [VMeter(c, "periods", k, n, u, dc,
                    SensorStateClass.TOTAL if dc == "monetary" else SensorStateClass.TOTAL_INCREASING, cycle=cyc)
             for k, n, cyc, _s, dc, u in PERIODS if k not in skip]
    for k, n, _h, _s, kind, u in WINDOWS:
        ents.append(VMeter(c, "windows", k, n, u, None, M, sub="mean" if kind == "mean" else "change"))
    ents.append(VPlan(c))
    ents.append(VBacktest(c))
    async_add_entities(ents)


def _dc(v):
    return SensorDeviceClass(v) if isinstance(v, str) else v


def _sc(v):
    return SensorStateClass(v) if isinstance(v, str) else v


class VMeasured(VaillantEntity, SensorEntity):
    _ent_domain = "sensor"
    def __init__(self, coordinator, section, key, name, unit, dc, sc, object_id=None) -> None:
        super().__init__(coordinator, f"m_{key}", name, object_id)
        self._sec, self._key = section, key
        self._attr_native_unit_of_measurement, self._attr_device_class, self._attr_state_class = unit, _dc(dc), _sc(sc)

    @property
    def native_value(self):
        d = self.coordinator.data or {}
        v = (d if self._sec == "top" else (d.get(self._sec) or {})).get(self._key)
        if v is not None and self._attr_device_class == TS:
            return dt_util.as_utc(v)
        return v


class VMeter(VaillantEntity, SensorEntity):
    _ent_domain = "sensor"
    def __init__(self, coordinator, section, key, name, unit, dc, sc, sub=None, cycle=None) -> None:
        super().__init__(coordinator, f"mt_{key}", name)
        self._sec, self._key, self._sub, self._cycle = section, key, sub, cycle
        self._attr_native_unit_of_measurement, self._attr_device_class, self._attr_state_class = unit, _dc(dc), _sc(sc)

    @property
    def native_value(self):
        v = ((self.coordinator.data or {}).get(self._sec) or {}).get(self._key)
        if self._sub and isinstance(v, dict):
            v = v.get(self._sub)
        return round(v, 3) if isinstance(v, float) else v

    @property
    def last_reset(self):
        """Periodens start (kun for state_class total, som utility_meter)."""
        if self._cycle is None or self._attr_state_class != SensorStateClass.TOTAL:
            return None
        n = dt_util.now()
        start = n.replace(hour=0, minute=0, second=0, microsecond=0)
        if self._cycle in ("monthly", "yearly"):
            start = start.replace(day=1)
        if self._cycle == "yearly":
            start = start.replace(month=1)
        return dt_util.as_utc(start)

    @property
    def extra_state_attributes(self):
        if self._sec == "windows" and self._sub == "change":
            v = ((self.coordinator.data or {}).get("windows") or {}).get(self._key) or {}
            return {"age_coverage_ratio": v.get("cov")}
        return None


class VSensor(VaillantEntity, SensorEntity):
    _ent_domain = "sensor"
    def __init__(self, coordinator, key, name, unit, dc) -> None:
        super().__init__(coordinator, key, name)
        self._key = key
        self._attr_native_unit_of_measurement = unit
        self._attr_device_class = dc
        if key in SENSOR_MEASURED:
            self._attr_state_class = SensorStateClass.MEASUREMENT

    @property
    def native_value(self):
        v = (self.coordinator.data or {}).get(self._key)
        if v is not None and self._attr_device_class == SensorDeviceClass.TIMESTAMP:
            return dt_util.as_utc(v)
        if self._key == "reason" and isinstance(v, str):
            return v[:255]
        return v

    @property
    def extra_state_attributes(self):
        if self._key == "state":
            d = self.coordinator.data or {}
            return {"onsket": d.get("wanted"), "beskyttelse": d.get("protection")}
        if self._key == "away_status":
            return (self.coordinator.data or {}).get("away") or {}
        return None


class VPlan(VaillantEntity, SensorEntity):
    """Tilstand = planlagt rumtemperatur-afvigelse nu; attributten ``timeline`` driver dashboardets grafer."""
    _ent_domain = "sensor"
    _unrecorded_attributes = frozenset({"timeline"})

    def __init__(self, coordinator) -> None:
        super().__init__(coordinator, "plan", "VP plan")
        self._attr_native_unit_of_measurement = "K"

    @property
    def native_value(self):
        return ((self.coordinator.data or {}).get("plan") or {}).get("offset")

    @property
    def extra_state_attributes(self):
        pl = (self.coordinator.data or {}).get("plan") or {}
        return {"timeline": pl.get("timeline") or [], "aktiv": pl.get("aktiv"), "udluftning": pl.get("udluftning"),
                "base_dag": self.coordinator.p["rum_dag_basis"],
                "min": self.coordinator.p["min_rumtemp"], "max": self.coordinator.p["max_rumtemp"]}


class VBacktest(VaillantEntity, SensorEntity):
    """Tilstand = opnået besparelse seneste 7 døgn (kr); attributten ``days`` er døgn-for-døgn-tallene."""
    _ent_domain = "sensor"
    _unrecorded_attributes = frozenset({"days"})

    def __init__(self, coordinator) -> None:
        super().__init__(coordinator, "backtest", "VP backtest")
        self._attr_native_unit_of_measurement = "DKK"

    @property
    def native_value(self):
        return ((self.coordinator.data or {}).get("backtest") or {}).get("opnaaet_kr")

    @property
    def extra_state_attributes(self):
        b = (self.coordinator.data or {}).get("backtest") or {}
        return {"days": b.get("alle_dage") or [], "potentiale_kr": b.get("potentiale_kr"),
                "effektivitet": b.get("effektivitet")}
