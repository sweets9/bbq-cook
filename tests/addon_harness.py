"""Helpers to run the real app as a subprocess in "add-on mode" against the Supervisor mock,
plus a real Mosquitto broker in Docker for the MQTT discovery tests."""
from __future__ import annotations

import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Optional

import httpx

ROOT = Path(__file__).resolve().parent.parent


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def wait(pred: Callable[[], Any], timeout: float = 20.0, interval: float = 0.1, msg: str = "condition") -> Any:
    end = time.time() + timeout
    last = None
    while time.time() < end:
        try:
            last = pred()
            if last:
                return last
        except (AssertionError, httpx.HTTPError, KeyError, IndexError, TypeError):
            pass
        time.sleep(interval)
    raise AssertionError(f"timed out waiting for {msg} (last={last!r})")


class AppServer:
    """``python -m bbq`` in a subprocess. ``supervisor`` (a MockSupervisor) turns on add-on mode."""

    def __init__(self, data_dir: Path, supervisor: Any = None, options: Optional[dict] = None,
                 env: Optional[dict] = None, allowed_ips: Optional[str] = "127.0.0.1") -> None:
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.port = free_port()
        self.supervisor = supervisor
        self.options = options
        self.extra_env = env or {}
        self.allowed_ips = allowed_ips
        self.proc: Optional[subprocess.Popen] = None
        self.log_path = self.data_dir.parent / f"app-{self.port}.log"

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def env(self) -> dict:
        e = {k: v for k, v in os.environ.items() if k not in ("SUPERVISOR_TOKEN", "HASSIO_TOKEN", "HA_URL", "HA_TOKEN")}
        if self.supervisor is not None:
            e["SUPERVISOR_TOKEN"] = self.supervisor.token
            e["BBQ_SUPERVISOR_URL"] = self.supervisor.url
            opts = self.data_dir / "options.json"
            opts.write_text(json.dumps(self.options or {}))
            e["BBQ_OPTIONS"] = str(opts)
        e.pop("BBQ_ALLOWED_IPS", None)
        if self.allowed_ips is not None:
            e["BBQ_ALLOWED_IPS"] = self.allowed_ips
        e.update(self.extra_env)
        return e

    def start(self, expect_status: int = 200) -> "AppServer":
        log = open(self.log_path, "a")
        self.proc = subprocess.Popen([sys.executable, "-m", "bbq", "--host", "127.0.0.1", "--port", str(self.port),
                                      "--data", str(self.data_dir)], cwd=ROOT, env=self.env(), stdout=log,
                                     stderr=subprocess.STDOUT)
        wait(lambda: httpx.get(self.url + "/healthz", timeout=1).status_code == expect_status, timeout=30,
             msg="app start")
        return self

    def stop(self, sig: int = signal.SIGTERM, timeout: float = 15) -> float:
        """Stop the server; returns how long it took."""
        if not self.proc or self.proc.poll() is not None:
            return 0.0
        t0 = time.time()
        self.proc.send_signal(sig)
        try:
            self.proc.wait(timeout)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait(5)
            raise AssertionError("server did not stop on SIGTERM")
        return time.time() - t0

    def log(self) -> str:
        return self.log_path.read_text() if self.log_path.exists() else ""

    def get(self, path: str, **kw) -> Any:
        r = httpx.get(self.url + path, timeout=15, **kw)
        r.raise_for_status()
        return r.json()

    def post(self, path: str, body: Optional[dict] = None, **kw) -> Any:
        r = httpx.post(self.url + path, json=body or {}, timeout=15, **kw)
        r.raise_for_status()
        return r.json()

    def put(self, path: str, body: dict) -> Any:
        r = httpx.put(self.url + path, json=body, timeout=15)
        r.raise_for_status()
        return r.json()


# ------------------------------------------------------------------ real Mosquitto in Docker

def docker_ok() -> bool:
    if not shutil.which("docker"):
        return False
    try:
        return subprocess.run(["docker", "info"], capture_output=True, timeout=20).returncode == 0
    except Exception:
        return False


class Mosquitto:
    """eclipse-mosquitto 2 with a username/password (like the HA Mosquitto app)."""

    IMAGE = "eclipse-mosquitto:2"

    def __init__(self, username: str = "addons", password: str = "s3cret-test-only") -> None:
        self.username, self.password = username, password
        self.port = free_port()
        self.name = f"bbq-test-mqtt-{uuid.uuid4().hex[:8]}"

    def start(self) -> "Mosquitto":
        conf = "listener 1883\\nallow_anonymous false\\npassword_file /mosquitto/config/pw\\npersistence false\\n"
        cmd = (f"printf '{conf}' > /mosquitto/config/m.conf && "
               f"touch /mosquitto/config/pw && chmod 0700 /mosquitto/config/pw && chown mosquitto:mosquitto /mosquitto/config/pw && "
               f"mosquitto_passwd -b /mosquitto/config/pw {self.username} {self.password} && "
               f"exec mosquitto -c /mosquitto/config/m.conf")
        subprocess.run(["docker", "run", "-d", "--rm", "--name", self.name, "-p", f"127.0.0.1:{self.port}:1883",
                        self.IMAGE, "sh", "-c", cmd], check=True, capture_output=True, timeout=120)
        wait(self._ready, timeout=30, msg="mosquitto up")
        return self

    def _ready(self) -> bool:
        try:
            c = MqttSpy(self, topics=[])
            c.close()
            return True
        except Exception:
            return False

    def stop(self) -> None:
        subprocess.run(["docker", "rm", "-f", self.name], capture_output=True, timeout=60)


class MqttSpy:
    """A paho client that records every message on the given topics (retained ones too)."""

    def __init__(self, broker: Mosquitto, topics: list[str] = ("homeassistant/#", "bbq_cook/#")) -> None:
        import paho.mqtt.client as paho
        from paho.mqtt.enums import CallbackAPIVersion
        self.msgs: list[tuple[float, str, str, bool]] = []
        self.lock = threading.Lock()
        self.connected = threading.Event()
        c = paho.Client(CallbackAPIVersion.VERSION2, client_id=f"spy-{uuid.uuid4().hex[:6]}")
        c.username_pw_set(broker.username, broker.password)

        def on_connect(cl, ud, fl, rc, pr=None):
            if not rc.is_failure:
                for t in topics:
                    cl.subscribe(t, qos=1)
                self.connected.set()

        def on_message(cl, ud, m):
            with self.lock:
                self.msgs.append((time.time(), m.topic, m.payload.decode("utf-8", "replace"), bool(m.retain)))
        c.on_connect, c.on_message = on_connect, on_message
        c.connect("127.0.0.1", broker.port, keepalive=10)
        c.loop_start()
        self.client = c
        if not self.connected.wait(10):
            c.loop_stop()
            raise RuntimeError("spy could not connect")
        time.sleep(0.3)   # retained messages arrive right after subscribing

    def on(self, topic: str) -> list[str]:
        with self.lock:
            return [p for _, t, p, _ in self.msgs if t == topic]

    def last(self, topic: str) -> Optional[str]:
        v = self.on(topic)
        return v[-1] if v else None

    def last_json(self, topic: str) -> Optional[dict]:
        v = self.last(topic)
        return json.loads(v) if v else None

    def publish(self, topic: str, payload: str, retain: bool = False) -> None:
        self.client.publish(topic, payload, qos=1, retain=retain).wait_for_publish(5)

    def clear(self) -> None:
        with self.lock:
            self.msgs.clear()

    def close(self) -> None:
        self.client.loop_stop()
        self.client.disconnect()
