"""Home Assistant add-on ("app") runtime.

Inside the add-on container the Supervisor gives us everything; nothing has to be typed in:

* ``SUPERVISOR_TOKEN``: bearer token for the Supervisor API and the Home Assistant Core
  proxy (``homeassistant_api: true`` in config.yaml).
* ``http://supervisor/core/api`` and ``ws://supervisor/core/websocket``: HA REST and
  WebSocket APIs through the Supervisor proxy.
* ``http://supervisor/services/mqtt``: broker host/port/credentials of the Mosquitto add-on
  (``services: [mqtt:want]``).
* ``/data/options.json``: the add-on options from the Configuration tab.
* ``/data``: persistent storage, included in HA backups.

Outside the add-on (standalone ``make run``) ``SUPERVISOR_TOKEN`` is unset and all of this is
skipped. ``BBQ_SUPERVISOR_URL`` overrides the Supervisor address (tests point it at a mock).
"""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any, Optional

import httpx

log = logging.getLogger(__name__)

INGRESS_PORT = 8099
# Only the Supervisor (ingress gateway + watchdog) may talk to the ingress port.
SUPERVISOR_IP = "172.30.32.2"

DEFAULT_OPTIONS: dict[str, Any] = {
    "log_level": "info",
    "units": "C",
    "notify_services": [],
    "smoothing": "normal",
    "mqtt_discovery": True,
}
SMOOTHING = {  # option value -> (pit EMA tau s, meat EMA tau s)
    "low": (20.0, 45.0),
    "normal": (45.0, 90.0),
    "high": (90.0, 180.0),
}


def supervisor_url() -> str:
    return os.environ.get("BBQ_SUPERVISOR_URL", "http://supervisor").rstrip("/")


def token() -> str:
    return os.environ.get("SUPERVISOR_TOKEN") or os.environ.get("HASSIO_TOKEN") or ""


def is_addon() -> bool:
    """True when running as a Home Assistant add-on (the Supervisor injected a token)."""
    return bool(token())


def core_url() -> str:
    """Base URL of the HA Core proxy; the HA adapter appends /api/... (and uses /websocket)."""
    return f"{supervisor_url()}/core"


def options_path() -> Path:
    return Path(os.environ.get("BBQ_OPTIONS", "/data/options.json"))


def load_options(path: Optional[Path] = None) -> dict:
    """The add-on options merged over the defaults; bad or missing file -> defaults."""
    p = path or options_path()
    out = dict(DEFAULT_OPTIONS)
    try:
        raw = json.loads(p.read_text())
    except FileNotFoundError:
        return out
    except (OSError, ValueError) as exc:
        log.warning("could not read %s: %s", p, exc)
        return out
    if isinstance(raw, dict):
        for k, v in raw.items():
            if k in out and v is not None:
                out[k] = v
    if out["units"] not in ("C", "F"):
        out["units"] = "C"
    if out["smoothing"] not in SMOOTHING:
        out["smoothing"] = "normal"
    svcs = out.get("notify_services") or []
    if isinstance(svcs, str):
        svcs = [svcs]
    out["notify_services"] = [str(s).strip() for s in svcs if str(s).strip()]
    out["mqtt_discovery"] = bool(out.get("mqtt_discovery", True))
    return out


def options_as_settings(opts: dict) -> dict:
    """Map the simple add-on options onto the app's settings structure."""
    pit_tau, meat_tau = SMOOTHING.get(opts.get("smoothing", "normal"), SMOOTHING["normal"])
    out: dict[str, Any] = {"units": opts.get("units", "C"),
                           "engine": {"smoothing_tau_s": pit_tau, "meat_smoothing_tau_s": meat_tau}}
    if opts.get("notify_services"):
        out["notify"] = {"ha_services": list(opts["notify_services"])}
    return out


def _headers() -> dict[str, str]:
    return {"Authorization": f"Bearer {token()}"}


async def supervisor_get(path: str, timeout: float = 5.0) -> Optional[dict]:
    """GET a Supervisor API path; returns the ``data`` member or None on any failure."""
    if not is_addon():
        return None
    try:
        async with httpx.AsyncClient(timeout=timeout, trust_env=False) as c:
            r = await c.get(f"{supervisor_url()}{path}", headers=_headers())
    except httpx.HTTPError as exc:
        log.info("Supervisor %s unreachable: %s", path, exc)
        return None
    if r.status_code != 200:
        log.info("Supervisor %s: HTTP %s", path, r.status_code)
        return None
    try:
        body = r.json()
    except ValueError:
        return None
    data = body.get("data") if isinstance(body, dict) else None
    return data if isinstance(data, dict) else None


async def mqtt_service() -> Optional[dict]:
    """Broker details from the Supervisor services API (Mosquitto add-on), or None.

    Returns ``{"host", "port", "username", "password", "ssl", "protocol"}``.
    """
    d = await supervisor_get("/services/mqtt")
    if not d or not d.get("host"):
        return None
    return {"host": str(d["host"]), "port": int(d.get("port") or 1883),
            "username": d.get("username") or "", "password": d.get("password") or "",
            "ssl": bool(d.get("ssl")), "protocol": d.get("protocol") or "3.1.1"}


async def self_info() -> Optional[dict]:
    """``/addons/self/info``: slug, version, ingress_url/ingress_entry, ..."""
    return await supervisor_get("/addons/self/info")
