# Vaillant smartstyring for Home Assistant

Prisstyring og overblik for en **Vaillant-varmepumpe med VRC700**, der er koblet på **ebusd + MQTT**.
Samler det, der ellers kræver ~60 template-helpere, 14 automationer og 15 scripts, i én integration med opsætning i UI.

**NIBE (myUplink)** understøttes også (vælg anlæg `nibe` ved opsætning) – se [NIBE](#nibe-myuplink).

Elprisen hentes fra en sensor med en `prices`-attribut (kvartpriser). Testet med [Strømligning](https://github.com/Stromligning/home-assistant).

## Funktioner
| Område | Hvad den gør |
|---|---|
| **Prisstyring** | Prisniveau (billig/normal/dyr) fra kvartpriser **omregnet til varmepris** (elpris ÷ forventet COP pr. kvarter, se nedenfor), forvarmning før dyr periode og ved temperaturfald (vejrprognose), minimumstid i hver tilstand, beskyttelse (failsafe, bagud, kulde, høj last). Skriver måltemperaturer (`Z1DayTemp`, `Z1NightTemp`, `HwcTempDesired`) til VRC700 – kun ved ændring. |
| **Varmt vand** | Billigste samlede plan efter elpris, COP ved den ventede udetemperatur og beholderens lærte tab: lad højt i en billig time, og lad temperaturen falde mod fristen. De to frister er bløde, og planen lader aldrig i dyre timer. Alternativt engangsladning i billigste blok. **Legionella** efter pris i et vindue omkring et fast interval, med nødfrist og besked ved fejl. |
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

## Optimeret rumplan (MPC) og backtest
Hver kvarter beregnes en **plan for de næste op til 48 timer** (dynamisk programmering, ~0,1 s). Planen vælger time for time, hvor meget varme der skal produceres, så rumtemperaturen holder sig i komfortbåndet (`VP min/max rumtemp`) til lavest mulig pris:

`pris = (elpris + kWh-straf) · varme / COP`

**Komfortbåndet er frit rum:** når planen flytter VRC700's rummål, koster det ingen straf at være hvor som helst mellem `VP min rumtemp` og `VP max rumtemp`. Uden prisforskelle glider huset derfor mod min, så sæt min til det køligste, du vil acceptere. (Uden rumføler og på NIBE lægges `komfortstraf · (afvigelse fra basis)²` stadig til.)

COP kommer fra den lærte model, husets varmebehov (inkl. sol og vind) fra den lærte varmebehovsmodel, og husets varmekapacitet fra `VP plan husets varmekapacitet` (med rumføler justeret efter målingerne over hele døgn, også dem med varmt vand; indstillingen er udgangspunktet). **Med rumføler (ebusd)** er VRC700's rummål planens håndtag: den vælger time for time, hvor meget målet skal flyttes fra basis i trin på 0,5 K, og skifter kun, når det sparer mindst 2 øre (højst `VP plan max forskydning`, standard 2 K), ud fra hvor meget varme en grad giver på dit anlæg (`VP læring varme pr. K rummål`, lært af historikken). Målet kan derfor kortvarigt være fx 22,5 °C, selvom huset kun skal være 20,5 °C; `VP min/max rumtemp` gælder den *målte* temperatur. Sæt `VP plan max forskydning` til 0 for den gamle opførsel.
**Uden rumføler og på NIBE** skrives den planlagte rumtemperatur som måltemperatur (afrundet til 0,5 °C).

Efter en genstart røres rummålet ikke, før rumføler og plan er klar (højst 5 minutter). `VP plan status` viser, om planen styrer, og hvad der eventuelt mangler (priser, rumføler, prognose, forbindelse). Beskyttelser (failsafe, bagud, kulde), pause og fravær har altid forrang (under fravær med hjemkomst bruges planen til genopvarmningen, se nedenfor). Slå planen fra med `VP optimeret rumplan (MPC)` for at gå tilbage til de faste tillæg/fradrag.
**Natsænkning af kun den nedre grænse:** `VP nat lavere min` (K, standard 0) er det antal grader, den nedre grænse sænkes mellem `VP nat fra` og `VP nat til` (standard 22-06): min 19 °C og 1 K giver 18 °C om natten. `VP max rumtemp` er uændret, så planen både kan spare i en dyr aften og lagre varme, når natstrømmen er billig. Dagens grænse gælder, når natten begynder og slutter; planen regner i hele timer og varmer op i tide. Vil du sænke hele natten inkl. loftet, bruges `VP rum nat basis`.
Justér med `VP min/max rumtemp`, `VP plan kWh-straf` og min/max varmeeffekt.

**Huset læres hver nat (efter kl. 3) af hele døgn.** Over et døgn udlignes pumpens start og stop. Læringen finder varmetab, vind, sol og *gratis varme* fra mennesker og apparater, og den prøves på døgn, den ikke har set. Den tages kun i brug, når den rammer mindst lige så godt som læringen time for time (kræver mindst 6 hele døgn med målinger). `VP læring metode`, `VP læring døgnfejl` og `VP læring gratis varme` viser resultatet.

**Backtest kører altid.** Hver time gemmes behov, COP og pris. Efter hvert døgn beregnes varmeudgiften i tre scenarier med samme COP-model, så kun *timingen* tæller: *uden flytning*, *faktisk* og *ideel* (fuld forudsigelse). Sensorerne `VP backtest …` viser opnået besparelse, mulig besparelse og effektivitet de seneste 7 døgn. Testsuiten kræver desuden, at planlæggeren aldrig er dyrere end ingen flytning. Eget historik-data kan prøves med `python3 tools/backtest_csv.py data.csv` (kolonner: start, q, need, cop, price).

Første fane i dashboardet (**Plan**) viser rumtemperatur (plan, faktisk, bånd), kompressor og temperaturer, forventet mod faktisk el/varme/omkostning, el- og varmepris, og backtest pr. døgn. Kræver `apexcharts-card` og `mushroom`.

## Fravær med hjemkomsttidspunkt
Slå `VP fravær` (switch.vp_ude) til, når I tager af sted, og sæt `VP hjemkomst` (dato og klokkeslæt):
- Huset holdes på `VP fraværstemperatur` (standard 15 °C), og **brugsvandet slukkes** (VRC700 `HwcOpMode` = off). Kun radiatorerne får varme.
- **Rummålet under fravær (kræver rumføler):** `VP rum korrektion` bruges også, når du er væk, så huset faktisk falder til fraværstemperaturen; er huset koldere end den, eller mangler føleren, sænkes der ikke. Genopvarmningen regnes med den varme, rummålet kan give (højst 5 K over basis), og begynder derfor tidligere.
- **Genopvarmning før hjemkomst:** MPC-planen lader huset falde til fraværstemperaturen uden komfortstraf og holder den, indtil der er et genopvarmningsvindue tilbage (2 × beregnet genopvarmningstid, mindst 6 t); der lagres ikke billig varme i det tomme hus (gevinsten er få øre). Mens huset køler frit af, skrives fraværstemperaturen til VRC700. Fra en time før ankomst skal huset være højst 0,5 K under dagbasis. Planen lægger selv genopvarmningen i de billigste timer ud fra den lærte COP, varmebehov og kapacitet. Ligger hjemkomst uden for planens horisont, holdes fraværstemperaturen. Uden MPC bruges et skøn (kapacitet × ΔT / overskudseffekt + 25 %).
- **Ved ankomst** må huset være `VP hjemkomst temp. offset` under dagbasis (standard 1,5 K). Efter hjemkomst holdes den temperatur, til prisniveauet er billigt (højst et døgn); derefter normal drift.
- **Varmt vand ved ankomst:** inden for `VP vand søgevindue` før ankomst tændes brugsvandet igen, og beholderen opvarmes i de billigste kvarterer til `VP varmt vand basis`. Varer fraværet længere end `VP fravær legionella efter` (standard 6 døgn) og er `VP legionella` slået til, opvarmes der i stedet til legionella-temperaturen.
- Fraværet **slutter af sig selv** ved hjemkomsttidspunktet, og tidspunktet ryddes. Sættes en ny dato, forlænges fraværet (og brugsvandet slukkes igen, hvis det var tændt til den gamle).
- `VP jeg er hjemme` (knap) eller tjenesten `vaillant_smartstyring.home_now` afslutter fraværet med det samme og varmer brugsvand nu, hvis beholderen er under basis.
- **Beskeder** ved start på genopvarmningen og når vandet er klar sendes til notify-tjenesten i `VP besked-tjeneste` (fx `notify.mobile_app_telefon`); tom = Home Assistant-notifikation.
- **Dashboard:** al betjening af fravær ligger i en Bubble Card-popup (`#fravaer`) i Oversigt: til/fra, hjemkomst, fraværstemperatur, 'Jeg er hjemme' og status. Popuppen åbnes kun ved klik (fravær-chippen i toppen). I `heatpump-hydraulic-card` er det et statistikfelt, der kun åbner popuppen og ikke slår noget til eller fra: `stats: [{entity: sensor.vp_fravaer_status, name: Fravær, tap_action: {action: navigate, navigation_path: '#fravaer'}}]`.
- **Beregnet besparelse:** `VP fravær status` har attributterne `besparelse_*` (kr, kWh el, kWh varme, % og opdeling på rumvarme og brugsvand) til hjemkomst, eller for 3 døgns fravær som eksempel, når fravær er slået fra. Rummet simuleres med det lærte varmetab, varmekapacitet, behov (sol og vind), COP, vejrprognose og elpriser (kendte, ellers gennemsnit), inkl. genopvarmningen før ankomst; brugsvandet som stilstandstab ved normal drift mod én opvarmning efter afkøling. COP ved fraværstemperatur regnes som ved basis, så skønnet er forsigtigt.
- `VP fravær status` viser fasen og har attributter med hjemkomst, genopvarmningsstart, forventet temperatur ved ankomst og varmtvandsplanen.

Uden hjemkomsttidspunkt holder fraværet blot fraværstemperaturen med brugsvandet slukket, til det slås fra.

## Selvlæring
Integrationen lærer din varmepumpe og dit hus at kende (gemmes og overlever genstart; nulstil med `learning_reset`):
- **COP:** måler varme/el pr. bin (udetemp 2 K × fremløb 5 K) og korrigerer Carnot-modellen. Få data trækker mod typeskiltet, mere data mod målingerne (Bayesiansk indsnævring, langsom glemsel).
- **Varmebehov:** timemiddel af rumvarme mod ΔT, **vind** og **sol** (solhøjde beregnes ud fra HA-lokation, skydække fra vejrprognosen): `Q = a·ΔT + b·vind·ΔT − c·sol + C·dT_rum/dt`. Giver sensorerne *effektiv udetemperatur* og *varmebehov næste 24 t*, som bruges til vejr-forvarmning. Med en **rumtemperatur-sensor** i opsætningen læres også husets varmekapacitet. Halveringstiden er ca. 30 dage, og historikken gemmes i 90 dage.
- **Husets temperatur:** er der valgt en *Rumtemperatur-sensor*, er den det eneste mål for husets temperatur. Mangler den, springes læringen over; hverken VRC700's føler eller måltemperaturen træder i stedet. Skiftes sensoren, læres huset forfra af den nye.
- **Radiatorerne (ebusd, kræver rumføler):** hver nat læres, hvad vandet ind i radiatorerne (VRC700's systemfremløb) gør ved husets temperatur: `ændring = A · (vand − rum)^1,3 − B · (inde − ude)`. Det giver radiatorernes styrke og husets varmelager uden forstyrrelse fra pumpens start og stop. Når det forklarer husets temperatur mindst lige så godt som pumpens varme (tidligst efter ca. 3 døgn), regner planen med profilen: hvor varmt vandet skal være for at give varmen, hvad det koster i COP, og at VRC700 ikke går under sit mindste fremløb. `VP læring radiatorydelse ved 15 K` viser varmen, når vandet er 15 K varmere end huset.
- **Udluftning (kræver rumføler):** falder huset mindst 0,5 K under det seneste kvarters midterværdi, regner planen videre med temperaturen fra før i højst 45 minutter, mens vægge og møbler varmer luften op igen. Kommer huset under den nedre grænse, bruges målingen straks. Timerne udelades af læringen af varmekapacitet og rumkorrektion, men tæller med i varmebehovet. Attributten `udluftning` på `VP plan` viser, om reglen er i brug.
- **Pumpestop tæller med:** timer, hvor pumpen står stille, selvom huset har brug for varme, indgår i læringen af varmebehovet. Ellers ville behovet blive gættet for højt.
- **Rum selvjustering (kræver ekstern rumføler, kun ebusd):** er den målte temperatur mere end 0,3 K over det ønskede, sænkes rummålet til VRC700 med 0,5 K; er den under, hæves det. Når planen flytter målet, sammenlignes i stedet med den temperatur, planen ventede (middel over et døgn), så forvarmning ikke tæller som "for varmt". Højst ét trin hver anden time, mellem −4 og +1 K. Udgangspunktet kan sættes med `number.vp_rum_korrektion`. `VP rum basis` betyder derfor den temperatur, du ønsker i huset. Se `VP rum korrektion`; slå fra med `VP rum selvjustering`.
- **Husmodel med to tidskonstanter (kræver rumføler):** hver dag tilpasses en 2R2C-model (hurtig rumluft + langsom hus-/gulvmasse) til de målte timer og sammenlignes med den enkle model. Kun hvis den reducerer kvadratfejlen med mindst 15 %, bruger planlæggeren den (2D-dynamisk programmering). Så forvarmer planen i tide, selvom rummet først mærker varmen efter nogle timer. Sensor `VP læring husmodel` viser hvilken model der er i brug.
- **Varmtvandsbeholder:** afkøling (målt i hvile over mindst 45 min, uden tapning) læres af følerens målinger, og hver opvarmning regnes som `tid = fast + pr. K` og `el = fast + pr. K` (opstart tæller med). Målt walk-forward på 5 åbne anlæg fra HeatpumpMonitor.org (`tools/tank_backtest.py`): varighedsfejl 10 min mod 57 min med faste værdier, el-fejl 24 % mod 402 %. De indstillede værdier (*VP vand afkoling/opvarmning/kwh pr k*) er a priori og trækkes ud, efterhånden som der kommer data; vandplanen bruger de lærte værdier.
- **Elprisens døgnform:** lærer afvigelsen fra dagsgennemsnittet pr. klokketime (hverdag/weekend). Planen forlænges til 36 t med forventet pris efter de kendte timer, så den ikke tømmer huset lige før en pris, den endnu ikke kender.
- Sensorer `VP læring …` viser hvad den har lært og hvor sikker den er. Timer med varmt vand springes over.

## NIBE (myUplink)
Vælg `nibe` som anlæg ved opsætning. Entiteterne findes ud fra to præfiks (standard `udenfor_vvm_310_3x400v` for enhedens sensorer/numbers/selects og `vvm_310_3x400v` for energimålerne fra NIBE-integrationen). Planlægning, selvlæring, fravær, legionella og målere er de samme som for Vaillant; kun læsning og skrivning er anderledes:

| | Vaillant (ebusd) | NIBE (myUplink) |
|---|---|---|
| Rum | `Z1DayTemp`/`Z1NightTemp` (°C) | **varmeforskydning** (`number.…_offset`, hele trin): `basisforskydning + (mål − dagbasis) / K pr. trin`. Én værdi – dag- eller natmål vælges efter ugeplanen. |
| Dag/nat | VRC700's tidsprogram | `VP natsænkning` + `VP uge mandag…søndag` (fx `05:30-22:00`); slukket = dag hele døgnet |
| Varmt vand | `HwcTempDesired` | stop-/starttemperatur for niveau **Normal** (start = stop − `VP vand hysterese`); `hot_water_demand` sættes til Normal |
| Opladning / legionella | `HwcSFMode = load` | starttemperaturen lægges 1 K under stop, til målet er nået (højst 3 t) |
| Brugsvand slukket (fravær) | `HwcOpMode = off` | stop/start sættes til 25/20 °C |
| El og varme | integreret effekt | NIBEs timetællere (`… current hour`) – samme tal som myUplink |
| Quick veto | VRC700 | rummålet = `VP veto temp` i `VP veto timer` timer |

**Skyggedrift:** når `VP smart prisstyring` er slukket, skrives intet til NIBE (kun basisværdierne én gang ved slukning). Integrationen måler, lærer og planlægger stadig, og ændringer i myUplink-appen (forskydning, stop-temperatur, hysterese) bliver nye basisværdier.

`VP K pr. trin` (standard 0,4): NIBE angiver ca. 1 trin pr. grad for gulvvarme og 2–3 trin pr. grad for radiatorer. Rumføler er valgfri (indstilling *Rumtemperatur-sensor*); uden den regnes der på modellen alene.

Ekstra entiteter med NIBE (bruges bl.a. af `heatpump-hydraulic-card`): `sensor.vp_kort_tilstand`, `vp_driftsstatus`, `vp_mal_forskydning`, `vp_el_effekt`, `vp_varmeeffekt_nibe`, `vp_el_time`/`vp_varme_time`/`vp_rumvarme_time`, `vp_scop_1_aar`, `vp_scop_10_aar` og `binary_sensor.vp_afrimning`, `vp_ventil_varmt_vand`, `vp_varmt_vand_engangshaevning`, `vp_dagperiode`.

**Solvarme** (begge anlæg, når en solfanger-sensor er sat; NIBE bruger BT53/BT54 som standard): `sensor.vp_sol_delta_t`, `vp_sol_status`, `vp_solvarme_timer_i_dag`, `vp_solfanger_max_24_t` og `binary_sensor.vp_solvarme_aktiv` (start/stop-ΔT fra NIBE, ellers 8/4 K).

**Spejlede hjælpere:** findes `input_boolean.vp_smart_prisstyring`, `vp_ude`, `vp_natsaenkning` (m.fl.), følger de integrationens kontakter begge veje, så kort og automationer der peger på dem virker uændret.

Dashboardet til NIBE laves med `python3 tools/nibe_dashboard.py` (oversætter ebusd-entiteter og fjerner kort, anlægget ikke har).

## Forudsætninger
- Home Assistant med **MQTT** og **ebusd** (MQTT-integration slået til), så sensorer som `sensor.heating_ebusd_hmu_flowtemp` og `sensor.heating_ebusd_700_z1daytemp` findes. Skrivning sker på `ebusd/<kreds>/<parameter>/set`.
- En elpris-sensor med `prices`-attribut (`start`, `end`, `price`) for nu og i morgen.
- Valgfrit: en `weather`-entitet (forvarmning), en elpris-prognose-sensor (legionella), en kontakt og effektmåler til radiatorpumpen.

## Installation
1. Kopiér `custom_components/vaillant_smartstyring` til `<config>/custom_components/` (eller tilføj repoet i HACS som brugerdefineret repository). Genstart.
2. *Indstillinger → Enheder & tjenester → Tilføj integration → Vaillant smartstyring*. Standardværdierne passer til `ebusd`, kreds `700` og præfikset `heating_ebusd`.
3. Det er det hele. **Smart prisstyring er tændt fra start** og går forsigtigt i gang (se *Blød start* nedenfor). Vil du først se, hvad den ville gøre, så sluk `switch.vp_smart_prisstyring`. Så rører integrationen ikke VRC700's mål.

## Blød start
- **Basis fra VRC700:** Ved første start sættes *VP rum dag basis*, *rum nat basis* og *varmt vand basis* til det, VRC700 står på (`Z1DayTemp`, `Z1NightTemp`, `HwcTempDesired`). Der skrives intet, før de er hentet. Har du allerede sat basisværdier, beholdes de.
- **Indkøring:** Afvigelserne fra basis (pristillæg/-fradrag og MPC-planens forskydning) starter ved 25 % og vokser til fuld styrke over *VP indkøring dage* (standard 21). Det går hurtigere, hvis varmebehovsmodellen bliver sikker før tid. Sensoren `VP indkøring` viser den aktuelle styrke i %. Sæt dagene til 0 for at styre med fuld styrke med det samme.
- **Ladehysterese:** VRC700 lader først, når beholderen er `CylinderChargeHyst` (typisk 5 K) under målet. Vandplanen sætter derfor målet mindst så højt over beholderen, dog højst `vand_max_temp`, og `VP vand sidst opladet` opdateres først, når opladningen faktisk er startet.
- **Små skridt:** Rummålene flyttes højst 0,5 °C pr. 30 min (1 °C, når planen flytter målet), også efter indkøringen. Fravær, pause og fejlsikring slår igennem med det samme.

Entiteterne hedder `sensor.vp_…`, `number.vp_…`, `switch.vp_…`, `select.vp_…`, `time.vp_…`, `text.vp_…` (fast `entity_id`, uafhængigt af enhedsnavn).

## Tjenester
`vaillant_smartstyring.` `pause` · `resume` · `quick_veto` · `stop_special_modes` · `hot_water_now` · `poll_all` ·
`parameter_load` · `parameter_write` · `schedule_load` · `schedule_save` · `week_load` · `week_save` · `week_copy` · `reload_schedules` · `scop_reset` · `learning_reset` · `home_now` · `set_legionella_done`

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
pytest            # ren logik + integration i HA-kerne
```

## Licens
MIT – se [LICENSE](LICENSE).
