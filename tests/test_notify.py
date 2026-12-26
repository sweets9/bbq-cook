"""Notifier / webhook tests against local mock receivers (no real network)."""
from __future__ import annotations

import pytest
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from bbq.notify import Notifier, send_webhook
from tests.mock_ha import GOOD_TOKEN, MockHA, ServerThread, free_port


class Receiver:
    def __init__(self) -> None:
        self.calls: list[dict] = []
        self.srv = ServerThread(Starlette(routes=[
            Route("/hook", self._hook, methods=["POST"]),
            Route("/broken", self._broken, methods=["POST"]),
        ]))

    async def _hook(self, request: Request) -> JSONResponse:
        self.calls.append(await request.json())
        return JSONResponse({"ok": True})

    async def _broken(self, request: Request) -> JSONResponse:
        return JSONResponse({"error": "nope"}, status_code=500)


@pytest.fixture(scope="module")
def receiver():
    r = Receiver()
    r.srv.start()
    yield r
    r.srv.stop()


@pytest.fixture(scope="module")
def mock_ha():
    m = MockHA().start()
    yield m
    m.stop()


async def test_send_webhook_ok(receiver):
    ok, msg = await send_webhook(f"{receiver.srv.url}/hook", {"a": 1})
    assert ok and msg == "HTTP 200"
    assert receiver.calls[-1] == {"a": 1}


@pytest.mark.parametrize("url, needle", [
    ("/broken", "HTTP 500"),
    ("/missing", "HTTP 404"),
    ("ftp://example.invalid/x", "http"),
    (None, "http"),
])
async def test_send_webhook_failures_reported(receiver, url, needle):
    if isinstance(url, str) and url.startswith("/"):
        url = receiver.srv.url + url
    ok, msg = await send_webhook(url, {"a": 1})
    assert not ok and needle in msg


async def test_send_webhook_unreachable():
    ok, msg = await send_webhook(f"http://127.0.0.1:{free_port()}/hook", {"a": 1}, timeout=1)
    assert not ok and "unreachable" in msg


async def test_send_webhook_unserialisable(receiver):
    ok, msg = await send_webhook(f"{receiver.srv.url}/hook", {"a": object()})
    assert not ok


async def test_notifier_all_channels(receiver, mock_ha):
    n = Notifier({"ha_url": mock_ha.url, "ha_token": GOOD_TOKEN,
                  "ha_service": "notify.mobile_app_my_phone",
                  "ha_data": {"priority": "high"},
                  "webhook_url": f"{receiver.srv.url}/hook"})
    assert n.channels == ["ha", "webhook"]
    res = await n.send("Wrap now", "Meat at 74 °C", {"alarm": "wrap", "probe": "p2"})
    assert res[0].startswith("ha: ok") and res[1].startswith("webhook: ok"), res
    call = mock_ha.notify_calls[-1]
    assert call == {"service": "mobile_app_my_phone",
                    "body": {"title": "Wrap now", "message": "Meat at 74 °C",
                             "data": {"priority": "high"}}}
    hook = receiver.calls[-1]
    assert hook["title"] == "Wrap now" and hook["message"] == "Meat at 74 °C"
    assert hook["data"] == {"alarm": "wrap", "probe": "p2"} and isinstance(hook["ts"], float)


async def test_notifier_failures_never_raise(receiver, mock_ha):
    n = Notifier({"ha_url": mock_ha.url, "ha_token": "bad-token", "ha_service": "mobile_app_x",
                  "webhook_url": f"{receiver.srv.url}/broken"})
    res = await n.send("t", "m", {})
    assert res == ["ha: failed: Home Assistant rejected the token", "webhook: failed: HTTP 500"]
    n.configure({"ha_url": f"http://127.0.0.1:{free_port()}", "ha_token": "x", "ha_service": "a",
                 "webhook_url": "not a url"})
    res = await n.send("t", "m", {})
    assert len(res) == 2 and all(": failed: " in r for r in res)


async def test_notifier_unconfigured():
    assert await Notifier().send("t", "m", {}) == []
    assert await Notifier({"ha_url": "http://x", "ha_token": ""}).send("t", "m", {}) == []
