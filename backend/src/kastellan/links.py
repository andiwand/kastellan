"""Ethernet ports: the speed each really links at, and whether it is the speed it should be.

A bad cable, splitter or port makes a gigabit link fall back to 100 Mbit/s and says nothing. The
ports come from OpenWrt devices (openwrt/client.py) and TP-Link Easy Smart switches
(easysmart.py), as the same small dicts (`port`). `Store` remembers the fastest each port linked
at (`<data>/links.json`) and how its bad packets grow; `problems` turns that into warnings.

What a port should link at (`expected`): the speed set in config.yaml (`ports:`), else the
fastest seen on it or the fastest both ends say they can, and never more than it is set to on the
device itself.
"""

from __future__ import annotations

import json
import logging
import os
import threading
from collections.abc import Collection
from datetime import datetime, timedelta
from itertools import pairwise
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .alarms import Problem, Severity
from .monitor import State

if TYPE_CHECKING:
    from .config import Device
    from .hub import Hub

log = logging.getLogger(__name__)

# Bad packets "keep rising": in several readings within the window, and more than a handful.
ERRORS_WINDOW = timedelta(hours=2)
ERRORS_RISES = 3
ERRORS_MIN = 50

# An older reading says nothing about now (OpenWrt: every 2 minutes, a switch: every 15).
ROUTER_MAX_AGE, SWITCH_MAX_AGE = timedelta(minutes=10), timedelta(minutes=50)

Sample = tuple[datetime, int]


def port(
    id: str,
    up: bool | None,
    speed: int | None = None,
    duplex: str | None = None,
    *,
    enabled: bool = True,
    configured: str | None = None,
    limit: int | None = None,
    common: int | None = None,
    good: int | None = None,
    bad: int | None = None,
) -> dict[str, Any]:
    """One port's reading. `speed` in Mbit/s; `configured`: "auto" or what the device fixes it
    to; `limit`: the speed that is; `common`: the fastest both ends say they can."""
    return {
        "id": id,
        "up": up,
        "speed": speed if up else None,
        "duplex": duplex if up else None,
        "enabled": enabled,
        "configured": configured,
        "limit": limit,
        "common": common if up else None,
        "good": good,
        "bad": bad,
    }


def reading(device: Device, status: Any) -> tuple[list[dict[str, Any]] | None, datetime | None]:
    """A device's ports and when they were read, whichever way it is read."""
    if device.easysmart is not None:
        return (status.switch or {}).get("ports"), status.switch_checked
    return (status.router or {}).get("ports"), status.router_checked


class Store:
    """What each port did before: the fastest link seen, since when it is slow, its bad packets."""

    def __init__(self, folder: Path) -> None:
        self.path = folder / "links.json"
        self._lock = threading.Lock()
        self._data: dict[str, dict[str, Any]] = {}
        self._bad: dict[tuple[str, str], list[Sample]] = {}
        try:
            data = json.loads(self.path.read_text())
            for id, entry in data.items():
                ports = {
                    str(p): {
                        "best": int(v["best"]) if v.get("best") else None,
                        "slow_since": datetime.fromisoformat(v["slow_since"]).isoformat()
                        if v.get("slow_since")
                        else None,
                    }
                    for p, v in entry["ports"].items()
                }
                self._data[str(id)] = {"host": str(entry["host"]), "ports": ports}
        except FileNotFoundError:
            pass
        except (OSError, ValueError, TypeError, KeyError, AttributeError) as e:
            log.warning("cannot read %s (%s); starting afresh", self.path, e)
            self._data = {}

    def _port(self, id: str, pid: str) -> dict[str, Any]:
        return self._data.get(id, {}).get("ports", {}).get(pid) or {}

    def expected(self, id: str, device: Device, p: dict[str, Any]) -> int | None:
        """What this port should link at (Mbit/s); None when nothing says so yet."""
        own = device.ports.get(p["id"])
        if own and own.speed:
            return own.speed
        known = [s for s in (self._port(id, p["id"]).get("best"), p.get("common")) if s]
        if not known:
            return None
        return min(max(known), p["limit"]) if p.get("limit") else max(known)

    def slow(self, id: str, device: Device, p: dict[str, Any]) -> bool:
        expected = self.expected(id, device, p)
        return bool(p["up"] and p["speed"] and expected and p["speed"] < expected)

    def slow_since(self, id: str, pid: str) -> datetime | None:
        since = self._port(id, pid).get("slow_since")
        return datetime.fromisoformat(since) if since else None

    def note(
        self,
        id: str,
        device: Device,
        ports: list[dict[str, Any]],
        now: datetime,
        asleep: Collection[str] = (),
    ) -> bool:
        """Take a reading; whether there is something new to save. `asleep`: the devices that are
        off now and may be (a PC then links slowly, for wake-on-LAN): no fault."""
        old = self._data.get(id)
        if old is None or old["host"] != device.host:  # new, or another device
            old = {"host": device.host, "ports": {}}
            for key in [k for k in self._bad if k[0] == id]:
                del self._bad[key]
        entry = {"host": device.host, "ports": dict(old["ports"])}
        self._data[id] = entry
        for p in ports:
            was = old["ports"].get(p["id"]) or {"best": None, "slow_since": None}
            new = {**was, "best": max(was["best"] or 0, p["speed"] or 0) or None}
            entry["ports"][p["id"]] = new
            own = device.ports.get(p["id"])
            slow = self.slow(id, device, p) and not (own and own.device in asleep)
            new["slow_since"] = (was["slow_since"] or now.isoformat(timespec="seconds")) if slow else None
            if p["bad"] is not None:
                samples = [s for s in self._bad.get((id, p["id"]), []) if now - s[0] <= ERRORS_WINDOW]
                if samples and p["bad"] < samples[-1][1]:  # it restarted: the counter began anew
                    samples = []
                self._bad[(id, p["id"])] = [*samples, (now, p["bad"])]
        return entry != old

    def rising(self, id: str, pid: str) -> int:
        """How many bad packets came lately, when they keep coming; else 0."""
        samples = self._bad.get((id, pid), [])
        steps = [b[1] - a[1] for a, b in pairwise(samples)]
        total = sum(steps)
        return total if total >= ERRORS_MIN and sum(s > 0 for s in steps) >= ERRORS_RISES else 0

    def dump(self) -> str:
        """What to save: taken at once, before a thread writes it (`save`)."""
        return json.dumps(self._data, separators=(",", ":"))

    def save(self, text: str) -> None:
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_name(f".{self.path.name}.{os.getpid()}.tmp")
            tmp.write_text(text)
            tmp.replace(self.path)

    def forget(self, keep: set[str]) -> None:
        """Devices no longer in the config."""
        for id in set(self._data) - keep:
            del self._data[id]
        for key in [k for k in self._bad if k[0] not in keep]:
            del self._bad[key]

    def view(self, id: str, device: Device, status: Any) -> list[dict[str, Any]] | None:
        """The ports as the app shows them, with their names from config.yaml."""
        ports, _ = reading(device, status)
        if not ports:
            return None
        out = []
        for p in ports:
            own = device.ports.get(p["id"])
            out.append(
                {
                    **{k: v for k, v in p.items() if k not in ("limit", "common")},
                    "name": own.name if own else "",
                    "device": own.device if own else None,
                    "wanted": own.speed if own else None,
                    "expected": self.expected(id, device, p),
                    "slow": self.slow(id, device, p) and self.slow_since(id, p["id"]) is not None,
                    "errors": self.rising(id, p["id"]),
                }
            )
        return out


def say(mbit: int) -> str:
    return f"{mbit / 1000:g} Gbit/s" if mbit >= 1000 else f"{mbit} Mbit/s"


def asleep(hub: Hub) -> set[str]:
    """The devices that are off or asleep now, and may be."""
    return {
        id
        for id, device in hub.config.devices.items()
        if not device.always_on
        and (status := hub.monitor.status.get(id)) is not None
        and status.state is State.DOWN
    }


def problems(hub: Hub, now: datetime, unjudged: set[str]) -> list[Problem]:
    """Ports that link slower than they should, or whose bad packets keep rising (warnings)."""
    out: list[Problem] = []
    muted, off = hub.alarms.muted_now(now), asleep(hub)
    for id, device in hub.config.devices.items():
        status = hub.monitor.status.get(id)
        if id in muted or status is None or (device.openwrt is None and device.easysmart is None):
            continue
        ports, checked = reading(device, status)
        max_age = SWITCH_MAX_AGE if device.easysmart else ROUTER_MAX_AGE
        if ports is None or checked is None or checked < hub.started or now - checked > max_age:
            unjudged.add(f"link:{id}:*")
            continue
        for p in ports:
            own = device.ports.get(p["id"])
            other = hub.config.devices.get(own.device) if own and own.device else None
            hangs = (own.name if own else "") or (other.name if other else "")
            where = f"port {p['id']}" + (f" ({hangs})" if hangs else "")
            what = f"{hub.config.label(id)}: {where}"
            key = f"link:{id}:{p['id']}"
            since = hub.links.slow_since(id, p["id"])
            expected = hub.links.expected(id, device, p)
            if since and hub.links.slow(id, device, p) and not (own and own.device in off):
                if checked - since >= timedelta(seconds=hub.config.alarms.down_after):
                    title = f"{what} links at {say(p['speed'])} instead of {say(expected or 0)}"
                    detail = "Check the cable, any splitter or wall socket, and the port at the other end"
                    out.append(Problem(f"{key}:slow", Severity.WARNING, id, what, title, detail, since))
                else:
                    unjudged.add(f"{key}:slow")
            if bad := hub.links.rising(id, p["id"]):
                title = f"{what} keeps getting bad packets"
                detail = f"{bad} in the last two hours: usually the cable or a plug"
                out.append(Problem(f"{key}:errors", Severity.WARNING, id, what, title, detail))
    return out
