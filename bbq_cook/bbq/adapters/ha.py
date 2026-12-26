"""Home Assistant adapter: probe temperatures from HA entities (REST + WebSocket).

Flow (see ``HAAdapter._run``)::

    REST GET /api/states/<id> for every mapped entity   (initial values, token check)
    -> WebSocket /api/websocket: auth handshake, subscribe_events(state_changed)
    -> REST resync (closes the gap between the first sync and the subscription)
    -> handle state_changed events for mapped entities; REST refresh every
       ``resync_s`` (HA only pushes on change, the refresh keeps last_reported fresh)

With ``use_ws=False`` the adapter polls REST every ``poll_s`` instead.

HA only pushes on change, so while the connection is healthy the latest value
of every probe is republished every ``republish_s``. Nothing is republished
while disconnected (the engine then sees the probe go stale), and a value whose
HA ``last_reported``/``last_updated`` is older than ``max_age_s`` is published
as ``None``/unavailable instead of being repeated.

A rejected token (HTTP 401/403 or ``auth_invalid``) puts the adapter in
``error`` and retries only every ``auth_backoff_s``; network failures retry
with exponential backoff from ``reconnect_initial_s`` to ``reconnect_max_s``.

This module also holds helpers shared with the MQTT adapter (``ProbeMap``,
``parse_mapping``, ``LatestCache``) and the settings-page helpers
``test_connection``, ``list_entities`` and ``ha_notify``.
"""
from __future__ import annotations

import asyncio
import contextlib
import email.utils
import json
import logging
import math
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Optional
from urllib.parse import quote, urlparse

import httpx
from websockets.asyncio.client import ClientConnection, connect as ws_connect
from websockets.exceptions import WebSocketException

from ..decoder import KINDS, convert_value
from ..models import PROBE_IDS, Q_FROZEN, Q_OK, Q_UNAVAILABLE, Reading
from .base import Adapter, Publish

log = logging.getLogger(__name__)

__all__ = [
    "HAAdapter", "HAError", "ProbeMap", "parse_mapping", "LatestCache",
    "test_connection", "list_entities", "ha_notify", "ha_call_service",
]

TOKEN_REJECTED = "Home Assistant rejected the token"
_WS_MAX_MSG = 16 * 1024 * 1024


class HAError(RuntimeError):
    """A Home Assistant request failed (message is safe to show to the user)."""


class _AuthError(HAError):
    """Token rejected (HTTP 401/403 or websocket auth_invalid)."""


# --------------------------------------------------------------------------- mapping


@dataclass(frozen=True)
class ProbeMap:
    """One probe <- source mapping (HA entity or MQTT topic)."""
    probe: str
    source: str                 # entity_id (HA) or topic (MQTT)
    kind: str = "celsius"
    scale: float = 1.0
    offset: float = 0.0
    index: int = 0
    attribute: Optional[str] = None   # HA: read this attribute instead of the state
    json_key: Optional[str] = None    # MQTT: dotted path into a JSON payload

    def convert(self, raw: Any) -> tuple[Optional[float], str]:
        return convert_value(raw, self.kind, self.scale, self.offset, self.index)


def parse_mapping(mapping: Optional[list[dict]], source_key: str) -> list[ProbeMap]:
    """Validate and normalise mapping dicts. Entries with an empty source are skipped.

    Raises ValueError for an unknown probe id or kind, or a non-numeric scale/offset/index.
    """
    out: list[ProbeMap] = []
    for i, item in enumerate(mapping or []):
        if not isinstance(item, dict):
            raise ValueError(f"mapping[{i}] must be a dict")
        source = str(item.get(source_key) or "").strip()
        if not source:
            continue
        probe = item.get("probe")
        if probe not in PROBE_IDS:
            raise ValueError(f"mapping[{i}]: probe must be one of {PROBE_IDS}, got {probe!r}")
        kind = item.get("kind") or "celsius"
        if kind not in KINDS:
            raise ValueError(f"mapping[{i}]: kind must be one of {KINDS}, got {kind!r}")
        try:
            scale = float(item.get("scale", 1.0) if item.get("scale") is not None else 1.0)
            offset = float(item.get("offset", 0.0) if item.get("offset") is not None else 0.0)
            index = int(item.get("index", 0) or 0)
        except (TypeError, ValueError):
            raise ValueError(f"mapping[{i}]: scale/offset/index must be numbers") from None
        if not (math.isfinite(scale) and math.isfinite(offset)):
            raise ValueError(f"mapping[{i}]: scale/offset must be finite")
        out.append(ProbeMap(probe=probe, source=source, kind=kind, scale=scale, offset=offset,
                            index=index, attribute=(item.get("attribute") or None),
                            json_key=(item.get("json_key") or None)))
    return out


# --------------------------------------------------------------------------- latest-value cache


@dataclass
class _Latest:
    temp_c: Optional[float]
    quality: str
    src_ts: float          # when the source last vouched for this value (local clock)
    last_pub: float        # when we last published this probe (local clock)
    detail: str = ""
    rate: float = 0.0      # deg C / min over the last couple of minutes of updates
    hist: tuple = ()       # recent (src_ts, temp) updates
    stamp: Any = None
    seen: Optional[dict] = None   # since this probe last updated: other probe -> [lowest, highest] in hot air


# An unplugged Inkbird probe can keep its last number in Home Assistant for hours. A probe in hot
# air always moves, so silence gives it away; meat can sit on one value for a long time (the
# stall), so meat below 100 C is only ever judged by the long age limit.
AIR_C = 100.0
FROZEN_MIN_S = 300.0
AIR_MAX_AGE_S = 900.0


class LatestCache:
    """Latest value per probe, with staleness and republish bookkeeping.

    Shared by the HA and MQTT adapters. Single-threaded (asyncio loop only).
    """

    def __init__(self, max_age_s: float, republish_s: float, probe_max_age: Optional[dict] = None,
                 roles: Optional[dict] = None) -> None:
        self.roles = dict(roles or {})                      # probe -> role
        self.max_age_s = float(max_age_s)
        self.probe_max_age = dict(probe_max_age or {})      # probe -> seconds, overrides max_age_s
        self.republish_s = float(republish_s)
        self._d: dict[str, _Latest] = {}

    def update(self, probe: str, temp_c: Optional[float], quality: str, src_ts: float,
               now: float, detail: str = "", stamp: Any = None) -> tuple[Reading, bool]:
        """Store a new value; return (reading to publish now, value-or-quality changed).

        ``stamp`` is the source's own timestamp of this value. The local ``src_ts`` wobbles by up
        to a second between requests (it is corrected by HTTP's whole-second Date header), so only
        the stamp can tell a repeat of the same value from a new report of it."""
        prev = self._d.get(probe)
        src_ts = min(src_ts, now)
        if prev is not None and stamp is not None and prev.stamp == stamp and prev.quality == quality:
            src_ts = prev.src_ts
        hist = prev.hist if prev is not None else ()
        if quality != Q_OK:
            hist = ()
        elif not hist or src_ts > hist[-1][0]:
            hist = tuple(p for p in hist if src_ts - p[0] <= 180)[-40:] + ((src_ts, temp_c),)
        span = hist[-1][0] - hist[0][0] if hist else 0.0
        rate = (hist[-1][1] - hist[0][1]) / span * 60.0 if span >= 20 else 0.0
        same = prev is not None and prev.quality == quality and src_ts <= prev.src_ts
        self._d[probe] = _Latest(temp_c, quality, src_ts, now, detail, rate, hist, stamp,
                                 prev.seen if same else {})
        if quality == Q_OK and temp_c is not None and temp_c >= AIR_C:
            for p, o in self._d.items():
                if p != probe and src_ts >= o.src_ts and o.seen is not None:
                    lo, hi = o.seen.get(probe, (temp_c, temp_c))
                    o.seen[probe] = (min(lo, temp_c), max(hi, temp_c))
        reading = self.reading(probe, now)
        assert reading is not None
        changed = prev is None or (prev.temp_c, prev.quality) != (temp_c, quality)
        return reading, changed

    def reading(self, probe: str, now: float) -> Optional[Reading]:
        """The probe's current reading (stale -> None/unavailable), or None if unknown."""
        e = self._d.get(probe)
        if e is None:
            return None
        if e.quality == Q_OK and self._frozen(probe, e, now):
            return Reading(probe, None, now, Q_FROZEN)
        if e.quality == Q_OK and now - e.src_ts > self.probe_max_age.get(probe, self.max_age_s):
            return Reading(probe, None, now, Q_UNAVAILABLE)
        return Reading(probe, e.temp_c, now, e.quality)

    def _frozen(self, probe: str, e: _Latest, now: float) -> bool:
        """Silent for 5+ min in hot air although it was moving, or the air clearly moved since."""
        silent = now - e.src_ts
        role = self.roles.get(probe)
        air = role in ("grate", "exhaust") or (role is not None and (e.temp_c or 0) >= AIR_C)
        if not air or silent < FROZEN_MIN_S:
            return False
        if not any(p != probe and o.quality == Q_OK and now - o.src_ts <= 120 for p, o in self._d.items()):
            return False                      # everything is quiet: the device or the link, not this plug
        if silent > AIR_MAX_AGE_S and role == "meat":
            return True
        # exhaust gas swings on its own, so it has to move much further to say anything
        moved = any(hi - lo >= (25.0 if self.roles.get(p) == "exhaust" else 10.0) for p, (lo, hi) in (e.seen or {}).items())
        return moved or abs(e.rate) * silent / 60.0 >= 5.0

    def set_roles(self, roles: dict, probe_max_age: Optional[dict] = None) -> None:
        self.roles = dict(roles)
        if probe_max_age is not None:
            self.probe_max_age = dict(probe_max_age)

    def silent_s(self, probe: str, now: float) -> Optional[float]:
        e = self._d.get(probe)
        return None if e is None else max(0.0, now - e.src_ts)

    def due(self, now: float) -> list[Reading]:
        """Readings not published for ``republish_s``; marks them published."""
        out = []
        for probe, e in self._d.items():
            if now - e.last_pub >= self.republish_s * 0.95:
                r = self.reading(probe, now)
                if r is not None:
                    out.append(r)
                    e.last_pub = now
        return out

    def mark_published(self, probe: str, now: float) -> None:
        if probe in self._d:
            self._d[probe].last_pub = now

    def snapshot(self, now: float) -> dict[str, dict]:
        """Per-probe summary for AdapterStatus.extra."""
        out = {}
        for probe, e in sorted(self._d.items()):
            r = self.reading(probe, now)
            out[probe] = {"temp_c": r.temp_c if r else None, "quality": r.quality if r else None,
                          "age_s": round(now - e.src_ts, 1), "detail": e.detail}
        return out

    def clear(self) -> None:
        self._d.clear()


def republish_tick(republish_s: float) -> float:
    """Republish loop tick: fine enough that gaps stay close to ``republish_s``."""
    return max(0.02, min(1.0, republish_s / 4.0))


# --------------------------------------------------------------------------- helpers


def _base(url: str) -> str:
    url = (url or "").strip().rstrip("/")
    if not url.startswith(("http://", "https://")):
        raise ValueError("Home Assistant URL must start with http:// or https://")
    return url


def _ws_url(url: str) -> str:
    """WebSocket URL for a base URL: ``<base>/api/websocket``, except the Supervisor
    proxy (``http://supervisor/core``) whose WebSocket lives at ``/core/websocket``."""
    base = _base(url)
    ws = ("wss://" + base[len("https://"):] if base.startswith("https://")
          else "ws://" + base[len("http://"):])
    return ws + ("/websocket" if urlparse(base).path.rstrip("/").endswith("/core") else "/api/websocket")


def _headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}


def _client(token: str, timeout: float) -> httpx.AsyncClient:
    # trust_env=False: never route LAN Home Assistant traffic through an env proxy.
    return httpx.AsyncClient(headers=_headers(token), timeout=timeout, trust_env=False)


def _parse_ts(value: Any) -> Optional[float]:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _state_ts(state: dict) -> Optional[float]:
    """Newest of last_reported / last_updated / last_changed (epoch seconds, HA clock)."""
    stamps = [t for t in (_parse_ts(state.get(k)) for k in
                          ("last_reported", "last_updated", "last_changed")) if t is not None]
    return max(stamps) if stamps else None


def _err_text(exc: BaseException) -> str:
    text = str(exc) or type(exc).__name__
    return text if len(text) < 200 else text[:197] + "..."


def _service_path(service: str) -> str:
    svc = (service or "").strip()
    if svc.startswith("notify."):
        svc = svc[len("notify."):]
    if not svc or not all(c.isalnum() or c == "_" for c in svc):
        raise ValueError(f"invalid notify service {service!r}")
    return svc


# --------------------------------------------------------------------------- module helpers


async def test_connection(url: str, token: str, timeout: float = 5.0) -> dict:
    """Check that ``url`` is a reachable Home Assistant that accepts ``token``.

    Returns ``{"ok": bool, "message": str}``; never raises.
    """
    try:
        base = _base(url)
        async with _client(token, timeout) as client:
            r = await client.get(f"{base}/api/")
    except ValueError as exc:
        return {"ok": False, "message": str(exc)}
    except httpx.HTTPError as exc:
        return {"ok": False, "message": f"Cannot reach Home Assistant: {_err_text(exc)}"}
    if r.status_code in (401, 403):
        return {"ok": False, "message": TOKEN_REJECTED}
    if r.status_code != 200:
        return {"ok": False, "message": f"Unexpected response: HTTP {r.status_code}"}
    try:
        msg = r.json().get("message", "")
    except (ValueError, AttributeError):
        msg = ""
    return {"ok": True, "message": f"Connected to Home Assistant ({msg or 'API running'})"}


test_connection.__test__ = False  # type: ignore[attr-defined]  # not a pytest test


async def list_entities(url: str, token: str, filter_text: str = "",
                        domains: tuple[str, ...] = ("sensor",), timeout: float = 10.0) -> list[dict]:
    """List entities for the mapping UI.

    Returns ``[{"entity_id", "name", "state", "unit"}, ...]`` sorted by entity id,
    restricted to ``domains`` and to entities whose id or friendly name contains
    ``filter_text`` (case-insensitive). Raises HAError with a user-facing message.
    """
    try:
        base = _base(url)
        async with _client(token, timeout) as client:
            r = await client.get(f"{base}/api/states")
    except ValueError as exc:
        raise HAError(str(exc)) from None
    except httpx.HTTPError as exc:
        raise HAError(f"Cannot reach Home Assistant: {_err_text(exc)}") from None
    if r.status_code in (401, 403):
        raise HAError(TOKEN_REJECTED)
    if r.status_code != 200:
        raise HAError(f"Unexpected response: HTTP {r.status_code}")
    needle = filter_text.strip().lower()
    out = []
    for st in r.json():
        eid = st.get("entity_id", "")
        if eid.split(".", 1)[0] not in domains:
            continue
        attrs = st.get("attributes") or {}
        name = str(attrs.get("friendly_name") or "")
        if needle and needle not in eid.lower() and needle not in name.lower():
            continue
        out.append({"entity_id": eid, "name": name, "state": st.get("state"),
                    "unit": attrs.get("unit_of_measurement")})
    return sorted(out, key=lambda e: e["entity_id"])


async def ha_call_service(url: str, token: str, domain: str, service: str, body: dict,
                          timeout: float = 10.0) -> tuple[bool, str]:
    """POST ``body`` to ``/api/services/<domain>/<service>``. Returns ``(ok, message)``; never raises."""
    try:
        base = _base(url)
        if not (domain.replace("_", "").isalnum() and service and service.replace("_", "").isalnum()):
            raise ValueError(f"invalid service {domain}.{service}")
    except ValueError as exc:
        return False, str(exc)
    try:
        async with _client(token, timeout) as client:
            r = await client.post(f"{base}/api/services/{domain}/{service}", json=body)
    except httpx.HTTPError as exc:
        return False, f"Cannot reach Home Assistant: {_err_text(exc)}"
    if r.status_code in (401, 403):
        return False, TOKEN_REJECTED
    if r.status_code != 200:
        return False, f"{domain}.{service} failed: HTTP {r.status_code} {r.text[:120]}".rstrip()
    return True, f"sent via {domain}.{service}"


async def ha_notify(url: str, token: str, service: str, title: str, message: str,
                    data: Optional[dict] = None, timeout: float = 10.0) -> tuple[bool, str]:
    """Call ``notify.<service>`` (``service`` may include the ``notify.`` prefix).

    POSTs ``{"title", "message"[, "data"]}`` to ``/api/services/notify/<service>``.
    Returns ``(ok, message)``; never raises.
    """
    try:
        svc = _service_path(service)
    except ValueError as exc:
        return False, str(exc)
    body: dict[str, Any] = {"title": title, "message": message}
    if data:
        body["data"] = data
    return await ha_call_service(url, token, "notify", svc, body, timeout=timeout)


# --------------------------------------------------------------------------- adapter


class HAAdapter(Adapter):
    """Reads mapped Home Assistant entities and publishes probe readings."""

    name = "ha"

    def __init__(self, url: str, token: str, mapping: list[dict], poll_s: float = 10,
                 use_ws: bool = True, republish_s: float = 10, max_age_s: float = 300, *,
                 resync_s: float = 60.0, auth_backoff_s: float = 45.0,
                 reconnect_initial_s: float = 1.0, reconnect_max_s: float = 60.0,
                 timeout_s: float = 10.0, probe_max_age: Optional[dict] = None,
                 roles: Optional[dict] = None) -> None:
        super().__init__()
        self.url = _base(url)
        self._token = token
        self.mapping = parse_mapping(mapping, "entity_id")
        self.poll_s = max(0.05, float(poll_s))
        self.use_ws = use_ws
        self.republish_s = max(0.05, float(republish_s))
        self.max_age_s = float(max_age_s)
        self.resync_s = max(0.05, float(resync_s))
        self.auth_backoff_s = float(auth_backoff_s)
        self.reconnect_initial_s = float(reconnect_initial_s)
        self.reconnect_max_s = float(reconnect_max_s)
        self.timeout_s = float(timeout_s)

        self._by_entity: dict[str, list[ProbeMap]] = {}
        for m in self.mapping:
            self._by_entity.setdefault(m.source, []).append(m)
        self._cache = LatestCache(self.max_age_s, self.republish_s, probe_max_age, roles)
        self._publish: Optional[Publish] = None
        self._tasks: list[asyncio.Task] = []
        self._healthy = False
        self._was_healthy = False         # this connection attempt reached "ok"
        self._skew = 0.0                  # local clock - HA clock (from HTTP Date header)
        self._missing: set[str] = set()   # mapped entities HA reported as 404
        self._mode = "websocket" if use_ws else f"polling every {self.poll_s:g} s"
        self._status.extra = {"mode": "ws" if use_ws else "poll", "connects": 0, "probes": {}}

    # -- lifecycle -------------------------------------------------------------

    async def start(self, publish: Publish) -> None:
        if self._tasks:
            return
        self._publish = publish
        self._healthy = False
        self._set("connecting", "Connecting to Home Assistant")
        self._tasks = [asyncio.create_task(self._run(), name="ha-run"),
                       asyncio.create_task(self._republish_loop(), name="ha-republish")]

    async def stop(self) -> None:
        tasks, self._tasks = self._tasks, []
        for t in tasks:
            t.cancel()
        for t in tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await t
        self._healthy = False
        if tasks or self._status.state != "stopped":
            self._set("stopped", "Stopped")

    @property
    def healthy(self) -> bool:
        """True while connected and in sync (republishing allowed)."""
        return self._healthy

    # -- main loop ---------------------------------------------------------------

    async def _run(self) -> None:
        backoff = self.reconnect_initial_s
        while True:
            self._healthy = False
            self._was_healthy = False
            self._status.extra["connects"] += 1
            if self._status.state != "error":
                self._set("connecting", "Connecting to Home Assistant")
            try:
                async with _client(self._token, self.timeout_s) as client:
                    await self._sync_rest(client, only_changed=False)
                    if self.use_ws:
                        await self._ws_session(client)
                        # A websocket session only returns when HA closed it cleanly.
                        raise HAError("Home Assistant closed the connection")
                    self._mark_healthy()
                    while True:
                        await asyncio.sleep(self.poll_s)
                        await self._sync_rest(client, only_changed=False)
                        self._mark_healthy()
            except asyncio.CancelledError:
                raise
            except _AuthError:
                self._healthy = False
                log.warning("Home Assistant rejected the token; retrying in %g s", self.auth_backoff_s)
                self._set("error", TOKEN_REJECTED)
                await asyncio.sleep(self.auth_backoff_s)
                backoff = self.reconnect_initial_s
            except Exception as exc:  # network errors, HTTP 5xx, ws closed, bad JSON
                self._healthy = False
                if self._was_healthy:  # a working session dropped: start the backoff over
                    backoff = self.reconnect_initial_s
                msg = f"Home Assistant connection problem: {_err_text(exc)}; retrying in {backoff:g} s"
                log.info(msg)
                self._set("error", msg)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, self.reconnect_max_s)

    def _mark_healthy(self) -> None:
        self._healthy = True
        self._was_healthy = True
        msg = "Connected (websocket)" if self.use_ws else f"Connected ({self._mode})"
        if self._missing:
            msg += "; not found in Home Assistant: " + ", ".join(sorted(self._missing))
        self._set("ok", msg)

    async def _ws_session(self, client: httpx.AsyncClient) -> None:
        async with ws_connect(_ws_url(self.url), open_timeout=self.timeout_s, max_size=_WS_MAX_MSG,
                              ping_interval=20, ping_timeout=20, close_timeout=2,
                              proxy=None) as ws:
            await self._ws_auth(ws)
            await self._ws_subscribe(ws)
            # Values may have changed between the first REST sync and the subscription.
            await self._sync_rest(client, only_changed=True)
            self._mark_healthy()
            refresher = asyncio.create_task(self._refresh_loop(client), name="ha-refresh")
            receiver = asyncio.create_task(self._ws_recv_loop(ws), name="ha-ws-recv")
            try:
                done, _ = await asyncio.wait({refresher, receiver}, return_when=asyncio.FIRST_COMPLETED)
                for t in done:
                    t.result()  # re-raise the failure, if any
            finally:
                for t in (refresher, receiver):
                    t.cancel()
                await asyncio.gather(refresher, receiver, return_exceptions=True)

    async def _ws_recv_json(self, ws: ClientConnection) -> dict:
        async with asyncio.timeout(self.timeout_s):
            raw = await ws.recv()
        msg = json.loads(raw)
        if not isinstance(msg, dict):
            raise HAError(f"unexpected websocket message: {str(raw)[:80]}")
        return msg

    async def _ws_auth(self, ws: ClientConnection) -> None:
        msg = await self._ws_recv_json(ws)
        if msg.get("type") != "auth_required":
            raise HAError(f"unexpected websocket greeting {msg.get('type')!r}")
        await ws.send(json.dumps({"type": "auth", "access_token": self._token}))
        msg = await self._ws_recv_json(ws)
        if msg.get("type") == "auth_invalid":
            raise _AuthError(TOKEN_REJECTED)
        if msg.get("type") != "auth_ok":
            raise HAError(f"unexpected auth reply {msg.get('type')!r}")

    async def _ws_subscribe(self, ws: ClientConnection) -> None:
        await ws.send(json.dumps({"id": 1, "type": "subscribe_events", "event_type": "state_changed"}))
        while True:
            msg = await self._ws_recv_json(ws)
            if msg.get("id") == 1 and msg.get("type") == "result":
                if not msg.get("success"):
                    raise HAError(f"subscribe_events failed: {msg.get('error')}")
                return

    async def _ws_recv_loop(self, ws: ClientConnection) -> None:
        try:
            async for raw in ws:
                try:
                    msg = json.loads(raw)
                except ValueError:
                    log.debug("ignoring non-JSON websocket message")
                    continue
                for m in msg if isinstance(msg, list) else [msg]:
                    await self._handle_ws_message(m)
        except WebSocketException as exc:
            raise HAError(f"websocket closed: {_err_text(exc)}") from None

    async def _handle_ws_message(self, msg: Any) -> None:
        if not isinstance(msg, dict) or msg.get("type") != "event":
            return
        event = msg.get("event") or {}
        if event.get("event_type") != "state_changed":
            return
        data = event.get("data") or {}
        eid = data.get("entity_id")
        if eid not in self._by_entity:
            return
        self._missing.discard(eid)
        readings = self._ingest(eid, data.get("new_state"))
        await self._emit([r for r, _ in readings])

    async def _refresh_loop(self, client: httpx.AsyncClient) -> None:
        """WS mode: periodic REST refresh so last_reported (staleness) stays current."""
        while True:
            await asyncio.sleep(self.resync_s)
            await self._sync_rest(client, only_changed=True)

    async def _republish_loop(self) -> None:
        tick = republish_tick(self.republish_s)
        while True:
            await asyncio.sleep(tick)
            if self._healthy:
                due = self._cache.due(self.now())
                if due:
                    await self._emit(due, mark=False)

    # -- REST ----------------------------------------------------------------------

    def _note_skew(self, response: httpx.Response) -> None:
        date = response.headers.get("date")
        if not date:
            return
        try:
            server_ts = email.utils.parsedate_to_datetime(date).timestamp()
        except (TypeError, ValueError):
            return
        self._skew = self.now() - server_ts

    async def _sync_rest(self, client: httpx.AsyncClient, only_changed: bool) -> None:
        out: list[Reading] = []
        for eid in self._by_entity:
            r = await client.get(f"{self.url}/api/states/{quote(eid, safe='._')}")
            if r.status_code in (401, 403):
                raise _AuthError(TOKEN_REJECTED)
            if r.status_code == 404:
                self._missing.add(eid)
                state: Optional[dict] = None
            elif r.status_code != 200:
                raise HAError(f"GET /api/states/{eid}: HTTP {r.status_code}")
            else:
                self._missing.discard(eid)
                self._note_skew(r)
                state = r.json()
            for reading, changed in self._ingest(eid, state):
                if changed or not only_changed:
                    out.append(reading)
        await self._emit(out)

    # -- value handling -------------------------------------------------------------

    def _ingest(self, entity_id: str, state: Optional[dict]) -> list[tuple[Reading, bool]]:
        """Update the cache from an HA state object (None = entity missing)."""
        now = self.now()
        src_ts, ha_ts = now, None
        if isinstance(state, dict):
            ha_ts = _state_ts(state)
            if ha_ts is not None:
                src_ts = ha_ts + self._skew
        out = []
        for m in self._by_entity.get(entity_id, []):
            temp, quality, detail = self._value(m, state)
            out.append(self._cache.update(m.probe, temp, quality, src_ts, now, detail, stamp=ha_ts))
        self._status.extra["probes"] = self._cache.snapshot(now)
        return out

    @staticmethod
    def _value(m: ProbeMap, state: Optional[dict]) -> tuple[Optional[float], str, str]:
        if not isinstance(state, dict):
            return None, Q_UNAVAILABLE, f"{m.source} not found in Home Assistant"
        raw_state = state.get("state")
        if raw_state is None or str(raw_state).strip().lower() in ("unavailable", "unknown", ""):
            return None, Q_UNAVAILABLE, f"{m.source} is {raw_state or 'empty'}"
        raw = raw_state
        if m.attribute:
            attrs = state.get("attributes") or {}
            if m.attribute not in attrs:
                return None, Q_UNAVAILABLE, f"{m.source} has no attribute {m.attribute!r}"
            raw = attrs[m.attribute]
        temp, quality = m.convert(raw)
        return temp, quality, "" if quality == Q_OK else f"{m.source}: {quality}"

    async def _emit(self, readings: list[Reading], mark: bool = True) -> None:
        if not readings or self._publish is None:
            return
        now = self.now()
        if mark:
            for r in readings:
                self._cache.mark_published(r.probe, now)
        self._status.last_reading_ts = now
        try:
            await self._publish(readings)
        except Exception:  # a broken consumer must not kill the adapter
            log.exception("publish callback failed")
