<p align="center">
  <img src="custom_components/smart_heat_optimizer/brand/logo@2x.png" alt="Smart Heat Optimizer-logo, een huis met warmtegolf" width="128" height="128">
</p>

# Smart Heat Optimizer

Home Assistant-integratie voor verwarmen tegen dynamische stroomprijzen. Eén rollende planning voor maximaal vier zones met een gedeelde warmtepomp. Simulatie staat standaard aan.

## Installatie via HACS of Marketplace

Home Assistant Core 2026.1.3 of nieuwer, met Recorder actief. Zorg dat je thermostaten, stroomprijzen en een weerentiteit met uurverwachting al beschikbaar zijn in Home Assistant.

1. Open **HACS** of **Marketplace** en kies **⋮ → Aangepaste repositories** (*Custom repositories*).
2. Voeg `https://github.com/PsychoMnts/smart-heat-optimizer` toe als type **Integratie**.
3. Download **Smart Heat Optimizer** en herstart Home Assistant.
4. Open **Instellingen → Apparaten en diensten → Integratie toevoegen** en zoek op **Smart Heat Optimizer**.

Bij een handmatige installatie kopieer je de map `custom_components/smart_heat_optimizer` naar `/config/custom_components/`. Herstart daarna en volg stap 4. [HACS-documentatie over aangepaste repositories](https://www.hacs.xyz/docs/faq/custom_repositories/)

### Een update installeren

Zie je een korte commitcode als geïnstalleerde versie? Open **Smart Heat Optimizer** in Marketplace en kies **⋮ → Een andere versie installeren**. Selecteer de nieuwste genummerde release en herstart Home Assistant. Controleer bij een ontbrekende versie of Marketplace met GitHub verbonden is. Gebruik in de oudere HACS-interface **⋮ → Informatie bijwerken** en daarna **Opnieuw downloaden** om een releasetag te selecteren. [Marketplace-versies](https://www.home-assistant.io/integrations/marketplace/#installing-another-version) · [HACS-repositoryinformatie](https://www.hacs.xyz/docs/use/repositories/dashboard/#updating-repository-metadata)

## Configuratie stap voor stap

1. **Kies zones, prijzen en weer.** Selecteer één tot vier `climate`-entiteiten met één verwarmingssetpoint, een prijssensor met tarieven per uur of kwartier en een `weather`-entiteit met een uurverwachting. Laat **Simulatiemodus** aan. [Ondersteunde gegevensbronnen](#invoer)
2. **Stel de warmtebron en tarieven in.** Vul het maximale thermische vermogen in **kW warmte**, de COP bij 7 °C en, indien bekend, de capaciteit bij koud weer in. Kies oplopende grenzen voor goedkoop, duur en extreem, in dezelfde valuta per kWh als je contract. Reken btw en variabele toeslagen één keer mee.
3. **Koppel optionele sensoren.** Kies een vermogenssensor en/of energieteller per buitenunit. Zet **Eén gezamenlijke meter voor de buitenunits** aan als beide units achter dezelfde meter zitten en vul die in bij buitenunit 1. Je kunt ook een buitentemperatuursensor, voorspeld PV-overschot en een `input_boolean` voor handmatige pauze koppelen. [Elektriciteitsmeting en COP](#elektriciteitsmeting)
4. **Configureer elke zone.** Kies de comforttemperatuur, de onder- en bovengrens, het minimumsetpoint en het type warmteafgifte. Zet **Verwarmingscircuit staat altijd open** aan als een zone geen afsluitbare kraan heeft. [Voorbeeld voor Quatt Duo met Tado](#quatt-duo-met-tado)
5. **Kies wie de warmtepomp kan starten.** Selecteer de enige bronthermostaat als je installatie zo is aangesloten. Laat het veld leeg als iedere gekozen zone de warmtepomp kan inschakelen.
6. **Controleer de planning in simulatie.** Bekijk de planning, voorspelde temperaturen en modelbetrouwbaarheid. Als de plannen bij je woning passen, zet je simulatie uit via de opties. Zones met te weinig trainingsdata volgen hun comfortsetpoint. Als alleen één thermostaat de bron kan starten, wacht actieve optimalisatie totdat het model voor die zone betrouwbaar is. [Regeling en terugval](#regeling) · [Voorbeelddashboard](#dashboard)

### Eerste controles

| Wat zie je? | Wat controleer je? |
| --- | --- |
| Planning blijft leeg | De prijssensor bevat een geldig tarief voor het huidige tijdvak en de weerentiteit levert een uurverwachting. |
| Model blijft leren | Recorder bewaart kamertemperatuur, thermostaatstatus en buitentemperatuur. Historie met en zonder warmtevraag is nodig. |
| Kosten voor morgen zijn leeg | Open de sensorattributen voor de beschikbare kwartieren. Een dagtotaal verschijnt zodra alle tarieven voor morgen beschikbaar zijn en een bruikbare uurvoorspelling beschikbaar is. |
| Gemeten verbruik toont weinig kwartieren | Controleer eenheden en Recorder-historie van alle ingestelde buitenunits. |

## Quatt Duo met Tado

| Zone | Comfort | Comfortgrenzen om mee te beginnen | Afgifte | Altijd open |
| --- | ---: | ---: | --- | --- |
| Woonkamer | 21 °C | 20,5–21,5 °C | Vloerverwarming | Ja |
| Badkamer | 20 °C | 19,5–20,5 °C | Radiator | Nee |

Stel per zone ook een minimumsetpoint in. Kies de woonkamer als enige bronthermostaat als alleen die Tado-zone de Quatt kan inschakelen. Laat het veld leeg als beide zones de bron kunnen inschakelen. De woonkamer kan warmte blijven ontvangen zodra de bron draait. De badkamer krijgt een eigen model dat sneller warmteverlies kan leren. Stel het maximale thermische vermogen, de COP en het koudweervermogen in aan de hand van de gegevens van de installatie. Selecteer bij voorkeur ook het actuele elektrische vermogen van de warmtepomp in W of kW.

## Invoer

- **Stroomprijzen** · Kies een sensor met `raw_today` en `raw_tomorrow` (bijvoorbeeld de Nord Pool HACS-sensor), complete numerieke daglijsten in `today` en `tomorrow`, of tijdstempelrecords in `data`, `prices`, `forecast`, `prices_today` of `prices_tomorrow`. Records bevatten `start`, bij voorkeur `end`, en `price` of `value`. Gebruik ISO 8601 met UTC-offset. Zowel uur- als kwartiertarieven werken, ook op dagen met 23 of 25 uur. Een nog ontbrekende morgenprijs verkort de horizon. De [voorbeeld-template](examples/nord_pool.yaml) vult de stand-alone prijssensor van Nord Pool Core aan en controleert rond 13:00 elke minuut op nieuwe morgenprijzen. De integratie herberekent zodra de gekoppelde sensor nieuwe prijzen doorgeeft. [Nord Pool-actiedocumentatie](https://www.home-assistant.io/integrations/nordpool/)
- **Prijsinstellingen** · Gebruik dezelfde valuta als in Home Assistant. Per MWh en herkenbare cent/kWh-eenheden worden omgerekend. Stel eventueel een vermenigvuldiger en vaste opslag in voor btw en kosten per kWh als de bron die nog niet bevat. De drie configureerbare drempels gelden na die correctie.
- **Weer** · Kies een `weather`-entiteit die `weather.get_forecasts` voor `hourly` ondersteunt. Een eigen buitensensor is optioneel voor lokale meting en training. Laat Recorder klimaatattributen, weer of buitentemperatuur en eventueel warmtepompvermogen bewaren.
- **Zon** · Optioneel. Een sensor kan in `forecast` intervallen met `start`, `end` en `surplus_kw` of `power_kw` aanbieden. Solcast-lijsten met `period_start` en `pv_estimate` en ISO-getimestampte `watts`-mappings worden ook gelezen. Lever waar mogelijk het overschot na huisverbruik aan. Het model waardeert verbruikte zonnestroom tegen de ingestelde terugleververgoeding. [Home Assistant-weerentiteiten](https://www.home-assistant.io/integrations/weather/)

## Elektriciteitsmeting

Open de integratieopties en kies per meetcircuit een actuele vermogenssensor in W of kW, een cumulatieve teller in Wh of kWh, of beide. Bestaande energievelden worden automatisch overgenomen.

| Installatie | Invullen |
| --- | --- |
| Eén meter voor beide buitenunits | Zet **Eén gezamenlijke meter voor de buitenunits** aan en gebruik alleen de velden van unit 1. |
| Afzonderlijke meters | Vul unit 1 en 2 elk in met hun eigen sensoren. |
| Een afzonderlijke meter voor elektrische bijverwarming | Vul de velden voor bijverwarming in. Zet **Bijverwarming zit in het hoofdtotaal** aan als de buitenunitmeters de bijverwarming al omvatten. Als het een apart stroomcircuit is, laat de schakelaar uit zodat die energie bij het totaal komt. |

De bijverwarming krijgt, indien gekoppeld, een aparte sensor voor gemeten verbruik vandaag. Het totale metergedeelte vormt de basis voor de werkelijke kosten en elektrische modeltraining.

Per kwartier telt elk gekozen circuit één keer mee. Een bruikbare teller heeft voorrang en bij ontbrekende tellerdata gebruikt de integratie het vermogen van diezelfde unit. Bij een reset zoekt de integratie vanaf de nieuwe tellerstand verder. Onvolledige circuits, ongeldige waarden en onwaarschijnlijke sprongen worden overgeslagen. Vermogen wordt maximaal een uur doorgetrokken vanaf de laatste Recorder-meting. Tellerstappen tot een uur worden gelijkmatig verdeeld over hun meetinterval. Neem alle gekozen meters en thermostaten op in Recorder.

- **Gemeten stroomverbruik vandaag en stroomkosten vandaag** · Uit volledig gedekte kwartieren sinds lokale middernacht. Kosten gebruiken de gearchiveerde variabele tarieven en zijn vóór toerekening van eigen zonnestroom. De attributen tonen hoeveel verstreken kwartieren gemeten en geprijsd zijn.
- **Voorspeld verbruik en voorspelde kosten morgen** · Verbruik over de beschikbare planning. De kostensensor voor morgen wacht op dekking van de hele lokale dag en toont tussentijds de kosten voor de beschikbare kwartieren in de attributen. Dit werkt ook op dagen met zomer- of wintertijd. De voorspelde kosten houden rekening met optionele PV en terugleververgoeding.
- **Geschatte besparing en modelafwijking** · De bestaande besparingssensor vergelijkt met vaste comfortsetpoints onder dezelfde omstandigheden. Het attribuut `preheat_savings` toont het verschil met een geoptimaliseerde planning zonder voorverwarming, wanneer een voorverwarmingsplan beschikbaar is. De afwijkingssensor vergelijkt opgeslagen kwartierprognoses met metingen waarbij de thermostaatsetpoints overeenkwamen, en toont ook de validatiefout van het verbruiksmodel.
- **Gemeten COP vandaag** · Verschijnt bij een optionele sensor voor werkelijk afgegeven thermisch vermogen of cumulatieve warmteproductie. De warmtemeter moet dezelfde installatie dekken als de elektriciteitsmeters. COP is de verhouding tussen gemeten warmte en stroom in gezamenlijk gedekte kwartieren.

Het elektrische model gebruikt buitentemperatuur, kamertemperaturen, setpoints, opwarmsnelheid en het geschatte bronvermogen. Het gaat pas in gebruik als het de COP-schatting op apart gehouden metingen verslaat. Tot die tijd schat de optimizer het verbruik met het COP-model. Voorverwarmen wordt alleen gekozen als het over de prijshorizon goedkoper is dan een uitvoerbare planning zonder voorverwarming. Beide plannen gebruiken dezelfde weersomstandigheden, COP, comfortgrenzen en extra warmteverliezen bij hogere temperaturen.

## Regeling

De integratie herberekent elk kwartier en bij gewijzigde tarieven en uurverwachtingen. Ze plant over de volledige aaneengesloten prijshorizon, inclusief morgen. De weging wordt voorzichtiger op langere termijn en bij ontbrekende weerwaarden verderop gebruikt het model de laatste bruikbare verwachting met een lagere betrouwbaarheidsweging. Prijspieken buiten vier uur tellen mee.

Het 2R2C-model leert warmteverlies, effectieve thermische massa en afgiftevertraging. Bij voldoende variatie kan het warmteoverdracht tussen zones leren. Bij het laden onderzoekt de integratie direct tot **30 dagen Recorder-historie**. Stel het venster in op 7 tot 90 dagen. De eigen bewaartermijn van Recorder bepaalt hoeveel gegevens werkelijk beschikbaar zijn. Daarna controleert de integratie elk uur op minimaal twee nieuwe bruikbare kwartieren per model. De training verlangt aparte perioden met en zonder verwarming en houdt een deel van de metingen achter voor validatie. Een bestaande betrouwbare fit blijft behouden als de nieuwe slechter presteert. Beheerders kunnen via **Nu trainen** of de actie `smart_heat_optimizer.train` direct opnieuw trainen.

Voorspellingen in simulatie gebruiken waar nodig voorlopige modelwaarden. Bij actieve regeling krijgen zones onder 45% modelbetrouwbaarheid hun gewone comfortsetpoint. Betrouwbare zones kunnen zelfstandig blijven optimaliseren als de bron veilig aangestuurd kan worden. Bij een probleem met verplichte invoer valt de regeling terug op bereikbare comfortsetpoints.

Voor een verwacht duur prijsblok kan de optimizer het setpoint tijdelijk verhogen binnen de comfortgrenzen. Ook een normaal tarief komt in aanmerking als het volgende prijsblok boven de ingestelde dure grens komt. Met 180 minuten vasthoudtijd kan de verhoging alleen beginnen als er nog minstens drie uur tot dat prijsblok over is. Zo kan het setpoint bij het begin van het dure blok weer omlaag.

Bij extreme tarieven kiest de regeling het ingestelde minimumsetpoint zodra de vasthoudtijd is verstreken. Bij een setpoint van 18 °C bepaalt de thermostaat zelf wanneer hij warmte vraagt om 18 °C te bewaken. De Quatt blijft zijn eigen compressor, bijverwarming, vorstbeveiliging en tapwater regelen. De integratie gebruikt alleen `climate.set_temperature`, in verwarmingsmodus of een automatische modus met één verwarmingssetpoint. Tado kan zo’n setpoint als tijdelijke of handmatige overlay behandelen, afhankelijk van de Tado-instellingen. Verwarmingsmodi en Tado-schema’s worden door Smart Heat Optimizer niet gewijzigd.

De minimale vasthoudtijd geldt standaard per zone, ook bij een extreem tarief, herplanning, terugval naar comfort en herstart. Met **Sta een tussentijdse wijziging toe bij voorrang** kan een betrouwbare zone hooguit eenmaal per vasthoudperiode afwijken. Dat kan bij twee opeenvolgende extreme kwartieren, voor herstel naar comfort als de kamer meer dan 0,3 °C onder de comfortondergrens komt tijdens een gewoon tarief, of voor correctie van een setpoint onder het ingestelde minimum. Onder het gekozen minimumsetpoint blijft de thermostaat zelf de temperatuur regelen. Een handmatig aangepast setpoint start een nieuwe vasthoudtijd voor de integratie. Bij het uitschakelen van de integratie worden bereikbare setpoints pas teruggezet als hun vasthoudtijd al verstreken is. Met een `input_boolean`-helper kun je de regeling handmatig pauzeren.


## ApexCharts-dashboard

1. Installeer **ApexCharts Card 2.x** via HACS of Marketplace onder **Dashboard**. Controleer bij **Instellingen → Dashboards → ⋮ → Bronnen** dat ApexCharts Card als JavaScript-module is geladen. [ApexCharts Card](https://github.com/RomRider/apexcharts-card)
2. Voeg bij **Bronnen** ook `/smart_heat_optimizer/dashboard.js` toe als **JavaScript-module**. Herstart Home Assistant na installatie of update van de integratie en vernieuw de browserpagina.
3. Maak een leeg dashboard. Open via de bewerkstand **⋮ → Ruwe configuratie-editor** en plak [de complete ApexCharts-configuratie](examples/apexcharts-dashboard.yaml). Je kunt ook alleen de kaart met type `custom:smart-heat-optimizer-dashboard` aan een bestaand dashboard toevoegen.
4. Houd de planningssensor van Smart Heat Optimizer ingeschakeld. Het dashboard vindt de geconfigureerde zones en sensor-ID zelf.

**Strategie** toont de beslisreden, simulatiestatus, volgende actie, stroomprijs, actueel vermogen of een recent gemeten kwartiergemiddelde, en COP als er een warmtemeter is. Gemeten kosten staan apart van de geschatte of gesimuleerde besparing ten opzichte van vaste comfortsetpoints. Voor de besparing is geen gemeten referentie beschikbaar.

Onder **Gewenst setpoint per zone** zie je de actuele temperatuur, comfortgrenzen, actief en gepland setpoint en thermische autonomie. Beheerders kunnen de comforttemperatuur direct wijzigen. **Leerstatus** toont per model bruikbare, afgekeurde en nieuwe kwartieren, de verklaringen bij blokkades, betrouwbaarheid, validatiefout en trainingsmomenten.

**Vandaag en morgen** toont gesynchroniseerde grafieken voor stroomprijzen, voorspeld en gemeten vermogen en verbruik, en per zone temperatuur, setpoints en comfortgrenzen. Verticale markeringen tonen de huidige tijd. De achtergrond markeert voorverwarmen, verlagen en extreme prijspauzes. Kies een datum bij **Opgeslagen voorspellingen** voor een oorspronkelijke dagplanning of herberekening met latere metingen ernaast. Via **Gisteren**, **Afgelopen 7 dagen** of **Afgelopen 30 dagen** vergelijk je de oorspronkelijke referentieplannen met de metingen. De grafieken tonen ook de dagelijkse MAE/RMSE, modelbetrouwbaarheid en thermische parameters. Dagtotalen in de oudere perioden tellen uitsluitend kwartieren met gegevens aan beide kanten op.

Het [dashboard met standaardkaarten](examples/dashboard.yaml) blijft beschikbaar. Voor dat voorbeeld kun je de entiteit-ID’s aanpassen aan je installatie.

## Historische prognoses en modelvalidatie

Iedere herberekening krijgt een eigen archiefrecord met aanmaaktijd en tijdstempels in UTC. Zodra de tarieven voor morgen compleet zijn, legt de integratie de eerste prijsreeks vast. De eerste beschikbare deelplanning en de eerste volledige dagplanning krijgen elk een eigen record. Vergelijkingen gebruiken de vastgelegde dagplanning, met de deelplanning of de eerste beschikbare herberekening als terugval. De ingestelde bewaartermijn is standaard **90 dagen** en staat bij de integratieopties. Een lokaal SQLite-bestand bewaart prognoses en metingen afzonderlijk.

Temperatuur wordt vergeleken op het einde van een kwartier. Energie en kosten gebruiken aaneensluitende, volledig gemeten kwartieren. Voor historische kosten gebruiken voorspelling en meting de variabele tarieven vóór PV-toerekening. Bias en procentuele afwijking zijn positief bij overschatting. De procentuele afwijking gebruikt de absolute som van het gemeten totaal als noemer en blijft leeg bij een totaal rond nul. De integratie kan eerder hertrainen bij aanhoudende fouten tijdens kwartieren met overeenkomende setpoints. Bestaande acceptatiecontroles op aparte trainingsdata blijven gelden.

De sensor **Temperatuurafwijking gisteren** toont een compacte validatiesamenvatting. De bestaande plannings- en temperatuursensoren geven de eerste acht kwartieren in hun attributen. Het dashboard haalt het volledige bereik en archief op via het geauthenticeerde Home Assistant WebSocket-commando `smart_heat_optimizer/history`.

| Modus | Velden | Resultaat |
| --- | --- | --- |
| `planning` | Geen | Actuele planning voor vandaag en morgen, met referenties naar de dagplannen |
| `comparison` | `days`: `1`, `7` of `30` | Kwartierwaarden, dagelijkse validatiefouten en ontwikkeling van de modellen |
| `runs` | `day` in formaat `JJJJ-MM-DD`, optioneel `before_id` | Tot 100 versies met aanmaaktijd, nieuwste eerst |
| `run` | `id_of_run` | Exact bewaarde prognose met afzonderlijke metingen, of tariefpublicatie |

## Ontwikkeling

Installeer Home Assistant Core, `pytest`, `pytest-asyncio` en `ruff` in een aparte virtualenv. Voer `python -m pytest`, `ruff check .` en `ruff format --check .` uit. De integratie heeft geen eigen runtime-dependencies. Architectuurkeuzes staan in [AGENTS.md](AGENTS.md).
