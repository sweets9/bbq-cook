# Development

The app and the standalone server share one code base in `bbq_cook/bbq/`. [DESIGN.md](../DESIGN.md) explains how the vent coach works.

## Run standalone

The standalone version has no login, so keep it on your home network.

Python 3.12+ (tested on 3.14), no Node needed.

```bash
make install        # venv + deps + Playwright chromium (for tests)
make run            # http://<this machine>:8765   (data in ./data)
```

or without make: `python3 -m venv .venv && .venv/bin/pip install -e . && .venv/bin/python -m bbq --port 8765`

or Docker: `docker compose up --build` (port 8765, data in `./data`, TZ Australia/Adelaide). With
[uv](https://docs.astral.sh/uv/): `uv run python -m bbq`.

| What | Where |
|---|---|
| App | `http://<host>:8765/` (HTTPS variant: `make run-https` → `https://<host>:8443/`) |
| Health | `GET /healthz` → `{"ok": true, "active_cook": …, "adapter": …}` |
| API | `/api/...` (OpenAPI docs at `/docs`) |
| Data | `./data/bbq.db` (SQLite), photos in `./data/photos/` |

### On the phone

Open the URL on the phone and "Add to Home Screen". Over **plain http on the LAN**, browsers disable screen
wake lock, PWA install and lock-screen notifications (they need a secure context). Options:

1. `make cert IP=192.168.x.y && make run-https`, open `https://192.168.x.y:8443`, accept/install the
   self-signed certificate (`certs/cert.pem`) on the phone. Wake lock, install and notifications then work.
2. Or put it behind an existing HTTPS reverse proxy on the LAN.
3. Either way, for alarms that must reach you with the phone locked, configure the **Home Assistant notify
   service** (Settings → Notifications), e.g. `notify.mobile_app_my_phone`. Alarms go to the HA
   Companion app with `priority: high`, `channel: alarm_stream`.

## Configure

Settings page (all stored in SQLite, nothing in the repo):

* Units, theme (light for sunlight / dark), Komodo size (scales fuel amounts).
* Probe roles: `grate` (the control probe, at meat level), `meat` (several, named), `exhaust` (optional),
  `ambient` (optional), `unused`.
* Coach: settle time (12 min), dead band (5 °C), smoothing, hold time; alarm thresholds.
* Home Assistant: per-probe sensor picker (search, filters Temperature / LocalTuya / Tuya / Inkbird), value
  kind (°C, °F, °F × 0.01, DP 107 base64 + index), test button. In the add-on HA is reached through the
  Supervisor; standalone it needs a URL and long-lived token (or `HA_URL` / `HA_TOKEN` env), which the add-on
  also accepts as an override to read probes from another HA.
* MQTT: broker (in the add-on: the Mosquitto app automatically), topic per probe (plain number or JSON), and
  whether to publish the "BBQ Cook" device to HA (MQTT discovery).
* Notifications: notify services listed from HA (tick them), HA sidebar notification as fallback/always/never,
  vent advice on/off, minimum alarm severity, webhook, test button (sends with action buttons).
* Move from the standalone app: import an old `data/bbq.db` (or `python -m bbq.migrate old.db --data DIR`).
* Cook profiles: edit the JSON (pit target/band, milestones, rest, hours per kg, fuel, notes with sources),
  save as new custom, reset built-ins.

## Tests

`python scripts/demo_screens.py` retakes the README screenshots from a simulated cook.

```bash
make test        # everything except the soak and the container test (~12 min): unit, sim, API, add-on mode
                 # vs a mock Supervisor, MQTT discovery vs a real Mosquitto (Docker), ingress paths, and the
                 # browser E2E twice: direct and through an HA-ingress-like proxy with a random prefix
make test-fast   # without the browser tests
make test-e2e    # Playwright, phone viewport 390x844, screenshots -> test-results/screens/
make test-e2e-ingress  # the same E2E through the ingress proxy -> test-results/
make addon-lint  # HA add-on linter (frenck/action-addon-linter v2.21), hadolint, shellcheck
make test-addon  # lint + build the add-on image + docker stop / docker kill mid-cook resume
make soak        # 30 min real-time soak (SOAK_MINUTES=… to change)
make sim-report  # regenerates docs/SIM_RESULTS.md (50+ seeded closed-loop cooks)
```

DESIGN.md explains how the coach and the simulator work. The thermal
model is a model: simulation shows the logic is sound, not that the numbers match your egg. The app records
everything needed to tune after the first real cook.

## Layout

```
repository.yaml       HA app repository
bbq_cook/             the HA app: config.yaml, Dockerfile, run.sh, apparmor.txt, DOCS.md, translations/, icons
bbq_cook/bbq/         app.py (API), manager.py (cook lifecycle), engine.py, coach.py, chef.py, signals.py,
                      alarms.py, planner.py, sim.py, closedloop.py, decoder.py, notify.py, db.py,
                      addon.py (Supervisor), ha_link.py (HA events/services), ha_mqtt.py (MQTT discovery),
                      migrate.py, backup.py
bbq_cook/bbq/adapters/  local.py (sim, manual, replay), ha.py, mqtt.py
bbq_cook/bbq/profiles/  cook profiles (JSON)
bbq_cook/bbq/static/    PWA (index.html, app.js, style.css, help.js, sw.js, vendored uPlot 1.6.31 MIT)
tests/                unit, simulation, replay, API, adapters, add-on mode (mock Supervisor), MQTT discovery
                      (real Mosquitto), ingress paths, container, restart, soak, e2e/
scripts/              tuning and sim report; haos_vm_*.py: checks against a throwaway HAOS test VM
```
