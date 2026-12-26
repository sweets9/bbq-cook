# BBQ Cook: design

## Architecture

```
 sensors ──► adapter ──► CookManager ──► CookEngine ──► advice / steps / alarms
 (sim, manual,  │  normalised      │           │  signals.py   smoothing, rates, lid, stall
  HA, MQTT,     │  Reading(probe,  │           │  coach.py     vent rules engine
  replay)       │  °C, ts, quality)│           │  chef.py      guided-cook state machine
                │                  │           │  alarms.py    de-dup / escalate / snooze
                │                  │           │  planner.py   plan + live forecast
                │                  ├─► SQLite (readings, events, cook state JSON, learned vents)
                │                  ├─► SSE /api/stream ──► PWA (vanilla JS + uPlot, vendored)
                │                  └─► HA notify service / webhook
```

* **Backend**: Python 3.12+ / FastAPI / stdlib `sqlite3` (WAL). One process, one active cook.
  `python -m bbq` or `docker compose up`. No cloud dependency, no CDN at runtime.
* **Clock**: the engine never reads the wall clock. Every call takes `now`, the *cook clock*:
  wall time for real sensors, simulated time for the simulator and replay. That is why a whole cook
  (planner, timers, alarms) runs correctly at ×60.
* **Persistence**: every reading and every event (vent change, step, alarm, note, learned setting) is
  written as it happens. The engine's durable state (step, vents, timers, alarm records, coach memory,
  detector states) is a JSON blob saved after any event and at least every 2 s; the simulator's full state
  (including its RNG) is saved alongside it. On start-up the manager reloads the active cook, replays the last
  4 h of readings to rebuild the smoothing/rate buffers, then restores the persisted detector states. Tested
  with `kill -9` mid-cook.
* **Adapters** (`bbq/adapters/`): simulator, manual entry, replay, Home Assistant (REST + WebSocket,
  reconnect with backoff, token-failure back-off, staleness from `last_reported`), MQTT (paho). All publish
  normalised readings; an unplugged/unavailable/unparsable probe is a reading with `temp_c=None` and a
  quality flag, never 0 and never a silently repeated old value. Silence = stale, shown in the UI.
* **Inkbird decoder** (`bbq/decoder.py`): DP 107 base64 (4 × little-endian int32, value/100 °F,
  −10 raw = unplugged), °F × 0.01, °C × 0.1, plain °F/°C, with per-probe scale/offset.

## Home Assistant app (add-on)

```
 HA frontend ──ingress /api/hassio_ingress/<token>/──► Supervisor ──► app :8099 (X-Ingress-Path)
 app ──SUPERVISOR_TOKEN──► http://supervisor/core/api, ws://supervisor/core/websocket   (HA proxy)
     ──────────────────► http://supervisor/services/mqtt, /addons/self/info
     ──MQTT (Mosquitto)──► homeassistant/device/bbq_cook/config, bbq_cook/state, bbq_cook/availability
                     ◄── bbq_cook/cmd/<button|number|select>, homeassistant/status (birth)
 phone ─ notification button ─► HA event mobile_app_notification_action ─► HA link (websocket) ─► engine
```

* **One code base.** `addon.is_addon()` is true when the Supervisor injected `SUPERVISOR_TOKEN`; then HA is
  reached through the Supervisor proxy (no URL/token), the MQTT broker comes from the services API
  (`mqtt:want`, so no broker = still works, entities off), the port is 8099 and data is `/data`. Standalone
  is unchanged. `/data/options.json` gives defaults under the app's own settings; a changed option wins once.
* **Ingress.** Every frontend URL is relative (a test fails on any absolute one). The server injects
  `<base href="<X-Ingress-Path>/">` (validated) so the page works whatever the URL; the service worker and
  manifest use relative scope. SSE goes through ingress; a polling fallback covers a stalled stream. Only
  the Supervisor (172.30.32.2) and the container itself may connect.
* **Entities.** One retained *device discovery* message with fixed `unique_id` / `default_entity_id`, one
  retained JSON state topic (discrete changes at once, temperatures at most every 10 s), availability with
  an MQTT last will. Retained commands are ignored, so a stale "finish" left on the broker can never fire.
* **Notifications.** `notify.<service>` per chosen service; `mobile_app_*` get `tag` (replace, not stack),
  `actions`, a tap URL to the panel and time-sensitive priority for urgent alarms. Each set of buttons has a
  single-use id stored in SQLite, so Done/Snooze applies exactly once, also across restarts. Acked alarms are
  cleared from the phone. `persistent_notification` when every notify call fails (or always/never).
  Advice is pushed once per distinct advice; "Can't right now" snoozes it 5 min, then it is pushed again.
* **Lifecycle.** Docker's init (`init: true`) runs `run.sh` which `exec`s Python, so SIGTERM reaches uvicorn;
  shutdown saves the cook (under 1 s), well inside the 20 s stop timeout. SQLite `synchronous=FULL` so a
  power cut loses at most the last save (found on a real HAOS VM reset: `NORMAL` lost the active cook).
  Health is the Dockerfile `HEALTHCHECK` on `/healthz` (the `watchdog` key is obsolete). Hot backups run
  `backup_pre` (`python -m bbq.backup`): an online SQLite snapshot that is restored at start if the db is
  damaged. AppArmor profile in `apparmor.txt`; no host network, no privileges, `homeassistant_api` only.

## Signals

* Pit: median-of-3 spike filter then a time-constant EMA (45 s). Meat: 90 s.
* Rate of change: least-squares slope over 5, 10 and 15 min windows, `None` if the window is not at least
  60 % covered or the data is stale. After a lid event the windows are trimmed to start when the lid event
  ended, so the bounce doesn't look like a trend.
* Lid detector: a raw drop of ≥ 8 °C at ≥ 4 °C/min → `open`; first rise → `recovering`; back within 6 °C
  of the pre-open level (or levelled out at a new level, e.g. cold meat) and at least 8 min after closing
  (the fire flares when it gets a gulp of air) → `closed`.
* Stall detector: meat in the profile's stall zone (±3 °C) and rising < 3 °C/h over 40 min, held 20 min.
  Ends at > 6 °C/h or leaving the zone upwards.

## Vent coach (rules engine)

Deterministic, explainable, no LLM. `coach.decide()` is a pure function of the inputs; rules are checked in
order and the first that fires wins. Every advice has a rule id, one instruction, a reason, and (if it asks
for a move) the exact target setting so the "Done, I did it" button can record it.

| # | Rule | Fires when | Says |
|---|---|---|---|
| R4s | surge (checked first) | raw 2 min rate ≥ 1.5 °C/min, within 12 °C of target or past it, vents far wider than the starting point; lid not open | close BOTH vents: to the starting point, then 60 %, then 30 % as it passes the target; never softens |
| R8s | no airflow | either vent shut | wait while well over; then open BOTH, early enough to keep the fire |
| R0 | prep / rest / carve | phase without control | nothing / close both vents to snuff |
| R1 | no pit | no valid fresh grate reading | check the probe; never advise vents blind |
| R2 | light / sear | lighting or searing | both vents fully open |
| R3 | lid | lid detector open/recovering, and the pit is not running away (≥ 15 over and rising) or dying (low, falling, 3+ min after closing) | leave it |
| R4 | runaway | ≥ 20 °C over (13 % of the rise when hotter) and not already falling, or over and ≥ 1.5 °C/min after stabilising | vents wide: both; else bottom to 40 %, then top; check latch/gasket |
| R5± | ramp | a new target or stage more than 12 °C away | heat up: open both, then R5 on the way; cool down: both to 60 % of the new starting point, wait |
| R7b | after refuel | lump added in last 30 min with vents opened wide | bottom (then top) back to normal |
| R5 | approach | coming up, vents still wide | top to start setting ~45 °C below, bottom ~20 °C below (scaled for hotter targets) |
| R6s | settle | < 12 min since last move | wait (early correction at 6 min only for a clear overshoot) |
| R7 | fire struggling | low, not rising, ≥ 3 opening moves while low and vents already wider than normal | poke ash; after 15 min or if fuel estimate is low, add lump |
| R8 | flame-out | > 15 °C under and falling ≥ 0.5 °C/min on 10 and 15 min windows | open bottom |
| R6 | fine control | predicted error > 5 °C | one small move, sized by a model, see below |
| R9 | default | | leave it alone (with the reason) |

**Prediction** uses the *most cautious* window: to close, every window must say "rising" (min rate, 12 min
horizon); to open, every window must say "flat/falling" (max rate, 20 min horizon). Closing is only advised
once the pit is within 10 °C of target, and opening never while the pit is climbing > 0.3 °C/min. This is what
gives "act early on the way up" without chasing bounces.

**Move size**: the coach's own simple model of the egg is two orifices in series,
`A = 1/sqrt(1/b² + 1/(0.6·t)²)`, and steady rise over ambient `ΔT ∝ A^0.5`. The wanted airflow ratio
`((target−amb)/(predicted−amb))^(1/0.5)` is damped (gain 0.6) and clamped to ±35 %. If the top vent is a
real part of the restriction (≥ 30 %) the move is on the top (5-15 % steps, kept within 10-60 %), otherwise
on the bottom (≥ 1 mm, ≤ +50 % / −40 %). One vent at a time for fine control; both together for lighting, sear, shut-down, surge, no airflow and big target changes. The wrapper `_with_airflow` turns any "open one" advice into both if the other is shut.

**Learning**: when the pit has been steady (|rate| < 0.06 °C/min over 15 min, < 4 °C spread over 30 min,
no lid, ≥ 45 min since a move) the (bottom, top, steady temp, ambient) is stored. New cooks start from the
closest learned setting ("last time 18 mm / 25 % held 124 °C"), scaled with the model for a different
target, else from the seed (15 mm / 30 % for ~125 °C). Simulator cooks never feed the real egg's memory.

**Exhaust probe**: never used for control. Only (a) grate-vs-exhaust disagreement for 10 min → "check the
pit probe", (b) exhaust-minus-grate gap shrinking 40 % in 45 min with vents unchanged → supporting evidence
for "fire fading", (c) charted for review.

## 1.0: stages, control, graph, fuel

**Stages.** `profile["stages"]` is the cook between "meat on" and "rest" (see `chef.py`): type cook / hot / sear / check,
optional pit and tolerance, ends at a meat temperature, minutes (at heat, for hot stages), a pit temperature, or by hand.
`chef.phase_of()` maps a stage to the phase the coach and alarms know. Profiles without stages get the 0.3.0 steps with
the same ids, which is what keeps an active 0.3.0 cook running. A cook stores its own copy of the profile, so editing a
running cook never touches the library.

**Control.** Every owner change is an action on the engine (`act`): targets per stage zone, meat targets per probe or
all, times, steps, alerts, probe roles, stages, coaching off, dismiss. A vent he sets himself on the way up becomes the
starting point the coach works from. Dismissed advice returns when its reason gets 10 °C worse, turns urgent, or after an
hour. An instruction is held for 30 s before another of equal urgency replaces it.

**Signals.** The number shown is the raw reading. Rules use the smoothed series, except the fast ones, which use a
Theil-Sen slope over 2 minutes of raw data (`signals.fast_trend`). A lid drop must last 8 s. A meat probe that jumps
(pushed in) restarts its smoothing and rates.

**Frozen probes** (`LatestCache._frozen`): only a probe in hot air (pit, exhaust, or reading ≥ 100 °C), silent 5+ min while
another probe still reports, and which was moving before or should have moved since. Meat under 100 °C is never judged
this way, so a stall can sit on one value for an hour.

**Graph** (`static/graph.js`, `GET /api/cooks/{id}/series`): one series per probe because each reports in its own time;
thinned by min/max per slot so spikes survive; a null marks a real gap. Colours belong to the socket, not the role.

**Fuel** (`fuel.py`): kg of lump equivalent inside, beads or lump outside. Recorded leftovers give used / modelled per cook;
the median of the last cooks scales the next suggestion.

**Fire strength** (`fire.py`): vigour = strength at a given opening against a normal fire. *Expected* comes from kind, piece size,
share that is fresh and amount left (a planned amount is trusted less than one he entered). *Observed* compares where the pit is
heading, after 25 undisturbed minutes, with what the opening should give; it wins for 75 minutes and is dropped on a top-up or
relight. It scales the starting vents (0.6-1.5 times the airflow), the surge threshold and the closing margins. A drop that goes on
35+ minutes at a setting that should hold = fading → add charcoal, with an amount. Hard limits on the estimate's say: past the
target and climbing, the surge rule ignores it. Relight: pit ignored for 8 min.

**Food safety** (`safety.py`): one table with its sources; it informs and never blocks.

## Alarms

Conditions (pit high/low for N min, runaway, fuel, flame-out, lid left open, probe lost/unplugged, meat
probe touching grate, grate/exhaust mismatch, frozen probe) notify once when they start, again only if they
escalate (level 2) or a snooze expires, and once on recovery. Clearing needs 2 min of "false" (hysteresis);
a condition that returns within 30 min of recovering is silent at the same level. Milestones (ready for meat,
stall, wrap, done, probe-tender, overcook, rest done, time to light) fire once per cook. Alarm state is
persisted, so a restart never repeats them. Repeats of unanswered alerts are off unless the owner turns them on. Channels: SSE → in-app banner, full-screen alert, sound,
vibration, system notification (when the page is hidden and permission given); Home Assistant
`notify.<service>`; webhook.

## Planner

`light = eat_by − 15 min carve − min rest − slow-end cook time − 1 h fire-up`, using the profile's
hours-per-kg range. Planning on the slow end is deliberate: early is easy (hold wrapped in a cooler for
hours), late is not. Live forecast once the meat is on: Newtonian approach `T(t) = Tpit − (Tpit−T)e^(−t/τ)`
with `τ = (Tpit − T)/rate`, plus the remaining expected stall (shortened ×0.35 when wrapped), blended with the
plan (trusting the trend more as the cook progresses), ±20-35 % range. Running late → raise pit to the
profile max, wrap; running early → cooler hold or lower pit. Always labelled as an estimate.

## Thermal model (simulator) assumptions

A *plausible* model for testing logic; **not** a model of any particular kamado.

* Air path: two orifices in series (bottom slider 0-100 mm, top 0-100 % with full area 0.6 × the bottom's),
  plus a gasket leak (0-0.02). Calibrated so steady pit ≈ ambient + 361·A^0.55: 15 mm / 30 % ≈ 134 °C,
  10 mm / 25 % ≈ 117 °C, wide open ≈ 270 °C (community vent charts put kamados at similar points).
* Fire: one-spot lighting starts at 3 % lit and spreads logistically at a rate proportional to airflow;
  output follows `min(lit capacity, air-limited output)` with a 4 min lag up and 10 min down; burns lump at
  ~22 MJ/kg effective (≈ 0.24 kg/h at 125 °C); capacity collapses below 0.5 kg of lump.
* Heat: pit node (4 kJ/K) ↔ ceramic (30 kJ/K, ~25 min time constant) ↔ ambient (12 W/K); exhaust loss grows
  with airflow; lid open adds 250 W/K loss and floods the fire with air (the post-lid flare).
* Meat: two nodes (shell 35 %, core 65 %, 3.5 kJ/kg·K), convection 10 W/m²K over an area ∝ mass^(2/3),
  internal conductance ∝ mass^(1/3); surface evaporation rises exponentially with surface temperature and
  is limited by a surface-moisture budget → a 3-4 h stall at 65-72 °C for a 5 kg brisket at ~120 °C;
  wrapping cuts evaporation by 90 %. Gives ~12 h for 5 kg brisket at 120-125 °C, ~8 h hot-and-fast,
  ~6 h ribs, ~1.7 h chicken at 170 °C.
* Every closed-loop scenario randomises the egg (heat output ±15 %, leak, ambient 8-34 °C, ceramic mass
  ±25 %, fire response ±30 %), adds probe noise and dropouts, and the owner reacts 0.5-4 min late.
* The coach's internal model (exponent 0.5, no ceramic, no lag) is deliberately *different* from the
  simulator's, so the tests don't pass just because the controller knows the plant.

## What only a real cook can prove

The vent numbers (seed setting, step sizes, settle time), the stall length, lump consumption and the
lid-open signature on the real Komodo with the Inkbird probe at the real sampling rate. The app records
everything needed to tune these after the first cook (review page, CSV/JSON export, replay).
