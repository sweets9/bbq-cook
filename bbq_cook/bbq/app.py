"""HTTP API + static PWA. Run: uvicorn bbq.app:app --host 0.0.0.0 --port 8765"""
from __future__ import annotations

import asyncio
import functools
import json
import logging
import os
import re
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Optional

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles

from . import __version__, addon, chef, safety
from .db import DB
from .manager import CookManager, builtin_profiles

log = logging.getLogger("bbq")
STATIC = Path(__file__).parent / "static"


def create_app(data_dir: Optional[str] = None, tick_s: float = 1.0) -> FastAPI:
    data = Path(data_dir or os.environ.get("BBQ_DATA", "data")).resolve()
    data.mkdir(parents=True, exist_ok=True)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        from .backup import ensure_healthy
        ensure_healthy(data / "bbq.db")
        db = DB(data / "bbq.db")
        mgr = CookManager(db, data, tick_s=tick_s)
        app.state.db, app.state.mgr = db, mgr
        await mgr.startup()
        try:
            yield
        finally:
            await mgr.shutdown()
            db.close()

    app = FastAPI(title="BBQ Cook", version=__version__, lifespan=lifespan)

    # Add-on: the ingress port must only answer the Supervisor (ingress gateway + watchdog)
    # and the container itself (Docker healthcheck). BBQ_ALLOWED_IPS overrides (tests).
    allowed = os.environ.get("BBQ_ALLOWED_IPS")
    allow = ({ip.strip() for ip in allowed.split(",") if ip.strip()} if allowed is not None
             else ({addon.SUPERVISOR_IP, "127.0.0.1", "::1"} if addon.is_addon() else set()))
    if allow and "*" not in allow:
        @app.middleware("http")
        async def only_supervisor(request: Request, call_next):
            host = request.client.host if request.client else ""
            if host not in allow:
                return PlainTextResponse("Forbidden: open BBQ Cook from the Home Assistant sidebar.", 403)
            return await call_next(request)

    def mgr(req: Request) -> CookManager:
        return req.app.state.mgr

    async def body(req: Request) -> dict:
        try:
            raw = await req.body()
            return json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            raise HTTPException(400, "Body must be JSON")

    def guard(fn):
        """Map domain errors to HTTP errors with readable messages."""
        @functools.wraps(fn)
        async def wrapper(*a, **kw):
            try:
                return await fn(*a, **kw)
            except HTTPException:
                raise
            except KeyError as e:
                raise HTTPException(404, f"Not found: {e}")
            except RuntimeError as e:
                raise HTTPException(409, str(e))
            except (ValueError, TypeError) as e:
                raise HTTPException(400, str(e))
        return wrapper

    # ------------------------------------------------------------------ health
    @app.get("/healthz")
    async def healthz(request: Request):
        m = mgr(request)
        ok = True
        try:
            m.db.q("SELECT 1")
        except Exception:
            ok = False
        a = m.adapter.status() if m.adapter else None
        return JSONResponse({"ok": ok, "version": __version__, "uptime_s": round(time.time() - m.started_at),
                             "active_cook": m.cook["id"] if m.cook else None,
                             "adapter": None if a is None else {"name": a.name, "state": a.state, "message": a.message}},
                            status_code=200 if ok else 503)

    # ------------------------------------------------------------------ state & stream
    @app.get("/api/state")
    async def state(request: Request):
        return mgr(request).state()

    @app.get("/api/stream")
    async def stream(request: Request):
        m = mgr(request)
        q = m.subscribe()

        async def gen():
            try:
                yield "retry: 2000\n\n"
                yield f"data: {json.dumps({'type': 'state', 'state': m.state()}, default=str)}\n\n"
                while True:
                    if await request.is_disconnected():
                        break
                    try:
                        msg = await asyncio.wait_for(q.get(), timeout=15)
                        yield f"data: {msg}\n\n"
                    except asyncio.TimeoutError:
                        yield ": ping\n\n"
            finally:
                m.unsubscribe(q)
        return StreamingResponse(gen(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    # ------------------------------------------------------------------ profiles
    @app.get("/api/profiles")
    async def profiles(request: Request):
        return list(mgr(request).profiles().values())

    @app.get("/api/profiles/{pid}")
    @guard
    async def profile(pid: str, request: Request):
        return mgr(request).profile(pid)

    @app.put("/api/profiles/{pid}")
    @guard
    async def save_profile(pid: str, request: Request):
        p = await body(request)
        p["id"] = pid
        _validate_profile(p)
        mgr(request).db.save_profile(p)
        return mgr(request).profile(pid)

    @app.post("/api/profiles")
    @guard
    async def new_profile(request: Request):
        p = await body(request)
        base = mgr(request).profile(p.get("base", "custom"))
        new = {**base, **{k: v for k, v in p.items() if k != "base"}, "group": "Your own"}
        name = new.get("name") or "My profile"
        pid = re.sub(r"[^a-z0-9_]+", "_", name.lower()).strip("_") or "custom"
        if pid in mgr(request).profiles():
            pid = f"{pid}_{int(time.time())}"
        new["id"] = pid
        _validate_profile(new)
        mgr(request).db.save_profile(new)
        return mgr(request).profile(pid)

    @app.delete("/api/profiles/{pid}")
    @guard
    async def delete_profile(pid: str, request: Request):
        mgr(request).db.delete_profile(pid)   # built-ins revert to their shipped version
        return {"ok": True, "builtin": pid in builtin_profiles()}

    # ------------------------------------------------------------------ settings
    @app.get("/api/settings")
    async def get_settings(request: Request):
        return mgr(request).public_settings()

    @app.put("/api/settings")
    @guard
    async def put_settings(request: Request):
        m = mgr(request)
        m.save_settings(await body(request))
        await m.restart_links()          # only restarts if HA/MQTT connection settings changed
        return m.public_settings()

    @app.get("/api/integrations")
    async def integrations(request: Request):
        """Status of the Home Assistant side: Supervisor, HA link, MQTT entities, notifications."""
        return mgr(request).integrations()

    @app.get("/api/ha/notify_services")
    @guard
    async def ha_notify_services(request: Request):
        from .adapters.ha import HAError
        m = mgr(request)
        if m.ha_link is None:
            raise HTTPException(400, "Home Assistant is not configured.")
        try:
            return await m.ha_link.notify_services()
        except HAError as e:
            raise HTTPException(502, str(e))

    @app.post("/api/migrate")
    @guard
    async def migrate_upload(request: Request):
        """Import cooks, learned vent settings, profiles (and settings on a fresh install)
        from a standalone BBQ Cook database file (data/bbq.db) uploaded as the body."""
        from .migrate import MigrationError, migrate_file
        raw = await request.body()
        if not raw:
            raise HTTPException(400, "Choose the bbq.db file from the standalone app's data folder.")
        if len(raw) > 512 * 1024 * 1024:
            raise HTTPException(413, "File too big")
        m = mgr(request)
        dst = m.data_dir / f"import-{int(time.time())}.db"
        dst.write_bytes(raw)
        try:
            return migrate_file(dst, m.db, addon=m.addon)
        except MigrationError as e:
            raise HTTPException(400, str(e))
        finally:
            for suffix in ("", "-wal", "-shm"):
                Path(str(dst) + suffix).unlink(missing_ok=True)

    @app.post("/api/settings/test/ha")
    @guard
    async def test_ha(request: Request):
        from .adapters import ha
        b = await body(request)
        s = mgr(request).settings()["ha"]
        url = b.get("url") or s["url"]
        token = b.get("token") if b.get("token") not in (None, "", "********") else s["token"]
        if b.get("url") in (None, "") and s.get("via_supervisor"):
            url, token = s["url"], s["token"]
        if not url or not token:
            return {"ok": False, "message": "Enter the Home Assistant URL and a long-lived token first."}
        r = await ha.test_connection(url, token)
        if r.get("ok") and s.get("via_supervisor") and b.get("url") in (None, ""):
            r["message"] += " through the Supervisor (no token needed)"
        return r

    @app.get("/api/ha/entities")
    @guard
    async def ha_entities(request: Request, q: str = "", filter: str = ""):
        from .adapters import ha
        m = mgr(request)
        s = m.settings()["ha"]
        if not s["url"] or not s["token"]:
            raise HTTPException(400, "Home Assistant is not configured.")
        try:
            if filter and m.ha_link is not None:
                return await m.ha_link.entities(q, filter)
            return await ha.list_entities(s["url"], s["token"], q)
        except ha.HAError as e:
            raise HTTPException(502, str(e))

    @app.post("/api/settings/test/mqtt")
    @guard
    async def test_mqtt(request: Request):
        from .adapters import mqtt
        b = await body(request)
        s = mgr(request).settings()["mqtt"]
        host = b.get("host") or s["host"]
        if not host:
            return {"ok": False, "message": "Enter the MQTT broker host first."}
        pw = b.get("password") if b.get("password") not in (None, "********") else s["password"]
        return await mqtt.test_connection(host, int(b.get("port") or s["port"]), b.get("username") or s["username"] or None,
                                          pw or None)

    @app.post("/api/settings/test/notify")
    @guard
    async def test_notify(request: Request):
        m = mgr(request)
        m._configure_notifier()
        if not m.notifier.channels:
            return {"ok": False, "results": [], "message": "No notification channel configured."}
        b = await body(request)
        actions = m._actions([("ACK", "OK, got it")], "test") if b.get("actions") else None
        res = await m.notifier.send("BBQ Cook test", "If you can read this, alarms will reach you.", {"test": True},
                                    tag="test" if actions else None, actions=actions)
        return {"ok": all(": ok" in r for r in res), "results": res}

    # ------------------------------------------------------------------ planning
    @app.post("/api/plan")
    @guard
    async def plan(request: Request):
        return mgr(request).plan_preview(await body(request))

    # ------------------------------------------------------------------ cooks
    @app.post("/api/cooks")
    @guard
    async def start_cook(request: Request):
        return await mgr(request).start_cook(await body(request))

    @app.get("/api/cooks")
    async def list_cooks(request: Request):
        return mgr(request).db.list_cooks()

    @app.get("/api/cooks/{cid}")
    @guard
    async def get_cook(cid: int, request: Request):
        return mgr(request).review(cid)

    @app.patch("/api/cooks/{cid}")
    @guard
    async def patch_cook(cid: int, request: Request):
        b = await body(request)
        mgr(request).db.update_cook_meta(cid, **{k: b.get(k) for k in ("name", "notes", "next_time", "rating")})
        return mgr(request).db.cook_row(cid) and {"ok": True}

    @app.delete("/api/cooks/{cid}")
    @guard
    async def delete_cook(cid: int, request: Request):
        m = mgr(request)
        if m.cook and m.cook["id"] == cid:
            raise HTTPException(409, "Finish or abort the active cook first.")
        m.db.delete_cook(cid)
        return {"ok": True}

    @app.get("/api/cooks/{cid}/readings")
    @guard
    async def cook_readings(cid: int, request: Request, since: Optional[float] = None, max_points: int = 4000):
        rows = mgr(request).db.readings(cid, since=since)
        # columnar for the chart: ts + one column per probe (None where missing)
        by_ts: dict[float, dict] = {}
        for r in rows:
            by_ts.setdefault(r["ts"], {})[r["probe"]] = r["temp_c"]
        ts = sorted(by_ts)
        step = max(1, len(ts) // max_points) if max_points > 0 else 1
        ts = ts[::step]
        cols = {p: [by_ts[t].get(p) for t in ts] for p in ("p1", "p2", "p3", "p4")}
        return {"ts": ts, **cols}

    @app.get("/api/cooks/{cid}/series")
    @guard
    async def cook_series(cid: int, request: Request, since: Optional[float] = None, until: Optional[float] = None,
                          points: int = 600):
        """Raw readings for the graph, one line per probe (each probe reports in its own time).
        Thinned by keeping the lowest and highest value of each slot, so short spikes stay visible.
        A null marks a real gap: unplugged, or silent for five minutes."""
        return {"probes": thin_series(mgr(request).db.readings(cid, since=since, until=until), points)}

    @app.post("/api/cooks/{cid}/leftover")
    @guard
    async def leftover(cid: int, request: Request):
        return mgr(request).record_leftover(cid, await body(request))

    @app.get("/api/fuel")
    async def fuel_info(request: Request):
        return mgr(request).fuel_info()

    @app.post("/api/fuel/stock")
    @guard
    async def fuel_stock(request: Request):
        return mgr(request).set_stock(await body(request))

    @app.get("/api/safety")
    async def safety_info():
        return safety.all_info()

    @app.get("/api/cooks/{cid}/events")
    @guard
    async def cook_events(cid: int, request: Request, since: Optional[float] = None, kinds: Optional[str] = None):
        return mgr(request).db.events(cid, kinds=kinds.split(",") if kinds else None, since=since)

    @app.get("/api/cooks/{cid}/export.json")
    @guard
    async def export_json(cid: int, request: Request):
        d = mgr(request).export_json(cid)
        return Response(json.dumps(d), media_type="application/json",
                        headers={"Content-Disposition": f'attachment; filename="cook-{cid}.json"'})

    @app.get("/api/cooks/{cid}/export.csv")
    @guard
    async def export_csv(cid: int, request: Request):
        return PlainTextResponse(mgr(request).export_csv(cid), media_type="text/csv",
                                 headers={"Content-Disposition": f'attachment; filename="cook-{cid}.csv"'})

    @app.post("/api/cooks/import")
    @guard
    async def import_cook(request: Request, fmt: str = "json", profile_id: str = "brisket_low_slow",
                          name: str = "Imported cook", weight_kg: Optional[float] = None):
        raw = await request.body()
        if not raw:
            raise HTTPException(400, "Empty upload")
        if len(raw) > 50 * 1024 * 1024:
            raise HTTPException(413, "Too big")
        meta = {"profile_id": profile_id, "name": name}
        if weight_kg:
            meta["weight_kg"] = weight_kg
        if fmt == "json":
            cid = mgr(request).import_cook(json.loads(raw), "json", meta)
        else:
            cid = mgr(request).import_cook(raw.decode("utf-8", "replace"), "csv", meta)
        return {"id": cid}

    @app.post("/api/cooks/{cid}/replay")
    @guard
    async def replay(cid: int, request: Request):
        b = await body(request)
        return await mgr(request).start_replay(cid, float(b.get("speed", 60)))

    @app.post("/api/cooks/{cid}/photos")
    @guard
    async def upload_photo(cid: int, request: Request):
        m = mgr(request)
        if m.db.cook_row(cid) is None:
            raise HTTPException(404, "No such cook")
        ctype = request.headers.get("content-type", "")
        ext = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp"}.get(ctype.split(";")[0])
        if not ext:
            raise HTTPException(415, "Send the photo as image/jpeg, image/png or image/webp")
        raw = await request.body()
        if len(raw) > 15 * 1024 * 1024:
            raise HTTPException(413, "Photo too big (15 MB max)")
        d = m.data_dir / "photos" / str(cid)
        d.mkdir(parents=True, exist_ok=True)
        name = f"{int(time.time() * 1000)}.{ext}"
        (d / name).write_bytes(raw)
        ts = m.now() if (m.cook and m.cook["id"] == cid) else time.time()
        m.db.add_events(cid, [{"ts": ts, "kind": "photo", "data": {"file": name,
                                                                   "caption": request.headers.get("x-caption", "")}}])
        return {"ok": True, "file": name}

    @app.get("/api/photos/{cid}/{name}")
    async def get_photo(cid: int, name: str, request: Request):
        if not re.fullmatch(r"[0-9]{1,20}\.(jpg|png|webp)", name):
            raise HTTPException(404)
        p = mgr(request).data_dir / "photos" / str(cid) / name
        if not p.exists():
            raise HTTPException(404)
        return FileResponse(p)

    @app.get("/api/learned")
    async def learned(request: Request):
        return mgr(request).db.learned(include_sim=True)

    # ------------------------------------------------------------------ live cook
    @app.post("/api/action")
    @guard
    async def action(request: Request):
        b = await body(request)
        kind = b.get("kind")
        if not kind:
            raise HTTPException(400, "kind is required")
        return await mgr(request).act(kind, b.get("data") or {})

    @app.post("/api/readings")
    @guard
    async def manual(request: Request):
        b = await body(request)
        n = await mgr(request).manual_readings(b.get("temps") or {}, b.get("unit", "C"))
        return {"ok": True, "accepted": n}

    @app.post("/api/sim/speed")
    @guard
    async def sim_speed(request: Request):
        b = await body(request)
        return {"speed": mgr(request).set_speed(float(b.get("speed", 1)))}

    @app.post("/api/sim/fault")
    @guard
    async def sim_fault(request: Request):
        b = await body(request)
        return await mgr(request).sim_fault(b["fault"], b.get("value"), b.get("probe"))

    # ------------------------------------------------------------------ static PWA
    @app.get("/")
    async def index(request: Request):
        # Behind Home Assistant ingress the page lives at /api/hassio_ingress/<token>/ and the
        # Supervisor tells us that prefix in X-Ingress-Path. All frontend URLs are relative;
        # a <base> pinned to the prefix makes them resolve even if the URL lacks its "/".
        html = (STATIC / "index.html").read_text()
        prefix = ingress_prefix(request)
        base = f'<base href="{prefix}/">' if prefix else ""
        return HTMLResponse(html.replace("<!--BASE-->", base, 1), headers={"Cache-Control": "no-cache"})

    @app.get("/sw.js")
    async def sw():
        return FileResponse(STATIC / "sw.js", media_type="application/javascript",
                            headers={"Cache-Control": "no-cache", "Service-Worker-Allowed": "/"})

    @app.get("/manifest.webmanifest")
    async def manifest():
        return FileResponse(STATIC / "manifest.webmanifest", media_type="application/manifest+json")

    app.mount("/static", StaticFiles(directory=STATIC), name="static")
    return app


_INGRESS_RE = re.compile(r"^/[A-Za-z0-9._~\-/]*$")


def ingress_prefix(request: Request) -> str:
    """The Home Assistant ingress path prefix without a trailing slash ('' when not behind ingress)."""
    p = request.headers.get("x-ingress-path", "").strip()
    if not p or not _INGRESS_RE.match(p) or ".." in p:
        return ""
    return p.rstrip("/")


GAP_S = 300.0


def thin_series(rows: list, points: int = 600) -> dict:
    by: dict[str, tuple[list, list]] = {}
    for r in rows:
        t, v = by.setdefault(r["probe"], ([], []))
        t.append(r["ts"])
        v.append(r["temp_c"])
    out = {}
    for p, (t, v) in by.items():
        n = max(1, -(-len(t) // max(1, points // 2))) if points > 0 else 1
        ts: list = []
        vs: list = []

        def put(x, y):
            if ts and vs[-1] is not None and x - ts[-1] > GAP_S and y is not None:
                ts.append(ts[-1] + 1)
                vs.append(None)
            if y is None and vs and vs[-1] is None:
                return
            ts.append(x)
            vs.append(y)
        for i in range(0, len(t), n):
            idx = range(i, min(i + n, len(t)))
            good = [k for k in idx if v[k] is not None]
            keep = {idx[-1]} if n == 1 or not good else {min(good, key=lambda k: v[k]), max(good, key=lambda k: v[k])}
            # an outage inside the slot must still break the line
            hole = next((k for k in idx if v[k] is None), None)
            if hole is not None and n > 1:
                keep.add(hole)
            if idx[-1] == len(t) - 1:
                keep.add(idx[-1])
            for k in sorted(keep):
                put(t[k], v[k])
        out[p] = {"t": ts, "v": vs}
    return out


def _validate_profile(p: dict) -> None:
    p.pop("customised", None)
    p.pop("custom", None)
    for k in ("name", "pit", "milestones", "hours_per_kg", "rest_min"):
        if k not in p:
            raise ValueError(f"profile is missing '{k}'")
    if not str(p["name"]).strip() or len(p["name"]) > 60:
        raise ValueError("Give the cook a name of up to 60 characters.")
    pit = p["pit"]
    for k in ("target", "min", "max", "tolerance"):
        if not isinstance(pit.get(k), (int, float)):
            raise ValueError(f"pit.{k} must be a number")
    if not (40 <= pit["min"] <= pit["target"] <= pit["max"] <= 400):
        raise ValueError("pit temperatures must satisfy 40 <= min <= target <= max <= 400 °C")
    h = p["hours_per_kg"]
    if not (isinstance(h, list) and len(h) == 3 and h[0] <= h[1] <= h[2]):
        raise ValueError("hours_per_kg must be [low, typical, high]")
    if p.get("meat_kind") not in KINDS:
        raise ValueError("meat_kind must be one of " + ", ".join(k for k in KINDS if k))
    d = (p.get("milestones") or {}).get("done")
    if d and not (len(d) == 2 and 20 <= d[0] <= d[1] <= 110):
        raise ValueError("The meat target must be a range between 20 and 110 °C.")
    r = p["rest_min"]
    if not (isinstance(r, list) and len(r) == 2 and 0 <= r[0] <= r[1]):
        raise ValueError("rest_min must be [shortest, longest] in minutes")
    if p.get("stages"):
        p["stages"] = chef.clean_stages(p["stages"])


KINDS = (None, "none", "brisket", "pork", "lamb", "ribs", "chicken", "steak", "roast", "belly", "ham", "fish")

app = create_app()
