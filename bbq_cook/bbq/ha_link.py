"""Always-on link to Home Assistant (separate from the probe adapter).

Used for everything that is not reading probe temperatures:

* listening for ``mobile_app_notification_action`` events over the WebSocket API, so the
  Done / Can't right now / OK / Snooze buttons on a phone notification reach the cook;
* listing ``notify.*`` services and entities for the Settings page (entity picker);
* calling services (``notify.*``, ``persistent_notification.*``).

In the add-on the URL is the Supervisor proxy (``http://supervisor/core``) and the token is
``SUPERVISOR_TOKEN``; standalone it is the URL + long-lived token from Settings / env.
The WebSocket reconnects with backoff and never raises into the caller.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from typing import Any, Awaitable, Callable, Optional

import httpx
from websockets.asyncio.client import connect as ws_connect

from .adapters.ha import TOKEN_REJECTED, HAError, _base, _client, _err_text, _ws_url

log = logging.getLogger(__name__)

EventCallback = Callable[[str, dict], Awaitable[None]]
NOTIFICATION_ACTION_EVENT = "mobile_app_notification_action"

# Entity-picker quick filters (also matched against the entity registry platform).
FILTERS = ("temperature", "localtuya", "tuya", "inkbird", "all")


class HALink:
    def __init__(self, url: str, token: str, on_event: Optional[EventCallback] = None,
                 events: tuple[str, ...] = (NOTIFICATION_ACTION_EVENT,),
                 reconnect_initial_s: float = 2.0, reconnect_max_s: float = 60.0, timeout_s: float = 10.0) -> None:
        self.url = _base(url)
        self.token = token
        self.on_event = on_event
        self.events = events
        self.reconnect_initial_s = reconnect_initial_s
        self.reconnect_max_s = reconnect_max_s
        self.timeout_s = timeout_s
        self.state = "idle"          # idle | connecting | ok | error
        self.message = ""
        self.connected = asyncio.Event()
        self._task: Optional[asyncio.Task] = None
        self._ws: Any = None
        self._next_id = 1
        self._pending: dict[int, asyncio.Future] = {}

    # ------------------------------------------------------------------ lifecycle
    def start(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run(), name="ha-link")

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._task
        self._task = None
        self.state = "idle"
        self.connected.clear()

    def status(self) -> dict:
        return {"state": self.state, "message": self.message, "url": self.url}

    async def _run(self) -> None:
        delay = self.reconnect_initial_s
        while True:
            self.state, self.message = "connecting", "Connecting to Home Assistant"
            try:
                await self._session()
                delay = self.reconnect_initial_s
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - keep the link alive whatever happens
                self.state = "error"
                self.message = TOKEN_REJECTED if "auth_invalid" in str(exc) else f"Home Assistant: {_err_text(exc)}"
                log.info("HA link: %s; retrying in %.0f s", self.message, delay)
            finally:
                self.connected.clear()
                self._ws = None
                for f in self._pending.values():
                    if not f.done():
                        f.set_exception(HAError("connection lost"))
                self._pending.clear()
            await asyncio.sleep(delay)
            delay = min(self.reconnect_max_s, delay * 2)

    async def _session(self) -> None:
        async with ws_connect(_ws_url(self.url), open_timeout=self.timeout_s, max_size=32 * 1024 * 1024,
                              ping_interval=20, ping_timeout=20, close_timeout=2, proxy=None) as ws:
            msg = json.loads(await asyncio.wait_for(ws.recv(), self.timeout_s))
            if msg.get("type") != "auth_required":
                raise HAError(f"unexpected greeting {msg.get('type')!r}")
            await ws.send(json.dumps({"type": "auth", "access_token": self.token}))
            msg = json.loads(await asyncio.wait_for(ws.recv(), self.timeout_s))
            if msg.get("type") != "auth_ok":
                raise HAError(str(msg.get("type")))
            self._ws = ws
            self._next_id = 1
            for ev in self.events:
                sid = self._take_id()
                await ws.send(json.dumps({"id": sid, "type": "subscribe_events", "event_type": ev}))
            self.state, self.message = "ok", f"Connected (HA {msg.get('ha_version', '')})".replace(" )", ")")
            self.connected.set()
            log.info("HA link: %s", self.message)
            async for raw in ws:
                try:
                    m = json.loads(raw)
                except ValueError:
                    continue
                for one in (m if isinstance(m, list) else [m]):
                    await self._handle(one)
            raise HAError("websocket closed")

    def _take_id(self) -> int:
        i = self._next_id
        self._next_id += 1
        return i

    async def _handle(self, m: dict) -> None:
        if not isinstance(m, dict):
            return
        if m.get("type") == "event":
            ev = m.get("event") or {}
            if self.on_event and ev.get("event_type") in self.events:
                try:
                    await self.on_event(ev["event_type"], ev.get("data") or {})
                except Exception:  # noqa: BLE001
                    log.exception("HA event handler failed")
            return
        if m.get("type") == "result":
            f = self._pending.pop(m.get("id"), None)
            if f and not f.done():
                if m.get("success"):
                    f.set_result(m.get("result"))
                else:
                    f.set_exception(HAError(str((m.get("error") or {}).get("message", "failed"))))

    async def ws_call(self, payload: dict, timeout: float = 10.0) -> Any:
        """Send a WebSocket command and wait for its result (raises HAError)."""
        if self._ws is None:
            raise HAError("not connected to Home Assistant")
        i = self._take_id()
        fut = asyncio.get_running_loop().create_future()
        self._pending[i] = fut
        await self._ws.send(json.dumps({**payload, "id": i}))
        try:
            return await asyncio.wait_for(fut, timeout)
        finally:
            self._pending.pop(i, None)

    # ------------------------------------------------------------------ REST helpers
    async def _get(self, path: str) -> Any:
        try:
            async with _client(self.token, self.timeout_s) as c:
                r = await c.get(f"{self.url}{path}")
        except httpx.HTTPError as exc:
            raise HAError(f"Cannot reach Home Assistant: {_err_text(exc)}") from None
        if r.status_code in (401, 403):
            raise HAError(TOKEN_REJECTED)
        if r.status_code != 200:
            raise HAError(f"GET {path}: HTTP {r.status_code}")
        return r.json()

    async def call_service(self, domain: str, service: str, data: dict) -> tuple[bool, str]:
        """POST /api/services/<domain>/<service>. Returns (ok, message); never raises."""
        if not (domain.replace("_", "").isalnum() and service.replace("_", "").isalnum()):
            return False, f"invalid service {domain}.{service}"
        try:
            async with _client(self.token, self.timeout_s) as c:
                r = await c.post(f"{self.url}/api/services/{domain}/{service}", json=data)
        except httpx.HTTPError as exc:
            return False, f"Cannot reach Home Assistant: {_err_text(exc)}"
        if r.status_code in (401, 403):
            return False, TOKEN_REJECTED
        if r.status_code != 200:
            return False, f"{domain}.{service} failed: HTTP {r.status_code} {r.text[:120]}".rstrip()
        return True, f"sent via {domain}.{service}"

    async def notify_services(self) -> list[dict]:
        """``[{"service": "notify.mobile_app_x", "name": ..., "mobile": bool}]``, mobile apps first."""
        out = []
        for dom in await self._get("/api/services"):
            if dom.get("domain") != "notify":
                continue
            for svc, info in (dom.get("services") or {}).items():
                if svc in ("send_message", "persistent_notification"):
                    continue    # entity-based action / we handle persistent notifications separately
                out.append({"service": f"notify.{svc}", "name": (info or {}).get("name") or svc,
                            "mobile": svc.startswith("mobile_app_")})
        return sorted(out, key=lambda s: (not s["mobile"], s["service"]))

    async def entities(self, q: str = "", filt: str = "temperature", limit: int = 300) -> list[dict]:
        """Entities for the probe picker, filtered by text and a quick filter (see FILTERS).

        Uses the entity registry (over the WebSocket) for the integration platform when
        available, so LocalTuya/Tuya entities can be found even with odd names.
        """
        states = await self._get("/api/states")
        platforms: dict[str, str] = {}
        with contextlib.suppress(Exception):
            if self.connected.is_set():
                reg = await self.ws_call({"type": "config/entity_registry/list"}, timeout=8)
                platforms = {e["entity_id"]: e.get("platform", "") for e in reg or [] if "entity_id" in e}
        return filter_entities(states, platforms, q, filt, limit)


def filter_entities(states: list[dict], platforms: dict[str, str], q: str = "", filt: str = "temperature",
                    limit: int = 300) -> list[dict]:
    needle = (q or "").strip().lower()
    filt = filt if filt in FILTERS else "temperature"
    out = []
    for st in states:
        eid = st.get("entity_id", "")
        dom = eid.split(".", 1)[0]
        if dom not in ("sensor", "number", "input_number"):
            continue
        attrs = st.get("attributes") or {}
        name = str(attrs.get("friendly_name") or "")
        plat = platforms.get(eid, "")
        unit = attrs.get("unit_of_measurement")
        hay = f"{eid} {name} {plat}".lower()
        is_temp = attrs.get("device_class") == "temperature" or unit in ("°C", "°F", "C", "F")
        if filt == "temperature" and not is_temp:
            continue
        if filt == "localtuya" and plat != "localtuya" and "localtuya" not in hay:
            continue
        if filt == "tuya" and "tuya" not in hay:
            continue
        if filt == "inkbird" and "inkbird" not in hay and "ibbq" not in hay:
            continue
        if needle and needle not in hay:
            continue
        state = st.get("state")
        if isinstance(state, str) and len(state) > 40:
            state = state[:37] + "..."
        out.append({"entity_id": eid, "name": name, "state": state, "unit": unit, "platform": plat,
                    "device_class": attrs.get("device_class")})
    out.sort(key=lambda e: (e["entity_id"]))
    return out[:limit]
