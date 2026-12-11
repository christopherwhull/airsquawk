# How the simulator differs from real airspace operations

The PiAware simulator (`tools/piaware-simulator.py`) produces traffic that *looks*
like a real ADS-B feed: airline callsigns, real airports and runways, published routes,
SIDs and STARs, ILS approaches, holding and go-arounds. It is built to exercise this
dashboard, not to model the National Airspace System (NAS). This document lists where
it departs from real operations, so that nobody reads simulated numbers as real ones.

**Do not use the simulator, its procedures or its figures for real flight planning,
training or operational analysis.**

The sim's own rules are in [SIM_ATC.md](SIM_ATC.md). The values below come from the
constants in `tools/piaware-simulator.py`.

## At a glance

| Area | Real NAS | Simulator |
|---|---|---|
| Who controls traffic | Many facilities (towers, TRACONs, centers), each owning its airspace, with handoffs between them | One central program that sees and moves every aircraft at once |
| Traffic demand | Airline schedules, banks at hubs, time-of-day patterns | Random city pairs from each airline's network, at a fixed rate per minute |
| Separation | 3 nm or 5 nm radar separation and 1,000 ft vertically, plus wake turbulence spacing | Time slots on the runway (90 s), and a 3 nm / 1,000 ft check above 10,000 ft every 5 s |
| Weather | Wind, ceilings, visibility, storms, icing; runway configuration follows the weather | No weather. One fixed "prevailing wind" per airport picks the runways |
| Approaches | ILS, RNAV, RNP, visual, circling; chosen by weather and equipment | Every arrival flies an ILS-style approach |
| Ground | Gates, taxiways, runway crossings, de-icing, ground stops | None. Aircraft appear at the runway threshold and vanish on landing |
| Aircraft performance | Depends on type, weight, wind and temperature | A few fixed rates and speeds shared by all airliners |
| Procedures in Canada | NAV CANADA published SIDs and STARs | Procedures the sim generates itself |
| Time | Real time | Real time, or faster with `--speed` |

## Air traffic control

**No facilities, sectors or handoffs.** In the NAS an aircraft is worked by clearance
delivery, ground, tower, departure, one or more centers, approach and tower again, each
on its own frequency and inside fixed airspace boundaries. The sim has none of that: one
loop applies all rules to all aircraft. There are no frequencies, no radio calls, no
sector capacity and no controller workload.

**Separation is simplified.**

| | Real NAS | Simulator |
|---|---|---|
| En route | 5 nm (3 nm in some terminal airspace), or 1,000 ft vertically up to FL410 with RVSM | 3 nm and 1,000 ft, checked every 5 s, only for climbing or cruising IFR above 10,000 ft |
| Conflict resolution | Controller issues headings, altitudes or speeds before separation is lost | The lower aircraft is climbed 1,000 ft (up to 42,000 ft) after the conflict is detected |
| Terminal area | Radar separation on final (often 2.5–3 nm), plus wake categories | No distance check on final; spacing is a 90 s time slot at the runway |
| Wake turbulence | Extra spacing behind heavy and super aircraft, and 2–3 min departure delays behind them | Not modelled. Every aircraft gets the same 90 s slot |
| Arrivals vs departures | Departures released between arrivals with defined gaps, and diverging courses | A departure waits 60 s after a landing or departure on that runway, and for no arrival due within 90 s |

**Holding is a simple orbit.** Real holds are racetracks at published fixes and
altitudes, with expect-further-clearance times and stacked levels. The sim slows an
early arrival to 160 kt and, if that isn't enough, puts it in a right-hand,
standard-rate orbit at 210 kt wherever it is (never within 15 nm of the airport).
Holders are released first in, first out, and no hold lasts more than 15 minutes, even
if the runway still has no room. With every runway closed, arrivals hold at 3,000 ft
above the airport until one reopens; there are no diversions.

**Landing too close behind another aircraft is allowed.** A landing 30–89 s behind the
previous one on the same runway still lands and logs a `separation` incident; only
under 30 s does it go around. In real operations a controller would have spaced the
aircraft or sent it around well before that.

**No traffic management.** There are no ground delay programs, ground stops, EDCTs,
miles-in-trail restrictions, arrival metering (TBFM) or reroutes. The only flow
control is the hold and the departure queue at each airport. A busy airport can build
up far longer queues than the real system would ever allow.

**Corrections a controller would never make.** Once a minute a watchdog finds en-route
aircraft pointed more than 90° away from their destination and turns them straight back
on course. A real aircraft would be turned gradually, by ATC instruction.

## Airports and runways

- **Runway choice.** Real airports change configuration with wind, weather, noise rules
  and time of day, and may use different runways for arrivals and departures. The sim
  takes one fixed wind per airport (westerly between 30° and 60° N, with a small
  per-airport offset) and lands and departs on the same runways in the same direction.
  The only way to change runways is by command (see [SIM_ATC.md](SIM_ATC.md#controlling-runways)).
- **Runway assignment.** Real arrivals usually learn their runway from the STAR and
  ATIS long before the field. The sim assigns the least-loaded runway once the aircraft
  is within 40 nm.
- **Capacity.** Real arrival rates depend on weather, runway layout and fleet mix. The
  sim's capacity follows directly from the 90 s slot per landing runway.
- **No ground movement.** No gates, taxi times, runway crossings, de-icing or
  turnarounds. A departure appears at the threshold at 150 kt and climbs; an arrival
  disappears at touchdown.

## Routes and procedures

- **Routes.** Where a real filed route for a city pair is on file, the sim flies its
  fixes. Otherwise the aircraft flies direct (`DCT`) between airports, which real
  long-haul IFR traffic rarely does.
- **SIDs and STARs at US airports** come from the FAA's published procedure data
  (CIFP), but only their fixes are used. Altitude and speed restrictions, runway-specific
  legs and published vectors are not flown as published. The STAR is chosen by the
  sim's fixed wind; the SID by the direction of the first route fix.
- **Canadian airports use generated procedures.** The FAA data has no Canadian
  procedures, and NAV CANADA's are licensed. For CYYZ, CYVR, CYYC, CYUL, CYEG, CYWG,
  CYOW, CYQB, CYXU and CYHZ the sim builds its own: `SIMARRN/E/S/W` and
  `SIMDEPN/E/S/W`, with six-character fixes such as `YYZW02`. **They are not the
  published procedures and bear no relation to them.** See
  [SIM_ATC.md](SIM_ATC.md#canadian-airports-and-generated-procedures).
- **Approaches.** Every arrival flies an ILS-style approach: an intercept fix 16 nm out
  and 3 nm to the side, at most a 30° intercept, and a 3° glideslope. There are no
  RNAV, visual, circling or side-step approaches, and no missed approach procedure from
  the chart. A go-around flies runway heading up to 3,000 ft above the airport and 5 nm,
  then rejoins at an intercept fix.
- **Minimum altitudes.** The sim uses a coarse minimum safe altitude grid for flight
  plan text. It does not model terrain, MVAs or obstacle clearance on procedures.

## Aircraft

| | Real | Simulator |
|---|---|---|
| Climb | Varies with type, weight and altitude | 2,000 ft/min for all airliners; 700 ft/min for light aircraft |
| Descent | Planned from a top of descent, often with continuous descents | 1,500 ft/min, starting about 120 nm out (up to 2,500 ft/min near the field) |
| Cruise speed | Mach number by type; groundspeed changes with wind | 420–490 kt groundspeed, random per flight; no wind aloft |
| Cruise altitude | By direction of flight, type and weight; step climbs | Random from FL280–FL400 in even thousands, whatever the direction |
| Approach speed | Type and weight specific | Up to 200 kt until 3 nm from the threshold, then 160 kt |
| Turns | Bank-limited, standard rate in holds | Up to 3°/s high, 7°/s low |
| Light aircraft (VFR) | Many profiles, flight following, airspace clearances | 95–125 kt at 2,500–5,500 ft, 70–160 nm trips, squawk 1200, never sequenced |

The emitter category (A3–A5) is picked at random and does not change performance.

## Airspace and traffic types

- **No airspace classes.** There is no Class B, C or D, no TFRs, no restricted or
  military areas, and no special use airspace. VFR aircraft fly through busy terminal
  areas without clearances, and IFR arrivals don't avoid them.
- **Only airliners and light aircraft.** No military, cargo patterns, business jets,
  helicopters, gliders, balloons, drones, or oceanic and international traffic outside
  the airports in the sim.
- **Squawk codes** are discrete for every IFR flight and reserved codes are never
  assigned, which matches real practice. This simulator does not generate emergencies
  (7500, 7600, 7700): the `emergency` field is always `none`.
- **Callsigns and pairs.** Airline prefixes and the airports each airline serves come
  from the airline network data, but flight numbers are random and do not match real
  schedules. The same callsign can mean different flights on different days.

## Time and data

- **Steady demand.** Flights start at a fixed rate per minute, day and night. Real
  traffic has morning and evening peaks, hub banks, overnight lulls and weekly and
  seasonal cycles.
- **`--speed`.** The sim can run faster than real time. Log timestamps, landing and
  incident records then use the sim clock, which runs ahead of the wall clock. The
  `now` in the aircraft feed stays on real time. See [SIM_ATC.md](SIM_ATC.md#running-faster).
- **ADS-B reception.** The sim reports every aircraft it simulates, perfectly, at every
  step. A real receiver loses aircraft behind terrain and beyond about 250 miles, and
  sees gaps, garbled messages and aircraft without position.
- **Incidents.** The incident log (`tools/incidents.ndjson`) records the sim's own rule
  breaks: go-arounds, short landing gaps, conflicts, off-airport landings and runway
  changes. These are not loss-of-separation events as the FAA defines them, and their
  rates say nothing about real-world safety.

## What the sim is good for

- Exercising the dashboard, APIs and pages with realistic-looking, high-volume traffic.
- Seeing how a set of simple rules (fixed slots, holding, departure gaps) behaves under
  load, for example closing runways or flooding an airport.
- Repeatable stress tests, faster than real time with `--speed`.

It is **not** a model of NAS capacity, delays, controller procedures or safety, and its
procedures, routes and figures should not be quoted as if they were.
