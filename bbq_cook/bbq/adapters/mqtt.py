"""MQTT adapter: probe temperatures from MQTT topics (paho-mqtt 2.x).

paho runs its network loop in its own thread (``loop_start``); every callback
is marshalled onto the asyncio loop with ``loop.call_soon_threadsafe`` so all
adapter state is only touched from the event loop.

Mapping items: ``{"probe": "p1", "topic": "bbq/probe1", "kind": "celsius",
"scale": 1.0, "offset": 0.0, "index": 0, "json_key": "temps.p1"}``. The payload
may be a plain number/string or JSON; ``json_key`` (dotted path, list indices
allowed) selects a field of a JSON object. ``unavailable``/``offline``/
``unknown``/empty payloads are published as ``None``/unavailable. Topic
filters may use MQTT wildcards.

paho reconnects automatically (``reconnect_delay_set``) and the adapter
re-subscribes on every connect. Republish and staleness rules match the HA
adapter: the latest value is republished every ``republish_s`` while connected,
nothing is republished while disconnected, and a value older than
``max_age_s`` (since its message arrived) becomes ``None``/unavailable.

Retained messages are ignored by default (``trust_retained=False``): a retained
payload can be hours old and MQTT gives no way to tell its age.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import threading
import time
import uuid
from typing import Any, Callable, Optional

import paho.mqtt.client as paho
from paho.mqtt.enums import CallbackAPIVersion

from ..decoder import is_unavailable
from ..models import Q_INVALID, Q_OK, Q_UNAVAILABLE, Reading
from .base import Adapter, Publish
from .ha import LatestCache, ProbeMap, parse_mapping, republish_tick

log = logging.getLogger(__name__)

__all__ = ["MQTTAdapter", "test_connection", "extract_value"]

_MISSING = object()


def _json_path(obj: Any, path: str) -> Any:
    """Follow a dotted path (``a.b.0.c``) into decoded JSON; _MISSING if absent."""
    for part in path.split("."):
        if isinstance(obj, dict) and part in obj:
            obj = obj[part]
        elif isinstance(obj, list) and part.lstrip("-").isdigit() and -len(obj) <= int(part) < len(obj):
            obj = obj[int(part)]
        else:
            return _MISSING
    return obj


def extract_value(payload: bytes, m: ProbeMap) -> tuple[Optional[float], str, str]:
    """Turn a raw MQTT payload into ``(deg C or None, quality, detail)`` for mapping ``m``."""
    try:
        text = payload.decode("utf-8").strip()
    except UnicodeDecodeError:
        return None, Q_INVALID, "payload is not UTF-8"
    if is_unavailable(text):
        return None, Q_UNAVAILABLE, f"{m.source}: {text or 'empty'}"
    raw: Any = text
    try:
        decoded = json.loads(text)
    except ValueError:
        decoded = _MISSING
    if m.json_key:
        if decoded is _MISSING:
            return None, Q_INVALID, f"{m.source}: payload is not JSON"
        raw = _json_path(decoded, m.json_key)
        if raw is _MISSING:
            return None, Q_INVALID, f"{m.source}: no key {m.json_key!r} in payload"
    elif isinstance(decoded, (int, float, str)) or decoded is None:
        raw = decoded           # plain number or JSON string ("21.5" / "\"21.5\"")
    elif decoded is not _MISSING:
        return None, Q_INVALID, f"{m.source}: JSON payload needs a json_key"
    temp, quality = m.convert(raw)
    return temp, quality, "" if quality == Q_OK else f"{m.source}: {quality}"


def _client_id() -> str:
    return f"bbq-cook-{uuid.uuid4().hex[:10]}"


class MQTTAdapter(Adapter):
    """Subscribes to mapped MQTT topics and publishes probe readings."""

    name = "mqtt"

    def __init__(self, host: str, port: int = 1883, username: Optional[str] = None,
                 password: Optional[str] = None, mapping: Optional[list[dict]] = None,
                 republish_s: float = 10, max_age_s: float = 300, *,
                 keepalive: int = 30, reconnect_min_s: float = 1.0, reconnect_max_s: float = 60.0,
                 trust_retained: bool = False, client_id: Optional[str] = None,
                 probe_max_age: Optional[dict] = None, roles: Optional[dict] = None) -> None:
        super().__init__()
        if not host:
            raise ValueError("MQTT host is required")
        self.host, self.port = host, int(port)
        self._username, self._password = username or None, password or None
        self.mapping = parse_mapping(mapping, "topic")
        self.republish_s = max(0.05, float(republish_s))
        self.max_age_s = float(max_age_s)
        self.keepalive = int(keepalive)
        self.reconnect_min_s = float(reconnect_min_s)
        self.reconnect_max_s = float(reconnect_max_s)
        self.trust_retained = trust_retained
        self.client_id = client_id or _client_id()

        self._filters = sorted({m.source for m in self.mapping})
        self._cache = LatestCache(self.max_age_s, self.republish_s, probe_max_age, roles)
        self._publish: Optional[Publish] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._client: Optional[paho.Client] = None
        self._tasks: list[asyncio.Task] = []
        self._queue: asyncio.Queue[list[Reading]] = asyncio.Queue()
        self._healthy = False
        self._status.extra = {"connects": 0, "probes": {}}

    @property
    def healthy(self) -> bool:
        return self._healthy

    # -- lifecycle -------------------------------------------------------------------------

    async def start(self, publish: Publish) -> None:
        if self._client is not None:
            return
        self._publish = publish
        self._loop = asyncio.get_running_loop()
        self._healthy = False
        self._set("connecting", f"Connecting to MQTT broker {self.host}:{self.port}")
        client = paho.Client(CallbackAPIVersion.VERSION2, client_id=self.client_id,
                             protocol=paho.MQTTv311, clean_session=True)
        if self._username:
            client.username_pw_set(self._username, self._password)
        client.reconnect_delay_set(self.reconnect_min_s, self.reconnect_max_s)  # type: ignore[arg-type]
        client.on_connect = self._cb_connect
        client.on_connect_fail = self._cb_connect_fail
        client.on_disconnect = self._cb_disconnect
        client.on_message = self._cb_message
        self._client = client
        # connect_async + loop_start: the paho thread does the (re)connecting,
        # including retrying a broker that is down at start.
        client.connect_async(self.host, self.port, keepalive=self.keepalive)
        client.loop_start()
        self._queue = asyncio.Queue()
        self._tasks = [asyncio.create_task(self._republish_loop(), name="mqtt-republish"),
                       asyncio.create_task(self._emit_loop(), name="mqtt-emit")]

    async def stop(self) -> None:
        tasks, self._tasks = self._tasks, []
        client, self._client = self._client, None
        for t in tasks:
            t.cancel()
        for t in tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await t
        self._healthy = False
        if client is not None:
            client.on_connect = client.on_disconnect = client.on_message = None
            client.on_connect_fail = None

            def shutdown() -> None:
                with contextlib.suppress(Exception):
                    client.disconnect()
                client.loop_stop()

            await asyncio.to_thread(shutdown)
        if tasks or client is not None or self._status.state != "stopped":
            self._set("stopped", "Stopped")

    # -- paho callbacks (paho thread) -> event loop -----------------------------------------

    def _post(self, fn: Callable[..., None], *args: Any) -> None:
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        with contextlib.suppress(RuntimeError):   # loop shutting down
            loop.call_soon_threadsafe(fn, *args)

    def _cb_connect(self, client: paho.Client, userdata: Any, flags: Any, reason_code: Any,
                    properties: Any) -> None:
        if not reason_code.is_failure and self._filters:
            # Subscribing from the paho thread is the documented pattern; it
            # also re-subscribes after every reconnect (clean session).
            client.subscribe([(f, 0) for f in self._filters])
        self._post(self._on_connect, bool(reason_code.is_failure), str(reason_code))

    def _cb_connect_fail(self, client: paho.Client, userdata: Any) -> None:
        self._post(self._on_connect_fail)

    def _cb_disconnect(self, client: paho.Client, userdata: Any, flags: Any, reason_code: Any,
                       properties: Any) -> None:
        self._post(self._on_disconnect, str(reason_code))

    def _cb_message(self, client: paho.Client, userdata: Any, msg: paho.MQTTMessage) -> None:
        self._post(self._on_message, msg.topic, bytes(msg.payload), bool(msg.retain), time.time())

    # -- event-loop handlers -----------------------------------------------------------------

    def _on_connect(self, failed: bool, reason: str) -> None:
        if failed:
            self._healthy = False
            self._set("error", f"MQTT broker refused the connection: {reason}")
            return
        self._healthy = True
        self._status.extra["connects"] += 1
        self._set("ok", f"Connected to {self.host}:{self.port}")

    def _on_connect_fail(self) -> None:
        self._healthy = False
        self._set("error", f"Cannot connect to MQTT broker {self.host}:{self.port}; retrying")

    def _on_disconnect(self, reason: str) -> None:
        was_healthy, self._healthy = self._healthy, False
        if self._client is None:
            return
        if was_healthy or self._status.state != "error":
            self._set("connecting", f"Lost connection to MQTT broker ({reason}); reconnecting")

    def _on_message(self, topic: str, payload: bytes, retain: bool, recv_ts: float) -> None:
        if self._client is None:
            return
        if retain and not self.trust_retained:
            log.debug("ignoring retained message on %s", topic)
            return
        now = self.now()
        out: list[Reading] = []
        for m in self.mapping:
            if paho.topic_matches_sub(m.source, topic):
                temp, quality, detail = extract_value(payload, m)
                reading, _ = self._cache.update(m.probe, temp, quality, recv_ts, now, detail)
                out.append(reading)
        if out:
            self._status.extra["probes"] = self._cache.snapshot(now)
            self._queue.put_nowait(out)

    async def _emit_loop(self) -> None:
        """Publish message-driven readings in arrival order."""
        while True:
            readings = await self._queue.get()
            await self._emit(readings)

    async def _republish_loop(self) -> None:
        tick = republish_tick(self.republish_s)
        while True:
            await asyncio.sleep(tick)
            if self._healthy:
                due = self._cache.due(self.now())
                if due:
                    await self._emit(due, mark=False)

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
        except Exception:
            log.exception("publish callback failed")


async def test_connection(host: str, port: int = 1883, username: Optional[str] = None,
                          password: Optional[str] = None, timeout: float = 5.0) -> dict:
    """Try to connect to an MQTT broker. Returns ``{"ok": bool, "message": str}``; never raises."""

    def probe() -> dict:
        result: dict[str, Any] = {}
        done = threading.Event()

        def on_connect(client: paho.Client, userdata: Any, flags: Any, rc: Any, props: Any) -> None:
            result["rc"] = rc
            done.set()

        client = paho.Client(CallbackAPIVersion.VERSION2, client_id=_client_id(),
                             protocol=paho.MQTTv311)
        client.connect_timeout = timeout
        if username:
            client.username_pw_set(username, password or None)
        client.on_connect = on_connect
        try:
            client.connect(host, int(port), keepalive=max(5, int(timeout) + 1))
        except (OSError, ValueError) as exc:
            return {"ok": False, "message": f"Cannot connect to {host}:{port}: {exc}"}
        try:
            deadline = time.monotonic() + timeout
            while not done.is_set() and time.monotonic() < deadline:
                client.loop(timeout=0.05)
        finally:
            with contextlib.suppress(Exception):
                client.disconnect()
                client.loop(timeout=0.01)   # flush DISCONNECT and close the socket
        if not done.is_set():
            return {"ok": False, "message": f"No answer from {host}:{port} within {timeout:g} s"}
        rc = result["rc"]
        if rc.is_failure:
            return {"ok": False, "message": f"Broker refused the connection: {rc}"}
        return {"ok": True, "message": f"Connected to MQTT broker {host}:{port}"}

    return await asyncio.to_thread(probe)


test_connection.__test__ = False  # type: ignore[attr-defined]  # not a pytest test
