"""Printers that announce themselves on the hub's own network (mDNS, DNS-SD: AirPrint and IPP
Everywhere). One question by multicast, answered straight back to the hub; it doesn't cross
routers or VPNs."""

from __future__ import annotations

import asyncio
import logging
import re
import socket
from dataclasses import dataclass

import dns.exception
import dns.message
import dns.name
import dns.rdatatype

log = logging.getLogger(__name__)

GROUP = ("224.0.0.251", 5353)
SERVICES = ("_ipp._tcp.local.", "_ipps._tcp.local.")
TRIES, WAIT = 3, 2  # a sleeping printer on Wi-Fi misses some: asked again after these seconds


@dataclass(frozen=True)
class Announced:
    name: str  # "EPSON ET-4800 Series"
    address: str
    uuid: str | None


def _skip_name(wire: bytes | bytearray, at: int) -> int:
    while True:
        n = wire[at]
        if n == 0:
            return at + 1
        if n & 0xC0:
            return at + 2
        at += n + 1


def _plain(wire: bytes) -> bytes:
    """mDNS uses the class's top bit ("forget what you had"), which DNS doesn't know: cleared."""
    out = bytearray(wire)
    questions, *records = (int.from_bytes(wire[i : i + 2], "big") for i in (4, 6, 8, 10))
    at = 12
    for _ in range(questions):
        at = _skip_name(out, at) + 4
    for _ in range(sum(records)):
        at = _skip_name(out, at)
        out[at + 2] &= 0x7F
        at += 10 + int.from_bytes(out[at + 8 : at + 10], "big")
    return bytes(out)


def _clean(text: str) -> str:
    return re.sub(r"[\x00-\x1f\x7f]+", " ", text).strip()[:64]


def parse(wire: bytes, source: str) -> list[Announced]:
    """The printers one answer (from the address `source`) speaks of; none when it makes no sense."""
    try:
        message = dns.message.from_wire(_plain(wire), ignore_trailing=True)
    except (dns.exception.DNSException, IndexError, ValueError):
        return []
    services = [dns.name.from_text(s) for s in SERVICES]
    records = [r for section in (message.answer, message.additional) for r in section]
    instances = [
        rd.target for r in records if r.rdtype == dns.rdatatype.PTR and r.name in services for rd in r
    ]
    out = []
    for instance in instances:
        about: dict[str, str] = {}
        host = None
        for r in records:
            if r.name != instance:
                continue
            if r.rdtype == dns.rdatatype.TXT:
                for part in (p.decode("utf-8", "replace") for rd in r for p in rd.strings):
                    key, _, value = part.partition("=")
                    about.setdefault(key.lower(), value)
            elif r.rdtype == dns.rdatatype.SRV:
                host = next(iter(r)).target
        address = next(
            (rd.address for r in records if r.rdtype == dns.rdatatype.A and r.name == host for rd in r),
            source,
        )
        name = _clean(about.get("ty") or "") or _clean(instance.labels[0].decode("utf-8", "replace"))
        uuid = about.get("uuid", "").lower().removeprefix("urn:uuid:")
        known = uuid if re.fullmatch(r"[0-9a-f-]{8,40}", uuid) else None
        out.append(Announced(name or "Printer", address, known))
    return out


async def printers() -> list[Announced]:
    """The printers that answer now, one per address."""
    found: dict[str, Announced] = {}

    class Listen(asyncio.DatagramProtocol):
        def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
            for p in parse(data, addr[0]):
                if len(found) < 200:
                    found.setdefault(p.address, p)

        def error_received(self, exc: Exception) -> None:
            log.debug("mDNS: %s", exc)

    transport, _ = await asyncio.get_running_loop().create_datagram_endpoint(
        Listen, local_addr=("0.0.0.0", 0), family=socket.AF_INET
    )
    try:
        transport.get_extra_info("socket").setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 255)
        for _ in range(TRIES):
            for service in SERVICES:
                query = dns.message.make_query(service, "PTR", flags=0)
                query.id = 0
                transport.sendto(query.to_wire(), GROUP)
            await asyncio.sleep(WAIT)
    finally:
        transport.close()
    return sorted(found.values(), key=lambda p: p.address)
