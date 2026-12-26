"""Shared fixtures for the Playwright end-to-end tests.

The real server runs as a subprocess (``python -m bbq``) against a throw-away
data directory, and every test gets a fresh phone-sized browser context
(390x844, DPR 2, touch). Console errors and uncaught page errors fail the test.

Run:  .venv/bin/python -m pytest tests/e2e -q -m e2e
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCREENS = ROOT / "test-results" / "screens"
PHONE = dict(viewport={"width": 390, "height": 844}, device_scale_factor=2, is_mobile=True, has_touch=True,
             locale="en-AU", timezone_id="Australia/Adelaide")


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Api:
    """Tiny JSON client for the app's HTTP API (stdlib only)."""

    def __init__(self, base: str) -> None:
        self.base = base

    def req(self, method: str, path: str, body: dict | None = None, timeout: float = 10):
        data = None if body is None else json.dumps(body).encode()
        r = urllib.request.Request(self.base + path, data=data, method=method,
                                   headers={"Content-Type": "application/json"} if data else {})
        with urllib.request.urlopen(r, timeout=timeout) as resp:
            raw = resp.read()
            return json.loads(raw) if raw else None

    def get(self, path: str):
        return self.req("GET", path)

    def post(self, path: str, body: dict | None = None):
        return self.req("POST", path, body or {})

    def state(self) -> dict:
        return self.get("/api/state")

    def abort_active(self) -> None:
        try:
            if self.state().get("active"):
                self.post("/api/action", {"kind": "abort"})
        except urllib.error.URLError:
            pass


INGRESS = os.environ.get("BBQ_E2E_INGRESS") == "1"


def _start_app(data: Path, env: dict, port: int):
    log = open(data / "server.log", "wb")
    proc = subprocess.Popen([sys.executable, "-m", "bbq", "--host", "127.0.0.1", "--port", str(port),
                             "--data", str(data)], cwd=ROOT, stdout=log, stderr=subprocess.STDOUT, env=env)
    base = f"http://127.0.0.1:{port}"
    deadline = time.time() + 30
    while True:
        if proc.poll() is not None:
            log.close()
            raise RuntimeError(f"server exited early ({proc.returncode}):\n{(data / 'server.log').read_text()}")
        try:
            with urllib.request.urlopen(base + "/healthz", timeout=2) as r:
                if r.status == 200:
                    break
        except (urllib.error.URLError, ConnectionError, OSError):
            pass
        if time.time() > deadline:
            proc.kill()
            raise RuntimeError("server did not become healthy in 30 s")
        time.sleep(0.2)
    return proc, log, base


@pytest.fixture(scope="session")
def ingress_env(tmp_path_factory):
    """Ingress mode only: mock Supervisor (+ real Mosquitto when Docker is there) and the
    ingress proxy. None in the normal (standalone) mode."""
    if not INGRESS:
        yield None
        return
    from tests.addon_harness import Mosquitto, docker_ok
    from tests.mock_ha import MockSupervisor
    broker = Mosquitto().start() if docker_ok() else None
    sup = MockSupervisor(mqtt=None if broker is None else {"host": "127.0.0.1", "port": broker.port,
                                                            "username": broker.username,
                                                            "password": broker.password})
    sup.add_notify_service("mobile_app_my_phone")
    sup.start()
    yield {"supervisor": sup, "broker": broker}
    sup.stop()
    if broker:
        broker.stop()


@pytest.fixture(scope="session")
def server(tmp_path_factory, ingress_env):
    """Start the real app on a free port with an empty data dir; yield its base URL.

    With BBQ_E2E_INGRESS=1 the app runs as a Home Assistant add-on (SUPERVISOR_TOKEN, mock
    Supervisor, only 127.0.0.1 allowed) and the yielded base URL is the ingress proxy's
    random prefix, e.g. http://127.0.0.1:PORT/api/hassio_ingress/<random token>; the
    browser and the API client never talk to the app directly."""
    data = tmp_path_factory.mktemp("bbq-e2e-data")
    port = _free_port()
    env = {**os.environ, "PYTHONUNBUFFERED": "1"}
    for k in ("SUPERVISOR_TOKEN", "HASSIO_TOKEN", "HA_URL", "HA_TOKEN", "BBQ_ALLOWED_IPS"):
        env.pop(k, None)
    proxy = None
    if ingress_env:
        sup = ingress_env["supervisor"]
        (data / "options.json").write_text(json.dumps({"notify_services": ["notify.mobile_app_my_phone"]}))
        env.update(SUPERVISOR_TOKEN=sup.token, BBQ_SUPERVISOR_URL=sup.url, BBQ_OPTIONS=str(data / "options.json"),
                   BBQ_ALLOWED_IPS="127.0.0.1")
    proc, log, base = _start_app(data, env, port)
    if ingress_env:
        from tests.ingress_proxy import IngressProxy
        proxy = IngressProxy(base).start()
        ingress_env["proxy"] = proxy
        base = proxy.origin + proxy.prefix
    yield base
    proc.terminate()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
    log.close()
    if proxy:
        proxy.stop()


@pytest.fixture()
def api(server) -> Api:
    """API client; aborts any cook a test left running."""
    a = Api(server)
    a.abort_active()
    yield a
    a.abort_active()


@pytest.fixture(scope="session")
def browser_instance():
    from playwright.sync_api import sync_playwright
    with sync_playwright() as pw:
        b = pw.chromium.launch()
        yield b
        b.close()


def _attach_error_collector(page, errors: list[str]) -> None:
    def on_console(msg):
        if msg.type == "error":
            errors.append(f"console.error: {msg.text} @ {msg.location}")

    page.on("console", on_console)
    page.on("pageerror", lambda exc: errors.append(f"pageerror: {exc}"))


@pytest.fixture()
def make_page(browser_instance, server, api):
    """Factory for phone pages: make_page(color_scheme="dark"). Fails the test on JS errors."""
    contexts, errors, outside = [], [], []

    def make(**over):
        ctx = browser_instance.new_context(base_url=server, **{**PHONE, **over})
        ctx.set_default_timeout(15_000)
        contexts.append(ctx)
        p = ctx.new_page()
        _attach_error_collector(p, errors)
        if INGRESS:
            # tests say page.goto("/#/history"); behind ingress "/" is the ingress prefix
            prefix = server[len(server.split("/api/hassio_ingress/")[0]):]
            orig = p.goto
            p.goto = lambda url, **kw: orig(prefix + url if url.startswith("/") else url, **kw)
            off = []
            p.on("request", lambda r: off.append(r.url) if r.url.startswith("http") and
                 not r.url.startswith(server + "/") and r.url != server else None)
            outside.append(off)
        return p

    yield make
    for c in contexts:
        try:
            c.close()
        except Exception:
            pass
    assert not errors, "browser console/page errors:\n" + "\n".join(errors)
    stray = [u for lst in outside for u in lst]
    assert not stray, "requests outside the ingress prefix:\n" + "\n".join(stray)


@pytest.fixture()
def page(make_page):
    return make_page()


@pytest.fixture(scope="session")
def screens() -> Path:
    d = SCREENS / "ingress" if INGRESS else SCREENS
    d.mkdir(parents=True, exist_ok=True)
    return d
