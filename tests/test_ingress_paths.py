"""Everything the page needs works under a random Home Assistant ingress prefix.

The app runs in add-on mode behind :class:`tests.ingress_proxy.IngressProxy`, which strips
``/api/hassio_ingress/<token>`` and sends ``X-Ingress-Path`` like the Supervisor does.
(The frontend's own rule, "no absolute URL anywhere", is tests/test_frontend_urls.py.)
"""
from __future__ import annotations

import json
import re
import secrets
import time
from html.parser import HTMLParser
from urllib.parse import urljoin, urlparse

import httpx
import pytest

from tests.addon_harness import AppServer
from tests.ingress_proxy import IngressProxy
from tests.mock_ha import MockSupervisor

TOKENS = [secrets.token_urlsafe(32), "Ab-_9" + secrets.token_hex(8), "x"]


@pytest.fixture(scope="module")
def stack(tmp_path_factory):
    sup = MockSupervisor().start()
    app = AppServer(tmp_path_factory.mktemp("ingress") / "data", supervisor=sup).start()
    proxies = [IngressProxy(app.url, token=t).start() for t in TOKENS]
    yield app, proxies
    for p in proxies:
        p.stop()
    app.stop()
    sup.stop()


class Refs(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.refs: list[str] = []
        self.base: str | None = None

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "base":
            self.base = a.get("href")
            return
        for k in ("src", "href"):
            v = a.get(k)
            if v and not v.startswith(("#", "data:", "mailto:")):
                self.refs.append(v)


@pytest.mark.parametrize("i", range(len(TOKENS)))
def test_page_assets_api_sse_and_sw_under_prefix(stack, i):
    app, proxies = stack
    px = proxies[i]
    c = httpx.Client(timeout=10)
    # trailing-slash variants of the entry URL both serve the page
    for url in (px.origin + px.prefix, px.origin + px.prefix + "/"):
        r = c.get(url)
        assert r.status_code == 200 and "BBQ Cook" in r.text, url
    html = c.get(px.url).text
    refs = Refs()
    refs.feed(html)
    assert refs.base == px.prefix + "/"                     # <base> pinned to the ingress prefix
    base = px.origin + refs.base
    assert refs.refs, "no assets found"
    for ref in refs.refs:
        assert not ref.startswith("/"), f"absolute URL in index.html: {ref}"
        u = urljoin(base, ref)
        assert urlparse(u).path.startswith(px.prefix + "/"), u
        r = c.get(u)
        assert r.status_code == 200, (ref, r.status_code)
    # manifest: relative start_url/scope, icons resolve under the prefix
    man_url = urljoin(base, "manifest.webmanifest")
    man = c.get(man_url).json()
    assert man["start_url"] == "./" and man["scope"] == "./"
    for ic in man["icons"]:
        assert c.get(urljoin(man_url, ic["src"])).status_code == 200
    # service worker: served under the prefix, so its default scope is the prefix; every
    # shell URL it pre-caches resolves (relative to the worker) and exists
    sw_url = urljoin(base, "sw.js")
    sw = c.get(sw_url)
    assert sw.status_code == 200 and "javascript" in sw.headers["content-type"]
    shell = json.loads(re.search(r"const SHELL = (\[.*?\]);", sw.text, re.S).group(1))
    for u in shell:
        assert not u.startswith("/")
        assert c.get(urljoin(sw_url, u)).status_code == 200, u
    # API calls the way the page makes them (relative to the base)
    assert c.get(urljoin(base, "api/state")).json()["active"] in (True, False)
    assert "units" in c.get(urljoin(base, "api/settings")).json()
    assert c.get(urljoin(base, "healthz")).json()["ok"] is True
    # SSE streams through the prefix (first event within a few seconds, not buffered)
    t0 = time.time()
    with c.stream("GET", urljoin(base, "api/stream"), timeout=10) as r:
        assert r.status_code == 200 and r.headers["content-type"].startswith("text/event-stream")
        got = ""
        for chunk in r.iter_text():
            got += chunk
            if "data: " in got:
                break
    assert '"type": "state"' in got and time.time() - t0 < 5


def test_live_events_stream_through_ingress(stack):
    app, proxies = stack
    px = proxies[0]
    base = px.url
    httpx.post(base + "api/cooks", json={"profile_id": "whole_chicken", "source": "manual"}, timeout=10).raise_for_status()
    try:
        seen = []
        with httpx.stream("GET", base + "api/stream", timeout=10) as r:
            t_end = time.time() + 6
            posted = False
            for line in r.iter_lines():
                if line.startswith("data: "):
                    seen.append(json.loads(line[6:]))
                    if not posted:
                        httpx.post(base + "api/readings", json={"temps": {"p1": 111}}, timeout=10)
                        posted = True
                    pits = [p["temp"] for m in seen if m.get("type") == "state" and m["state"].get("active")
                            for p in m["state"]["probes"] if p["role"] == "grate"]
                    if 111 in [round(x) for x in pits if x is not None]:
                        break
                if time.time() > t_end:
                    break
        assert any(m.get("type") == "state" for m in seen)
        pits = [p["temp"] for m in seen if m.get("type") == "state" and m["state"].get("active")
                for p in m["state"]["probes"] if p["role"] == "grate"]
        assert 111 in [round(x) for x in pits if x is not None], "live update did not arrive through ingress"
    finally:
        httpx.post(base + "api/action", json={"kind": "abort"}, timeout=10)


def test_bad_ingress_header_is_ignored(stack):
    app, _ = stack
    for bad in ('"><script>alert(1)</script>', "/x/../../etc", "javascript:alert(1)"):
        r = httpx.get(app.url + "/", headers={"X-Ingress-Path": bad})
        assert r.status_code == 200 and "<base href" not in r.text and "script>alert" not in r.text
    r = httpx.get(app.url + "/", headers={"X-Ingress-Path": "/api/hassio_ingress/abc/"})
    assert '<base href="/api/hassio_ingress/abc/">' in r.text
    r = httpx.get(app.url + "/")
    assert "<base href" not in r.text                     # standalone: no base, plain relative URLs


def test_wrong_ingress_token_is_rejected_by_the_proxy_not_cached(stack):
    _, proxies = stack
    px = proxies[0]
    r = httpx.get(px.origin + "/api/hassio_ingress/wrong/")
    assert r.status_code == 401
