# v1.5.0: bedre udnyttelse af VRC700's rummål

Grundlag: v1.4.8 (`3480b67`) + dit commit om 30 dages glemsel og 90 dages historik (`debb770`).
Der styres stadig kun med `Z1DayTemp`, `Z1NightTemp` og `HwcTempDesired`. Udkastet blev udgivet som v1.5.0; "Udkast" nedenfor er denne version.

## Kort fortalt

**Problemet:** v1.4.8 flytter næsten ingen varme. Backtesten i dit anlæg viser −0,01 kr opnået af 6,68 kr mulige på 7 døgn. Der er to årsager:

1. Planen skriver den *temperatur, den venter i huset* (fx 20,4 °C), som mål. Men VRC700 styrer fremløbet, og 0,1–0,4 K ændring giver næsten ingen varme og forsvinder ofte i afrundingen.
2. Den lærte varmekapacitet er endt på 0,0 kWh/K, så planen regnede med den nødværdi på 2,0, der ligger i koden, og ikke med dine 4,5. Så tror den, at huset ikke kan lagre varme.

**Løsningen:** Planen vælger nu, hvor mange hele grader målet skal flyttes (−2 til +2 K fra basis), ud fra hvor meget varme en grad giver. Det er HeishaOpts hovedidé, brugt på rummålet i stedet for kompressoren.

## Simuleret effekt

29. nov–29. dec 2026 med din målte udetemperatur, DK1-spotpriser og tariffer, og en varmepumpe tilpasset dine målinger. "Værdi" er renset for, at huset i snit er lidt koldere.

| Husets varmekapacitet | v1.4.8 | Udkast | Forskel pr. måned |
|---|---|---|---|
| 4,5 kWh/K | −1,0 % | −4,2 % | ca. 55 kr |
| 8 kWh/K | −0,8 % | −5,2 % | ca. 75 kr |
| 15 kWh/K | −0,8 % | −5,9 % | ca. 85 kr |
| 2 + 10 kWh/K (luft + gulv/vægge) | −0,9 % | −5,9 % | ca. 85 kr |

Udkastet var bedst i alle 20 afprøvede tilfælde, også når anlægget gav 0,4 eller 0,8 kW pr. grad i stedet for 0,55, når det gav 1 kW for meget, og når behovsmodellen ramte ±0,5 kW forkert.

**Prisen er større temperaturudsving.** I snit er huset 0,45 K under basis (v1.4.8: ca. 0,1 K), og det koldeste punkt er 1,3–1,55 K under. Det kan du justere (tallene er for 4,5 / 8 / 15 kWh/K):

| Indstilling | Værdi | Gennemsnit under basis |
|---|---|---|
| Max forskydning 2 K, komfortstraf 0,2 (din nuværende) | −4,2 / −5,2 / −5,9 % | 0,45 K |
| Max forskydning 1 K, komfortstraf 0,2 | −3,2 / −3,5 / −3,9 % | 0,45 K |
| Max forskydning 2 K, komfortstraf 0,4 | −3,1 / −4,1 / −4,9 % | 0,25 K |
| Max forskydning 2 K, komfortstraf 0,8 | −2,0 / −3,0 / −3,9 % | 0,12 K |

Er huset for koldt, så prøv komfortstraf 0,4 først.

### Det ved jeg ikke
- Alt ovenfor er simuleret. Det er **ikke afprøvet på varmepumpen**.
- Husets varmekapacitet er usikker: der er kun 1–2 døgns rumdata, og vinduerne var åbne undervejs. Indtil der er flere målinger, bruges dine 4,5.
- Flere kompressorstarter er ikke regnet med. Målet flyttes ca. 11–16 gange i døgnet mod ca. 8 i dag.
- +2 K hæver fremløbsønsket ca. 4 K og trækker energiintegralet ned. Da målet gik fra 18 til 20 °C den 27. december, nåede det −92 °min; din grænse for "bagud" er −180. Rammes den, går styringen selv tilbage til basis.

## HeishaOpt og din smartstyring

| Emne | HeishaOpt | v1.4.8 | Udkast |
|---|---|---|---|
| Hvad planen vælger | Varme, omregnet til varmepumpens styring | Rumtemperatur | Varme, omregnet til rummål |
| Varme pr. trin | Lært/omregnet | Ukendt | Lært dagligt; 0,46 kW/K på dine data |
| Varmekapacitet | Lært af længere perioder | Lært time for time (blev 0) | Lært over 12 timer, holdt mod din indstilling |
| Manglende målinger | Springes over | Talt som 0 kW varme | Springes over |
| Langsom fejlretning | Efter planens fejl | Efter afstand til målet | Efter planens fejl |
| Driftsstatus | ok / nedsat / ingen plan | Ingen | `sensor.vp_plan_status` |
| Frit komfortbånd ±0,3 K | Ja | Nej | Nej: gav kun ca. 0,4 procentpoint og 0,2 K koldere hus |
| Kompressor, pumpe, elpatron, tænd/sluk | Styres direkte | Nej | Nej: kræver andet end temperaturmål |

Det, din løsning allerede gør mindst lige så godt: COP lært af egne målinger, sol og vind i varmebehovet, model med to tidskonstanter, fravær med genopvarmning, legionella og lært varmtvandsbeholder.

## Fejl, der er rettet

**Læring og regnskab**
- 90 dages historik sammen med kun 60 gemte backtest-døgn ville få døgn 61–90 regnet om hver time og fortrænge de nyeste, så 7-dages-tallene blev forkerte. Det ramte, så snart `debb770` blev lagt ind.
- Manglende effekt- eller varmemåling blev til 0 kW varme og COP 1,0 i læringen.
- Afrimning og ukendt status blev talt som varmt vand.
- El- og varmetællere talte videre på sidste værdi, hvis målingen forsvandt. Nu højst 30 minutter.
- "Målt varmetab pr. grad" gav meningsløse tal, når det var næsten lige så varmt ude som balancetemperaturen.
- Backtestens "mulige besparelse" var varme, anlægget ikke kunne levere på kommando. Nu er det, hvad rummålet kan nå. Tallet bliver derfor lavere.

**Drift**
- Genindlæsning efter ændrede indstillinger (nyt i `3480b67`) lod en igangværende legionella eller opladning køre videre på den gamle instans, som så overskrev de gemte data.
- Blev Home Assistant genstartet under "varmt vand nu", blev driftsformen stående på "day".
- En kontakt gemt som "unavailable" blev slået fra ved opstart, også selve prisstyringen.
- En død rumføler blev brugt i det uendelige. Nu ignoreres den efter 6 timer uden livstegn.
- En gammel vejrprognose blev ved med at styre. Overståede timer fjernes nu.
- Planens timer forskød sig ved skift til og fra sommertid.
- Beskeden om en mislykket legionella kunne selv fejle, hvis føleren manglede.
- Husmodel og backtest regnes nu i baggrunden og blokerer ikke Home Assistant.

## Ryddet ud
- Importen fra det gamle hjælper-setup (`legacy.py`, tællerimport fra recorderen, tests og README-afsnit). Den kører kun ved allerførste start, og begge dine anlæg er for længst i gang.
- Kode, ingen brugte: `total_cost`, `legionella_due`, `cap1`, `NAMES`, `SAVE_TO`, `_leg_running`, `_unsub` og en dobbelt omkostningsberegning i planlæggeren.

**Ikke fjernet – kræver din stillingtagen:**
- Faste tillæg/fradrag, prisforvarmning og vejrforvarmning. De bruges kun, når MPC-planen er slået fra eller mangler, men er reserven.
- Spejlingen af `input_boolean.vp_*`. Den bruges af kortet på NIBE-anlægget.
- Brændselspriserne. Integrationen bruger dem ikke, men NIBE-dashboardet gør.

## NIBE-anlægget
Styringen dér er uændret bortset fra fejlrettelserne. Loggen viser, at myUplink 21. december afviste legionellaens stoptemperatur 60 °C og starttemperatur 55 °C. Det er ikke rettet; tjek, hvad anlægget tillader.

## Prøv det, og gå tilbage
1. Installér v1.5.0 via opdateringen i Home Assistant.
2. Behold komfortstraf 0,2 og max forskydning 2 K, eller start forsigtigt med 1 K.
3. Følg `sensor.vp_plan_status`, `sensor.vp_laering_varme_pr_k_rummal`, kompressorstarter og rumtemperatur i en uge.
4. Tilbage til den gamle opførsel uden ny version: sæt `number.vp_plan_max_forskydning` til 0.
