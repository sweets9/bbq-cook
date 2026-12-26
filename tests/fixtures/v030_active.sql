BEGIN TRANSACTION;
CREATE TABLE cooks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    profile_id TEXT NOT NULL,
    profile_json TEXT NOT NULL,
    weight_kg REAL NOT NULL,
    eat_by REAL NOT NULL,
    source TEXT NOT NULL,
    probes_json TEXT NOT NULL,
    settings_json TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active',      -- active | finished | aborted
    created_at REAL NOT NULL,
    ended_at REAL,
    state_json TEXT,
    source_state_json TEXT,                     -- simulator / replay state for resume
    notes TEXT DEFAULT '',
    next_time TEXT DEFAULT '',
    rating INTEGER,
    updated_at REAL
);
INSERT INTO "cooks" VALUES(1,'Whole chicken 25 Dec','whole_chicken','{"id": "whole_chicken", "name": "Whole chicken", "meat_kind": "chicken", "default_weight_kg": 1.8, "pit": {"target": 170, "min": 160, "max": 185, "tolerance": 10}, "milestones": {"stall": null, "wrap": null, "probe_tender_from": null, "done": [74, 78], "pull_max": 85, "doneness_note": "Breast at least 74 C (USDA 165 F); thighs 80-85 C for best texture. Probe the thickest part of the breast without touching bone."}, "rest_min": [10, 20], "max_hold_min": 30, "hours_per_kg": [0.75, 0.95, 1.15], "base_hours": 0.0, "fuel": {"kg": 2.5, "guidance": "Half a firebox is plenty for a 2 h cook at 170 C."}, "notes": "Pit 160-180 C (325-350 F) for crisp skin, about 1.5-2 h for a 1.8 kg bird. Breast 74 C (USDA FSIS 165 F safe minimum for poultry), thigh 80 C+ for texture. Sources: USDA FSIS safe minimum internal temperatures chart; AmazingRibs.com (Meathead Goldwyn) poultry guide."}',1.8,1.79820947479267048e+09,'manual','[{"probe": "p1", "role": "grate", "name": "Pit"}, {"probe": "p2", "role": "meat", "name": "Flat"}, {"probe": "p3", "role": "meat", "name": "Point"}, {"probe": "p4", "role": "unused", "name": ""}]','{"smoothing_tau_s": 45.0, "meat_smoothing_tau_s": 90.0, "stale_after_s": 1200, "sensor_lost_min": 30, "pit_high_margin_c": 15.0, "pit_high_min": 5.0, "pit_low_margin_c": 15.0, "pit_low_min": 10.0, "hold_min": 30.0, "stable_band_min": 10.0, "ambient_c": 20.0, "kk_size": "21", "learn_steady_min": 45.0, "tender_recheck_min": 20.0, "coach": {"settle_min": 12.0, "deadband_c": 5.0, "horizon_min": 12.0, "max_extrapolation_c": 25.0, "approach_top_c": 45.0, "approach_bottom_c": 20.0, "approach_horizon_min": 8.0, "runaway_over_c": 20.0, "runaway_rate_c_per_min": 1.5, "flameout_rate_c_per_min": -0.5, "top_fine_min": 10.0, "top_fine_max": 60.0, "bottom_min_mm": 2.0, "bottom_max_mm": 100.0, "struggle_moves": 3, "fuel_low_kg": 0.5}, "pieces": 1}','finished',1.79815907479267048e+09,1.79815907479744982e+09,'{"step": "light", "step_since": 1798159074.7951484, "history": [{"step": "prep", "ts": 1798159074.7926705}, {"step": "light", "ts": 1798159074.7951484, "auto": false}], "checks": {}, "bottom_mm": 100.0, "top_pct": 100.0, "vents_known": false, "last_move_ts": null, "lit_at": 1798159074.7951484, "meat_on_at": null, "wrapped_at": null, "wrap_skipped": false, "rest_at": null, "finished_at": null, "sear_at": null, "tender_checks": [], "target_override": null, "fuel_loaded_kg": 2.1, "fuel_added_kg": 0.0, "fuel_burned_kg": 0.0, "fuel_ts": 1798159074.7951484, "start_bottom": 31, "start_top": 60, "start_reason": "Based on typical kamado settings (bottom 1-2 cm, top 25-33% for 120-130 \u00b0C). The app learns your egg as you cook.", "cond_since": {"lost:p1": 1798159074.7951484}, "in_band_since": null, "hold_accum_s": 0.0, "hold_ts": null, "learned_keys": {}, "plan": {"light_at": 1798159074.7951484, "meat_on_at": 1798162674.7951484, "wrap_at": null, "done_at": 1798168830.7951484, "done_lo": 1798167534.7951484, "done_hi": 1798170126.7951484, "rest_from": 1798168830.7951484, "rest_to": 1798208574.7926705, "eat_by": 1798209474.7926705, "cook_hours": [1.35, 1.71, 2.07], "slack_h": 10.51, "late": false, "notes": ["You have about 10.5 h to spare on the slow estimate.", "Or run the pit at the low end (160 \u00b0C) to slow things down."], "estimate": true}, "advice_key": "R1.no_pit::", "advice_since": 1798159074.7951484, "lid_open_since": null, "grace_until": null, "alarms": {"clear_hold_s": 120.0, "rearm_s": 1800.0, "records": {}, "recovered_at": {}, "fired_events": []}, "coach": {"open_moves_while_low": 0, "approach_done": false}, "lid": {"state": "closed", "pre_temp": null, "opened_ts": null, "min_temp": null, "closed_ts": null, "ended_ts": null}, "stalls": {}}',NULL,'','',NULL,1.79815907479759955e+09);
INSERT INTO "cooks" VALUES(2,'Brisket, low and slow 25 Dec','brisket_low_slow','{"id": "brisket_low_slow", "name": "Brisket, low and slow", "meat_kind": "brisket", "default_weight_kg": 5.0, "pit": {"target": 125, "min": 115, "max": 135, "tolerance": 8}, "milestones": {"stall": [65, 77], "wrap": {"temp": [72, 77], "material": "butcher paper", "optional": true, "hint": "Wrap once the bark is set: dark mahogany, does not smear when you touch it."}, "probe_tender_from": 90, "done": [93, 96], "pull_max": 98}, "rest_min": [60, 120], "max_hold_min": 240, "hours_per_kg": [1.8, 2.3, 2.9], "base_hours": 0.5, "fuel": {"kg": 4.5, "guidance": "Fill the firebox with large lump to the top of the fire ring (roughly 4-5 kg in a 23\"; scale for your model). Big lumps at the bottom, smaller on top. Light one spot in the centre for a slow, clean burn."}, "notes": "Pit 120-135 C (250-275 F), wrap in butcher paper at about 72-77 C (160-170 F) once the bark is set, pull at 93-96 C (200-205 F) when probe-tender, rest 1-2 h wrapped in a towel in a cooler; whole packer roughly 10-14 h. Sources: Aaron Franklin & Jordan Mackay, ''Franklin Barbecue: A Meat-Smoking Manifesto'' (2015) for pit range, paper wrap and probe-tender doneness; Meathead Goldwyn, AmazingRibs.com ''The Stall'' article for the evaporative-cooling stall at ~65-75 C. Hours per kg are a planning estimate only; every brisket differs."}',4.0,1.79820947479924917e+09,'manual','[{"probe": "p1", "role": "grate", "name": "Pit"}, {"probe": "p2", "role": "meat", "name": "Flat"}, {"probe": "p3", "role": "meat", "name": "Point"}, {"probe": "p4", "role": "unused", "name": ""}]','{"smoothing_tau_s": 45.0, "meat_smoothing_tau_s": 90.0, "stale_after_s": 1200, "sensor_lost_min": 30, "pit_high_margin_c": 15.0, "pit_high_min": 5.0, "pit_low_margin_c": 15.0, "pit_low_min": 10.0, "hold_min": 30.0, "stable_band_min": 10.0, "ambient_c": 20.0, "kk_size": "21", "learn_steady_min": 45.0, "tender_recheck_min": 20.0, "coach": {"settle_min": 12.0, "deadband_c": 5.0, "horizon_min": 12.0, "max_extrapolation_c": 25.0, "approach_top_c": 45.0, "approach_bottom_c": 20.0, "approach_horizon_min": 8.0, "runaway_over_c": 20.0, "runaway_rate_c_per_min": 1.5, "flameout_rate_c_per_min": -0.5, "top_fine_min": 10.0, "top_fine_max": 60.0, "bottom_min_mm": 2.0, "bottom_max_mm": 100.0, "struggle_moves": 3, "fuel_low_kg": 0.5}, "pieces": 2}','active',1.79815907479924917e+09,NULL,'{"step": "cook", "step_since": 1798159074.8051348, "history": [{"step": "prep", "ts": 1798159074.7992492}, {"step": "light", "ts": 1798159074.8013535, "auto": false}, {"step": "cook", "ts": 1798159074.8051348, "auto": false}], "checks": {}, "bottom_mm": 14.0, "top_pct": 28.0, "vents_known": true, "last_move_ts": null, "lit_at": 1798159074.8013535, "meat_on_at": 1798159074.8051348, "wrapped_at": null, "wrap_skipped": false, "rest_at": null, "finished_at": null, "sear_at": null, "tender_checks": [], "target_override": 131.0, "fuel_loaded_kg": 6.0, "fuel_added_kg": 0.0, "fuel_burned_kg": 1.1067390441894533e-07, "fuel_ts": 1798159074.8013535, "start_bottom": 18, "start_top": 30, "start_reason": "Based on typical kamado settings (bottom 1-2 cm, top 25-33% for 120-130 \u00b0C). The app learns your egg as you cook.", "cond_since": {}, "in_band_since": null, "hold_accum_s": 0.0, "hold_ts": null, "learned_keys": {}, "plan": {"light_at": 1798159074.8013535, "meat_on_at": 1798159074.8051348, "wrap_at": 1798178280.8051348, "done_at": 1798193994.8051348, "done_lo": 1798186794.8051348, "done_hi": 1798202634.8051348, "rest_from": 1798193994.8051348, "rest_to": 1798208574.7992492, "eat_by": 1798209474.7992492, "cook_hours": [7.7, 9.7, 12.1], "slack_h": 0.65, "late": false, "notes": [], "estimate": true}, "advice_key": "R6.open_top:top:40", "advice_since": 1798159074.810971, "lid_open_since": null, "grace_until": 1798160274.8051348, "alarms": {"clear_hold_s": 120.0, "rearm_s": 1800.0, "records": {"time_to_start": {"key": "time_to_start", "kind": "event", "title": "Time to light the fire", "message": "According to the plan (estimate), light now to eat on time.", "severity": "warn", "level": 1, "first_ts": 1798159074.7995915, "last_ts": 1798159074.7995915, "notified_level": 1, "acked": false, "snoozed_until": null, "false_since": null, "active": true}}, "recovered_at": {}, "fired_events": ["time_to_start"]}, "coach": {"open_moves_while_low": 0, "approach_done": true}, "lid": {"state": "closed", "pre_temp": null, "opened_ts": null, "min_temp": null, "closed_ts": null, "ended_ts": null}, "stalls": {"p2": {"state": "none", "since": null, "started_ts": null, "ended_ts": null, "entry_temp": null}, "p3": {"state": "none", "since": null, "started_ts": null, "ended_ts": null, "entry_temp": null}}}',NULL,'','',NULL,1.79815907481136894e+09);
CREATE TABLE events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    cook_id INTEGER NOT NULL,
    ts REAL NOT NULL,
    kind TEXT NOT NULL,
    data_json TEXT NOT NULL
);
INSERT INTO "events" VALUES(1,1,1.79815907479267048e+09,'cook_start','{"profile": "whole_chicken", "weight_kg": 1.8, "source": "manual", "plan": {"light_at": 1798196922.7926705, "meat_on_at": 1798200522.7926705, "wrap_at": null, "done_at": 1798206678.7926705, "done_lo": 1798205382.7926705, "done_hi": 1798207974.7926705, "rest_from": 1798206678.7926705, "rest_to": 1798208574.7926705, "eat_by": 1798209474.7926705, "cook_hours": [1.35, 1.71, 2.07], "slack_h": 0.0, "late": false, "notes": [], "estimate": true}}');
INSERT INTO "events" VALUES(2,1,1.7981590747931683e+09,'advice','{"rule": "R0.prep", "action": "none", "message": "Nothing to adjust yet. Work through the prep checklist.", "reason": "The fire is not lit; vents only matter once it is.", "severity": "info", "vent": null, "to_value": null, "to_bottom": null, "to_top": null, "direction": null, "predicted": null, "key": "R0.prep::"}');
INSERT INTO "events" VALUES(3,1,1.79815907479514837e+09,'step','{"from": "prep", "to": "light", "auto": false}');
INSERT INTO "events" VALUES(4,1,1.79815907479514837e+09,'lit','{}');
INSERT INTO "events" VALUES(5,1,1.79815907479514837e+09,'advice','{"rule": "R1.no_pit", "action": "check", "message": "No pit temperature. Check the grate probe and the Wi-Fi.", "reason": "I only give vent advice from a live grate probe reading. Leave the vents where they are until it is back.", "severity": "warn", "vent": null, "to_value": null, "to_bottom": null, "to_top": null, "direction": null, "predicted": null, "key": "R1.no_pit::"}');
INSERT INTO "events" VALUES(6,1,1.79815907479744982e+09,'cook_end','{"status": "finished"}');
INSERT INTO "events" VALUES(7,2,1.79815907479924917e+09,'cook_start','{"profile": "brisket_low_slow", "weight_kg": 4.0, "source": "manual", "plan": {"light_at": 1798159074.7992492, "meat_on_at": 1798162674.7992492, "wrap_at": 1798181880.7992492, "done_at": 1798197594.7992492, "done_lo": 1798190394.7992492, "done_hi": 1798206234.7992492, "rest_from": 1798197594.7992492, "rest_to": 1798208574.7992492, "eat_by": 1798209474.7992492, "cook_hours": [7.7, 9.7, 12.1], "slack_h": -0.35, "late": false, "notes": ["Estimate says you could be about 0.3 h late (estimate, not a promise).", "Raise the pit to 135 \u00b0C (the top of this profile''s range); that typically cuts the remaining time by 15-25%.", "Wrap as soon as the bark is set: wrapping shortens the stall a lot.", "Rest can be shortened to the minimum, but don''t skip it."], "estimate": true}}');
INSERT INTO "events" VALUES(8,2,1.79815907479959154e+09,'advice','{"rule": "R0.prep", "action": "none", "message": "Nothing to adjust yet. Work through the prep checklist.", "reason": "The fire is not lit; vents only matter once it is.", "severity": "info", "vent": null, "to_value": null, "to_bottom": null, "to_top": null, "direction": null, "predicted": null, "key": "R0.prep::"}');
INSERT INTO "events" VALUES(9,2,1.79815907479959154e+09,'alarm','{"key": "time_to_start", "title": "Time to light the fire", "message": "According to the plan (estimate), light now to eat on time.", "severity": "warn", "ts": 1798159074.7995915, "reason": "event"}');
INSERT INTO "events" VALUES(10,2,1.79815907480135345e+09,'step','{"from": "prep", "to": "light", "auto": false}');
INSERT INTO "events" VALUES(11,2,1.79815907480135345e+09,'lit','{}');
INSERT INTO "events" VALUES(12,2,1.79815907480135345e+09,'advice','{"rule": "R1.no_pit", "action": "check", "message": "No pit temperature. Check the grate probe and the Wi-Fi.", "reason": "I only give vent advice from a live grate probe reading. Leave the vents where they are until it is back.", "severity": "warn", "vent": null, "to_value": null, "to_bottom": null, "to_top": null, "direction": null, "predicted": null, "key": "R1.no_pit::"}');
INSERT INTO "events" VALUES(13,2,1.79815907480309057e+09,'vent','{"bottom_mm": 14.0, "top_pct": 28.0, "from_bottom": 100.0, "from_top": 100.0, "advised": false, "advice_key": null, "pit": null}');
INSERT INTO "events" VALUES(14,2,1.79815907480513477e+09,'step','{"from": "light", "to": "cook", "auto": false}');
INSERT INTO "events" VALUES(15,2,1.79815907480513477e+09,'meat_on','{}');
INSERT INTO "events" VALUES(16,2,1.79815907480717086e+09,'target','{"target": 131.0}');
INSERT INTO "events" VALUES(17,2,1798159074.80916,'note','{"text": "apple wood"}');
INSERT INTO "events" VALUES(18,2,1.79815907481097102e+09,'advice','{"rule": "R6.open_top", "action": "set_vent", "message": "Open the top vent a notch, to 40%.", "reason": "Pit 120 \u00b0C, rate unknown, target 131. The top vent fine-tunes.", "severity": "info", "vent": "top", "to_value": 40.0, "to_bottom": null, "to_top": null, "direction": "open", "predicted": 120.0, "key": "R6.open_top:top:40"}');
CREATE TABLE learned (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    cook_id INTEGER,
    ts REAL NOT NULL,
    bottom_mm REAL NOT NULL,
    top_pct REAL NOT NULL,
    steady_c REAL NOT NULL,
    ambient_c REAL,
    meat_on INTEGER
);
CREATE TABLE profiles (
    id TEXT PRIMARY KEY,
    json TEXT NOT NULL,
    updated_at REAL
);
INSERT INTO "profiles" VALUES('pork_ribs','{"id": "pork_ribs", "name": "Pork ribs", "meat_kind": "ribs", "default_weight_kg": 2.0, "pit": {"target": 130, "min": 120, "max": 135, "tolerance": 8}, "milestones": {"stall": [65, 75], "wrap": {"temp": [70, 75], "material": "foil (optional, with a splash of liquid)", "optional": true, "hint": "Optional: wrap when the colour is where you like it (the ''2'' of 3-2-1)."}, "probe_tender_from": 88, "done": [90, 95], "pull_max": 96, "tender_test": "Bend test: pick the rack up in the middle with tongs; it should bend to ~90 degrees and the surface should crack. Probe should slide in between bones like butter."}, "rest_min": [10, 20], "max_hold_min": 60, "hours_per_kg": [2.2, 2.7, 3.2], "base_hours": 0.0, "fuel": {"kg": 3.0, "guidance": "Fill the firebox about half to two thirds; a 6 h cook at 125 C uses roughly 1.5-2 kg."}, "notes": "Pit 120-130 C (250-265 F), ~5-6 h for spare ribs, done by bend test / probe-tender around 90-95 C between the bones. Sources: owner brief; AmazingRibs.com (Meathead Goldwyn) ribs guide and bend test; the classic 3-2-1 method (unwrapped / foil / sauce)."}',1.79815907478999876e+09);
CREATE TABLE readings (
    cook_id INTEGER NOT NULL,
    ts REAL NOT NULL,
    probe TEXT NOT NULL,
    temp_c REAL,
    quality TEXT NOT NULL
);
INSERT INTO "readings" VALUES(2,1.79815907481097102e+09,'p1',120.0,'ok');
INSERT INTO "readings" VALUES(2,1.79815907481097102e+09,'p2',40.0,'ok');
INSERT INTO "readings" VALUES(2,1.79815907481097102e+09,'p3',44.0,'ok');
INSERT INTO "readings" VALUES(2,1.79815907511372542e+09,'p1',124.0,'ok');
INSERT INTO "readings" VALUES(2,1.79815907511372542e+09,'p2',40.0,'ok');
INSERT INTO "readings" VALUES(2,1.79815907511372542e+09,'p3',44.0,'ok');
INSERT INTO "readings" VALUES(2,1.79815907541772842e+09,'p1',128.0,'ok');
INSERT INTO "readings" VALUES(2,1.79815907541772842e+09,'p2',40.0,'ok');
INSERT INTO "readings" VALUES(2,1.79815907541772842e+09,'p3',44.0,'ok');
INSERT INTO "readings" VALUES(2,1.79815907572198033e+09,'p1',131.0,'ok');
INSERT INTO "readings" VALUES(2,1.79815907572198033e+09,'p2',40.0,'ok');
INSERT INTO "readings" VALUES(2,1.79815907572198033e+09,'p3',44.0,'ok');
CREATE TABLE settings (
    key TEXT PRIMARY KEY,
    value_json TEXT NOT NULL
);
INSERT INTO "settings" VALUES('app','{"kk_size": "21", "probes": [{"probe": "p1", "role": "grate", "name": "Pit"}, {"probe": "p2", "role": "meat", "name": "Flat"}, {"probe": "p3", "role": "meat", "name": "Point"}, {"probe": "p4", "role": "unused", "name": ""}], "ha": {"mapping": [{"probe": "p1", "entity_id": "sensor.inkbird_bbq_temperature_probe_1", "kind": "celsius", "index": 0, "scale": 1, "offset": 0, "attribute": ""}, {"probe": "p2", "entity_id": "sensor.inkbird_bbq_temperature_probe_2", "kind": "celsius", "index": 1, "scale": 1, "offset": 0, "attribute": ""}, {"probe": "p3", "entity_id": "sensor.inkbird_bbq_temperature_probe_3", "kind": "celsius", "index": 2, "scale": 1, "offset": 0, "attribute": ""}, {"probe": "p4", "entity_id": "sensor.inkbird_bbq_temperature_probe_4", "kind": "celsius", "index": 3, "scale": 1, "offset": 0, "attribute": ""}]}}');
CREATE INDEX readings_cook_ts ON readings(cook_id, ts);
CREATE INDEX events_cook_ts ON events(cook_id, ts);
COMMIT;
