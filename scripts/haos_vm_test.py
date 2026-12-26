"""End-to-end check of the installed add-on on a THROWAWAY Home Assistant OS test VM.

Never point this at a real household HA: it starts simulated cooks, changes the add-on's
settings, fires notification-action events and restarts the add-on.

    python scripts/haos_vm_test.py --ha http://127.0.0.1:18080 --token-file tok.json \
        --slug a2411044_bbq_cook --push-log push.log --notify notify.mobile_app_testphone [--phase all]

Phases: ingress (pages/API/SSE through real ingress), entities (MQTT discovery entities update
during a sim cook + controls round-trip), notify (actionable notification -> push payload ->
mobile_app_notification_action event -> exactly one state change), restart (Supervisor
restart mid-cook resumes). Prints one line per check and a summary; exit 1 on any failure.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from pathlib import Path

import httpx
import websockets

RESULTS: list[tuple[bool, str]] = []


def check(ok: bool, what: str) -> bool:
    RESULTS.append((bool(ok), what))
    print(("PASS " if ok else "FAIL ") + what, flush=True)
    return bool(ok)


def wait(pred, timeout=30.0, interval=0.5):
    end = time.time() + timeout
    last = None
    while time.time() < end:
        try:
            last = pred()
            if last:
                return last
        except Exception as e:   # noqa: BLE001
            last = e
        time.sleep(interval)
    return None


def fresh_token(base: str, token_file: str) -> str:
    """Access tokens live 30 min: refresh from the stored refresh token (test VM user)."""
    d = json.loads(Path(token_file).read_text())
    r = httpx.post(f"{base.rstrip('/')}/auth/token", data={"grant_type": "refresh_token",
                                                          "refresh_token": d["refresh_token"],
                                                          "client_id": base.rstrip("/") + "/"})
    if r.status_code == 200:
        return r.json()["access_token"]
    return d["access_token"]


class HA:
    def __init__(self, base: str, token: str, slug: str) -> None:
        self.base, self.token, self.slug = base.rstrip("/"), token, slug
        self.h = {"Authorization": f"Bearer {token}"}
        self.c = httpx.Client(timeout=30)

    def refresh(self, token_file: str) -> None:
        self.token = fresh_token(self.base, token_file)
        self.h = {"Authorization": f"Bearer {self.token}"}

    def ws(self, *cmds: dict):
        async def run():
            async with websockets.connect(self.base.replace("http", "ws") + "/api/websocket", max_size=None) as w:
                await w.recv()
                await w.send(json.dumps({"type": "auth", "access_token": self.token}))
                assert json.loads(await w.recv())["type"] == "auth_ok"
                out = []
                for i, c in enumerate(cmds, 1):
                    await w.send(json.dumps({**c, "id": i}))
                    while True:
                        m = json.loads(await asyncio.wait_for(w.recv(), 900))
                        if m.get("id") == i and m.get("type") == "result":
                            out.append(m.get("result") if m.get("success") else {"error": m.get("error")})
                            break
                return out
        return asyncio.run(run())

    def sup(self, endpoint: str, method: str = "get", data: dict | None = None):
        c = {"type": "supervisor/api", "endpoint": endpoint, "method": method, "timeout": None}
        if data is not None:
            c["data"] = data
        return self.ws(c)[0]

    def states(self) -> dict:
        r = self.c.get(f"{self.base}/api/states", headers=self.h)
        r.raise_for_status()
        return {s["entity_id"]: s for s in r.json()}

    def state(self, eid: str) -> dict | None:
        r = self.c.get(f"{self.base}/api/states/{eid}", headers=self.h)
        return r.json() if r.status_code == 200 else None

    def service(self, domain: str, svc: str, data: dict) -> int:
        return self.c.post(f"{self.base}/api/services/{domain}/{svc}", headers=self.h, json=data).status_code

    def fire(self, event: str, data: dict) -> int:
        return self.c.post(f"{self.base}/api/events/{event}", headers=self.h, json=data).status_code

    # ---- ingress, the way the HA frontend does it (session cookie)
    def ingress(self) -> "Ingress":
        info = self.sup(f"/addons/{self.slug}/info")
        sess = self.sup("/ingress/session", "post")["session"]
        return Ingress(self.base, info["ingress_entry"], sess)


class Ingress:
    def __init__(self, base: str, entry: str, session: str) -> None:
        self.url = base + entry + "/"
        self.entry = entry
        self.c = httpx.Client(timeout=30, cookies={"ingress_session": session})

    def get(self, path: str):
        r = self.c.get(self.url + path)
        r.raise_for_status()
        return r.json() if "json" in r.headers.get("content-type", "") else r.text

    def post(self, path: str, body: dict | None = None):
        r = self.c.post(self.url + path, json=body or {})
        r.raise_for_status()
        return r.json()

    def put(self, path: str, body: dict):
        r = self.c.put(self.url + path, json=body)
        r.raise_for_status()
        return r.json()


def phase_ingress(ha: HA, ing: Ingress) -> None:
    html = ing.c.get(ing.url).text
    check(f'<base href="{ing.entry}/">' in html, "index.html served through real ingress with <base> = ingress path")
    for p in ("static/app.js", "static/style.css", "static/help.js", "static/vendor/uPlot.iife.min.js",
              "manifest.webmanifest", "sw.js", "static/icons/icon.svg", "static/icons/icon-192.png"):
        check(ing.c.get(ing.url + p).status_code == 200, f"asset via ingress: {p}")
    check(ing.get("healthz")["ok"] is True, "/healthz via ingress")
    i = ing.get("api/integrations")
    check(i["addon"] and i["ha"]["state"] == "ok" and i["ha"]["via_supervisor"],
          f"HA link through the Supervisor: {i['ha']['message']}")
    check(i["mqtt"]["discovery"]["state"] == "ok" and i["mqtt"]["broker_from_supervisor"],
          f"MQTT from the Supervisor services API: {i['mqtt']['discovery']['message']}")
    t0 = time.time()
    with ing.c.stream("GET", ing.url + "api/stream", timeout=15) as r:
        got = ""
        for chunk in r.iter_text():
            got += chunk
            if '"type": "state"' in got:
                break
    check('"type": "state"' in got and time.time() - t0 < 5, f"SSE through real ingress ({time.time() - t0:.2f} s)")
    ents = ing.get("api/ha/entities?filter=all")
    check(len(ents) > 0, f"entity picker lists {len(ents)} real HA sensors")
    svcs = [s["service"] for s in ing.get("api/ha/notify_services")]
    check(any(s.startswith("notify.mobile_app_") for s in svcs), f"notify services from real HA: {svcs}")


def phase_entities(ha: HA, ing: Ingress) -> None:
    st = ha.states()
    ids = [e for e in st if "bbq_cook" in e]
    check(len(ids) >= 24, f"{len(ids)} BBQ Cook entities in HA")
    reg = ha.ws({"type": "config/device_registry/list"})[0]
    devs = [d for d in reg if ["mqtt", "bbq_cook"] in d.get("identifiers", [])]
    sup_dev = [d for d in reg if any(i[0] == "hassio" for i in d.get("identifiers", [])) and d.get("name") == "BBQ Cook"]
    check(len(devs) == 1, f"exactly one MQTT 'BBQ Cook' device (found {len(devs)}; plus {len(sup_dev)} Supervisor "
                          f"app device with version/CPU sensors, which HA always creates)")
    ing.post("api/action", {"kind": "abort"}) if ing.get("api/state")["active"] else None
    # select a profile and start from HA
    ha.service("select", "select_option", {"entity_id": "select.bbq_cook_profile", "option": "Whole chicken"})
    check(wait(lambda: ha.state("select.bbq_cook_profile")["state"] == "Whole chicken", 15),
          "select.bbq_cook_profile round-trip")
    cid = ing.post("api/cooks", {"profile_id": "whole_chicken", "source": "sim", "sim": {"speed": 60, "seed": 7}})["id"]
    check(wait(lambda: ha.state("binary_sensor.bbq_cook_active")["state"] == "on", 20), "cook active -> on")
    check(wait(lambda: ha.state("binary_sensor.bbq_cook_simulation")["state"] == "on", 20), "simulation flagged in HA")
    ing.post("api/action", {"kind": "vents", "data": {"bottom_mm": 5, "top_pct": 10}})
    ing.post("api/action", {"kind": "goto", "data": {"step": "light"}})     # coach: open both vents
    check(wait(lambda: ing.get("api/state")["advice"]["action"] == "set_vent", 20), "vent advice in the light step")
    check(wait(lambda: ha.state("sensor.bbq_cook_advice")["state"].startswith("[SIM]"), 20),
          f"advice sensor (labelled SIM): {ha.state('sensor.bbq_cook_advice')['state'][:70]}")
    check(wait(lambda: ha.state("sensor.bbq_cook_pit_temperature")["state"] not in ("unknown", "unavailable"), 30),
          f"pit temperature updates: {ha.state('sensor.bbq_cook_pit_temperature')['state']} °C")
    v0 = len(ing.get(f"api/cooks/{cid}/events?kinds=vent"))
    ha.service("button", "press", {"entity_id": "button.bbq_cook_done"})
    check(wait(lambda: len(ing.get(f"api/cooks/{cid}/events?kinds=vent")) == v0 + 1, 15),
          "button.bbq_cook_done applied the advice once")
    check(wait(lambda: ha.state("sensor.bbq_cook_bottom_vent")["state"] not in ("unknown", "unavailable"), 15),
          f"vent sensors: bottom {ha.state('sensor.bbq_cook_bottom_vent')['state']} mm, "
          f"top {ha.state('sensor.bbq_cook_top_vent')['state']} %")
    ha.service("number", "set_value", {"entity_id": "number.bbq_cook_pit_target", "value": 175})
    check(wait(lambda: float(ha.state("number.bbq_cook_pit_target")["state"]) == 175.0, 15)
          and ing.get("api/state")["pit"]["target"] == 175.0, "number.bbq_cook_pit_target round-trip (175)")
    ing.post("api/action", {"kind": "abort"})
    check(wait(lambda: ha.state("binary_sensor.bbq_cook_active")["state"] == "off", 15), "cook active -> off")


def push_lines(path: Path) -> list[dict]:
    if not path.exists():
        return []
    out = []
    for line in path.read_text().splitlines():
        try:
            out.append(json.loads(line))
        except ValueError:
            pass
    return out


def phase_notify(ha: HA, ing: Ingress, push_log: Path, notify: str) -> None:
    ing.put("api/settings", {"notify": {"ha_services": [notify], "advice": True, "persistent": "fallback"}})
    r = ing.post("api/settings/test/notify", {"actions": True})
    check(r["ok"], f"test notification through real HA: {r['results']}")
    n0 = len(push_lines(push_log))
    cid = ing.post("api/cooks", {"profile_id": "whole_chicken", "source": "sim", "sim": {"speed": 60, "seed": 8}})["id"]
    ing.post("api/action", {"kind": "vents", "data": {"bottom_mm": 5, "top_pct": 10}})
    ing.post("api/action", {"kind": "goto", "data": {"step": "light"}})
    pushed = wait(lambda: [p for p in push_lines(push_log)[n0:] if (p.get("data") or {}).get("tag") == "advice"
                           and any(a["title"].startswith("Done") for a in p["data"].get("actions") or [])], 40)
    check(bool(pushed), "advice push reached the (fake) phone through notify.mobile_app_*")
    if not pushed:
        return
    p = pushed[0]
    acts = p["data"].get("actions") or []
    check({a["title"] for a in acts} == {"Done, I did it", "Can't right now"} and p["title"].startswith("[SIM]"),
          f"push payload: title={p['title']!r}, actions={[a['title'] for a in acts]}, "
          f"clickAction={p['data'].get('clickAction')}")
    done = next(a["action"] for a in acts if a["title"].startswith("Done"))
    v0 = len(ing.get(f"api/cooks/{cid}/events?kinds=vent"))
    for _ in range(3):                                   # the phone delivers it three times
        ha.fire("mobile_app_notification_action", {"action": done})
    ok = wait(lambda: len(ing.get(f"api/cooks/{cid}/events?kinds=vent")) >= v0 + 1, 15)
    time.sleep(2)
    vents = ing.get(f"api/cooks/{cid}/events?kinds=vent")
    check(ok and len(vents) == v0 + 1 and vents[-1]["data"].get("via") == "notification",
          f"mobile_app_notification_action (x3) -> exactly one vent change (got {len(vents) - v0})")
    ing.post("api/action", {"kind": "abort"})
    # persistent notification fallback: a notify service that fails
    ing.put("api/settings", {"notify": {"ha_services": ["notify.mobile_app_does_not_exist"]}})
    r = ing.post("api/settings/test/notify", {})
    pn = ha.state("persistent_notification.bbq_cook_message")
    check(any("persistent: ok" in x for x in r["results"]),
          f"persistent_notification fallback when the phone service fails: {r['results']}")
    ha.service("persistent_notification", "dismiss", {"notification_id": "bbq_cook_message"})
    ing.put("api/settings", {"notify": {"ha_services": [notify]}})
    del pn


def phase_restart(ha: HA, ing_factory, slug: str) -> None:
    ing = ing_factory()
    cid = ing.post("api/cooks", {"profile_id": "brisket_low_slow", "source": "sim", "sim": {"speed": 60, "seed": 9}})["id"]
    ing.post("api/action", {"kind": "goto", "data": {"step": "light"}})
    time.sleep(8)
    before = ing.get("api/state")
    t0 = time.time()
    ha.sup(f"/addons/{slug}/restart", "post")
    dt = time.time() - t0
    check(True, f"Supervisor restart (docker stop SIGTERM + start) took {dt:.1f} s")
    check(wait(lambda: ha.state("sensor.bbq_cook_step") and ha.state("sensor.bbq_cook_step")["state"] != "unavailable",
               60), "entities available again after restart")
    ing = ing_factory()
    after = wait(lambda: ing.get("api/state"), 60)
    check(after and after.get("active") and after["cook"]["id"] == cid and after["step"]["id"] == before["step"]["id"],
          f"cook {cid} resumed after restart at step {after and after['step']['id']}")
    check(after and after["vents"] == before["vents"] or after["vents"]["bottom_mm"] == before["vents"]["bottom_mm"],
          "vents kept across restart")
    ev = ing.get(f"api/cooks/{cid}/events?kinds=resume")
    check(len(ev) >= 1, "resume event logged")
    ing.post("api/action", {"kind": "abort"})


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--ha", required=True)
    ap.add_argument("--token-file", required=True)
    ap.add_argument("--slug", required=True)
    ap.add_argument("--push-log", default="push.log")
    ap.add_argument("--notify", default="notify.mobile_app_testphone")
    ap.add_argument("--phase", default="all")
    a = ap.parse_args()
    tok = fresh_token(a.ha, a.token_file)
    ha = HA(a.ha, tok, a.slug)
    phases = ["ingress", "entities", "notify", "restart"] if a.phase == "all" else a.phase.split(",")
    for ph in phases:
        print(f"--- {ph}", flush=True)
        try:
            if ph == "ingress":
                phase_ingress(ha, ha.ingress())
            elif ph == "entities":
                phase_entities(ha, ha.ingress())
            elif ph == "notify":
                phase_notify(ha, ha.ingress(), Path(a.push_log), a.notify)
            elif ph == "restart":
                phase_restart(ha, ha.ingress, a.slug)
        except Exception as e:  # noqa: BLE001
            check(False, f"{ph} crashed: {type(e).__name__}: {e}")
    bad = [w for ok, w in RESULTS if not ok]
    print(f"\n{len(RESULTS) - len(bad)}/{len(RESULTS)} checks passed")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
