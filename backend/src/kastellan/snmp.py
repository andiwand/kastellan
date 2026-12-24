"""One SNMP question (v2c, read-only, the `public` community printers ship with): a single number.
For the page count of printers that tell it nowhere else (printers.py)."""

from __future__ import annotations

import asyncio
import secrets

PORT = 161
WAIT = 2.0  # seconds for an answer, asked twice
# Printer-MIB prtMarkerLifeCount, the first marker: the pages printed in its life.
PAGES = "1.3.6.1.2.1.43.10.2.1.4.1.1"

_INTEGERS = (0x02, 0x41, 0x42, 0x43, 0x46)  # INTEGER, Counter32, Gauge32, TimeTicks, Counter64


def _tlv(tag: int, content: bytes) -> bytes:
    n = len(content)
    size = bytes([n]) if n < 128 else bytes([0x81, n])
    return bytes([tag]) + size + content


def _int(n: int) -> bytes:
    return _tlv(0x02, n.to_bytes(n.bit_length() // 8 + 1, "big"))


def _oid(text: str) -> bytes:
    a, b, *rest = (int(p) for p in text.split("."))
    out = bytearray([a * 40 + b])
    for n in rest:
        part = [n & 0x7F]
        while n := n >> 7:
            part.append(0x80 | (n & 0x7F))
        out += bytes(reversed(part))
    return _tlv(0x06, bytes(out))


def encode(oid: str, request: int) -> bytes:
    pdu = _int(request) + _int(0) + _int(0) + _tlv(0x30, _tlv(0x30, _oid(oid) + _tlv(0x05, b"")))
    return _tlv(0x30, _int(1) + _tlv(0x04, b"public") + _tlv(0xA0, pdu))


def _read(data: bytes, at: int) -> tuple[int, bytes, int]:
    """The element at `at`: its tag, content, and where the next begins."""
    tag, size = data[at], data[at + 1]
    at += 2
    if size & 0x80:
        n = size & 0x7F
        size = int.from_bytes(data[at : at + n], "big")
        at += n
    if at + size > len(data):
        raise ValueError("cut short")
    return tag, data[at : at + size], at + size


def decode(data: bytes, oid: str, request: int) -> int | None:
    """The number in the answer to this very question, or None (an error, no such thing)."""
    try:
        _, message, _ = _read(data, 0)
        _, _, at = _read(message, 0)  # version
        _, _, at = _read(message, at)  # community
        tag, pdu, _ = _read(message, at)
        _, rid, at = _read(pdu, 0)
        _, error, at = _read(pdu, at)
        _, _, at = _read(pdu, at)
        _, binding, _ = _read(_read(pdu, at)[1], 0)
        _, _, value_at = _read(binding, 0)
        kind, value, _ = _read(binding, value_at)
    except (IndexError, ValueError):
        return None
    asked = binding[:value_at] == _oid(oid)
    if tag != 0xA2 or int.from_bytes(rid, "big") != request or any(error) or not asked:
        return None
    return int.from_bytes(value, "big") if kind in _INTEGERS else None


async def number(host: str, oid: str) -> int | None:
    """The number at `oid`, or None when the device doesn't say."""
    request = secrets.randbelow(2**30) + 1
    answer: asyncio.Future[int | None] = asyncio.get_running_loop().create_future()

    class Ask(asyncio.DatagramProtocol):
        def datagram_received(self, data: bytes, addr: object) -> None:
            if not answer.done():
                answer.set_result(decode(data, oid, request))

        def error_received(self, exc: Exception) -> None:
            if not answer.done():
                answer.set_result(None)  # nothing listens there

    try:
        transport, _ = await asyncio.get_running_loop().create_datagram_endpoint(
            Ask, remote_addr=(host, PORT)
        )
    except OSError:
        return None
    try:
        for _ in range(2):
            transport.sendto(encode(oid, request))
            done, _ = await asyncio.wait([answer], timeout=WAIT)
            if done:
                return answer.result()
        return None
    finally:
        transport.close()
        answer.cancel()
