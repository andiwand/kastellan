"""IPP, the printing protocol every network printer speaks (RFC 8010, 8011): only what Kastellan
needs of it, asking a printer about itself (Get-Printer-Attributes) and having it show itself
(Identify-Printer). Nothing is ever printed.

A message is binary, sent as an HTTP POST: version, operation or status, request id, then groups
of attributes (a tag, a name, a value; more values of the same attribute have an empty name).
"""

from __future__ import annotations

import struct
from dataclasses import dataclass
from typing import Any

import httpx

PORT = 631
GET_PRINTER_ATTRIBUTES, IDENTIFY_PRINTER = 0x000B, 0x003C
# Where printers answer: the standard's path first, then older ones (an HP of 2011: /ipp/printer).
PATHS = ("/ipp/print", "/ipp/printer", "/ipp", "/")
MAX_ANSWER = 512 * 1024

_OPERATION, _END, _PRINTER = 0x01, 0x03, 0x04  # group tags
_URI, _CHARSET, _LANGUAGE, _KEYWORD, _NAME = 0x45, 0x47, 0x48, 0x44, 0x42
_INTEGER, _BOOLEAN, _ENUM = 0x21, 0x22, 0x23
_BEGIN, _STOP = 0x34, 0x37  # a collection: values with members of their own (skipped)
_WITH_LANGUAGE = (0x35, 0x36)


class IppError(Exception):
    """The printer can't be asked, or says no; the message is for people."""


@dataclass(frozen=True)
class Endpoint:
    scheme: str  # http or https (how IPP travels)
    path: str

    def url(self, host: str) -> str:
        return f"{self.scheme}://{_bracket(host)}:{PORT}{self.path}"

    def uri(self, host: str) -> str:
        return f"{'ipps' if self.scheme == 'https' else 'ipp'}://{_bracket(host)}:{PORT}{self.path}"


def _bracket(host: str) -> str:
    return f"[{host}]" if ":" in host else host


def encode(operation: int, uri: str, keywords: dict[str, list[str]] | None = None) -> bytes:
    """A request about the printer at `uri`."""
    out = bytearray(struct.pack(">BBHI", 1, 1, operation, 1))
    out.append(_OPERATION)

    def add(tag: int, name: str, value: str) -> None:
        n, v = name.encode(), value.encode()
        out.extend(struct.pack(">BH", tag, len(n)) + n + struct.pack(">H", len(v)) + v)

    add(_CHARSET, "attributes-charset", "utf-8")
    add(_LANGUAGE, "attributes-natural-language", "en")
    add(_URI, "printer-uri", uri)
    add(_NAME, "requesting-user-name", "kastellan")
    for name, values in (keywords or {}).items():
        for i, value in enumerate(values):
            add(_KEYWORD, name if i == 0 else "", value)
    out.append(_END)
    return bytes(out)


def _value(tag: int, raw: bytes) -> Any:
    if tag < 0x20:
        return None  # "unknown", "no value", "unsupported"
    if tag in (_INTEGER, _ENUM):
        return struct.unpack(">i", raw)[0]
    if tag == _BOOLEAN:
        return raw != b"\x00"
    if tag in _WITH_LANGUAGE:  # a length and the language, a length and the text
        skip = 2 + struct.unpack_from(">H", raw)[0]
        size = struct.unpack_from(">H", raw, skip)[0]
        raw = raw[skip + 2 : skip + 2 + size]
    return raw.decode("utf-8", errors="replace")


def decode(body: bytes) -> tuple[int, dict[str, list[Any]]]:
    """An answer: its status (below 0x100: fine) and the printer's attributes, each a list of
    values. ValueError when it isn't IPP."""
    try:
        status = struct.unpack_from(">H", body, 2)[0]
        at, group, depth, name = 8, 0, 0, ""
        out: dict[str, list[Any]] = {}
        while True:
            tag = body[at]
            at += 1
            if tag == _END:
                return status, out
            if tag < 0x10:
                group, name = tag, ""
                continue
            size = struct.unpack_from(">H", body, at)[0]
            own = body[at + 2 : at + 2 + size]
            at += 2 + size
            size = struct.unpack_from(">H", body, at)[0]
            raw = body[at + 2 : at + 2 + size]
            if len(raw) != size:
                raise ValueError("cut short")
            at += 2 + size
            if tag == _BEGIN:
                depth += 1
            elif tag == _STOP:
                depth -= 1
            elif depth == 0:
                name = own.decode("ascii", errors="replace") or name
                if group == _PRINTER:
                    out.setdefault(name, []).append(_value(tag, raw))
    except (IndexError, struct.error) as e:
        raise ValueError("not an IPP answer") from e


async def _post(client: httpx.AsyncClient, url: str, content: bytes) -> tuple[int, bytes]:
    headers = {"Content-Type": "application/ipp", "Accept-Encoding": "identity"}
    async with client.stream("POST", url, content=content, headers=headers) as r:
        body = bytearray()
        async for chunk in r.aiter_bytes():
            body += chunk
            if len(body) > MAX_ANSWER:
                raise IppError("its IPP answer is too large")
        return r.status_code, bytes(body)


async def printer_attributes(
    client: httpx.AsyncClient, host: str, wanted: list[str], known: Endpoint | None = None
) -> tuple[Endpoint, dict[str, list[Any]]]:
    """What the printer says about itself, and where it answered (`known`: where it did last
    time, tried first). IppError when it doesn't."""
    tries = [Endpoint(s, p) for s in ("http", "https") for p in PATHS]
    if known in tries:
        tries.remove(known)
        tries.insert(0, known)
    why, dead = "", set()
    for at in tries:
        if at.scheme in dead:
            continue
        try:
            request = encode(GET_PRINTER_ATTRIBUTES, at.uri(host), {"requested-attributes": wanted})
            http, body = await _post(client, at.url(host), request)
        except (httpx.ReadTimeout, httpx.ReadError, httpx.RemoteProtocolError):
            # On a wrong path an HP of 2011 never answers; others may just hang up.
            why = why or "it doesn't answer IPP"
            continue
        except (httpx.TransportError, httpx.InvalidURL) as e:
            dead.add(at.scheme)  # nothing (of that kind) on the port: another path won't help
            why = why or f"no answer on port {PORT} ({type(e).__name__})"
            continue
        if http == 426:  # "upgrade": only over https
            dead.add(at.scheme)
            why = why or "it wants IPP over https"
        elif http in (401, 403):
            why = "it wants a login for IPP"
        elif http != 200:
            why = f"IPP answered HTTP {http}"
        else:
            try:
                status, attributes = decode(body)
            except ValueError as e:
                why = str(e)
                continue
            if status < 0x100 and "printer-state" in attributes:
                return at, attributes
            why = f"IPP status 0x{status:04x}"
    raise IppError(why)


async def identify(client: httpx.AsyncClient, host: str, at: Endpoint) -> None:
    """Have the printer show itself (it blinks, beeps or lights its display, as it chooses)."""
    try:
        http, body = await _post(client, at.url(host), encode(IDENTIFY_PRINTER, at.uri(host)))
        status = decode(body)[0] if http == 200 else 0x500
    except (httpx.HTTPError, ValueError) as e:
        raise IppError("the printer doesn't answer") from e
    if status >= 0x100:
        raise IppError("the printer refused")
