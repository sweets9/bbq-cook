"""A small but real mock Home Assistant for adapter tests.

Runs a Starlette app under uvicorn in a background thread (own event loop) on
127.0.0.1 and a random free port. Implements:

* ``GET /api/``                         -> ``{"message": "API running."}``
* ``GET /api/states``                   -> all entity states
* ``GET /api/states/{entity_id}``       -> one state, 404 if unknown
* ``POST /api/services/notify/{svc}``   -> records the call
* ``/api/websocket``                    -> auth handshake, subscribe_events,
  ping/pong, pushes ``state_changed`` events

Test controls are synchronous and thread-safe: ``set_state``, ``push_event``,
``reject_tokens``, ``refuse_ws``, ``fail_rest``, ``drop_ws``. Counters:
``ws_connects``, ``auth_attempts``, ``rest_requests``, ``notify_calls``.

Also contains ``ServerThread`` (run any ASGI app on a random port), ``Collector``
(a publish callback that records readings) and ``wait_until`` (async polling).
"""
from __future__ import annotations

import asyncio
import json
import socket
import threading
import time
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Optional

import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route, WebSocketRoute
from starlette.websockets import WebSocket, WebSocketDisconnect

GOOD_TOKEN = "good-token"


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat()


async def wait_until(pred: Callable[[], Any], timeout: float = 5.0, interval: float = 0.01,
                     msg: str = "condition") -> Any:
    """Poll ``pred`` until truthy; return its value or raise AssertionError."""
    deadline = time.monotonic() + timeout
    while True:
        val = pred()
        if val:
            return val
        if time.monotonic() > deadline:
            raise AssertionError(f"timed out after {timeout} s waiting for {msg}")
        await asyncio.sleep(interval)


class Collector:
    """A ``publish`` callback that records every reading."""

    def __init__(self) -> None:
        self.readings: list = []

    async def __call__(self, readings: list) -> None:
        self.readings.extend(readings)

    def for_probe(self, probe: str) -> list:
        return [r for r in self.readings if r.probe == probe]

    def latest(self, probe: str):
        rs = self.for_probe(probe)
        return rs[-1] if rs else None

    def count(self, probe: Optional[str] = None) -> int:
        return len(self.readings) if probe is None else len(self.for_probe(probe))


class ServerThread:
    """Run an ASGI app with uvicorn in a daemon thread on 127.0.0.1:<random port>."""

    def __init__(self, app: Any) -> None:
        self.app = app
        self.port = 0
        self.loop: Optional[asyncio.AbstractEventLoop] = None
        self._server: Optional[uvicorn.Server] = None
        self._thread: Optional[threading.Thread] = None

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def start(self) -> "ServerThread":
        sock = socket.socket()
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("127.0.0.1", 0))
        self.port = sock.getsockname()[1]
        config = uvicorn.Config(self.app, log_level="error", lifespan="off",
                                ws_ping_interval=None, timeout_graceful_shutdown=1)
        self._server = uvicorn.Server(config)

        def run() -> None:
            self.loop = asyncio.new_event_loop()
            asyncio.set_event_loop(self.loop)
            try:
                self.loop.run_until_complete(self._server.serve(sockets=[sock]))
            finally:
                self.loop.close()

        self._thread = threading.Thread(target=run, name=f"asgi-{self.port}", daemon=True)
        self._thread.start()
        deadline = time.monotonic() + 5
        while not self._server.started:
            if time.monotonic() > deadline or not self._thread.is_alive():
                raise RuntimeError("mock server did not start")
            time.sleep(0.005)
        return self

    def call(self, coro: Awaitable[Any], timeout: float = 5.0) -> Any:
        """Run a coroutine on the server's loop and wait for its result."""
        assert self.loop is not None
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(timeout)

    def stop(self) -> None:
        if self._server is not None:
            self._server.should_exit = True
        if self._thread is not None:
            self._thread.join(5)


class MockHA:
    """Mock Home Assistant. Use ``with MockHA() as ha:`` or start()/stop()."""

    def __init__(self, token: str = GOOD_TOKEN, prefix: str = "", ws_path: str = "/api/websocket",
                 extra_routes: Optional[list] = None) -> None:
        self.token = token
        self.reject_tokens = False     # every token is rejected (401 / auth_invalid)
        self.refuse_ws = False         # close websocket before accepting
        self.fail_rest: Optional[int] = None   # status code for every REST call (e.g. 500)
        self.ws_connects = 0
        self.auth_attempts = 0
        self.rest_requests: list[str] = []
        self.notify_calls: list[dict] = []
        self.service_calls: list[dict] = []          # every POST /api/services/<domain>/<service>
        self.fail_services: set[str] = set()         # "notify.mobile_app_x" -> HTTP 500
        self.services: dict[str, dict] = {"notify": {"persistent_notification": {}, "send_message": {}},
                                          "persistent_notification": {"create": {}, "dismiss": {}}}
        self.registry: list[dict] = []               # entity registry entries (entity_id, platform)
        self.ws_commands: list[dict] = []
        self._states: dict[str, dict] = {}
        self._lock = threading.Lock()
        self._subs: dict[WebSocket, list[tuple[int, Optional[str]]]] = {}   # server-loop only
        self._srv = ServerThread(Starlette(routes=[
            Route(f"{prefix}/api/", self._api_root),
            Route(f"{prefix}/api/states", self._api_states),
            Route(f"{prefix}/api/states/{{entity_id}}", self._api_state),
            Route(f"{prefix}/api/services", self._api_services),
            Route(f"{prefix}/api/services/{{domain}}/{{svc}}", self._api_service, methods=["POST"]),
            WebSocketRoute(f"{prefix}{ws_path}", self._ws),
            *(extra_routes or []),
        ]))

    # -- lifecycle ------------------------------------------------------------------

    @property
    def url(self) -> str:
        return self._srv.url

    @property
    def port(self) -> int:
        return self._srv.port

    def start(self) -> "MockHA":
        self._srv.start()
        return self

    def stop(self) -> None:
        try:
            self.drop_ws()
        except Exception:
            pass
        self._srv.stop()

    def __enter__(self) -> "MockHA":
        return self.start()

    def __exit__(self, *exc: Any) -> None:
        self.stop()

    # -- controls -------------------------------------------------------------------

    def set_state(self, entity_id: str, state: Any, attributes: Optional[dict] = None, *,
                  last_updated: Optional[float] = None, push: bool = True) -> dict:
        """Create/update an entity; push a state_changed event unless push=False."""
        ts = time.time() if last_updated is None else last_updated
        with self._lock:
            old = self._states.get(entity_id)
            new = {"entity_id": entity_id, "state": str(state),
                   "attributes": dict(attributes or {}),
                   "last_changed": iso(ts), "last_reported": iso(ts), "last_updated": iso(ts),
                   "context": {"id": "01MOCK", "parent_id": None, "user_id": None}}
            self._states[entity_id] = new
        if push:
            self._push(entity_id, old, new)
        return new

    def remove_entity(self, entity_id: str, push: bool = True) -> None:
        with self._lock:
            old = self._states.pop(entity_id, None)
        if push:
            self._push(entity_id, old, None)

    def push_event(self, entity_id: str) -> None:
        """Push the current state of ``entity_id`` as a state_changed event."""
        with self._lock:
            st = self._states.get(entity_id)
        self._push(entity_id, st, st)

    def add_notify_service(self, name: str) -> None:
        self.services.setdefault("notify", {})[name] = {"name": name, "description": "Send a notification"}

    def fire_event(self, event_type: str, data: dict) -> int:
        """Fire an HA event to every websocket subscribed to it; returns how many got it."""
        return self._srv.call(self._fire(event_type, data))

    async def _fire(self, event_type: str, data: dict) -> int:
        n = 0
        for ws, subs in list(self._subs.items()):
            for sid, et in subs:
                if et not in (None, event_type):
                    continue
                msg = {"id": sid, "type": "event", "event": {"event_type": event_type, "origin": "REMOTE",
                                                             "time_fired": iso(time.time()), "data": data}}
                try:
                    await ws.send_text(json.dumps(msg))
                    n += 1
                except Exception:
                    self._subs.pop(ws, None)
        return n

    def drop_ws(self) -> None:
        """Close every websocket connection (like an HA restart)."""
        self._srv.call(self._drop_all())

    @property
    def subscriber_count(self) -> int:
        return sum(len(v) for v in list(self._subs.values()))

    # -- internals --------------------------------------------------------------------

    def _push(self, entity_id: str, old: Optional[dict], new: Optional[dict]) -> None:
        self._srv.call(self._broadcast(entity_id, old, new))

    async def _broadcast(self, entity_id: str, old: Optional[dict], new: Optional[dict]) -> None:
        for ws, subs in list(self._subs.items()):
            for sid, et in subs:
                if et not in (None, "state_changed"):
                    continue
                msg = {"id": sid, "type": "event", "event": {
                    "event_type": "state_changed", "origin": "LOCAL", "time_fired": iso(time.time()),
                    "data": {"entity_id": entity_id, "old_state": old, "new_state": new}}}
                try:
                    await ws.send_text(json.dumps(msg))
                except Exception:
                    self._subs.pop(ws, None)

    async def _drop_all(self) -> None:
        conns = list(self._subs)
        self._subs.clear()
        for ws in conns:
            try:
                await ws.close(code=1012)
            except Exception:
                pass

    def _authorized(self, request: Request) -> bool:
        return (not self.reject_tokens
                and request.headers.get("authorization") == f"Bearer {self.token}")

    def _gate(self, request: Request) -> Optional[JSONResponse]:
        self.rest_requests.append(request.url.path)
        if self.fail_rest:
            return JSONResponse({"message": "boom"}, status_code=self.fail_rest)
        if not self._authorized(request):
            return JSONResponse({"message": "401: Unauthorized"}, status_code=401)
        return None

    async def _api_root(self, request: Request) -> JSONResponse:
        return self._gate(request) or JSONResponse({"message": "API running."})

    async def _api_states(self, request: Request) -> JSONResponse:
        if (err := self._gate(request)) is not None:
            return err
        with self._lock:
            return JSONResponse(list(self._states.values()))

    async def _api_state(self, request: Request) -> JSONResponse:
        if (err := self._gate(request)) is not None:
            return err
        with self._lock:
            st = self._states.get(request.path_params["entity_id"])
        if st is None:
            return JSONResponse({"message": "Entity not found."}, status_code=404)
        return JSONResponse(st)

    async def _api_services(self, request: Request) -> JSONResponse:
        if (err := self._gate(request)) is not None:
            return err
        return JSONResponse([{"domain": d, "services": svcs} for d, svcs in self.services.items()])

    async def _api_service(self, request: Request) -> JSONResponse:
        if (err := self._gate(request)) is not None:
            return err
        body = await request.json()
        domain, svc = request.path_params["domain"], request.path_params["svc"]
        self.service_calls.append({"domain": domain, "service": svc, "body": body})
        if f"{domain}.{svc}" in self.fail_services:
            return JSONResponse({"message": "Service call failed"}, status_code=500)
        if domain == "notify":
            self.notify_calls.append({"service": svc, "body": body})
        return JSONResponse([])

    async def _ws(self, ws: WebSocket) -> None:
        self.ws_connects += 1
        if self.refuse_ws:
            await ws.close(code=1013)
            return
        await ws.accept()
        try:
            await ws.send_text(json.dumps({"type": "auth_required", "ha_version": "2026.12.0"}))
            auth = json.loads(await ws.receive_text())
            self.auth_attempts += 1
            if (auth.get("type") != "auth" or self.reject_tokens
                    or auth.get("access_token") != self.token):
                await ws.send_text(json.dumps({"type": "auth_invalid", "message": "Invalid access token"}))
                await ws.close()
                return
            await ws.send_text(json.dumps({"type": "auth_ok", "ha_version": "2026.12.0"}))
            while True:
                msg = json.loads(await ws.receive_text())
                mid, mtype = msg.get("id"), msg.get("type")
                self.ws_commands.append(msg)
                if mtype == "subscribe_events":
                    self._subs.setdefault(ws, []).append((mid, msg.get("event_type")))
                    await ws.send_text(json.dumps({"id": mid, "type": "result", "success": True,
                                                   "result": None}))
                elif mtype == "config/entity_registry/list":
                    await ws.send_text(json.dumps({"id": mid, "type": "result", "success": True,
                                                   "result": self.registry}))
                elif mtype == "ping":
                    await ws.send_text(json.dumps({"id": mid, "type": "pong"}))
                else:
                    await ws.send_text(json.dumps({"id": mid, "type": "result", "success": False,
                                                   "error": {"code": "unknown_command",
                                                             "message": "Unknown command."}}))
        except (WebSocketDisconnect, RuntimeError):
            pass
        finally:
            self._subs.pop(ws, None)


class MockSupervisor(MockHA):
    """Mock of the parts of the HA Supervisor an add-on talks to (``http://supervisor``).

    * ``/core/api/...`` and ``/core/websocket``: the Home Assistant Core proxy (same API
      as MockHA, authenticated with the add-on's ``SUPERVISOR_TOKEN``)
    * ``GET /addons/self/info``: slug and ingress details
    * ``GET /services/mqtt``: Mosquitto credentials (set ``mqtt`` to a dict, or None for
      "no broker"; the real Supervisor then answers 400 "No provider")
    """

    def __init__(self, token: str = "supervisor-token", slug: str = "local_bbq_cook",
                 mqtt: Optional[dict] = None) -> None:
        self.slug = slug
        self.mqtt = mqtt
        self.supervisor_requests: list[str] = []
        super().__init__(token=token, prefix="/core", ws_path="/websocket", extra_routes=[
            Route("/addons/self/info", self._self_info),
            Route("/services/mqtt", self._svc_mqtt),
        ])

    async def _self_info(self, request: Request) -> JSONResponse:
        self.supervisor_requests.append(request.url.path)
        if request.headers.get("authorization") != f"Bearer {self.token}":
            return JSONResponse({"result": "error", "message": "Unauthorized"}, status_code=401)
        return JSONResponse({"result": "ok", "data": {
            "name": "BBQ Cook", "slug": self.slug, "version": "0.2.0", "ingress": True,
            "ingress_entry": f"/api/hassio_ingress/{self.slug}-token", "ingress_url": f"/api/hassio_ingress/{self.slug}-token/",
            "ingress_port": 8099, "ingress_panel": True, "state": "started"}})

    async def _svc_mqtt(self, request: Request) -> JSONResponse:
        self.supervisor_requests.append(request.url.path)
        if request.headers.get("authorization") != f"Bearer {self.token}":
            return JSONResponse({"result": "error", "message": "Unauthorized"}, status_code=401)
        if not self.mqtt:
            return JSONResponse({"result": "error", "message": "No mqtt service provider", "data": {}},
                                status_code=400)
        return JSONResponse({"result": "ok", "data": {"addon": "core_mosquitto", "ssl": False,
                                                      "protocol": "3.1.1", **self.mqtt}})
