"""Restart/crash resume and soak tests (real server subprocesses).

* test_restart_resumes_in_process: graceful shutdown mid-cook, new app on the same DB.
* test_crash_kill9_resumes: SIGKILL the server mid-cook; it must come back with the cook intact.
* test_soak_14h_fast: a 14 h simulated brisket at x3600 with an autopilot owner; RSS and
  CPU are sampled; memory must not keep growing.
* test_soak_realtime (marked slow): the same at x1 for SOAK_MINUTES (default 30) minutes.
"""
import os
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx
import psutil
import pytest

ROOT = Path(__file__).resolve().parent.parent


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


class Server:
    def __init__(self, data_dir: Path, port: int | None = None):
        self.data_dir, self.port = data_dir, port or free_port()
        self.proc = None

    @property
    def url(self):
        return f"http://127.0.0.1:{self.port}"

    def start(self):
        log = open(self.data_dir.parent / f"server-{self.port}.log", "a")
        self.proc = subprocess.Popen([sys.executable, "-m", "bbq", "--host", "127.0.0.1", "--port", str(self.port),
                                      "--data", str(self.data_dir)], cwd=ROOT, stdout=log, stderr=subprocess.STDOUT)
        end = time.time() + 20
        while time.time() < end:
            try:
                if httpx.get(self.url + "/healthz", timeout=1).status_code == 200:
                    return self
            except httpx.HTTPError:
                pass
            time.sleep(0.1)
        raise RuntimeError("server did not start")

    def kill9(self):
        self.proc.send_signal(signal.SIGKILL)
        self.proc.wait(10)

    def stop(self):
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(10)
            except subprocess.TimeoutExpired:
                self.proc.kill()


def get(srv, path):
    r = httpx.get(srv.url + path, timeout=10)
    r.raise_for_status()
    return r.json()


def post(srv, path, body=None):
    r = httpx.post(srv.url + path, json=body or {}, timeout=10)
    r.raise_for_status()
    return r.json()


def autopilot(srv, state):
    """One tick of an owner who does what the app says."""
    a = state.get("advice") or {}
    step = state["step"]["id"]
    if a.get("action") in ("set_vent", "shutdown"):
        d = {"advised": True, "advice_key": a["key"]}
        if a["vent"] == "both":
            d.update(bottom_mm=a["to_bottom"], top_pct=a["to_top"])
        elif a["vent"] == "bottom":
            d["bottom_mm"] = a["to_value"]
        else:
            d["top_pct"] = a["to_value"]
        post(srv, "/api/action", {"kind": "vents", "data": d})
    elif a.get("action") == "add_fuel":
        post(srv, "/api/action", {"kind": "add_fuel", "data": {"kg": 2}})
    elif a.get("rule") == "R7.ash":
        post(srv, "/api/action", {"kind": "ash_poked"})
    if step in ("prep", "meat_on"):
        post(srv, "/api/action", {"kind": "next"})
    if state.get("wrap_prompt"):
        post(srv, "/api/action", {"kind": "wrap"})
    for al in state.get("alarms", []):
        post(srv, "/api/action", {"kind": "ack", "data": {"key": al["key"]}})


def drive_until(srv, pred, timeout, tick=0.3):
    end = time.time() + timeout
    while time.time() < end:
        s = get(srv, "/api/state")
        if pred(s):
            return s
        autopilot(srv, s)
        time.sleep(tick)
    raise AssertionError("timeout driving the cook")


@pytest.fixture
def server(tmp_path):
    srvs = []

    def make(port=None):
        s = Server(tmp_path / "data", port).start()
        srvs.append(s)
        return s
    yield make
    for s in srvs:
        s.stop()


def snapshot(srv):
    s = get(srv, "/api/state")
    cid = s["cook"]["id"]
    alarms = [e for e in get(srv, f"/api/cooks/{cid}/events?kinds=alarm")]
    return s, cid, alarms


def test_crash_kill9_resumes(server):
    srv = server()
    post(srv, "/api/cooks", {"profile_id": "brisket_low_slow", "source": "sim", "sim": {"speed": 1200, "seed": 11}})
    s = drive_until(srv, lambda s: s["step"]["id"] == "cook" and s["times"]["meat_on_at"]
                    and s["now"] - s["times"]["meat_on_at"] > 1800, timeout=90)
    time.sleep(3)            # let a couple of periodic saves happen
    before, cid, alarms_before = snapshot(srv)
    n_before = httpx.get(srv.url + f"/api/cooks/{cid}/readings?max_points=0").json()["ts"]
    srv.kill9()
    srv2 = server(srv.port)
    after, cid2, alarms_after = snapshot(srv2)
    assert cid2 == cid and after["active"]
    assert after["step"]["id"] == before["step"]["id"] == "cook"
    assert after["vents"]["bottom_mm"] == before["vents"]["bottom_mm"]
    assert after["vents"]["top_pct"] == before["vents"]["top_pct"]
    assert after["times"] == before["times"]
    assert after["cook"]["source"] == "sim"
    # sim clock resumes from the saved point (at most a few seconds of sim time lost)
    assert after["now"] >= before["now"] - 2 * 1200
    # the chart history survived, and new readings keep arriving
    n_after = httpx.get(srv2.url + f"/api/cooks/{cid}/readings?max_points=0").json()["ts"]
    assert len(n_after) >= len(n_before) - 20
    time.sleep(2)
    n_later = httpx.get(srv2.url + f"/api/cooks/{cid}/readings?max_points=0").json()["ts"]
    assert len(n_later) > len(n_after)
    # signal buffers were rebuilt: the pit reading and its rate are available immediately
    assert after["pit"]["temp"] is not None
    # no milestone alarm fires twice because of the restart
    time.sleep(2)
    keys = [a["data"]["key"] for a in get(srv2, f"/api/cooks/{cid}/events?kinds=alarm")
            if a["data"]["reason"] in ("event", "new")]
    events_only = [k for k in keys if k in ("ready_for_meat", "time_to_start")]
    assert len(events_only) == len(set(events_only))
    assert any(e["kind"] == "resume" for e in get(srv2, f"/api/cooks/{cid}/events?kinds=resume"))


def test_restart_resumes_in_process(tmp_path):
    from fastapi.testclient import TestClient
    from bbq.app import create_app
    data = tmp_path / "d"
    with TestClient(create_app(str(data), tick_s=0.2)) as c:
        c.post("/api/cooks", json={"profile_id": "pork_ribs", "source": "sim", "sim": {"speed": 600, "seed": 3}})
        c.post("/api/action", json={"kind": "next"})
        c.post("/api/action", json={"kind": "vents", "data": {"bottom_mm": 100, "top_pct": 100}})
        c.post("/api/action", json={"kind": "note", "data": {"text": "before restart"}})
        time.sleep(2)
        before = c.get("/api/state").json()
    with TestClient(create_app(str(data), tick_s=0.2)) as c:
        after = c.get("/api/state").json()
        assert after["active"] and after["cook"]["id"] == before["cook"]["id"]
        assert after["step"]["id"] in ("light", "stabilise", "hold")
        assert after["times"]["lit_at"] == before["times"]["lit_at"]
        assert after["now"] >= before["now"]
        notes = c.get(f"/api/cooks/{after['cook']['id']}/events?kinds=note").json()
        assert notes[0]["data"]["text"] == "before restart"
        c.post("/api/action", json={"kind": "abort"})


def _soak(server, speed, sim_hours, wall_timeout, sample_s):
    srv = server()
    post(srv, "/api/cooks", {"profile_id": "brisket_low_slow", "source": "sim", "weight_kg": 5,
                             "sim": {"speed": speed, "seed": 21}})
    proc = psutil.Process(srv.proc.pid)
    proc.cpu_percent(None)
    samples = []
    t_start = None
    end = time.time() + wall_timeout
    last_sample = 0
    while time.time() < end:
        s = get(srv, "/api/state")
        if not s["active"]:
            break
        if t_start is None:
            t_start = s["now"]
        autopilot(srv, s)
        if time.time() - last_sample >= sample_s:
            last_sample = time.time()
            samples.append((s["now"] - t_start, proc.memory_info().rss / 1e6, proc.cpu_percent(None)))
        if s["now"] - t_start >= sim_hours * 3600:
            break
        time.sleep(0.3)
    final = get(srv, "/api/state")
    return srv, samples, final, t_start


def _assert_flat_memory(samples, label):
    n = len(samples)
    assert n >= 6, samples
    warm = samples[n // 3:]                     # ignore warm-up (imports, caches, first chart)
    first = sum(x[1] for x in warm[:3]) / 3
    last = sum(x[1] for x in warm[-3:]) / 3
    print(f"\n{label}: RSS {samples[0][1]:.0f} -> {first:.0f} -> {last:.0f} MB, "
          f"CPU avg {sum(x[2] for x in samples) / n:.1f}%, samples {n}")
    assert last - first < 25, (first, last)     # no meaningful growth after warm-up


def test_soak_14h_fast(server):
    srv, samples, final, t0 = _soak(server, speed=3600, sim_hours=14, wall_timeout=240, sample_s=2)
    assert final["now"] - t0 >= 14 * 3600 * 0.98 or not final["active"]
    _assert_flat_memory(samples, "14 h at x3600")
    cid = final["cook"]["id"]
    rd = get(srv, f"/api/cooks/{cid}/readings?max_points=0")
    assert (rd["ts"][-1] - rd["ts"][0]) / 3600 >= 13.5
    assert get(srv, "/healthz")["ok"]


@pytest.mark.slow
def test_soak_realtime(server):
    minutes = float(os.environ.get("SOAK_MINUTES", "30"))
    srv, samples, final, t0 = _soak(server, speed=1, sim_hours=minutes / 60, wall_timeout=minutes * 60 + 120,
                                    sample_s=30)
    _assert_flat_memory(samples, f"{minutes:g} min real time")
    cpu = [x[2] for x in samples[2:]]
    assert sum(cpu) / len(cpu) < 25, cpu       # idle-ish server: well under a quarter of a core
