"""Printers (kind printer): their state, ink or toner, firmware and page count, asked every
`EVERY` seconds without a login.

- IPP (ipp.py) says how a printer is: its state and why, and its supplies.
- An HP's own status pages (LEDM: XML under /DevMgmt) add what it leaves out of IPP: firmware,
  pages, which cartridge is the trouble and which ones it takes, whether an admin password is set.
- SNMP adds the page count where nothing else has it (an Epson).

A printer may be asleep or off (`always_on` is false by default for printers): what it said last
stays, marked by its time, and says nothing new for the alarms. `Store` keeps the last reading and
the levels over time (`<data>/printers.json`), for when a colour runs out and pages a month.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import threading
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx

from . import ipp, snmp
from .alarms import Problem, Severity
from .config import Kind

if TYPE_CHECKING:
    from .hub import Hub

log = logging.getLogger(__name__)

EVERY = 300  # seconds between readings
LOOK_EVERY = 5  # and between looks for one just added to the config
FIND_EVERY = 300  # and between looks for new printers (mdns.py)
MAX_AGE = timedelta(minutes=15)  # an older reading says nothing about now
WITHIN = 60  # seconds for one printer, all its answers together
TIMEOUT = 5  # seconds for one answer
MAX_PAGE = 512 * 1024

STATES = {3: "idle", 4: "printing", 5: "stopped"}
ATTRIBUTES = [
    "printer-state",
    "printer-state-reasons",
    "printer-is-accepting-jobs",
    "queued-job-count",
    "printer-make-and-model",
    "printer-info",
    "printer-device-id",
    "printer-uuid",
    "printer-firmware-string-version",
    "printer-impressions-completed",
    "operations-supported",
    "marker-names",
    "marker-types",
    "marker-colors",
    "marker-levels",
]

# Why a printer has stopped (RFC 8011's printer-state-reasons), as people say it.
WORDS = {
    "media-jam": "paper jam",
    "media-empty": "out of paper",
    "media-needed": "it needs paper",
    "cover-open": "a cover is open",
    "door-open": "a door is open",
    "interlock-open": "a door is open",
    "input-tray-missing": "a paper tray is missing",
    "output-tray-missing": "the output tray is missing",
    "output-area-full": "the output tray is full",
    "marker-supply-empty": "out of ink or toner",
    "marker-supply-missing": "a cartridge is missing",
    "toner-empty": "out of toner",
    "marker-waste-full": "its waste tank is full",
    "marker-failure": "its print head has failed",
    "fuser-over-temp": "its fuser is too hot",
    "fuser-under-temp": "its fuser is too cold",
    "opc-life-over": "its drum is worn out",
    "paused": "it is paused",
    "stopped": "it doesn't say why",
}
EMPTY = {"marker-supply-empty", "toner-empty"}
PAPER = {"media-empty", "media-needed", "media-low"}
# Not a trouble by themselves.
QUIET = {"none", "connecting-to-device", "shutdown", "power-save", "identify-printer-requested"}

LETTERS = {"K": "black", "C": "cyan", "M": "magenta", "Y": "yellow"}


def _text(value: Any, longest: int = 80) -> str | None:
    """A printer's own words, in bounds; None when there are none."""
    if not isinstance(value, str):
        return None
    return re.sub(r"[\x00-\x1f\x7f]+", " ", value).strip()[:longest] or None


def _supplies(a: dict[str, list[Any]]) -> list[dict[str, Any]]:
    """Its ink, toner and waste tanks. Levels are percent; negative ones mean "can't tell"."""
    names, types = a.get("marker-names") or [], a.get("marker-types") or []
    colors, levels = a.get("marker-colors") or [], a.get("marker-levels") or []

    def nth(values: list[Any], i: int) -> Any:
        return values[i] if i < len(values) else None

    out: list[dict[str, Any]] = []
    for i, given in enumerate(names[:24]):
        name = _text(given, 60) or f"Supply {i + 1}"
        id = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or f"supply-{i + 1}"
        if any(s["id"] == id for s in out):
            id = f"{id}-{i + 1}"
        waste = "waste" in str(nth(types, i) or "").lower()
        level = nth(levels, i)
        good = type(level) is int and 0 <= level <= 100 and not waste
        out.append(
            {
                "id": id,
                "name": name[0].upper() + name[1:],
                "colors": re.findall(r"#[0-9A-Fa-f]{6}", str(nth(colors, i) or ""))[:4],
                # A waste tank's number is how full it is on some and how empty on others: its
                # state reasons say when it matters.
                "level": level if good else None,
                "waste": waste,
                "empty": good and level == 0,
                "takes": [],  # the cartridges it takes ("950XL"), where it says
            }
        )
    return out


def from_ipp(a: dict[str, list[Any]]) -> dict[str, Any]:
    """A reading from the printer's IPP attributes."""

    def first(name: str) -> Any:
        return next((v for v in a.get(name) or [] if v is not None), None)

    reasons = []
    for r in a.get("printer-state-reasons") or []:
        m = re.fullmatch(r"([a-z0-9.-]{1,60}?)(?:-(error|warning|report))?", str(r))
        if m and m[1] not in QUIET:
            reasons.append({"reason": m[1], "severity": m[2]})
    device = dict(p.split(":", 1) for p in str(first("printer-device-id") or "").split(";") if ":" in p)
    maker = device.get("MFG") or device.get("MANUFACTURER") or ""
    pages, jobs = first("printer-impressions-completed"), first("queued-job-count")
    return {
        "state": STATES.get(first("printer-state"), "unknown"),
        "reasons": reasons[:12],
        "accepting": first("printer-is-accepting-jobs") is not False,
        "jobs": jobs if type(jobs) is int and jobs >= 0 else 0,
        "maker": _text(maker, 40),
        "model": _text(first("printer-make-and-model")) or _text(device.get("MDL")),
        "name": _text(first("printer-info")),
        "uuid": (_text(first("printer-uuid")) or "").lower().removeprefix("urn:uuid:") or None,
        "firmware": _text(first("printer-firmware-string-version")),
        "firmware_date": None,
        "pages": pages if type(pages) is int and pages > 0 else None,
        "password_set": None,  # its admin password; None: it doesn't say
        "identify": ipp.IDENTIFY_PRINTER in (a.get("operations-supported") or []),
        "supplies": _supplies(a),
    }


# --- HP's own status pages ----------------------------------------------------------------------


def _local(el: ET.Element) -> str:
    return el.tag.rsplit("}", 1)[-1]


def _all(root: ET.Element, tag: str) -> list[ET.Element]:
    return [el for el in root.iter() if _local(el) == tag]


def _first(root: ET.Element | None, tag: str) -> str | None:
    found = next((el for el in root.iter() if _local(el) == tag), None) if root is not None else None
    return _text(found.text) if found is not None else None


def add_ledm(reading: dict[str, Any], pages: dict[str, ET.Element]) -> None:
    """What an HP's status pages add to a reading, by page (each may be missing)."""
    if (config := pages.get("ProductConfigDyn")) is not None:
        info = next(iter(_all(config, "ProductInformation")), None)
        version = next(iter(_all(info, "Version")), None) if info is not None else None
        reading["firmware"] = reading["firmware"] or _first(version, "Revision")
        date = _first(version, "Date") or ""
        reading["firmware_date"] = date if re.fullmatch(r"\d{4}-\d\d-\d\d", date) else None
        password = _first(info, "PasswordStatus")
        reading["password_set"] = {"set": True, "notSet": False}.get(password or "")
    if (usage := pages.get("ProductUsageDyn")) is not None:
        printed = _first(next(iter(_all(usage, "PrinterSubunit")), None), "TotalImpressions") or ""
        if printed.isdigit() and int(printed) > 0:
            reading["pages"] = int(printed)

    def of(color: str | None) -> list[dict[str, Any]]:
        """The supplies of a colour ("black": "Black ink", never "Photo black ink")."""
        return [s for s in reading["supplies"] if color and s["name"].lower().split()[0] == color.lower()]

    if (consumables := pages.get("ConsumableConfigDyn")) is not None:
        for supported in _all(consumables, "SupportedConsumable"):
            numbers = [_text(n.text, 20) for n in _all(supported, "ConsumableSelectibilityNumber")]
            # "951XL Z20" is the 951XL of another package.
            takes = list(dict.fromkeys(re.sub(r" Z\d+$", "", n) for n in numbers if n))[:4]
            for s in of(LETTERS.get(_first(supported, "ConsumableLabelCode") or "")):
                s["takes"] = takes
    if (status := pages.get("ProductStatusDyn")) is not None:
        for alert in _all(status, "Alert"):
            # A cartridge it won't print with, whatever level it still shows.
            if _first(alert, "Severity") == "Error" and _first(alert, "AlertDetailsConsumableTypeEnum") in (
                "ink",
                "inkCartridge",
                "toner",
                "tonerCartridge",
            ):
                for s in of(_first(alert, "AlertDetailsMarkerColor")):
                    s["empty"] = True


async def _ledm(client: httpx.AsyncClient, host: str) -> dict[str, ET.Element]:
    at = f"[{host}]" if ":" in host else host

    async def one(page: str) -> ET.Element | None:
        for scheme in ("http", "https"):
            try:
                async with client.stream("GET", f"{scheme}://{at}/DevMgmt/{page}.xml") as r:
                    if r.status_code != 200:
                        continue  # sent on to https, most likely
                    body = bytearray()
                    async for chunk in r.aiter_bytes():
                        body += chunk
                        if len(body) > MAX_PAGE:
                            return None
                if b"<!DOCTYPE" in body or b"<!ENTITY" in body:
                    return None
                return ET.fromstring(bytes(body))
            except (httpx.HTTPError, httpx.InvalidURL, ET.ParseError):
                continue
        return None

    names = ("ProductConfigDyn", "ProductUsageDyn", "ConsumableConfigDyn", "ProductStatusDyn")
    return {n: page for n in names if (page := await one(n)) is not None}  # one by one: it is small


async def read(host: str, before: dict[str, Any] | None = None) -> dict[str, Any]:
    """The printer now; ipp.IppError when it doesn't answer. `before`: its last reading (where
    it answered, and what a part that failed this time said then)."""
    known = ipp.Endpoint(*before["endpoint"]) if before and before.get("endpoint") else None
    try:
        async with asyncio.timeout(WITHIN), httpx.AsyncClient(timeout=TIMEOUT, verify=False) as client:
            at, attributes = await ipp.printer_attributes(client, host, ATTRIBUTES, known)
            reading = from_ipp(attributes)
            reading["endpoint"] = [at.scheme, at.path]
            if re.match(r"(hp|hewlett)\b", reading["maker"] or reading["model"] or "", re.IGNORECASE):
                add_ledm(reading, await _ledm(client, host))
            if reading["pages"] is None:
                reading["pages"] = await snmp.number(host, snmp.PAGES) or None
    except TimeoutError as e:
        raise ipp.IppError("it answers too slowly") from e
    if before and before.get("uuid") == reading["uuid"]:
        for key in ("firmware", "firmware_date", "pages", "password_set"):
            if reading[key] is None:
                reading[key] = before.get(key)
    return reading


async def identify(host: str, reading: dict[str, Any]) -> None:
    async with httpx.AsyncClient(timeout=TIMEOUT, verify=False) as client:
        await ipp.identify(client, host, ipp.Endpoint(*reading["endpoint"]))


# --- What is wrong ------------------------------------------------------------------------------


def trouble(reading: dict[str, Any]) -> list[str]:
    """Why it can't print now (its reasons), or nothing. An empty tray counts only when something
    waits to be printed: many printers at home stand without paper."""
    stopped = reading["state"] == "stopped"
    out = [
        r["reason"]
        for r in reading["reasons"]
        if (r["severity"] == "error" or (stopped and r["severity"] is None))
        and (r["reason"] not in PAPER or stopped or reading["jobs"])
    ]
    if stopped and not out:
        out = [r["reason"] for r in reading["reasons"] if r["severity"] == "warning"] or ["stopped"]
    return out


def _why(reading: dict[str, Any]) -> tuple[str, str]:
    """The trouble in words, and what else there is to say about it."""
    words, detail = [], ""
    for reason in trouble(reading):
        empty = [s for s in reading["supplies"] if s["empty"]]
        if reason in EMPTY and empty:
            words.append("out of " + " and ".join(s["name"].lower() for s in empty))
            detail = _takes(empty[0]) if len(empty) == 1 else ""
            if left := [s for s in empty if s["level"]]:
                said = ", ".join(f"{s['level']} %" for s in left)
                detail = "; ".join(p for p in (f"it won't print, though it shows {said} left", detail) if p)
        else:
            words.append(WORDS.get(reason) or reason.replace("-", " "))
    return ", ".join(dict.fromkeys(words)), detail


def _takes(s: dict[str, Any]) -> str:
    return f"takes {' or '.join(s['takes'])}" if s["takes"] else ""


def problems(hub: Hub, now: datetime, unjudged: set[str]) -> list[Problem]:
    """Printers that can't print, and ink or toner running low (warnings). A printer that is off
    or asleep says nothing new: its open alarms stay as they are."""
    out: list[Problem] = []
    muted = hub.alarms.muted_now(now)
    limits = hub.config.alarms
    for id, device in hub.config.devices.items():
        status = hub.monitor.status.get(id)
        if device.kind is not Kind.PRINTER or id in muted or status is None:
            continue
        reading, checked = status.printer, status.printer_checked
        if reading is None or checked is None or checked < hub.started or now - checked > MAX_AGE:
            unjudged.add(f"printer:{id}:*")
            continue
        name = hub.config.label(id)

        def add(key: str, what: str, title: str, detail: str = "", since: datetime | None = None) -> None:
            key = f"printer:{id}:{key}"  # noqa: B023 (called in this round of the loop only)
            out.append(Problem(key, Severity.WARNING, id, what, title, detail, since))  # noqa: B023

        since = hub.printers.troubled_since(id)
        if since is not None:
            # Seen by two readings far enough apart: putting paper in is no news.
            if checked - since >= timedelta(seconds=limits.down_after):
                why, detail = _why(reading)
                stopped = reading["state"] == "stopped"
                add("stopped", name, f"{name}{' has stopped' if stopped else ''}: {why}", detail, since)
            else:
                unjudged.add(f"printer:{id}:stopped")
        reasons = {r["reason"] for r in reading["reasons"]}
        said = since is not None and bool(EMPTY & set(trouble(reading)))
        levels = [s for s in reading["supplies"] if s["level"] is not None]
        ends = hub.printers.days_left(id, now)
        for s in levels:
            if not limits.ink_warning or s["level"] > limits.ink_warning:
                continue
            if s["empty"] and said:  # "out of black ink" says it; an open "low" doesn't "resolve"
                unjudged.add(f"printer:{id}:supply:{s['id']}")
                continue
            left = f"empty in about {weeks(ends[s['id']])}" if s["id"] in ends else ""
            detail = "; ".join(p for p in (left, _takes(s)) if p)
            what = f"{name}: {s['name'].lower()}"
            add(f"supply:{s['id']}", what, f"{what} low ({s['level']} %)", detail)
        if limits.ink_warning and not levels and {"marker-supply-low", "toner-low"} & reasons:
            add("supply:any", f"{name}: ink or toner", f"{name}: ink or toner low")
        if "marker-waste-almost-full" in reasons:
            add("waste", f"{name}: its waste tank", f"{name}: its waste tank is almost full")
    return out


def weeks(days: float) -> str:
    """ "5 days", "3 weeks", "4 months": as exact as such a forecast is."""
    n, unit = (days, "day") if days < 14 else (days / 7, "week") if days < 60 else (days / 30, "month")
    n = max(1, round(n))
    return f"{n} {unit}{'' if n == 1 else 's'}"


# --- Over time ----------------------------------------------------------------------------------

ROW_EVERY = timedelta(hours=6)
KEEP = timedelta(days=730)
REFILL = 5  # percent up at once: refilled, or a new cartridge
WINDOW = timedelta(days=180)  # the rate is from this much history at most
MIN_SPAN, MIN_DROP = timedelta(days=7), 5  # less says too little about the rate
MAX_DAYS = 365
PAGES_WINDOW, PAGES_SPAN = timedelta(days=90), timedelta(days=14)

Row = tuple[datetime, dict[str, int], int | None]


def forecast(rows: list[Row], supply: str, now: datetime) -> float | None:
    """Days until a supply is empty at the rate since it was last refilled (oldest row first)."""
    points = [(t, levels[supply]) for t, levels, _ in rows if supply in levels and now - t <= WINDOW]
    for i in range(len(points) - 1, 0, -1):
        if points[i][1] - points[i - 1][1] >= REFILL:
            points = points[i:]
            break
    if not points:
        return None
    (t0, first), (t1, last) = points[0], points[-1]
    if t1 - t0 < MIN_SPAN or first - last < MIN_DROP:
        return None
    days = last / ((first - last) / ((t1 - t0).total_seconds() / 86400))
    return round(days, 1) if days <= MAX_DAYS else None


def pages_a_month(rows: list[Row], now: datetime) -> int | None:
    """Pages in 30 days, from the last three months; None before two weeks are known."""
    points = [(t, pages) for t, _, pages in rows if pages is not None and now - t <= PAGES_WINDOW]
    for i in range(len(points) - 1, 0, -1):
        if points[i][1] < points[i - 1][1]:  # the counter began anew
            points = points[i:]
            break
    if not points or points[-1][0] - points[0][0] < PAGES_SPAN:
        return None
    days = (points[-1][0] - points[0][0]).total_seconds() / 86400
    return round((points[-1][1] - points[0][1]) / days * 30)


class Store:
    """Each printer's last reading and its levels over time. Files are written in a thread."""

    def __init__(self, folder: Path) -> None:
        self.path = folder / "printers.json"
        self._lock = threading.Lock()
        self._data: dict[str, dict[str, Any]] = {}
        self._rows: dict[str, list[Row]] = {}
        try:
            data = json.loads(self.path.read_text())
            for id, entry in data.items():
                rows = [
                    (datetime.fromisoformat(t), {str(k): int(v) for k, v in levels.items()}, pages)
                    for t, levels, pages in entry["rows"]
                ]
                datetime.fromisoformat(entry["checked"])
                self._data[id], self._rows[id] = entry, rows
        except FileNotFoundError:
            pass
        except (OSError, ValueError, TypeError, KeyError, AttributeError) as e:
            log.warning("cannot read %s (%s); starting afresh", self.path, e)

    def last(self, id: str, host: str) -> tuple[dict[str, Any], datetime] | None:
        """What this printer (still at this address) said last, and when."""
        entry = self._data.get(id)
        if entry is None or entry["host"] != host:
            return None
        return entry["reading"], datetime.fromisoformat(entry["checked"])

    def troubled_since(self, id: str) -> datetime | None:
        since = (self._data.get(id) or {}).get("troubled_since")
        return datetime.fromisoformat(since) if since else None

    def note(self, id: str, host: str, reading: dict[str, Any], now: datetime) -> bool:
        """Take a reading; whether there is something new to save."""
        old = self._data.get(id)
        if old is not None and (old["host"], old["reading"].get("uuid")) != (host, reading["uuid"]):
            old = None  # another printer
            self._rows.pop(id, None)
        since = (old or {}).get("troubled_since") or now.isoformat(timespec="seconds")
        rows = self._rows.setdefault(id, [])
        levels = {s["id"]: s["level"] for s in reading["supplies"] if s["level"] is not None}
        last = rows[-1] if rows else None
        refilled = last is not None and any(v - last[1].get(k, v) >= REFILL for k, v in levels.items())
        added = last is None or refilled or now - last[0] >= ROW_EVERY
        if added:
            rows.append((now, levels, reading["pages"]))
            self._rows[id] = [r for r in rows if now - r[0] <= KEEP]
        self._data[id] = {
            "host": host,
            "checked": now.isoformat(timespec="seconds"),
            "reading": reading,
            "troubled_since": since if trouble(reading) else None,
        }
        return added or old is None or old["reading"] != reading

    def save(self) -> None:
        with self._lock:
            data = {
                id: {
                    **entry,
                    "rows": [[t.isoformat(timespec="seconds"), v, p] for t, v, p in self._rows.get(id, [])],
                }
                for id, entry in list(self._data.items())
            }
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_name(f".{self.path.name}.{os.getpid()}.tmp")
            tmp.write_text(json.dumps(data, separators=(",", ":")))
            tmp.replace(self.path)

    def forget(self, keep: set[str]) -> None:
        """Printers no longer in the config."""
        for id in set(self._data) - keep:
            del self._data[id]
            self._rows.pop(id, None)

    def days_left(self, id: str, now: datetime) -> dict[str, float]:
        """Days until empty, per supply that has a rate."""
        rows = self._rows.get(id, [])
        supplies = rows[-1][1] if rows else {}
        return {s: d for s in supplies if (d := forecast(rows, s, now)) is not None}

    def view(self, id: str, reading: dict[str, Any] | None, now: datetime, low: int) -> dict[str, Any] | None:
        """A reading as the app shows it. `low`: the level that raises an alarm."""
        if reading is None:
            return None
        ends = self.days_left(id, now)
        why = _why(reading)[0] if trouble(reading) else None
        return {
            **{k: v for k, v in reading.items() if k not in ("endpoint", "uuid", "maker", "reasons")},
            "why": why,
            "supplies": [
                {
                    **s,
                    "low": low > 0 and s["level"] is not None and s["level"] <= low,
                    "days_left": ends.get(s["id"]),
                }
                for s in reading["supplies"]
            ],
            "pages_month": pages_a_month(self._rows.get(id, []), now),
        }
