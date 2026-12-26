# Changelog

## 1.0.2

First public release.

- The vent log shows only the vent that moved.
- The graph says its time to target assumes no stall, so it no longer looks like it disagrees with the finish estimate.
- New setup guide for the Inkbird IBBQ-4T with Tuya Local.

## 1.0.1

- **Lessons:** your "Next time" notes show when you start another cook of the same meat.
- **Brisket:** wrap when the bark is dry and set, take it off as soon as the skewer slides in, and slice at 60-65 °C.
  The rest alert says so if the middle is still too hot.
- No "stall" notice while the meat is resting.

## 1.0.0

- **Graph:** every probe on one live graph, raw readings, value and rate of change, time ranges, pinch zoom,
  show/hide, target band, marks for vents, lid, charcoal, wrap and steps, and where each line is heading.
- **You're in control:** set any vent, target, step, stage, time or meat temperature at any point. Pass on advice,
  or turn it off. Your own alerts on any probe. "Just monitor my probes" has no steps and no coaching.
- **Any cook:** 30 built-in cooks with their own stages, including pork roast with crackling (at the end or the
  start), belly, rack, loin, tenderloin, sliced shoulder, ham, more beef, lamb, poultry, fish, pizza and high heat.
  Create, copy and edit cooks and stages in the app. Food-safety temperatures with Australian sources.
- **Charcoal:** heat beads, lump or a mix, by count or weight. Weigh your beads, log top-ups, record leftovers.
  Suggestions reuse leftovers and learn from your own cooks.
- **Fuel-aware advice:** fresh small lump gets warnings and closes down earlier; beads are steadier; chunky leftovers
  lead to "add charcoal" instead of ever wider vents. What the pit really does outranks the estimate. Say what's left
  in one tap, log a relight, and flame on the probe is ignored for a few minutes.
- **Hot start:** a pit climbing fast with the vents open gets an urgent "close both vents" within about a minute.
- The lid rule no longer hides a pit that is running away or going out, and a two-second probe glitch isn't a lid.
- Advice never opens one vent while the other is shut.
- Change what each probe is during a cook, without losing anything.
- An unplugged probe that Home Assistant keeps showing is recognised and marked "stopped updating".
- Numbers on screen are what the probe says, not smoothed.
- Start part-way: fire already lit, or meat already on.
- Optional repeat of unanswered alerts. Off by default.
- Whole chicken is now done from 75 °C (was 74), to match Australian guidance.
- Upgrading keeps cooks, settings, probes, edited profiles and a cook in progress. Entity ids are unchanged.

## 0.3.0

- New cook: number of pieces and weight of each. Cook time follows one piece, not the total.
- Charcoal suggestion follows weight, pieces and Komodo size, in kg of lump and briquettes.
- With several meat probes, the forecast and done check follow the slowest one.
- "Ready for the meat" is now sent to the phone.
- A steady meat probe (the stall) is no longer reported as lost after 5 minutes.
- Changing the pit target recalculates the starting vents and keeps the early close-down.
- Only urgent alarms use the phone's alarm sound.
- New cooks default to the real probes once they are set up.

## 0.2.3

First Home Assistant app (add-on) release.

- Runs as a Home Assistant app: sidebar panel through ingress, open to every HA user.
- Talks to Home Assistant through the Supervisor: no URL or long-lived token needed.
- Probe sensors picked from a list of Home Assistant sensors (filters: temperature,
  LocalTuya, Tuya, Inkbird); DP 107 base64 and °F × 0.01 decoding kept. MQTT probes use the
  Mosquitto app's credentials automatically.
- "BBQ Cook" device over MQTT discovery: temperatures, step, advice, estimated done time,
  vents, cook/alarm/simulation binary sensors, Done / Can't right now / Ack / Next step /
  Start / Finish buttons, pit target number, profile select. Unavailable when stopped.
- Notifications through `notify.*` with action buttons (exactly once), cleared when
  acknowledged, Home Assistant notification as a fallback.
- Data in `/data`, in HA backups, with a consistent snapshot taken before each backup.
  Import from the standalone app.
- Cook resumes after restart, update, `docker kill` or a power cut.
- UI: inline SVG icons, short advice card with a "Why?" toggle, both vents always shown
  and editable, meat target and ETA, unmissable SIMULATION bar, "Can't right now".
