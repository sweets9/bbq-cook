"""HAAdapter against a real mock Home Assistant (REST + WebSocket) on 127.0.0.1."""
from __future__ import annotations

import asyncio
import base64
import struct
import time

import pytest

from bbq.adapters import ha
from bbq.adapters.ha import HAAdapter
from bbq.models import Q_INVALID, Q_OK, Q_UNAVAILABLE, Q_UNPLUGGED, f_to_c
from tests.mock_ha import GOOD_TOKEN, Collector, MockHA, free_port, wait_until

FAST = dict(reconnect_initial_s=0.05, reconnect_max_s=0.2, auth_backoff_s=0.5, timeout_s=2.0)

MAPPING = [
    {"probe": "p1", "entity_id": "sensor.pit", "kind": "celsius"},
    {"probe": "p2", "entity_id": "sensor.inkbird", "attribute": "probe_2", "kind": "f_x100"},
]


@pytest.fixture
def mock():
    m = MockHA().start()
    m.set_state("sensor.pit", "121.5", {"unit_of_measurement": "°C", "friendly_name": "Pit"})
    m.set_state("sensor.inkbird", "on", {"probe_2": 7712})
    yield m
    m.stop()


@pytest.fixture
async def make(mock):
    adapters: list[HAAdapter] = []

    async def _make(mapping=MAPPING, token=GOOD_TOKEN, **kw):
        opts = {**FAST, **kw}
        a = HAAdapter(mock.url, token, mapping, **opts)
        c = Collector()
        adapters.append(a)
        await a.start(c)
        return a, c

    yield _make
    for a in adapters:
        await a.stop()


def temp_of(c: Collector, probe: str):
    r = c.latest(probe)
    return None if r is None else (r.temp_c, r.quality)


async def test_initial_rest_sync(mock, make):
    a, c = await make()
    await wait_until(lambda: c.latest("p1") and c.latest("p2"), msg="initial readings")
    p1, p2 = c.latest("p1"), c.latest("p2")
    assert (p1.temp_c, p1.quality) == (121.5, Q_OK)
    assert p2.temp_c == pytest.approx(f_to_c(77.12)) and p2.quality == Q_OK
    assert abs(p1.ts - time.time()) < 2
    await wait_until(lambda: a.status().state == "ok", msg="status ok")
    assert "/api/states/sensor.pit" in mock.rest_requests
    assert a.status().extra["probes"]["p1"]["temp_c"] == 121.5


async def test_ws_updates_arrive(mock, make):
    a, c = await make()
    await wait_until(lambda: mock.subscriber_count == 1 and a.status().state == "ok", msg="subscribed")
    mock.set_state("sensor.pit", "130.25")
    await wait_until(lambda: temp_of(c, "p1") == (130.25, Q_OK), msg="ws update")
    mock.set_state("sensor.inkbird", "on", {"probe_2": 21200})
    await wait_until(lambda: temp_of(c, "p2") == (pytest.approx(100.0), Q_OK), msg="attr update")
    # events for unmapped entities are ignored
    n = c.count()
    mock.set_state("sensor.other", "5")
    await asyncio.sleep(0.05)
    assert all(r.probe in ("p1", "p2") for r in c.readings[n:])


async def test_dp107_end_to_end(mock, make):
    b64 = base64.b64encode(struct.pack("<4i", 7712, -10, 22500, 99999999)).decode()
    mock.set_state("sensor.ibbq_dp107", b64)
    mapping = [{"probe": f"p{i + 1}", "entity_id": "sensor.ibbq_dp107", "kind": "dp107", "index": i}
               for i in range(4)]
    a, c = await make(mapping)
    await wait_until(lambda: all(c.latest(p) for p in ("p1", "p2", "p3", "p4")), msg="4 probes")
    assert round(c.latest("p1").temp_c, 2) == 25.07
    assert temp_of(c, "p2") == (None, Q_UNPLUGGED)
    assert c.latest("p3").temp_c == pytest.approx(f_to_c(225.0))
    assert temp_of(c, "p4") == (None, Q_INVALID)
    # plug probe 2 in: one WS event updates it
    await wait_until(lambda: mock.subscriber_count == 1, msg="subscribed")
    mock.set_state("sensor.ibbq_dp107",
                   base64.b64encode(struct.pack("<4i", 7712, 15000, 22500, -10)).decode())
    await wait_until(lambda: temp_of(c, "p2") == (pytest.approx(f_to_c(150.0)), Q_OK), msg="plugged")
    assert temp_of(c, "p4") == (None, Q_UNPLUGGED)


async def test_entity_unavailable_is_none_never_zero(mock, make):
    mock.set_state("sensor.pit", "unavailable")
    a, c = await make([*MAPPING, {"probe": "p3", "entity_id": "sensor.missing", "kind": "celsius"}])
    await wait_until(lambda: c.latest("p1") and c.latest("p3"), msg="readings")
    assert temp_of(c, "p1") == (None, Q_UNAVAILABLE)
    assert temp_of(c, "p3") == (None, Q_UNAVAILABLE)            # 404
    await wait_until(lambda: a.status().state == "ok", msg="ok")
    assert "sensor.missing" in a.status().message
    await wait_until(lambda: mock.subscriber_count == 1, msg="subscribed")
    mock.set_state("sensor.pit", "118")
    await wait_until(lambda: temp_of(c, "p1") == (118.0, Q_OK), msg="back")
    mock.set_state("sensor.pit", "unknown")
    await wait_until(lambda: temp_of(c, "p1") == (None, Q_UNAVAILABLE), msg="unknown")
    mock.remove_entity("sensor.pit")
    mock.set_state("sensor.pit", "0")   # a genuine 0 C is still a number
    await wait_until(lambda: temp_of(c, "p1") == (0.0, Q_OK), msg="zero")
    assert all(r.temp_c is None for r in c.readings if r.quality != Q_OK)


async def test_bad_token_error_and_no_hot_loop(mock, make):
    a, c = await make(token="wrong", auth_backoff_s=0.4)
    await wait_until(lambda: a.status().state == "error", msg="error")
    assert a.status().message == "Home Assistant rejected the token"
    await asyncio.sleep(1.0)
    # 1.0 s with a 0.4 s auth backoff: at most 3-4 attempts, one GET each
    assert 1 <= len(mock.rest_requests) <= 4, mock.rest_requests
    assert c.count() == 0
    assert a.status().state == "error"


async def test_ws_auth_invalid_backs_off(mock, make):
    # REST accepts the token but the websocket rejects it (e.g. token revoked mid-way)
    a, c = await make(auth_backoff_s=0.4)
    await wait_until(lambda: a.status().state == "ok", msg="ok")
    mock.reject_tokens = True
    mock.drop_ws()
    await wait_until(lambda: a.status().message == "Home Assistant rejected the token", msg="rejected")
    start = len(mock.rest_requests) + mock.ws_connects
    await asyncio.sleep(0.9)
    assert len(mock.rest_requests) + mock.ws_connects - start <= 6
    mock.reject_tokens = False
    await wait_until(lambda: a.status().state == "ok", timeout=3, msg="recovered")


async def test_ws_drop_reconnects_and_resyncs(mock, make):
    a, c = await make()
    await wait_until(lambda: mock.subscriber_count == 1 and a.status().state == "ok", msg="subscribed")
    assert mock.ws_connects == 1
    mock.drop_ws()
    mock.set_state("sensor.pit", "140", push=False)     # only a REST resync can see this
    await wait_until(lambda: temp_of(c, "p1") == (140.0, Q_OK), msg="resynced value")
    await wait_until(lambda: mock.subscriber_count == 1 and a.status().state == "ok", msg="re-subscribed")
    assert mock.ws_connects >= 2
    mock.set_state("sensor.pit", "141")
    await wait_until(lambda: temp_of(c, "p1") == (141.0, Q_OK), msg="ws after reconnect")


async def test_republish_while_healthy_and_stops_while_down(mock, make):
    a, c = await make(republish_s=0.1)
    await wait_until(lambda: a.status().state == "ok", msg="ok")
    n0 = c.count("p1")
    await wait_until(lambda: c.count("p1") >= n0 + 3, timeout=2, msg="republishing")
    assert all(r.temp_c == 121.5 for r in c.for_probe("p1"))
    # HA goes down: REST fails and websockets are dropped
    mock.fail_rest = 503
    mock.refuse_ws = True
    mock.drop_ws()
    await wait_until(lambda: a.status().state == "error", msg="error")
    assert not a.healthy
    n1 = c.count()
    await asyncio.sleep(0.5)
    assert c.count() == n1, "must not republish while disconnected"
    assert "503" in a.status().message
    # HA comes back -> readings resume
    mock.fail_rest = None
    mock.refuse_ws = False
    await wait_until(lambda: a.status().state == "ok", timeout=3, msg="recovered")
    await wait_until(lambda: c.count("p1") >= n1 + 2, timeout=2, msg="resumed")


async def test_stale_values_become_unavailable(mock, make):
    mock.set_state("sensor.pit", "120", last_updated=time.time() - 1000)
    mock.set_state("sensor.inkbird", "on", {"probe_2": 7712})
    a, c = await make(republish_s=0.05, max_age_s=0.6)
    await wait_until(lambda: c.latest("p1") and c.latest("p2"), msg="readings")
    assert temp_of(c, "p1") == (None, Q_UNAVAILABLE)      # old last_updated -> never published as ok
    assert c.latest("p2").quality == Q_OK
    # p2 is not updated any more: republishing must turn it into unavailable after max_age
    await wait_until(lambda: temp_of(c, "p2") == (None, Q_UNAVAILABLE), timeout=3, msg="stale")
    assert not any(r.quality == Q_OK for r in c.for_probe("p1"))


async def test_rest_poll_mode(mock, make):
    a, c = await make(use_ws=False, poll_s=0.05)
    await wait_until(lambda: temp_of(c, "p1") == (121.5, Q_OK), msg="first poll")
    assert a.status().state == "ok" and "polling" in a.status().message
    mock.set_state("sensor.pit", "99.5", push=False)
    await wait_until(lambda: temp_of(c, "p1") == (99.5, Q_OK), msg="polled change")
    assert mock.ws_connects == 0
    # 500 during polling -> error, then recovery
    mock.fail_rest = 500
    await wait_until(lambda: a.status().state == "error", msg="error")
    mock.fail_rest = None
    await wait_until(lambda: a.status().state == "ok", timeout=3, msg="recovered")


async def test_unreachable_then_backoff(make):
    port = free_port()
    a = HAAdapter(f"http://127.0.0.1:{port}", GOOD_TOKEN, MAPPING, reconnect_initial_s=0.05,
                  reconnect_max_s=0.4, timeout_s=0.5)
    c = Collector()
    await a.start(c)
    try:
        await wait_until(lambda: a.status().state == "error", msg="error")
        await asyncio.sleep(0.8)
        # exponential backoff 0.05, 0.1, 0.2, 0.4, 0.4 ... -> only a handful of attempts
        assert a.status().extra["connects"] <= 7
        assert c.count() == 0
    finally:
        await a.stop()
    assert a.status().state == "stopped"


async def test_stop_cancels_everything(mock, make):
    a, c = await make(republish_s=0.05)
    await wait_until(lambda: c.count("p1") >= 2, msg="republishing")
    await a.stop()
    await a.stop()   # idempotent
    n = c.count()
    await asyncio.sleep(0.2)
    assert c.count() == n
    assert a.status().state == "stopped"
    await wait_until(lambda: mock.subscriber_count == 0, msg="ws closed")


def test_bad_mapping_rejected():
    with pytest.raises(ValueError):
        HAAdapter("http://x", "t", [{"probe": "p9", "entity_id": "sensor.a"}])
    with pytest.raises(ValueError):
        HAAdapter("http://x", "t", [{"probe": "p1", "entity_id": "sensor.a", "kind": "kelvin"}])
    with pytest.raises(ValueError):
        HAAdapter("ftp://x", "t", [])
    # empty entity ids (unmapped probes in the UI) are skipped
    assert HAAdapter("http://x", "t", [{"probe": "p1", "entity_id": ""}]).mapping == []


# --------------------------------------------------------------------------- module helpers


async def test_test_connection(mock):
    ok = await ha.test_connection(mock.url, GOOD_TOKEN)
    assert ok["ok"] is True and "API running" in ok["message"]
    bad = await ha.test_connection(mock.url, "nope")
    assert bad == {"ok": False, "message": "Home Assistant rejected the token"}
    down = await ha.test_connection(f"http://127.0.0.1:{free_port()}", GOOD_TOKEN, timeout=1)
    assert down["ok"] is False and "Cannot reach" in down["message"]
    assert (await ha.test_connection("homeassistant.local", GOOD_TOKEN))["ok"] is False


async def test_list_entities(mock):
    mock.set_state("switch.fan", "on")
    ents = await ha.list_entities(mock.url, GOOD_TOKEN)
    assert [e["entity_id"] for e in ents] == ["sensor.inkbird", "sensor.pit"]
    pit = ents[1]
    assert pit == {"entity_id": "sensor.pit", "name": "Pit", "state": "121.5", "unit": "°C"}
    assert [e["entity_id"] for e in await ha.list_entities(mock.url, GOOD_TOKEN, "PIT")] == ["sensor.pit"]
    with pytest.raises(ha.HAError, match="rejected"):
        await ha.list_entities(mock.url, "nope")


async def test_ha_notify_posts_body(mock):
    ok, msg = await ha.ha_notify(mock.url, GOOD_TOKEN, "notify.mobile_app_pixel", "Pit high",
                                 "Pit 150 °C")
    assert ok, msg
    assert mock.notify_calls[-1] == {"service": "mobile_app_pixel",
                                     "body": {"title": "Pit high", "message": "Pit 150 °C"}}
    ok, _ = await ha.ha_notify(mock.url, GOOD_TOKEN, "mobile_app_x", "t", "m", data={"priority": "high"})
    assert ok and mock.notify_calls[-1]["body"]["data"] == {"priority": "high"}
    ok, msg = await ha.ha_notify(mock.url, "nope", "mobile_app_x", "t", "m")
    assert not ok and "rejected" in msg
    ok, msg = await ha.ha_notify(mock.url, GOOD_TOKEN, "../evil", "t", "m")
    assert not ok and "invalid" in msg
    assert len(mock.notify_calls) == 2
