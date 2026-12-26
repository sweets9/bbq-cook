"""The real add-on image (bbq_cook/Dockerfile) under docker stop / docker kill mid-cook.

Runs the container like the Supervisor does (SUPERVISOR_TOKEN, /data volume with
options.json, init: true -> --init), but with host networking so it can reach the mock
Supervisor and a real Mosquitto on 127.0.0.1. Skipped without Docker or if port 8099 is busy.
"""
from __future__ import annotations

import json
import socket
import subprocess
import time
import uuid
from pathlib import Path

import httpx
import pytest

from tests.addon_harness import Mosquitto, MqttSpy, docker_ok, wait
from tests.mock_ha import MockSupervisor

ROOT = Path(__file__).resolve().parent.parent
IMAGE = "local/bbq_cook:test"
URL = "http://127.0.0.1:8099"


def _port_free(p: int) -> bool:
    with socket.socket() as s:
        return s.connect_ex(("127.0.0.1", p)) != 0


pytestmark = [pytest.mark.skipif(not docker_ok() or not _port_free(8099), reason="needs Docker and port 8099"),
              pytest.mark.container]


def sh(*args: str, timeout: float = 600) -> subprocess.CompletedProcess:
    return subprocess.run(list(args), capture_output=True, text=True, timeout=timeout)


@pytest.fixture(scope="module")
def image():
    r = sh("docker", "build", "-q", "-t", IMAGE, str(ROOT / "bbq_cook"))
    assert r.returncode == 0, r.stderr
    return IMAGE


@pytest.fixture(scope="module")
def broker():
    b = Mosquitto().start()
    yield b
    b.stop()


@pytest.fixture
def stack(image, broker, tmp_path):
    sup = MockSupervisor(mqtt={"host": "127.0.0.1", "port": broker.port, "username": broker.username,
                               "password": broker.password}).start()
    data = tmp_path / "data"
    data.mkdir()
    (data / "options.json").write_text(json.dumps({"log_level": "info", "units": "C", "notify_services": [],
                                                   "smoothing": "normal", "mqtt_discovery": True}))
    name = f"bbq-addon-test-{uuid.uuid4().hex[:6]}"
    r = sh("docker", "run", "-d", "--name", name, "--init", "--network", "host", "-v", f"{data}:/data",
           "-e", f"SUPERVISOR_TOKEN={sup.token}", "-e", f"BBQ_SUPERVISOR_URL={sup.url}",
           "-e", "TZ=Australia/Adelaide", image)
    assert r.returncode == 0, r.stderr
    try:
        wait(lambda: httpx.get(URL + "/healthz", timeout=2).status_code == 200, 60, msg="container up")
        yield name, sup, data
    finally:
        print(sh("docker", "logs", "--tail", "40", name).stdout)
        sh("docker", "rm", "-f", name)
        sh("docker", "run", "--rm", "-v", f"{data}:/data", image, "sh", "-c", "chmod -R a+rwX /data")
        sup.stop()


def api(method: str, path: str, body: dict | None = None):
    r = httpx.request(method, URL + path, json=body, timeout=15)
    r.raise_for_status()
    return r.json()


def _start_cook() -> tuple[int, dict]:
    cid = api("POST", "/api/cooks", {"profile_id": "brisket_low_slow", "source": "sim",
                                     "sim": {"speed": 60, "seed": 5}})["id"]
    api("POST", "/api/action", {"kind": "goto", "data": {"step": "light"}})
    api("POST", "/api/action", {"kind": "advice_done", "data": {}})
    time.sleep(6)                                  # a few simulated minutes
    return cid, api("GET", "/api/state")


def _resumed(cid: int, before: dict, max_lost_s: float = 5) -> dict:
    wait(lambda: httpx.get(URL + "/healthz", timeout=2).status_code == 200, 60, msg="back up")
    st = api("GET", "/api/state")
    assert st["active"] and st["cook"]["id"] == cid
    assert st["step"]["id"] == before["step"]["id"]
    assert st["vents"]["bottom_mm"] == before["vents"]["bottom_mm"]
    assert st["vents"]["top_pct"] == before["vents"]["top_pct"]
    # sim clock continues from the saved state (SIGTERM: saved at exit; SIGKILL: the last
    # periodic save, at most ~2 s of wall time = 120 s of sim time at x60)
    assert st["now"] >= before["now"] - max_lost_s, (before["now"], st["now"])
    assert len(api("GET", f"/api/cooks/{cid}/events?kinds=resume")) >= 1
    return st


def test_container_sigterm_and_kill_resume(stack, broker):
    name, sup, data = stack
    i = api("GET", "/api/integrations")
    assert i["addon"] and i["ha"]["via_supervisor"]
    wait(lambda: api("GET", "/api/integrations")["mqtt"]["discovery"]["state"] == "ok", 20, msg="mqtt in container")
    spy = MqttSpy(broker)
    try:
        cid, before = _start_cook()
        # --- docker stop = SIGTERM (what the Supervisor does), must exit well inside the 20 s timeout
        t0 = time.time()
        r = sh("docker", "stop", "-t", "20", name)
        dt = time.time() - t0
        assert r.returncode == 0 and dt < 10, f"docker stop took {dt:.1f} s"
        exit_code = sh("docker", "inspect", "-f", "{{.State.ExitCode}}", name).stdout.strip()
        assert exit_code in ("0", "143"), exit_code
        wait(lambda: spy.last("bbq_cook/availability") == "offline", 10, msg="offline published on stop")
        sh("docker", "start", name)
        before2 = _resumed(cid, before)
        logs = sh("docker", "logs", name).stdout + sh("docker", "logs", name).stderr
        assert "Application shutdown complete" in logs
        # --- docker kill = SIGKILL, no chance to save: resumes from the last save (<= 2 s old)
        time.sleep(4)
        before3 = api("GET", "/api/state")
        sh("docker", "kill", name)
        sh("docker", "start", name)
        _resumed(cid, before3, max_lost_s=3 * 60)
        assert (data / "bbq.db").exists()
        print(f"docker stop took {dt:.2f} s; resumed twice at step {before2['step']['id']}")
        api("POST", "/api/action", {"kind": "abort"})
    finally:
        spy.close()


def test_container_healthcheck_and_backup_snapshot(stack):
    name, _, data = stack
    wait(lambda: sh("docker", "inspect", "-f", "{{.State.Health.Status}}", name).stdout.strip() == "healthy",
         90, 2, msg="Docker HEALTHCHECK healthy")
    r = sh("docker", "exec", name, "python3", "-m", "bbq.backup")
    assert r.returncode == 0 and "snapshot written" in r.stdout, r.stdout + r.stderr
    assert (data / "bbq.db.snapshot").exists()
