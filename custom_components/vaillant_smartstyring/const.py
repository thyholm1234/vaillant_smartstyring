"""Konstanter for Vaillant smartstyring."""
from __future__ import annotations

DOMAIN = "vaillant_smartstyring"
PLATFORMS = ["sensor", "binary_sensor", "switch", "number", "time", "datetime", "select", "text", "button"]

CONF_MQTT_PREFIX = "mqtt_prefix"
CONF_CIRCUIT = "circuit"
CONF_ENTITY_PREFIX = "entity_prefix"
CONF_PRICE = "price_entity"
CONF_TOMORROW = "tomorrow_entity"
CONF_WEATHER = "weather_entity"
CONF_FORECAST = "forecast_entity"
CONF_RAD_SWITCH = "radiator_switch"
CONF_RAD_POWER = "radiator_power"
CONF_INSTALL = "install_date"
CONF_POLL = "poll_ebusd"
CONF_ROOM_SENSOR = "room_sensor"
CONF_BACKEND = "backend"                  # "ebusd" (Vaillant VRC700) | "nibe" (NIBE via myUplink)
CONF_NIBE_DEVICE = "nibe_device_prefix"   # fx udenfor_vvm_310_3x400v (sensor/number/select …)
CONF_NIBE_ENERGY = "nibe_energy_prefix"   # fx vvm_310_3x400v (el- og energimålere)
CONF_SOLAR_COLLECTOR = "solar_collector"  # solfanger-temperatur (valgfri)
CONF_SOLAR_TANK = "solar_tank"            # solartank bund (valgfri)
BACKENDS = ["ebusd", "nibe"]

DEFAULTS = {
    CONF_MQTT_PREFIX: "ebusd",
    CONF_CIRCUIT: "700",
    CONF_ENTITY_PREFIX: "heating_ebusd",
    CONF_PRICE: "sensor.stromligning_current_price_vat",
    CONF_TOMORROW: "binary_sensor.stromligning_tomorrow_available_vat",
    CONF_WEATHER: "",
    CONF_FORECAST: "sensor.stromligning_forecasts_vat",
    CONF_RAD_SWITCH: "",
    CONF_RAD_POWER: "",
    CONF_INSTALL: "",
    CONF_POLL: True,
    CONF_ROOM_SENSOR: "",
    CONF_BACKEND: "ebusd",
    CONF_NIBE_DEVICE: "",
    CONF_NIBE_ENERGY: "",
    CONF_SOLAR_COLLECTOR: "",
    CONF_SOLAR_TANK: "",
}
NIBE_DEFAULTS = {CONF_NIBE_DEVICE: "udenfor_vvm_310_3x400v", CONF_NIBE_ENERGY: "vvm_310_3x400v"}

# key, navn, min, max, step, enhed, standard
NUMBERS: list[tuple[str, str, float, float, float, str | None, float]] = [
    ("rum_dag_basis", "VP rum dag basis", 12, 26, 0.5, "°C", 21),
    ("rum_nat_basis", "VP rum nat basis", 10, 24, 0.5, "°C", 18),
    ("varmt_vand_basis", "VP varmt vand basis", 35, 60, 1, "°C", 50),
    ("rum_billig_tillaeg", "VP rum billig tillæg", 0, 3, 0.5, "°C", 1),
    ("rum_dyr_fradrag", "VP rum dyr fradrag", 0, 3, 0.5, "°C", 1),
    ("vand_billig_tillaeg", "VP vand billig tillæg", 0, 10, 1, "°C", 5),
    ("vand_dyr_fradrag", "VP vand dyr fradrag", 0, 10, 1, "°C", 5),
    ("billigste_andel", "VP billigste andel", 5, 50, 5, "%", 25),
    ("dyreste_andel", "VP dyreste andel", 5, 50, 5, "%", 25),
    ("pris_altid_billig", "VP pris altid billig", -1, 5, 0.05, "kr/kWh", -1),
    ("pris_altid_dyr", "VP pris altid dyr", 0, 10, 0.05, "kr/kWh", 10),
    ("cop_vaegt", "VP COP-vægt i prisstyring", 0, 100, 5, "%", 100),
    ("komfort_straf", "VP plan komfortstraf", 0, 3, 0.05, "kr/K²/t", 0.4),
    ("kwh_straf", "VP plan kWh-straf", 0, 2, 0.05, "kr/kWh", 0),
    ("radiator_design_flow", "VP radiator dimensionerende fremløb", 30, 60, 1, "°C", 45),
    ("plan_kapacitet", "VP plan husets varmekapacitet", 2, 40, 0.5, "kWh/K", 8),
    ("plan_max_varme", "VP plan max varmeeffekt", 3, 20, 0.5, "kW", 9),
    ("plan_min_varme", "VP plan min varmeeffekt", 0.5, 5, 0.1, "kW", 1.5),
    # hvor langt planen må flytte VRC700's rummål fra basis for at flytte varme (0 = målet er den planlagte temperatur)
    ("plan_max_forskydning", "VP plan max forskydning", 0, 3, 1, "K", 2),
    ("min_varighed", "VP min varighed", 15, 180, 15, "min", 30),
    ("min_rumtemp", "VP min rumtemp", 14, 24, 0.5, "°C", 19),
    ("max_rumtemp", "VP max rumtemp", 19, 28, 0.5, "°C", 24),
    # om natten (VP nat fra/til) må rummet falde så meget lavere end min rumtemp; max og basis er uændret (0 = fra)
    ("nat_min_fald", "VP nat lavere min", 0, 4, 0.5, "K", 0),
    ("vejr_fald", "VP vejr fald", 2, 15, 1, "K", 5),
    ("vejr_horisont", "VP vejr horisont", 3, 24, 1, "h", 12),
    ("vand_blok_timer", "VP vand blok timer", 1, 6, 0.5, "h", 2),
    ("vand_min_interval", "VP vand min interval", 4, 48, 1, "h", 20),
    # fravær (switch vp_ude): fast rumtemperatur, brugsvand slukket; nøglen er bevaret fra den gamle "ude min rumtemp"
    ("ude_min_rumtemp", "VP fraværstemperatur", 8, 20, 0.5, "°C", 15),
    # ved hjemkomst må huset være så meget under dagbasis; temperaturen holdes derefter til billig strøm
    ("fravaer_ankomst_under", "VP hjemkomst temp. offset", 0, 3, 0.5, "K", 1.5),
    # legionella før hjemkomst kun efter fravær længere end dette (vandet har stået stille)
    ("fravaer_legionella_dage", "VP fravær legionella efter", 1, 21, 1, "d", 6),
    ("veto_temp", "VP veto temp", 5, 30, 0.5, "°C", 21),
    ("forvarm_timer_for_dyr_periode", "VP forvarm timer før dyr periode", 0.5, 6, 0.5, "h", 2),
    ("forvarm_min_prisforhold", "VP forvarm min. prisforhold", 1, 3, 0.05, "x", 1.25),
    ("forvarm_rumtillaeg", "VP forvarm rumtillæg", 0, 2, 0.5, "°C", 1),
    ("bagud_graense", "VP bagud grænse", -1500, 0, 10, "°min", -300),
    ("boost_min_udetemp", "VP boost min udetemp", -20, 10, 0.5, "°C", -3),
    ("boost_max_el", "VP boost max el", 0.5, 8, 0.1, "kW", 3.5),
    ("min_tid_i_tilstand", "VP min tid i tilstand", 0, 240, 5, "min", 60),
    # indkøring: afvigelser fra basis starter ved 25 % og vokser til fuld styrke (0 = fra)
    ("indkoering_dage", "VP indkøring dage", 0, 60, 1, "d", 21),
    ("vand_frist_1_temp", "VP vand frist 1 temp", 35, 60, 0.5, "°C", 50),
    ("vand_frist_2_temp", "VP vand frist 2 temp", 35, 60, 0.5, "°C", 45),
    ("vand_hold_temp", "VP vand hold temp", 30, 50, 0.5, "°C", 38),
    ("vand_afkoling", "VP vand afkoling", 0.05, 2, 0.01, "K/h", 0.4),
    ("vand_opvarmning", "VP vand opvarmning", 2, 30, 0.5, "K/h", 8.5),
    ("vand_kwh_pr_k", "VP vand kwh pr k", 0.1, 2, 0.01, "kWh/K", 0.65),
    ("vand_soegevindue", "VP vand soegevindue", 2, 16, 0.5, "h", 10),
    ("vand_max_temp", "VP vand max temp", 45, 65, 0.5, "°C", 55),
    # legionella
    ("legionella_temp", "VP legionella temp", 55, 65, 0.5, "°C", 60),
    ("legionella_interval", "VP legionella interval", 3, 14, 1, "d", 7),
    ("legionella_vindue", "VP legionella vindue", 0, 3, 0.5, "d", 1),
    ("legionella_blok_timer", "VP legionella blok timer", 1, 5, 0.5, "h", 2.5),
    ("legionella_max_tid", "VP legionella max tid", 60, 300, 10, "min", 180),
    # varmetab, SCOP, flow, pumpe, økonomi
    ("balancetemperatur", "VP balancetemperatur", 10, 20, 0.5, "°C", 15.5),
    ("scop_eta", "VP scop eta", 0.3, 0.7, 0.005, None, 0.5),
    ("scop_radiatorskala", "VP scop radiatorskala", 0.5, 3, 0.1, None, 1.0),
    ("delta_t_maal", "VP ΔT mål", 3, 8, 0.5, "K", 5),
    ("flow_maal", "VP flow mål", 800, 2500, 50, "L/h", 1400),
    ("flow_minimum", "VP flow minimum", 500, 2000, 50, "L/h", 1200),
    ("konf_pumpe_varme", "VP beregner pumpe-% (styrer ikke pumpen)", 30, 100, 5, "%", 60),
    ("netabonnement", "VP netabonnement", 0, 500, 0.01, "kr/md", 0),
    ("elaftale_abonnement", "VP elaftale abonnement", 0, 500, 0.01, "kr/md", 0),
    ("abonnement_fast_andel", "VP abonnement fast andel", 0, 100, 1, "%", 50),
    # brændselspriser til varmeprissammenligning
    ("pris_traepiller", "VP pris traepiller", 1500, 7000, 50, "kr/t", 3000),
    ("virkningsgrad_naturgas", "VP virkningsgrad naturgas", 0.5, 1.1, 0.01, None, 0.95),
    ("virkningsgrad_fyringsolie", "VP virkningsgrad fyringsolie", 0.5, 1.1, 0.01, None, 0.9),
    ("virkningsgrad_traepiller", "VP virkningsgrad traepiller", 0.5, 1.1, 0.01, None, 0.85),
    # NIBE: rummål i °C omregnes til varmeforskydning (trin)
    ("k_pr_trin", "VP K pr. trin", 0.1, 3, 0.05, "K", 0.4),
    ("basis_forskydning", "VP basisforskydning", -10, 10, 1, "trin", 0),
    ("vand_hysterese", "VP vand hysterese", 3, 15, 1, "K", 7),
    ("veto_timer", "VP veto timer", 1, 24, 1, "h", 3),
    # parameter-editor
    ("parameter_vaerdi", "VP parameter værdi", -50, 100, 0.05, None, 0),
]

# key, navn, standard
SWITCHES: list[tuple[str, str, bool]] = [
    ("smart_prisstyring", "VP smart prisstyring", True),
    ("mpc_planlaegning", "VP optimeret rumplan (MPC)", True),
    ("vejr_forvarmning", "VP vejr forvarmning", False),
    ("prisforvarmning", "VP prisforvarmning", False),
    ("vand_plan", "VP vand plan", False),
    ("vand_billigste_blok", "VP vand billigste blok", False),
    ("ude", "VP fravær", False),
    ("brug_vrc_rumfoeler", "VP brug VRC700-rumføler", False),
    ("rum_selvjustering", "VP rum selvjustering", True),
    ("legionella", "VP legionella", False),
    ("natsaenkning", "VP natsænkning", False),
    ("stop_radiatorpumpe_under_varmt_vand", "VP stop radiatorpumpe under varmt vand", False),
    ("tp_aktiv_1", "VP tp aktiv 1", False),
    ("tp_aktiv_2", "VP tp aktiv 2", False),
    ("tp_aktiv_3", "VP tp aktiv 3", False),
]

# key, navn, standard (time)
TIMES: list[tuple[str, str, str]] = [
    ("vand_frist_1", "VP vand frist 1", "07:00:00"),
    ("vand_frist_2", "VP vand frist 2", "17:00:00"),
    ("nat_fra", "VP nat fra", "22:00:00"),       # tidsrummet for "VP nat lavere min"
    ("nat_til", "VP nat til", "06:00:00"),
] + [(f"tp_{w}_{i}", f"VP tp {w} {i}", "00:00:00") for i in (1, 2, 3) for w in ("fra", "til")]


# Valg der afspejler VRC700 direkte: key, navn, ebusd-parameter, indstillinger
VRC_SELECTS: list[tuple[str, str, str, list[str]]] = [
    ("rum_driftsform", "VP rum driftsform", "Z1OpMode", ["off", "auto", "day", "night"]),
    ("vand_driftsform", "VP vand driftsform", "HwcOpMode", ["off", "auto", "day"]),
    ("global_driftsform", "VP global driftsform", "OpMode", ["off", "auto", "day", "night"]),
    ("saenkningsdrift", "VP sænkningsdrift", "Hc1AutoOffMode", ["eco", "night"]),
    ("rumtemp_modulering", "VP rumtemp modulering", "Hc1RoomTempSwitchOn", ["off", "modulating", "thermostat"]),
    ("adaptiv_varmekurve", "VP adaptiv varmekurve", "AdaptHeatCurve", ["no", "yes"]),
    ("saerfunktion", "VP særfunktion", "Z1SFMode", ["auto", "party", "veto", "onedayaway", "onedayathome", "ventilation"]),
]

PARAMETERS = [
    "Varmekurve (Hc1HeatCurve)", "Min. fremløb (Hc1MinFlowTempDesired)", "Max. fremløb (Hc1MaxFlowTempDesired)",
    "Sommergrænse ude (Hc1SummerTempLimit)", "Fremløbstillæg (Hc1ExcessTemp)",
    "Varmt vand max fremløb (HwcMaxFlowTempDesired)", "Ferie rumtemp zone 1 (Z1HolidayTemp)",
    "Ferie temp (HolidayTemp)", "Quick veto temp (Z1QuickVetoTemp)", "Køling rumtemp (Z1CoolingTemp)",
    "Max. luftfugtighed (MaxRoomHumidity)",
]
PARAM_LIMITS = {"Hc1HeatCurve": (0.1, 4.0), "Hc1MinFlowTempDesired": (15, 90), "Hc1MaxFlowTempDesired": (15, 90),
                "Hc1SummerTempLimit": (10, 99), "Hc1ExcessTemp": (0, 30), "HwcMaxFlowTempDesired": (50, 90),
                "Z1HolidayTemp": (5, 30), "HolidayTemp": (5, 30), "Z1QuickVetoTemp": (5, 30),
                "Z1CoolingTemp": (15, 30), "MaxRoomHumidity": (30, 70)}

# Lokale valg (ingen VRC700-parameter): key, navn, indstillinger, standard
LOCAL_SELECTS: list[tuple[str, str, list[str], str]] = [
    ("parameter", "VP parameter", PARAMETERS, PARAMETERS[0]),
    ("tp_program", "VP tp program", ["Rum (Z1Timer)", "Varmt vand (HwcTimer)", "Støjreduktion (NoiseReductionTimer)"], "Rum (Z1Timer)"),
    ("tp_dag", "VP tp dag", ["Mandag", "Tirsdag", "Onsdag", "Torsdag", "Fredag", "Lørdag", "Søndag"], "Mandag"),
    ("tp_gem_til", "VP tp gem til", ["Kun valgt dag", "Hverdage (man–fre)", "Weekend (lør–søn)", "Alle dage"], "Kun valgt dag"),
    ("abonnement_fordeling", "VP abonnement fordeling", ["Fast andel", "Hele abonnementet", "Intet abonnement"], "Intet abonnement"),
    ("flow_maal_type", "VP flow mål type", ["Efter ΔT-mål", "Fast l/h"], "Efter ΔT-mål"),
]

# Tekstfelter: key, navn, maks længde, standard
TEXTS: list[tuple[str, str, int, str]] = [
    (f"uge_{k}", f"VP uge {n}", 80, "") for k, n in
    (("mandag", "Mandag"), ("tirsdag", "Tirsdag"), ("onsdag", "Onsdag"), ("torsdag", "Torsdag"),
     ("fredag", "Fredag"), ("lordag", "Lørdag"), ("sondag", "Søndag"))
] + [("radiatorpumpe_effekt_flow_kort", "VP radiatorpumpe effekt-flow kort", 120, "2:0,16.5:1000"),
       ("besked_tjeneste", "VP besked-tjeneste", 80, "")]   # fx notify.mobile_app_telefon; tom = HA-notifikation

# Dato og klokkeslæt: key, navn (gemmes i koordinatoren, se datetime.py)
DATETIMES: list[tuple[str, str]] = [("hjemkomst", "VP hjemkomst")]

# Rå ebusd-værdier: nøgle → (kreds: 'hmu' | 'c', parameter i små bogstaver)
RAW: dict[str, tuple[str, str]] = {
    "power": ("hmu", "currentconsumedpower"), "yield": ("hmu", "currentyieldpower"),
    "status": ("hmu", "rundatastatuscode"), "flowtemp": ("hmu", "flowtemp"),
    "ret": ("hmu", "status01_temp_1"), "temp1": ("hmu", "status01_temp"), "temp2": ("hmu", "status01_temp_1"),
    "pumpstate": ("hmu", "status01_pumpstate"), "airinlet": ("hmu", "rundataairinlettemp"),
    "yieldhc": ("hmu", "yieldhc"), "yieldhwc": ("hmu", "yieldhwc"), "totalenergy": ("hmu", "totalenergyusage"),
    "starts": ("hmu", "runstatscompressorstarts"), "comp_hours": ("hmu", "runstatscompressorhours"),
    "hwchours": ("hmu", "runstatshwchours"), "buildingflow": ("hmu", "buildingcircuitflow"),
    "pumppower": ("hmu", "rundatabuildingcpumppower"), "energyintegral": ("hmu", "energyintegral"),
    "prhc": ("c", "prenergysumhc"), "prhwc": ("c", "prenergysumhwc"), "systemflow": ("c", "systemflowtemp"),
    "hc1_desired": ("c", "hc1actualflowtempdesired"), "outside": ("c", "displayedoutsidetemp"),
    "hc1min": ("c", "hc1minflowtempdesired"), "hc1max": ("c", "hc1maxflowtempdesired"),
    "room": ("c", "z1roomtemp"), "storage": ("c", "hwcstoragetemp"), "hwcdesired": ("c", "hwctempdesired"),
    "z1day": ("c", "z1daytemp"), "z1night": ("c", "z1nighttemp"), "curve": ("c", "hc1heatcurve"),
}
STR_RAW = {"status", "pumpstate"}

# Indstillinger der kun giver mening for ét anlæg (entiteterne oprettes kun dér)
NIBE_ONLY_NUMBERS = {"k_pr_trin", "basis_forskydning", "vand_hysterese", "veto_timer"}
NIBE_ONLY_SWITCHES = {"natsaenkning"}
EBUSD_ONLY_NUMBERS = {"plan_max_forskydning"}
EBUSD_ONLY_SWITCHES = {"brug_vrc_rumfoeler", "rum_selvjustering", "tp_aktiv_1", "tp_aktiv_2", "tp_aktiv_3"}
EBUSD_ONLY_SELECTS = {"parameter", "tp_program", "tp_dag", "tp_gem_til"}

# Integratorer (effekt → energi): key, navn, kilde i basic/raw, device_class, enhed
INTEGRATORS = [
    ("elforbrug_malt", "VP elforbrug målt", "raw:power", "energy", "kWh"),
    ("varme_malt", "VP varme målt", "basic:varmeeffekt", "energy", "kWh"),
    ("elomkostning", "VP elomkostning", "basic:elomkostningsrate", "monetary", "DKK"),
    ("referenceomkostning", "VP referenceomkostning", "basic:referenceomkostningsrate", "monetary", "DKK"),
    ("rumvarme_malt", "VP rumvarme målt", "basic:varmeeffekt_rum", "energy", "kWh"),
]
# Periodetællere: key, navn, cyklus, kilde ('int:<key>' | 'raw:<key>'), device_class, enhed
PERIODS = [
    ("el_i_dag", "VP el i dag", "daily", "int:elforbrug_malt", "energy", "kWh"),
    ("el_maned", "VP el måned", "monthly", "int:elforbrug_malt", "energy", "kWh"),
    ("varme_i_dag", "VP varme i dag", "daily", "int:varme_malt", "energy", "kWh"),
    ("varme_maned", "VP varme måned", "monthly", "int:varme_malt", "energy", "kWh"),
    ("omkostning_i_dag", "VP omkostning i dag", "daily", "int:elomkostning", "monetary", "DKK"),
    ("omkostning_maned", "VP omkostning måned", "monthly", "int:elomkostning", "monetary", "DKK"),
    ("omkostning_aar", "VP omkostning år", "yearly", "int:elomkostning", "monetary", "DKK"),
    ("reference_i_dag", "VP reference i dag", "daily", "int:referenceomkostning", "monetary", "DKK"),
    ("reference_maned", "VP reference måned", "monthly", "int:referenceomkostning", "monetary", "DKK"),
    ("kompressorstarter_i_dag", "VP kompressorstarter i dag", "daily", "raw:starts", None, None),
    ("kompressortimer_i_dag", "VP kompressortimer i dag", "daily", "raw:comp_hours", None, "h"),
    ("varmtvandstimer_i_dag", "VP varmtvandstimer i dag", "daily", "raw:hwchours", None, "h"),
    ("el_opvarmning_i_dag_vrc", "VP el opvarmning i dag (VRC)", "daily", "raw:prhc", "energy", "kWh"),
    ("el_varmt_vand_i_dag_vrc", "VP el varmt vand i dag (VRC)", "daily", "raw:prhwc", "energy", "kWh"),
    ("rumvarme_i_dag", "VP rumvarme i dag", "daily", "int:rumvarme_malt", "energy", "kWh"),
]
# Glidende vinduer: key, navn, timer, kilde, karakteristik, enhed
WINDOWS = [
    ("udetemp_24_t_middel", "VP udetemp 24 t middel", 24, "raw:outside", "mean", "°C"),
    ("varme_24_t", "VP varme 24 t", 24, "int:varme_malt", "change", "kWh"),
    ("el_24_t", "VP el 24 t", 24, "int:elforbrug_malt", "change", "kWh"),
    ("rumvarme_24_t", "VP rumvarme 24 t", 24, "int:rumvarme_malt", "change", "kWh"),
    ("rumvarme_1_t", "VP rumvarme 1 t", 1, "int:rumvarme_malt", "change", "kWh"),
]
