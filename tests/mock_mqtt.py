"""A minimal asyncio MQTT 3.1.1 broker for adapter tests.

Supports CONNECT/CONNACK (optional username/password check), SUBSCRIBE/SUBACK
with ``+`` and ``#`` wildcards, UNSUBSCRIBE/UNSUBACK, PUBLISH QoS 0 (QoS 1 is
accepted and PUBACKed, delivery is always QoS 0), retained messages,
PINGREQ/PINGRESP and DISCONNECT. Test controls: ``publish``, ``kick_all``,
``stop``/``start`` (same port), ``wait_subscribed``.

Runs on the test's event loop; the paho client under test lives in its own thread.
"""
from __future__ import annotations

import asyncio
import struct
from typing import Optional

CONNECT, CONNACK, PUBLISH, PUBACK = 1, 2, 3, 4
SUBSCRIBE, SUBACK, UNSUBSCRIBE, UNSUBACK = 8, 9, 10, 11
PINGREQ, PINGRESP, DISCONNECT = 12, 13, 14


def topic_matches(filt: str, topic: str) -> bool:
    """MQTT topic filter matching with ``+`` (one level) and ``#`` (rest)."""
    f, t = filt.split("/"), topic.split("/")
    for i, part in enumerate(f):
        if part == "#":
            return True
        if i >= len(t) or (part != "+" and part != t[i]):
            return False
    return len(f) == len(t)


def _enc_len(n: int) -> bytes:
    out = bytearray()
    while True:
        byte, n = n % 128, n // 128
        out.append(byte | (0x80 if n else 0))
        if not n:
            return bytes(out)


def _str(s: str | bytes) -> bytes:
    b = s.encode() if isinstance(s, str) else s
    return struct.pack("!H", len(b)) + b


def _packet(ptype: int, flags: int, body: bytes) -> bytes:
    return bytes([(ptype << 4) | flags]) + _enc_len(len(body)) + body


class _Client:
    def __init__(self, writer: asyncio.StreamWriter) -> None:
        self.writer = writer
        self.subs: list[str] = []
        self.client_id = ""

    def send(self, data: bytes) -> None:
        if not self.writer.is_closing():
            self.writer.write(data)


class MockBroker:
    def __init__(self, port: int = 0, username: Optional[str] = None,
                 password: Optional[str] = None) -> None:
        self.port = port
        self.username, self.password = username, password
        self.connects = 0                 # successful CONNACKs
        self.connect_attempts = 0
        self.received: list[tuple[str, bytes]] = []
        self._clients: set[_Client] = set()
        self._retained: dict[str, bytes] = {}
        self._server: Optional[asyncio.Server] = None

    # -- lifecycle --------------------------------------------------------------------

    async def start(self) -> "MockBroker":
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", self.port,
                                                  reuse_address=True)
        self.port = self._server.sockets[0].getsockname()[1]
        return self

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            self.kick_all()
            await self._server.wait_closed()
            self._server = None

    async def restart(self) -> None:
        await self.stop()
        await self.start()

    async def __aenter__(self) -> "MockBroker":
        return await self.start()

    async def __aexit__(self, *exc: object) -> None:
        await self.stop()

    # -- controls ---------------------------------------------------------------------

    @property
    def client_count(self) -> int:
        return len(self._clients)

    def subscribed(self, topic: str) -> bool:
        return any(topic_matches(f, topic) for c in self._clients for f in c.subs)

    async def wait_subscribed(self, topic: str, timeout: float = 5.0) -> None:
        async with asyncio.timeout(timeout):
            while not self.subscribed(topic):
                await asyncio.sleep(0.01)

    def kick_all(self) -> None:
        """Drop every client connection without a DISCONNECT (like a broker crash)."""
        for c in list(self._clients):
            c.writer.transport.abort()
        self._clients.clear()

    def publish(self, topic: str, payload: str | bytes, retain: bool = False) -> None:
        data = payload.encode() if isinstance(payload, str) else payload
        if retain:
            if data:
                self._retained[topic] = data
            else:
                self._retained.pop(topic, None)
        for c in list(self._clients):
            if any(topic_matches(f, topic) for f in c.subs):
                c.send(_packet(PUBLISH, 0, _str(topic) + data))

    # -- protocol ---------------------------------------------------------------------

    async def _read_packet(self, reader: asyncio.StreamReader) -> tuple[int, int, bytes]:
        head = (await reader.readexactly(1))[0]
        mult, length = 1, 0
        while True:
            b = (await reader.readexactly(1))[0]
            length += (b & 0x7F) * mult
            mult *= 128
            if not b & 0x80:
                break
        return head >> 4, head & 0x0F, await reader.readexactly(length)

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        client = _Client(writer)
        try:
            ptype, _, body = await self._read_packet(reader)
            if ptype != CONNECT:
                return
            self.connect_attempts += 1
            if not self._accept_connect(client, body):
                client.send(_packet(CONNACK, 0, b"\x00\x05"))   # not authorized
                await writer.drain()
                return
            self.connects += 1
            self._clients.add(client)
            client.send(_packet(CONNACK, 0, b"\x00\x00"))
            while True:
                ptype, flags, body = await self._read_packet(reader)
                if ptype == PUBLISH:
                    self._on_publish(client, flags, body)
                elif ptype == SUBSCRIBE:
                    self._on_subscribe(client, body)
                elif ptype == UNSUBSCRIBE:
                    pid, pos = body[:2], 2
                    while pos < len(body):
                        n = struct.unpack("!H", body[pos:pos + 2])[0]
                        f = body[pos + 2:pos + 2 + n].decode()
                        pos += 2 + n
                        if f in client.subs:
                            client.subs.remove(f)
                    client.send(_packet(UNSUBACK, 0, pid))
                elif ptype == PINGREQ:
                    client.send(_packet(PINGRESP, 0, b""))
                elif ptype == DISCONNECT:
                    return
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError, OSError):
            pass
        finally:
            self._clients.discard(client)
            writer.close()

    def _accept_connect(self, client: _Client, body: bytes) -> bool:
        pos = 2 + struct.unpack("!H", body[:2])[0]          # protocol name
        flags = body[pos + 1]
        pos += 4                                             # level, flags, keepalive

        def take() -> bytes:
            nonlocal pos
            n = struct.unpack("!H", body[pos:pos + 2])[0]
            val = body[pos + 2:pos + 2 + n]
            pos += 2 + n
            return val

        client.client_id = take().decode()
        if flags & 0x04:              # will topic + message
            take(), take()
        user = take().decode() if flags & 0x80 else None
        pw = take().decode() if flags & 0x40 else None
        if self.username is None:
            return True
        return user == self.username and pw == self.password

    def _on_publish(self, client: _Client, flags: int, body: bytes) -> None:
        qos, retain = (flags >> 1) & 0x03, bool(flags & 0x01)
        n = struct.unpack("!H", body[:2])[0]
        topic = body[2:2 + n].decode()
        pos = 2 + n
        if qos:
            client.send(_packet(PUBACK, 0, body[pos:pos + 2]))
            pos += 2
        payload = body[pos:]
        self.received.append((topic, payload))
        self.publish(topic, payload, retain=retain)

    def _on_subscribe(self, client: _Client, body: bytes) -> None:
        pid, pos, granted, new = body[:2], 2, bytearray(), []
        while pos < len(body):
            n = struct.unpack("!H", body[pos:pos + 2])[0]
            filt = body[pos + 2:pos + 2 + n].decode()
            pos += 3 + n                                     # filter + requested QoS byte
            if filt not in client.subs:
                client.subs.append(filt)
            new.append(filt)
            granted.append(0)
        client.send(_packet(SUBACK, 0, pid + bytes(granted)))
        for topic, data in self._retained.items():
            if any(topic_matches(f, topic) for f in new):
                client.send(_packet(PUBLISH, 0x01, _str(topic) + data))
