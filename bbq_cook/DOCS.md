# BBQ Cook

A sidekick chef for a kamado. It charts every probe, walks you through whatever you're cooking, suggests
when to move a vent, and alerts your phone through Home Assistant. You can change or ignore anything it says.

## First start

1. Install **Mosquitto broker** (official app) and start it, if it isn't already. BBQ Cook
   finds it by itself. Without it BBQ Cook still works, but there are no BBQ Cook entities
   in Home Assistant (Settings in BBQ Cook says so).
2. Start BBQ Cook and open **BBQ Cook** in the sidebar.
3. In BBQ Cook, **Settings**:
   - **Probes**: give each Inkbird probe a role: `grate` (pit temperature at meat level),
     `meat`, `exhaust`, `ambient` or `unused`.
   - **Home Assistant → Probe sensors**: press **Pick** next to each probe and choose its
     sensor. For an Inkbird IBBQ-4T, see the
     [setup guide](https://github.com/sweets9/bbq-cook/blob/main/docs/INKBIRD.md). The filter buttons narrow the list to Temperature, LocalTuya, Tuya or Inkbird
     sensors. LocalTuya often gives one "DP 107" sensor with all four probes in it: pick it
     for every probe, set **Value is** to *DP 107 base64* and the **probe index** to 0-3.
     Sensors in °F × 0.01 (raw LocalTuya values) are handled too: choose *°F × 0.01*.
   - **Notifications**: tick your phone (`notify.mobile_app_...`) and press
     **Send test notification**.
   - **Save settings**.
4. Practise once with the **Simulator** at ×60 before the real cook.

## Cooking

**Start:** pick a cook, how many pieces and the weight of **each** (time follows one piece). Say where you're up
to: not lit, fire lit, or meat already on. **Just monitor probes** gives you the graph and your own alerts with no
steps or advice.

**Vents:** tap a vent on the top card, then tap how far it's open. By eye is fine. The app works from what you set.

**Change anything** (on the cook page): pit target, meat target, your own alerts, what each probe is, stages, times,
vent advice on or off. **Go to another step** jumps anywhere. **No thanks, I'll do it my way** passes on a piece of
advice for an hour unless things get clearly worse.

**Graph:** raw readings from every probe. Slide a finger to read values, pinch to zoom, tap a probe to hide it.
Marks: V vents, L lid, C charcoal, M meat on, W wrapped, S step, ! alarm. Short dashes show where a line is heading.

**Your own cooks:** Cook → All cooks → Make my own, Copy or Edit. A cook is a list of stages, each with a pit
temperature and an end (meat temperature, minutes, or when you say so).

**Charcoal:** heat beads, lump or a mix, by count or weight. Weigh 10 beads once in Settings → Charcoal. After the
cook, record what's left on its review page: the next suggestion uses it up and learns your real burn rate. Amounts
are estimates.

**Food safety:** temperatures and rests come from the NSW Food Authority and the Food Safety Information Council;
the links are in Help. You can go below them; the app says so once.

No URL or token is needed: the add-on talks to Home Assistant through the Supervisor.

## Options (Configuration tab)

| Option | Default | What it does |
|---|---|---|
| `log_level` | `info` | `debug`, `info`, `warning` or `error`. |
| `units` | `C` | Default display units (`C` or `F`); everything is stored in °C. |
| `notify_services` | `[]` | Default notify actions for alarms, e.g. `notify.mobile_app_my_phone`. You can also tick them in BBQ Cook's Settings. |
| `smoothing` | `normal` | Smoothing for the vent coach's fine control (numbers and graph are always raw): `low` (quicker, jumpier), `normal`, `high` (calmer, slower). |
| `mqtt_discovery` | `true` | Create the "BBQ Cook" device and entities over MQTT. |

These are defaults. Everything else (probe mapping, roles, profiles, thresholds) lives in
BBQ Cook's own Settings page and is stored in the add-on's `/data`. If you change an option
here and restart the add-on, the new value wins over what was set in the app.

## Notifications on your phone

Alarms (pit too hot or cold, fuel, probe lost, wrap now, done, ...) and "do this now" vent
advice go to the notify services you ticked, with buttons on the notification:

- vent advice: **Done, I did it** and **Can't right now** (reminds you again in 5 minutes),
- alarms: **OK, got it** and **Snooze 10 min**.

Pressing a button changes the cook exactly once, even if the phone sends it twice. Each
alarm alerts once, then only if it gets worse or the snooze runs out. If that's easy to miss,
Settings → Notifications → **Repeat until answered** sends it again every few minutes; a newer message
replaces the older one on the lock screen. When an alarm is acknowledged, its notification
is cleared from the phone. If the phone can't be reached, the message is posted as a Home
Assistant notification (the bell in the sidebar) instead; you can also have those always,
or never (Settings → Notifications). A simulated cook always starts its messages with
**[SIM]**.

The Home Assistant phone app keeps the screen on only while BBQ Cook is open and can't
show the in-app alarm when the phone is locked, so rely on these notifications.

## Entities

Device **BBQ Cook** (MQTT):

| Entity | |
|---|---|
| `sensor.bbq_cook_pit_temperature` | Pit (grate probe), °C |
| `sensor.bbq_cook_meat_temperature` | Hottest meat probe |
| `sensor.bbq_cook_probe_1` … `_4` | Each probe (name and role as attributes) |
| `sensor.bbq_cook_pit_target_temperature`, `sensor.bbq_cook_meat_target_temperature` | Targets |
| `sensor.bbq_cook_step` | Current step (Light, Stabilise, Cook, Rest, ...) |
| `sensor.bbq_cook_advice` | What to do now (reason, rule and severity as attributes) |
| `sensor.bbq_cook_estimated_done` | Estimated done time (timestamp, an estimate) |
| `sensor.bbq_cook_bottom_vent`, `sensor.bbq_cook_top_vent` | Vent positions you last told it (mm, %) |
| `binary_sensor.bbq_cook_active` | A cook is running |
| `binary_sensor.bbq_cook_alarm` | An alarm needs attention (list as attributes) |
| `binary_sensor.bbq_cook_simulation` | The running cook is the simulator |
| `button.bbq_cook_done` | "Done, I did it" for the current advice |
| `button.bbq_cook_later` | "Can't right now" |
| `button.bbq_cook_ack_alarms` | Acknowledge all alarms |
| `button.bbq_cook_next_step` | Go to the next step |
| `button.bbq_cook_start`, `button.bbq_cook_finish` | Start a cook with the selected profile / finish it |
| `number.bbq_cook_pit_target` | Pit target (°C, 40-400) |
| `select.bbq_cook_profile` | Profile for the next cook started from Home Assistant |

When the add-on stops, the entities show *unavailable*. Restarts update the same entities.

You will see two devices called BBQ Cook: this one (made by MQTT, model "Kamado sidekick
chef") and the one Home Assistant makes for every app (model "Home Assistant App": version,
CPU, memory, running). They don't overlap.

## Dashboard card

Add a card (Edit dashboard → Add card → Manual) and paste:

```yaml
type: vertical-stack
cards:
  - type: tile
    entity: sensor.bbq_cook_advice
    name: Do this now
    vertical: false
    hide_state: false
  - type: conditional
    conditions:
      - condition: state
        entity: binary_sensor.bbq_cook_active
        state: "on"
    card:
      type: horizontal-stack
      cards:
        - type: gauge
          entity: sensor.bbq_cook_pit_temperature
          name: Pit
          min: 0
          max: 300
          needle: true
          segments:
            - from: 0
              color: "#3b82f6"
            - from: 100
              color: "#16a34a"
            - from: 150
              color: "#f59e0b"
            - from: 200
              color: "#dc2626"
        - type: gauge
          entity: sensor.bbq_cook_meat_temperature
          name: Meat
          min: 0
          max: 100
          needle: true
  - type: entities
    state_color: true
    entities:
      - entity: sensor.bbq_cook_step
        name: Step
      - entity: sensor.bbq_cook_estimated_done
        name: Done (estimate)
        format: time
      - entity: sensor.bbq_cook_meat_target_temperature
        name: Meat target
      - entity: sensor.bbq_cook_bottom_vent
        name: Bottom vent
      - entity: sensor.bbq_cook_top_vent
        name: Top vent
      - entity: binary_sensor.bbq_cook_alarm
        name: Alarm
      - entity: binary_sensor.bbq_cook_simulation
        name: Simulation (not real)
  - type: horizontal-stack
    cards:
      - type: button
        entity: button.bbq_cook_done
        name: Done, I did it
        icon: mdi:check-bold
        tap_action:
          action: perform-action
          perform_action: button.press
          target:
            entity_id: button.bbq_cook_done
      - type: button
        entity: button.bbq_cook_later
        name: Can't right now
        icon: mdi:timer-sand
        tap_action:
          action: perform-action
          perform_action: button.press
          target:
            entity_id: button.bbq_cook_later
```

## Moving from the standalone app

If you ran BBQ Cook before as a standalone app (`make run` / Docker), bring your cooks,
learned vent settings and profiles over:

- **In the app:** Settings → *Move from the standalone app* → choose the old `data/bbq.db` →
  **Import**.
- **Or on the command line** (wherever the add-on's Python package runs, e.g. a copy of
  the add-on's data folder on another machine):
  `python3 -m bbq.migrate /path/to/old/bbq.db --data /path/to/addon/data`.
  On Home Assistant OS the button above is the easy way.

The import never overwrites anything here, imports a cook that was still running as
finished, drops the old Home Assistant URL and token, and does nothing if the same file
is imported twice.

## Data and backups

Everything is in the add-on's `/data` (SQLite `bbq.db`, photos) and is part of Home
Assistant backups. Backups are taken while the add-on runs; just before, BBQ Cook writes a
consistent copy of the database (`bbq.db.snapshot`), and on start it restores that copy if
the database was damaged.

A cook survives restarts, updates, a Home Assistant restart and a power cut: it resumes at
the same step with the same vents, timers and alarms (an alarm is never repeated).

## Security

The web UI is only reachable through Home Assistant (ingress, sidebar panel); the add-on
opens no port on your network and refuses any connection that doesn't come from the
Supervisor. It ships its own AppArmor profile, doesn't use the host network and asks for
no extra privileges. Any Home Assistant user can open the panel (not only admins), so the
whole household can follow the cook.
