<div align="center">

<img src="bbq_cook/icon.png" width="96" alt="">

# BBQ Cook

**A sidekick chef for your kamado, inside Home Assistant.**

Live probe graphs, step-by-step cooks, vent advice and alerts on your phone.

[![Tests](https://github.com/sweets9/bbq-cook/actions/workflows/ci.yml/badge.svg)](https://github.com/sweets9/bbq-cook/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/sweets9/bbq-cook?include_prereleases)](https://github.com/sweets9/bbq-cook/releases)

[![Add to Home Assistant](https://my.home-assistant.io/badges/supervisor_add_addon_repository.svg)](https://my.home-assistant.io/redirect/supervisor_add_addon_repository/?repository_url=https%3A%2F%2Fgithub.com%2Fsweets9%2Fbbq-cook)

<picture><source media="(prefers-color-scheme: dark)" srcset="docs/screens/cook-dark.png"><img src="docs/screens/cook-light.png" width="24%" alt="Live cook with vent advice, pit and brisket temperatures"></picture>
<picture><source media="(prefers-color-scheme: dark)" srcset="docs/screens/graph-dark.png"><img src="docs/screens/graph-light.png" width="24%" alt="Graph of every probe with vent, lid and meat marks"></picture>
<picture><source media="(prefers-color-scheme: dark)" srcset="docs/screens/charcoal-dark.png"><img src="docs/screens/charcoal-light.png" width="24%" alt="Charcoal left and the vent log"></picture>
<picture><source media="(prefers-color-scheme: dark)" srcset="docs/screens/cooks-dark.png"><img src="docs/screens/cooks-light.png" width="24%" alt="List of built-in cooks"></picture>

<sub>Screens from a simulated brisket cook.</sub>

</div>

## What it does

- **Shows every probe on one live graph**, with the target band and marks for vents, lid, charcoal and wrapping.
- **Tells you when to move a vent, and when to leave it alone.** Follow the advice, skip it or turn it off.
- **Walks you through 30 cooks**, from brisket and pork crackling to fish and pizza. Copy one or build your own.
- **Works back from dinner time** to tell you when to light the fire, then updates the finish time as you cook.
- **Tracks charcoal**, by weight or by counting heat beads, and learns from what's left over.
- **Alerts your phone** with buttons to mark a job done or snooze it.
- **Just monitors**, if all you want is a graph and your own alerts.

## Install

You need Home Assistant OS on a 64-bit Intel or AMD machine. Raspberry Pi and Home Assistant Green aren't supported yet.

1. Press the blue **Add app repository** button above. Or go to Settings → Apps → App store → ⋮ → Repositories and add `https://github.com/sweets9/bbq-cook`.
2. Open **BBQ Cook** in the store and press **Install**. It takes a minute or two to build.
3. Turn on **Show in sidebar**, then press **Start**.
4. In BBQ Cook, open **Settings**, pick your probe sensors and tick your phone for alerts.

Add the **Mosquitto broker** app as well if you want BBQ Cook's temperatures and buttons on your own dashboards.

## Probes

BBQ Cook works with any temperature sensor in Home Assistant, or with MQTT. It was built around the Inkbird IBBQ-4T: [here's how to connect one](docs/INKBIRD.md).

No probes yet? Type temperatures in by hand, or practise with the built-in simulator.

## Your first cook

Vent settings, cook times and charcoal amounts are starting points. They were tuned on a simulator and one Komodo Kamado, and yours will behave a little differently. Tell BBQ Cook when you move a vent, and it learns which settings hold steady on your kamado.

## More

- [User guide](bbq_cook/DOCS.md): cooking, alerts, entities and a ready-made dashboard card
- [What's new](bbq_cook/CHANGELOG.md)
- [How the vent coach works](DESIGN.md)
- [Development](docs/DEVELOPMENT.md)

Found a problem or have an idea? [Open an issue](https://github.com/sweets9/bbq-cook/issues).
