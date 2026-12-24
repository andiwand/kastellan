"""TP-Link Easy Smart switches (TL-SG105E, TL-SG108E, TL-SG108PE, ...), through their web page:
model and firmware, and each port's link, speed and packets. Read only.

These switches have one admin login, no read-only user and no HTTPS: the password crosses the
network as it is. Older firmware remembers who signed in by address, without a cookie
(CVE-2017-17746), so while Kastellan is signed in, everything behind the hub's address is. So a
reading is short: sign in, three pages, and always sign out again.

The pages hold their values as JavaScript (`all_info = {state:[...], ...}`); only the needed
arrays are taken, and a page that doesn't have them is an error, never a guess.
"""

from __future__ import annotations

import asyncio
import contextlib
import html
import logging
import re
from typing import Any

import httpx

from . import links

log = logging.getLogger(__name__)

EVERY = 900  # seconds between readings: each is a sign-in with the admin's password
REFUSED_WAIT = 3600  # after a refused password: not again for this long
TIMEOUT = 8  # seconds for one answer
WITHIN = 40  # and for a whole reading
MAX_PAGE = 256 * 1024
MAX_PORTS = 64

# The codes of a port's speed, set (1: auto) and actual (0: no link).
SPEEDS = {2: (10, "half"), 3: (10, "full"), 4: (100, "half"), 5: (100, "full"), 6: (1000, "full")}


class SwitchError(Exception):
    """It can't be read, in words for the page."""


class LoginRefused(SwitchError):
    pass


def _numbers(page: str, name: str, count: int) -> list[int] | None:
    """The array `name` of a page (`name:[1,2]` or `name = new Array(1,2)`), which must have at
    least `count` numbers (the firmware pads them with zeros); None when it isn't there."""
    m = re.search(rf"\b{name}\s*[:=]\s*(?:new\s+Array\s*\(|\[)([\s\d,-]*)[\])]", page)
    if m is None:
        return None
    values = [int(v) for v in re.findall(r"-?\d+", m[1])]
    return values if len(values) >= count else None


def _text(page: str, name: str) -> str | None:
    m = re.search(rf"""\b{name}\s*:\s*\[?\s*(["'])(.*?)\1""", page, re.DOTALL)
    if m is None:
        return None
    return re.sub(r"[\x00-\x1f\x7f]+", " ", html.unescape(m[2])).strip()[:80] or None


def _count(page: str) -> int:
    m = re.search(r"\bmax_port_num\s*=\s*(\d+)", page)
    count = int(m[1]) if m else 0
    if not 1 <= count <= MAX_PORTS:
        raise SwitchError("its port page isn't one Kastellan knows (no number of ports)")
    return count


def parse(system: str, settings: str, statistics: str) -> dict[str, Any]:
    """A reading from the three pages: System Info, Port Setting, Port Statistics."""
    hardware = _text(system, "hardwareStr")
    model = re.match(r"(\S+)\s+([\d.]+)$", hardware or "")  # "TL-SG108E 1.0"
    n = _count(settings)
    enabled = _numbers(settings, "state", n)
    wanted, actual = _numbers(settings, "spd_cfg", n), _numbers(settings, "spd_act", n)
    if enabled is None or wanted is None or actual is None:
        raise SwitchError("its Port Setting page isn't one Kastellan knows")
    # Four a port: sent, sent bad, received, received bad.
    packets = _numbers(statistics, "pkts", 4 * n) if _count(statistics) == n else None
    if packets is None:
        raise SwitchError("its Port Statistics page isn't one Kastellan knows")
    ports = []
    for i in range(n):
        speed, duplex = SPEEDS.get(actual[i], (None, None))
        limit = SPEEDS.get(wanted[i], (None, None))
        sent, sent_bad, received, received_bad = packets[4 * i : 4 * i + 4]
        ports.append(
            links.port(
                str(i + 1),
                actual[i] != 0,
                speed,
                duplex,
                enabled=enabled[i] != 0,
                configured="auto" if wanted[i] == 1 else f"{limit[0]} {limit[1]}" if limit[0] else None,
                limit=limit[0],
                good=sent + received,
                bad=sent_bad + received_bad,
            )
        )
    return {
        "model": model[1] if model else hardware,
        "hardware": model[2] if model else None,
        "firmware": _text(system, "firmwareStr"),
        "name": _text(system, "descriStr"),
        "ports": ports,
    }


async def _get(client: httpx.AsyncClient, method: str, path: str, **more: Any) -> tuple[int, str]:
    async with client.stream(method, path, **more) as r:
        body = bytearray()
        async for chunk in r.aiter_bytes():
            body += chunk
            if len(body) > MAX_PAGE:
                raise SwitchError("its answer is too large")
        return r.status_code, body.decode("utf-8", "replace")


def _login_page(status: int, page: str) -> bool:
    return status in (401, 403) or "logon.cgi" in page


async def read(
    host: str,
    port: int,
    user: str,
    password: str,
    transport: httpx.AsyncBaseTransport | None = None,  # tests
) -> dict[str, Any]:
    """Sign in, read, sign out. LoginRefused or SwitchError when that fails."""
    at = f"http://[{host}]:{port}" if ":" in host else f"http://{host}:{port}"
    # No proxy from the environment, no redirects: the password goes to this address only.
    async with httpx.AsyncClient(
        base_url=at,
        timeout=TIMEOUT,
        transport=transport,
        trust_env=False,
        headers={"Referer": f"{at}/"},
    ) as client:
        try:
            async with asyncio.timeout(WITHIN):
                login = {"username": user, "password": password, "logon": "Login"}
                signed_in = True  # perhaps, from here on: sign out whatever happens
                try:
                    _, answer = await _get(client, "POST", "/logon.cgi", data=login)
                    status, system = await _get(client, "GET", "/SystemInfoRpm.htm")
                    if _login_page(status, system):
                        signed_in = False
                        code = re.search(r"(?:errType\s*=|logonInfo\s*=\s*new\s+Array\s*\()\s*(\d+)", answer)
                        said = f" (its code {code[1]})" if code and code[1] != "0" else ""
                        raise LoginRefused(f"the switch refused the login{said}")
                    if status != 200 or "info_ds" not in system:
                        raise SwitchError("this doesn't look like a TP-Link Easy Smart switch")
                    pages = [system]
                    for path in ("/PortSettingRpm.htm", "/PortStatisticsRpm.htm"):
                        status, page = await _get(client, "GET", path)
                        if _login_page(status, page):
                            raise SwitchError("the switch ended the session (someone else signed in?)")
                        if status != 200:
                            raise SwitchError(f"{path} answered with HTTP {status}")
                        pages.append(page)
                    return parse(*pages)
                finally:
                    if signed_in:
                        with contextlib.suppress(httpx.HTTPError, SwitchError):
                            await _get(client, "GET", "/Logout.htm")
        except TimeoutError as e:
            raise SwitchError("the switch answers too slowly") from e
        except (httpx.HTTPError, httpx.InvalidURL) as e:
            raise SwitchError(f"no answer from the switch ({type(e).__name__})") from e
