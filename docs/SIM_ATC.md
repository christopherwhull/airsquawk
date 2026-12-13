# Simulator ATC rules: runways, arrivals, departures

How the PiAware simulator (`tools/piaware-simulator.py`) handles runways, arrivals and
departures for IFR traffic, and how to control those rules while the sim runs. VFR
traffic is not sequenced and does not use these rules.

The constants named below are defined in `tools/piaware-simulator.py`. Most sit on the
`Simulation` class; the others are module-level.

These rules are a simplification, not real ATC. For where they differ from real
operations, see [How the simulator differs from real airspace operations](SIM_VS_NAS.md).

## Landing runways

Each airport has a set of **landing runways**, the runway ends arrivals are assigned to.
The sim picks the set from the first of these that applies:

1. **Approaches opened by command.** If you set the approaches (see
   [Controlling runways](#controlling-runways)), those runway ends are used.
2. **The airport's normal runways.** These are the configured parallel pair if there is
   one (for example ORD 27L/27R, LAX 24R/25L), otherwise the primary runway.
3. **The best open runway into the wind,** if every normal runway is closed.
4. **None,** if every runway is closed. The airport is then closed.

**Parallel runways** (courses within 15°) keep their approaches apart. Each one is
given the intercept fixes on its outer side, so the two finals never cross. A runway
with no parallel can be joined from either side.

Departures take off from the same set of runways (see [Departures](#departures)).

## Arrivals

### Runway assignment

An arrival is assigned a landing runway once it is within 40 nm of the airport. It
gets the least-loaded runway; ties go to the centerline nearest the aircraft. If the
landing runways change, any aircraft not yet on final whose runway is no longer in the
set is reassigned on the next tick.

### ILS approach

| Rule | Value | Constant |
|---|---|---|
| Intercept fix | 16 nm out on the extended centerline, 3 nm to the side | `ILS_FIX_NM`, `ILS_FIX_OFFSET` |
| Largest intercept angle onto the localizer | 30° | `ILS_MAX_INTCPT` |
| Glideslope | 3° (about 318 ft per nm) | `ILS_GS_FT_PER_NM` |
| Approach speed | up to 200 kt until 3 nm from the threshold, then 160 kt | — |

### Spacing and holding

Every inbound IFR flight within 60 nm path distance (`ARR_ZONE_NM`) is given a landing
slot, in order of arrival time, at least 90 s (`RUNWAY_SEP_S`) behind the aircraft
ahead on the same runway.

- **Slowing down.** An aircraft that is early for its slot is slowed, down to 160 kt
  (`MIN_GS`).
- **Holding.** If slowing isn't enough, the aircraft enters a hold at 210 kt
  (`HOLD_GS`). A hold never starts within 15 nm of the airport (`HOLD_MIN_NM`).
- **Release.** Holders are released first in, first out as slots open. Nobody holds for
  more than 15 minutes (`HOLD_MAX_S`); after that the aircraft is let out regardless.
- **Airport closed.** If every runway is closed, arrivals hold at 3,000 ft AGL until a
  runway reopens.

The arrivals board shows each holder's place in the queue, how long it has held, and
its estimated release.

### Landing separation

At touchdown the sim checks the gap since the last landing on the same runway:

| Gap behind the previous landing | Result |
|---|---|
| 90 s or more (`RUNWAY_SEP_S`) | Lands normally |
| 30–89 s | Lands, and a `separation` incident is logged |
| Under 30 s (`RUNWAY_GA_S`) | Goes around ("runway busy") |

An aircraft on final to a runway that has just been closed also goes around.

### En-route conflict separation

Every five seconds, the simulator scans airborne IFR and high-altitude VFR traffic.
When aircraft are within 3 nm horizontally and 1,000 ft vertically:

- For IFR/IFR conflicts, one aircraft is issued a temporary `SEPxxxx` fix
  approximately 12 nm ahead, 45 degrees away from the conflicting traffic.
  The original route remains after the temporary fix.
- For IFR/VFR conflicts, the IFR aircraft keeps the existing vertical resolution
  and is climbed at least 1,000 ft above the VFR aircraft.

The temporary fix remains active for at most three minutes and is shown as a
`vector` next fix. Each resolution is recorded as a `conflict` incident with the
fix coordinates and vector bearing.

### Go-around

A go-around has its own phase, `go_around`, shown as "Go Around" on every page.

1. **Climb out.** The aircraft flies runway heading and climbs to at least 3,000 ft
   AGL (`GA_MIN_AGL`), at no more than 210 kt (`GA_GS`).
2. **Pick a fix.** Once it is at 3,000 ft AGL or higher and 5 nm (`GA_LEG_NM`) past the
   point where it went around, it picks an intercept fix to rejoin from. The fix must be
   at least 10 nm away (`GA_FIX_MIN_NM`), and the least-loaded one is chosen, on any
   open landing runway.
3. **Rejoin.** Within 2 nm of that fix it returns to the normal descent and approach.

## Departures

IFR departures wait in a queue and are released by `Simulation._release_departures`.
A departure takes off from one of the airport's current landing runways, in the same
direction as arrivals, when **all** of these hold for that runway:

| Rule | Value | Constant |
|---|---|---|
| No departure from this runway in the last | 60 s | `DEP_SPACING_S` |
| No landing on this runway in the last | 60 s | `DEP_AFTER_LAND_S` |
| No arrival on this runway's final due within | 90 s | `DEP_ARR_CLEAR_S` |

The arrival time is the aircraft's remaining distance on final divided by its ground
speed, counted as at least 120 kt.

If more than one runway qualifies, it uses the one whose last departure was longest
ago. If none qualifies, the aircraft holds short and is checked again every tick. The
first time it waits, the sim log prints a `DEP-HOLD` line.

On release, the aircraft starts at the runway threshold, on runway heading, at 150 kt,
and climbs.

**Special cases:**

- **Airport closed:** departures wait until a runway reopens.
- **No runway data:** the airport releases departures at once, with no spacing.
- **VFR flights** skip the queue. So do flights added with the insert API, unless
  the request asks for `"phase": "departure"` (see [Inserting flights](#inserting-flights)).

**What the rule doesn't cover:**

- Arrivals don't wait for departures. The landing check only looks at the previous
  landing.
- Departures are not counted in the landing gap figures or the incident log.

## Controlling runways

### From the page

Open `http://localhost:3002/insert-flights` and pick an airport. The **Runways** card
lists each physical runway (both ends, for example `04R/22L`):

- **Close runway / Open runway.** Closing covers both ends.
  - Aircraft on its final go around.
  - Aircraft vectored to it, and go-arounds heading for its fixes, move to an open
    runway.
- **▶ Approach 22R** opens an approach to that runway end for arrivals. It reopens the
  runway first if it's closed. Arrivals not yet on final are reassigned across all
  open approaches.
- **■ Stop 22R** takes that approach out of use. Aircraft already on that final still
  land; the rest move to another open approach.
- **Reset to normal** appears once you have changed the approaches. It returns to the
  airport's normal runways.
- An optional **reason** box. The reason is stored with the closure and written to the
  incident log.

**Refused commands:**

- Both ends of one runway can't take arrivals at the same time. The opposite end's
  button is grayed out.
- You can't stop the last open approach. To shut the airport, close the runway instead.

**Average gap chip.** Each runway shows a ⏱ chip with its average gap between landings
over the last hour:

| Colour | Average gap |
|---|---|
| Green | 90 s or more |
| Orange | 60–89 s |
| Red | under 60 s |

Hover over the chip to see the number of gaps, the shortest gap, and how many were
under 90 s. A runway needs two landings in the last hour before the chip appears.

### From the API

```http
GET  /api/sim/runways/KMDW
POST /api/sim/runways
Content-Type: application/json

{"airport": "KMDW", "runway": "22R", "action": "approach_on", "reason": "flood relief"}
```

| `action` | Effect |
|---|---|
| `close` | Close the runway (both ends) |
| `open` | Reopen it |
| `approach_on` | Open arrivals to this runway end |
| `approach_off` | Stop arrivals to this runway end |
| `approach_reset` | Back to the normal runways (`runway` is ignored) |

- **Runway names:** a missing leading zero is accepted ("4L" for "04L").
- **Response:** the runway status and `landing_rwys` (the runways now taking arrivals).
  It also includes `changed`, and `affected` (the callsigns sent around or
  reassigned).
- **Errors:** an error returns HTTP 400 with an `error` message.

The same endpoints are on the sim directly at `/data/runways/<ICAO>` and
`POST /data/runways`.

**Persistence:** closures and approach settings are saved in `tools/sim_state.json` and
restored when the sim restarts.

## Inserting flights

`POST /api/sim/flights` (or `/insert-flights`) adds IFR flights. Each item needs `dst`.

```http
POST /api/sim/flights
Content-Type: application/json

{"flights": [
  {"dep": "KORD", "dst": "CYYZ", "count": 3, "min_nm": 90, "max_nm": 120},
  {"dep": "CYYZ", "dst": "KATL", "phase": "departure"}
]}
```

| `phase` | Where the flight starts |
|---|---|
| `descend` (default within 200 nm of `dst`) | In the air, on the `dep`→`dst` line, `min_nm`–`max_nm` from `dst` (default 35–120 nm). It joins the STAR and the arrival sequence |
| `cruise` (default further out) | Same, in cruise |
| `departure` | On the ground at `dep`, in the departure queue. It takes off under the [departure rules](#departures) with a full filed plan: SID, route and STAR. `lat`, `lon`, `alt` and `gs` are ignored |

Other item fields: `count`, `lat`/`lon`, `alt` or `alt_min`/`alt_max`, `gs`,
`spread_deg`, and `flight`, `hex`, `squawk` (only with `count` 1).

**Response:** `inserted` (how many), `flights` (one summary each; departures show
`phase: "departure_queue"` with their `sid` and `star`), and `errors` (items refused,
by index). An item goes in whole or not at all. At most `INSERT_MAX` flights per
request.

**Airline:** one that serves both airports in `tools/airline-networks.json` (no
Southwest into O'Hare); for an international flight, else the airline serving the
international airport; else one serving `dst`.

## Diverting a flight

`/divert` (or the tracker's **Divert…** button) sends an airborne IFR flight to another
airport. The API is `GET /api/sim/divert/<hex>?dst=<ICAO>` for the choices and
`POST /api/sim/divert/<hex>` to divert (details in
[API_DOCUMENTATION.md](../API_DOCUMENTATION.md#post-apisimdiverthex)).

| Choice | Options |
|---|---|
| Route | **Filed route** from the airport it took off from, or **direct** from where it is. The filed route is joined at its earliest fix that lies within 60° of the way to the new airport and keeps the trip within 8% of the shortest join (`DIVERT_JOIN_SLACK`), so there is no long dogleg back to an early fix. International flights use their North Atlantic Track and US airways |
| STAR entry | Any STAR transition or the common route. Default: the entry the sim would pick for the direction it arrives from |
| ILS runway | Any open runway end. Ends within 60° of the wind are marked **into the wind**. Default: the runway in use |

- An aircraft on an approach breaks it off; one far from the new airport climbs back to
  cruise.
- A runway that the airport is not landing on is flown as chosen, but that aircraft is
  not sequenced against the runways in use.
- The divert (route, STAR, runway) is saved and restored on restart, and logged as a
  `divert` incident.

## International routes

Seven airports are added from `tools/airports-intl.json` (built with
`tools/build-canada-airports.py <dir> intl` from OurAirports data): EIDW, EGLL, EDDM,
LFPG, OMDB, RJTT and WSSS. They get generated SIDs and STARs like the Canadian airports
(not the published procedures).

- **Pairs:** each flies only to and from North American airports (K, C and P idents),
  up to 9,000 nm, by great circle. No flights between two of them.
- **Airlines:** Aer Lingus (EIN), Emirates (UAE), JAL, ANA and Singapore Airlines
  (SIA), plus BA, Lufthansa and Air France, each to its own gateways.
- Longitudes wrap at the dateline.
- **US airways at the North American end:** out of a US airport, the flight follows
  the start of one of that airport's filed routes, up to the fix nearest where it
  leaves for the ocean (the track entry, or the far airport). Into a US airport, it
  joins a filed route to that airport at the fix nearest where it arrives. Each leg
  may add at most 8% to flying direct (`INTL_US_DETOUR`). The SID and STAR are then
  picked from these fixes, as for domestic flights. The route reads like
  `EGLL 53/30 53/40 53/50 NATE PBERG RAKAM CFQHD DIXSN KORD`. Flights saved before
  this get the legs still ahead of them when the sim loads.

### North Atlantic Tracks

At every start the sim pulls the day's Organised Track System from the FAA NMS portal
(`https://nms.aim.faa.gov/datanat/nat.json`) and caches it in `tools/nat-tracks.json`
for starts without network. The startup log shows the tracks and their validity.

- Flights between North America and Dublin, London, Paris or Munich fly a track open in
  their direction if it adds at most 15% to the great circle, at one of that track's
  flight levels. The flight plan route reads like `EGLL 51/20 51/30 51/40 51/50 NATG KJFK`
  and has `nat_track`.
- Tracks run between the 20°W and 50°W points; the named entry and exit fixes are not in
  the nav data, so flights go direct to the first coordinate.
- The daytime message is westbound only; eastbound flights fly the great circle unless
  the sim starts while the night (eastbound) tracks are valid.

## Canadian airports and generated procedures

Ten Canadian airports are added from `tools/airports-canada.json`: CYYZ, CYVR, CYYC,
CYUL, CYEG, CYWG, CYOW, CYQB, CYXU and CYHZ. The file is built by
`tools/build-canada-airports.py` from OurAirports data (public domain). CYYZ, CYVR and
CYUL land on two parallel runways.

The FAA procedure data (CIFP) has no Canadian SIDs or STARs, and NAV CANADA's are
licensed. So the sim **generates its own procedures** for these airports at startup.
They are made up for the simulation: **they are not the published procedures** and must
not be used for anything real.

| | Name | Fixes |
|---|---|---|
| STAR | `SIMARRN`, `SIMARRE`, `SIMARRS`, `SIMARRW` (one per compass quadrant) | Three entry fixes 80 nm out (quadrant bearing −30°, 0°, +30°), then 40 nm and 25 nm on the quadrant bearing, then the normal intercept and ILS |
| SID | `SIMDEPN`, `SIMDEPE`, `SIMDEPS`, `SIMDEPW` | A climb fix 6 nm out on the departure course, then 20 nm on the quadrant bearing, then one of three exit fixes 40 nm out |

- **Fix names** have six characters: the airport's last three letters, the quadrant,
  and a number (for example `YYZW02`; `YYZD00` is the climb fix). Real fix names have
  at most five, so they never clash.
- **Choosing a STAR:** an arrival takes the STAR whose entry fix is nearest the point
  it comes from (KORD→CYYZ gets `SIMARRW`, CYUL→CYYZ gets `SIMARRE`). US airports
  keep choosing by wind.
- **Choosing a SID:** the same way as at US airports, from the direction of the first
  route fix.
- Each generated procedure carries `"generated": true`. They are built by
  `_generate_procedures` in `tools/piaware-simulator.py`, only for the airports merged
  from `airports-canada.json` and `airports-intl.json` that have runway data and no
  procedures.

## Running faster

```powershell
python tools/piaware-simulator.py --port 8080 --speed 10
```

`--speed N` runs the sim clock N times faster than real time. Each step is still
`--interval` sim-seconds long (default 1 s); there are just N times as many per real
second. Every timer runs on the sim clock, so the ATC rules behave exactly as at normal
speed: hold delays, landing gaps, the departure rules, go-arounds and airborne times.
A step takes about 10 ms with 450 flights, so ×10 keeps up easily.

**What changes:**

| | At `--speed` |
|---|---|
| Log timestamps, `landings.ndjson`, `incidents.ndjson`, landing gaps | Sim time, which runs ahead of the wall clock |
| `now` in `/data/aircraft.json` | Stays on wall-clock time, so the server's position records are not skewed. The feed also gives `sim_now` and `sim_speed` |
| State saves | Still once a real minute |

**Restarting:** the saved state records how far the sim clock is ahead of the wall
clock. A restart, at any speed, carries on from the sim time instead of jumping back,
so runway and departure timers stay consistent. The start-up log says how far ahead it
is.

To stop new aircraft and let the sky empty, start with
`--vfr-per-minute 0 --ifr-per-minute 0`. Flights already in the air and in the
departure queue still finish.

## Monitoring

| Where | What |
|---|---|
| `/insert-flights` | Airport load: inbound, holding, demand against capacity, per-runway counts and average gaps, recent incidents, next arrivals |
| `/arrival-sequence.html?airport=KORD` | Arrival board with holding position and release estimates |
| `/heatmap-v2` | Aircraft phase, assigned runway, next fix; ILS feathers on active runways |
| `/tracker` | One aircraft: phase, holding position and release estimate or speed restriction, next fix, departure and landing runways. The list filters by phase, including Hold and G/A |
| `GET /api/sim/airport/<ICAO>/load` | Load data as JSON, including `gaps_60m` and each runway's `gap_60m` |
| `GET /api/incidents?type=…&airport=…` | Incident log (also written to `tools/incidents.ndjson`) |
| `tools/landings.ndjson` | One line per landing |

**Incident types:**

| Type | Logged when |
|---|---|
| `separation` | An aircraft lands 30–89 s behind the previous landing |
| `go_around` | An aircraft goes around |
| `conflict` | Two aircraft lose separation in flight |
| `off_airport_landing` | An aircraft lands away from a runway |
| `runway_closed` / `runway_opened` | A runway is closed or reopened |
| `approach_change` | An approach is opened, stopped or reset |

**Landing capacity** on the load panel is 40 an hour per landing runway (one every 90 s).
