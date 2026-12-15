# Vaillant smartstyring for Home Assistant

Prisstyring og overblik for en **Vaillant-varmepumpe med VRC700**, der er koblet på **ebusd + MQTT**.
Samler det, der ellers kræver ~60 template-helpere, 14 automationer og 15 scripts, i én integration med opsætning i UI.

Elprisen hentes fra en sensor med en `prices`-attribut (kvartpriser). Testet med [Strømligning](https://github.com/Stromligning/home-assistant).

## Funktioner
| Område | Hvad den gør |
|---|---|
| **Prisstyring** | Prisniveau (billig/normal/dyr) fra kvartpriser **omregnet til varmepris** (elpris ÷ forventet COP pr. kvarter, se nedenfor), forvarmning før dyr periode og ved temperaturfald (vejrprognose), minimumstid i hver tilstand, beskyttelse (failsafe, bagud, kulde, høj last). Skriver måltemperaturer (`Z1DayTemp`, `Z1NightTemp`, `HwcTempDesired`) til VRC700 – kun ved ændring. |
| **Varmt vand** | Plan efter to frister (billigste opvarmningsblok), eller engangsladning i billigste blok. **Legionella** efter pris i et vindue omkring et fast interval, med nødfrist og besked ved fejl. |
| **Tidsprogrammer** | Redigér Z1Timer / HwcTimer / NoiseReductionTimer pr. dag (3 perioder) eller som uge-tekst (`06:00-16:00, 22:00-24:00`), kopiér mandag til hverdage/alle, genindlæs alle. Validerer overlap og 10-min-opløsning. |
| **Driftsform** | Valg for rum/vand/global driftsform, sænkningsdrift, rumtemp-modulering, adaptiv varmekurve og særfunktion følger VRC700 direkte begge veje. |
| **Parameter-editor** | Læs/skriv udvalgte VRC700-parametre med grænseværdier. |
| **Målinger** | El/varme (integreret fra effekt), dag/måned/år-tællere, 24 t-vinduer, COP, SCOP (målt siden nulstilling + beregnet efter bin-metoden), besparelse vs. dagsgennemsnit, varmepris, ΔT, flow-mål og anbefalet pumpe-% (lærer flow pr. pumpe-% løbende), varmetab pr. grad, kompressorstart-statistik, varmekurve-log. |
| **Sikkerhed** | Advarsel når elpatronen kører. Valgfrit: sluk radiatorpumpe (smart-stik) mens udedelen laver varmt vand, med flere sikringer. |
| **eBUS-poll** | Beder ebusd læse værdier (1/5/15/60 min). Kan slås fra. |

## COP-baseret prisstyring
Elprisen alene afgør ikke, hvornår der er billigst varme. Før prisniveau, forvarmning, varmtvandsblok og legionella vælges, omregnes hvert kvarters elpris til en **varmepris**: `elpris × (gns. COP / COP i kvarteret)`.
COP i kvarteret beregnes af en Carnot-model kalibreret til typeskiltet (4,1 ved A7/W45) med afrimningstab, ud fra **prognosens udetemperatur** (kræver en `weather`-entitet; ellers bruges aktuel udetemp, og prisen er uændret) og **fremløbstemperaturen efter varmekurven** (`hc1min`/`hc1max`). Varmt vand og legionella bruger deres egne (højere) temperaturer. En kold nat med 10 % billigere el taber derfor til en mild eftermiddag. Negative priser røres ikke.
`VP COP-vægt i prisstyring` (0–100 %, standard 100) skalerer effekten; 0 giver ren elpris som før.

## Selvlæring
Integrationen lærer din varmepumpe og dit hus at kende (gemmes og overlever genstart; nulstil med `learning_reset`):
- **COP:** måler varme/el pr. bin (udetemp 2 K × fremløb 5 K) og korrigerer Carnot-modellen. Få data trækker mod typeskiltet, mere data mod målingerne (Bayesiansk indsnævring, langsom glemsel).
- **Varmebehov:** timemiddel af rumvarme mod ΔT, **vind** og **sol** (solhøjde beregnes ud fra HA-lokation, skydække fra vejrprognosen): `Q = a·ΔT + b·vind·ΔT − c·sol + C·dT_rum/dt`. Giver sensorerne *effektiv udetemperatur* og *varmebehov næste 24 t*, som bruges til vejr-forvarmning. Angiv en **rumtemperatur-sensor** i opsætningen, så lærer den også husets varmekapacitet.
- Sensorer `VP læring …` viser hvad den har lært og hvor sikker den er. Timer med varmt vand springes over.

## Forudsætninger
- Home Assistant med **MQTT** og **ebusd** (MQTT-integration slået til), så sensorer som `sensor.heating_ebusd_hmu_flowtemp` og `sensor.heating_ebusd_700_z1daytemp` findes. Skrivning sker på `ebusd/<kreds>/<parameter>/set`.
- En elpris-sensor med `prices`-attribut (`start`, `end`, `price`) for nu og i morgen.
- Valgfrit: en `weather`-entitet (forvarmning), en elpris-prognose-sensor (legionella), en kontakt og effektmåler til radiatorpumpen.

## Installation
1. Kopiér `custom_components/vaillant_smartstyring` til `<config>/custom_components/` (eller tilføj repoet i HACS som brugerdefineret repository). Genstart.
2. *Indstillinger → Enheder & tjenester → Tilføj integration → Vaillant smartstyring*. Standardværdierne passer til `ebusd`, kreds `700` og præfikset `heating_ebusd`.
3. Sæt basisværdier (*VP rum dag basis*, *rum nat basis*, *varmt vand basis*) og tænd derefter `switch.vp_smart_prisstyring`.
   **Smart prisstyring er slukket fra start, og så rører integrationen ikke VRC700's mål.**

Entiteterne hedder `sensor.vp_…`, `number.vp_…`, `switch.vp_…`, `select.vp_…`, `time.vp_…`, `text.vp_…` (fast `entity_id`, uafhængigt af enhedsnavn).

## Tjenester
`vaillant_smartstyring.` `pause` · `resume` · `quick_veto` · `stop_special_modes` · `hot_water_now` · `poll_all` ·
`parameter_load` · `parameter_write` · `schedule_load` · `schedule_save` · `week_load` · `week_save` · `week_copy` · `reload_schedules` · `scop_reset`

## Dashboard
`dashboard/varmepumpe.json` er et komplet dashboard (8 faner) til integrationens entiteter. Opret et tomt dashboard, åbn *Rediger → Rå konfigurationseditor* og indsæt filen.
Kræver via HACS: [`apexcharts-card`](https://github.com/RomRider/apexcharts-card) og [`mushroom`](https://github.com/piitaya/lovelace-mushroom).
Kort der var bundet til en bestemt installation (egne målemodeller, specifikke smart-stik, to-do-lister, automations-status) er fjernet.

## Kendte begrænsninger
- `SCOP beregnet` bruger timer pr. temperatur for et dansk normalår og anlægskonstanter fra et bestemt hus (`derived.py`, `SCOP_*`). Se det som et skøn; ret konstanterne til dit anlæg. Angiv installationsdato i opsætningen for at få varmtvands-bidraget med.
- Ved slukket styring skrives der ikke basisværdier til VRC700 (ændring i forhold til de oprindelige automationer).
- Afprøvet i en HA-testkerne med mocket MQTT, men ikke mod alle Vaillant-/VRC700-varianter. Giv gerne besked, hvis en ebusd-parameter hedder anderledes hos dig.

## Test
```
pip install pytest-homeassistant-custom-component paho-mqtt
pytest            # 47 tests: ren logik + integration i HA-kerne
```

## Licens
MIT – se [LICENSE](LICENSE).
