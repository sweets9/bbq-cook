"""MQTTAdapter (paho-mqtt 2.x) against a minimal local MQTT 3.1.1 broker."""
from __future__ import annotations

import asyncio
import base64
import json
import struct

import pytest

from bbq.adapters import mqtt
from bbq.adapters.ha import parse_mapping
from bbq.adapters.mqtt import MQTTAdapter, extract_value
from bbq.models import Q_INVALID, Q_OK, Q_UNAVAILABLE, Q_UNPLUGGED, f_to_c
from tests.mock_ha import Collector, free_port, wait_until
from tests.mock_mqtt import MockBroker, topic_matches

FAST = dict(reconnect_min_s=0.05, reconnect_max_s=0.2)

MAPPING = [
    {"probe": "p1", "topic": "bbq/pit", "kind": "celsius"},
    {"probe": "p2", "topic": "inkbird/state", "json_key": "probes.p2", "kind": "fahrenheit"},
    {"probe": "p3", "topic": "inkbird/state", "json_key": "probes.p3", "kind": "fahrenheit"},
    {"probe": "p4", "topic": "tuya/+/dp107", "kind": "dp107", "index": 3},
]


@pytest.fixture
async def broker():
    b = await MockBroker().start()
    yield b
    await b.stop()


@pytest.fixture
async def make(broker):
    adapters: list[MQTTAdapter] = []

    async def _make(mapping=MAPPING, port=None, **kw):
        a = MQTTAdapter("127.0.0.1", port or broker.port, mapping=mapping, **{**FAST, **kw})
        c = Collector()
        adapters.append(a)
        await a.start(c)
        return a, c

    yield _make
    for a in adapters:
        await a.stop()


def tq(c: Collector, probe: str):
    r = c.latest(probe)
    return None if r is None else (r.temp_c, r.quality)


async def connected(a: MQTTAdapter, broker: MockBroker, topic: str = "bbq/pit") -> None:
    await wait_until(lambda: a.status().state == "ok", msg="connected")
    await broker.wait_subscribed(topic)


async def test_plain_and_json_payloads(broker, make):
    a, c = await make()
    await connected(a, broker)
    broker.publish("bbq/pit", "107.5")
    await wait_until(lambda: tq(c, "p1") == (107.5, Q_OK), msg="plain")
    broker.publish("inkbird/state", json.dumps({"probes": {"p2": 203.0, "p3": "-0.1"}}))
    await wait_until(lambda: c.latest("p2") and c.latest("p3"), msg="json")
    assert tq(c, "p2") == (pytest.approx(95.0), Q_OK)
    assert tq(c, "p3") == (None, Q_UNPLUGGED)
    b64 = base64.b64encode(struct.pack("<4i", 1, 2, 3, 22500)).decode()
    broker.publish("tuya/ibbq/dp107", b64)                     # wildcard mapping
    await wait_until(lambda: tq(c, "p4") == (pytest.approx(f_to_c(225.0)), Q_OK), msg="dp107")
    broker.publish("bbq/pit", '"99"')                          # JSON string scalar
    await wait_until(lambda: tq(c, "p1") == (99.0, Q_OK), msg="json scalar")
    broker.publish("bbq/other", "1")                           # unmapped topic: nothing
    await asyncio.sleep(0.05)
    assert a.status().extra["connects"] == 1


async def test_unavailable_and_garbage(broker, make):
    a, c = await make()
    await connected(a, broker)
    for payload, expected in [("offline", (None, Q_UNAVAILABLE)), ("12", (12.0, Q_OK)),
                              ("unavailable", (None, Q_UNAVAILABLE)), ("13", (13.0, Q_OK)),
                              ("", (None, Q_UNAVAILABLE)), ("14", (14.0, Q_OK)),
                              ("hot!", (None, Q_INVALID)), (b"\xff\xfe", (None, Q_INVALID))]:
        broker.publish("bbq/pit", payload)
        await wait_until(lambda: tq(c, "p1") == expected, msg=f"payload {payload!r}")
    broker.publish("inkbird/state", json.dumps({"probes": {"p3": 100}}))   # p2 key missing
    await wait_until(lambda: c.latest("p2"), msg="p2")
    assert tq(c, "p2") == (None, Q_INVALID)
    assert all(r.temp_c is None for r in c.readings if r.quality != Q_OK)


async def test_broker_kick_reconnects_and_resumes(broker, make):
    a, c = await make()
    await connected(a, broker)
    broker.publish("bbq/pit", "110")
    await wait_until(lambda: tq(c, "p1") == (110.0, Q_OK), msg="first")
    broker.kick_all()
    await wait_until(lambda: broker.connects >= 2 and a.status().state == "ok", msg="reconnected")
    await broker.wait_subscribed("bbq/pit")                  # re-subscribed
    broker.publish("bbq/pit", "111")
    await wait_until(lambda: tq(c, "p1") == (111.0, Q_OK), msg="resumed")
    assert a.status().extra["connects"] >= 2


async def test_republish_stops_while_broker_down(broker, make):
    a, c = await make(republish_s=0.1)
    await connected(a, broker)
    broker.publish("bbq/pit", "120")
    n0 = c.count("p1")
    await wait_until(lambda: c.count("p1") >= n0 + 3, timeout=2, msg="republishing")
    await broker.stop()
    await wait_until(lambda: a.status().state in ("connecting", "error"), msg="disconnected")
    assert not a.healthy
    n1 = c.count()
    await asyncio.sleep(0.4)
    assert c.count() == n1, "must not republish while disconnected"
    await broker.start()
    await wait_until(lambda: a.status().state == "ok", timeout=5, msg="reconnected")
    await wait_until(lambda: c.count("p1") > n1, timeout=2, msg="republish resumed")
    assert tq(c, "p1") == (120.0, Q_OK)


async def test_stale_value_becomes_unavailable(broker, make):
    a, c = await make(republish_s=0.05, max_age_s=0.4)
    await connected(a, broker)
    broker.publish("bbq/pit", "120")
    await wait_until(lambda: tq(c, "p1") == (120.0, Q_OK), msg="value")
    await wait_until(lambda: tq(c, "p1") == (None, Q_UNAVAILABLE), timeout=3, msg="stale")


async def test_retained_ignored_by_default(broker, make):
    broker.publish("bbq/pit", "150", retain=True)
    a, c = await make()
    await connected(a, broker)
    await asyncio.sleep(0.15)
    assert c.count("p1") == 0
    b, c2 = await make(trust_retained=True)
    await wait_until(lambda: tq(c2, "p1") == (150.0, Q_OK), msg="retained trusted")


async def test_broker_down_at_start_then_connects(make):
    port = free_port()
    a, c = await make(port=port)
    await wait_until(lambda: a.status().state == "error", msg="error")
    assert "Cannot connect" in a.status().message
    late = await MockBroker(port=port).start()
    try:
        await wait_until(lambda: a.status().state == "ok", timeout=5, msg="connected")
        await late.wait_subscribed("bbq/pit")
        late.publish("bbq/pit", "101")
        await wait_until(lambda: tq(c, "p1") == (101.0, Q_OK), msg="reading")
    finally:
        await a.stop()
        await late.stop()


async def test_bad_credentials_error_no_hot_loop(make):
    b = await MockBroker(username="u", password="right").start()
    try:
        a, c = await make(port=b.port, username="u", password="wrong")
        await wait_until(lambda: a.status().state == "error", msg="refused")
        assert "refused" in a.status().message.lower()
        await asyncio.sleep(0.5)
        # reconnect delay 0.05 -> 0.2 s cap: a handful of attempts, not thousands
        assert b.connect_attempts <= 8
    finally:
        await b.stop()


async def test_stop_is_clean(broker, make):
    a, c = await make(republish_s=0.05)
    await connected(a, broker)
    broker.publish("bbq/pit", "100")
    await wait_until(lambda: c.count("p1") >= 2, msg="republishing")
    await a.stop()
    await a.stop()
    n = c.count()
    broker.publish("bbq/pit", "101")
    await asyncio.sleep(0.2)
    assert c.count() == n
    assert a.status().state == "stopped"
    await wait_until(lambda: broker.client_count == 0, msg="client gone")


async def test_test_connection(broker):
    ok = await mqtt.test_connection("127.0.0.1", broker.port, timeout=2)
    assert ok["ok"] is True, ok
    down = await mqtt.test_connection("127.0.0.1", free_port(), timeout=1)
    assert down["ok"] is False and "Cannot connect" in down["message"]
    auth = await MockBroker(username="u", password="p").start()
    try:
        assert (await mqtt.test_connection("127.0.0.1", auth.port, "u", "p", timeout=2))["ok"]
        bad = await mqtt.test_connection("127.0.0.1", auth.port, "u", "x", timeout=2)
        assert bad["ok"] is False and "refused" in bad["message"]
    finally:
        await auth.stop()


@pytest.mark.parametrize("payload, item, expected", [
    (b"21.5", {}, (21.5, Q_OK)),
    (b'{"a": {"b": [1, {"t": 30}]}}', {"json_key": "a.b.1.t"}, (30.0, Q_OK)),
    (b'{"a": 1}', {}, (None, Q_INVALID)),              # JSON object without json_key
    (b"21.5", {"json_key": "a"}, (None, Q_INVALID)),   # json_key but scalar payload
    (b'{"t": null}', {"json_key": "t"}, (None, Q_UNAVAILABLE)),
    (b'{"t": "unavailable"}', {"json_key": "t"}, (None, Q_UNAVAILABLE)),
    (b"7712", {"kind": "f_x100"}, (pytest.approx(f_to_c(77.12)), Q_OK)),
    (b"OFFLINE", {}, (None, Q_UNAVAILABLE)),
])
def test_extract_value(payload, item, expected):
    m = parse_mapping([{"probe": "p1", "topic": "t", **item}], "topic")[0]
    temp, quality, _ = extract_value(payload, m)
    assert (temp, quality) == expected


def test_broker_topic_matching():
    assert topic_matches("a/+/c", "a/b/c") and topic_matches("a/#", "a/b/c")
    assert not topic_matches("a/+", "a/b/c") and not topic_matches("a/b", "a")
