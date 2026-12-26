"""A stand-in for Home Assistant ingress, for tests.

Real path: browser -> HA Core ``/api/hassio_ingress/<token>/<path>`` -> Supervisor ->
add-on ``http://<addon>:8099/<path>`` with ``X-Ingress-Path: /api/hassio_ingress/<token>``.
This proxy does the same in one hop:

* strips the prefix and forwards method, query, body and headers (minus hop-by-hop),
* adds ``X-Ingress-Path``, ``X-Hass-Source: core.ingress`` and ``X-Forwarded-For``,
* streams the response (so SSE works exactly as through the Supervisor, which streams any
  response without a small Content-Length),
* accepts ``.../<token>`` without the trailing slash like ``.../<token>/``,
* serves an HA-like shell at ``/ha?theme=dark|light`` that shows the app in an iframe
  under a header, the way the HA sidebar panel does.
"""
from __future__ import annotations

import secrets
from typing import Optional

import httpx
from starlette.applications import Starlette
from starlette.background import BackgroundTask
from starlette.requests import Request
from starlette.responses import HTMLResponse, StreamingResponse
from starlette.routing import Route

from tests.mock_ha import ServerThread

HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailers",
       "transfer-encoding", "upgrade", "host", "content-length"}

SHELL = """<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>BBQ Cook - Home Assistant</title>
<style>
 html,body{{margin:0;height:100%;font-family:Roboto,system-ui,sans-serif;background:{bg};color:{fg}}}
 header{{height:56px;display:flex;align-items:center;gap:12px;padding:0 12px;background:{bar};color:#fff;
        box-sizing:border-box;font-size:20px}}
 header .menu{{width:24px;height:24px;border-radius:4px;background:rgba(255,255,255,.35)}}
 iframe{{display:block;border:0;width:100%;height:calc(100% - 56px);background:{bg}}}
</style></head><body>
<header><span class="menu" aria-hidden="true"></span><span>BBQ Cook</span></header>
<iframe id="ingress" title="BBQ Cook" src="{src}" allow="fullscreen; screen-wake-lock"></iframe>
</body></html>"""


class IngressProxy:
    def __init__(self, upstream: str, token: Optional[str] = None) -> None:
        self.upstream = upstream.rstrip("/")
        self.token = token or secrets.token_urlsafe(24)
        self.requests: list[str] = []
        self.client = httpx.AsyncClient(timeout=httpx.Timeout(30, read=None), trust_env=False)
        self._srv = ServerThread(Starlette(routes=[
            Route("/ha", self._shell),
            Route("/api/hassio_ingress/{token}", self._proxy, methods=["GET", "POST", "PUT", "PATCH", "DELETE"]),
            Route("/api/hassio_ingress/{token}/{path:path}", self._proxy,
                  methods=["GET", "POST", "PUT", "PATCH", "DELETE"]),
        ]))

    @property
    def prefix(self) -> str:
        return f"/api/hassio_ingress/{self.token}"

    @property
    def url(self) -> str:
        """The app's URL through the proxy (with trailing slash, like the HA panel uses)."""
        return f"{self._srv.url}{self.prefix}/"

    @property
    def origin(self) -> str:
        return self._srv.url

    def start(self) -> "IngressProxy":
        self._srv.start()
        return self

    def stop(self) -> None:
        self._srv.stop()

    async def _shell(self, request: Request) -> HTMLResponse:
        dark = request.query_params.get("theme", "light") == "dark"
        return HTMLResponse(SHELL.format(src=f"{self.prefix}/", bg="#111111" if dark else "#fafafa",
                                         fg="#e1e1e1" if dark else "#212121", bar="#1c1c1c" if dark else "#03a9f4"))

    async def _proxy(self, request: Request):
        if request.path_params["token"] != self.token:
            return HTMLResponse("401: Unauthorized", status_code=401)
        path = request.path_params.get("path", "")
        self.requests.append("/" + path)
        headers = {k: v for k, v in request.headers.items() if k.lower() not in HOP}
        headers["X-Ingress-Path"] = self.prefix
        headers["X-Hass-Source"] = "core.ingress"
        headers["X-Forwarded-For"] = request.client.host if request.client else "127.0.0.1"
        url = f"{self.upstream}/{path}"
        if request.url.query:
            url += "?" + request.url.query
        req = self.client.build_request(request.method, url, headers=headers, content=await request.body())
        r = await self.client.send(req, stream=True)
        out_headers = {k: v for k, v in r.headers.items() if k.lower() not in HOP}
        return StreamingResponse(r.aiter_raw(), status_code=r.status_code, headers=out_headers,
                                 background=BackgroundTask(r.aclose))
