"""Wi-Fi across every access point Kastellan has a login on (OpenWrt, FRITZ!Box): the networks
by name, the radios, what the radios hear, and a channel plan from that.

Networks: the same name (SSID) on several access points is one network, wherever it runs;
passwords are compared by fingerprint (an HMAC with a key of Kastellan's), never shown.

Diagnostics come from scans (OpenWrt's `scan` ability: iwinfo scan and survey; a scan can make
clients pause a moment, so it runs on request): per radio the neighbouring networks (name,
channel, width, signal), how busy each channel was, and which of our own access points it hears.
Scans are kept (`<data>/wifi/scans.jsonl`, 30 days), since one scan is a moment.

The channel plan is a suggestion (`plan`): each band on its own, our radios apart from each
other first (they hear each other best), then away from loud neighbours and busy channels;
2.4 GHz only on 1, 6 or 11 at 20 MHz; 5 GHz in whole blocks of the radio's width; DFS channels
(radar: the radio must listen first and may have to move) only when asked. Every radio gets its
reason. Nothing is changed unless an admin applies it, one access point at a time with its
rollback.
"""

from __future__ import annotations

import contextlib
import itertools
import json
import os
import re
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

KEEP_SCANS = 30 * 86400
CH24 = (1, 6, 11)
# 5 GHz blocks by width: the channels each block covers.
BLOCKS = {
    20: [
        [c]
        for c in (
            36,
            40,
            44,
            48,
            52,
            56,
            60,
            64,
            100,
            104,
            108,
            112,
            116,
            120,
            124,
            128,
            132,
            136,
            140,
            144,
            149,
            153,
            157,
            161,
            165,
        )
    ],
    40: [[c, c + 4] for c in (36, 44, 52, 60, 100, 108, 116, 124, 132, 140, 149, 157)],
    80: [[c, c + 4, c + 8, c + 12] for c in (36, 52, 100, 116, 132, 149)],
    160: [[c + 4 * i for i in range(8)] for c in (36, 100)],
}
DFS = set(range(52, 145))
OWN_ASSUMED = -55  # dBm: two of our access points that don't report hearing each other


def width_of(htmode: str | None, band: str | None) -> int:
    m = re.search(r"(\d+)", htmode or "")
    if m:
        return int(m.group(1))
    return 20 if band == "2g" else 80


def span(channel: int, width: int, band: str) -> tuple[float, float]:
    """The frequency range (MHz) a network on `channel` with `width` occupies."""
    if band == "2g":
        centre = 2407 + 5 * channel if channel < 14 else 2484
        return centre - max(width, 20) / 2 - 1, centre + max(width, 20) / 2 + 1
    block = next((b for b in BLOCKS.get(width, BLOCKS[20]) if channel in b), [channel])
    low, high = 5000 + 5 * block[0] - 10, 5000 + 5 * block[-1] + 10
    return low, high


def overlap(a: tuple[float, float], b: tuple[float, float]) -> bool:
    return a[0] < b[1] and b[0] < a[1]


def loudness(signal: float | None) -> float:
    """How much a network at `signal` dBm disturbs (dB above the noise, roughly)."""
    if signal is None:
        return 0.0
    return max(0.0, float(signal) + 92)


@dataclass
class Radio:
    device: str
    radio: str  # OpenWrt's radio section, or a FRITZ!Box's "wlanN"
    band: str  # 2g, 5g
    channel: int | None  # None: automatic
    width: int
    neighbours: list[dict[str, Any]] = field(default_factory=list)  # from its scan
    busy: dict[int, int] = field(default_factory=dict)  # channel -> percent (survey)
    allowed: list[int] | None = None  # channels it may use (freqlist); None: unknown
    hears: dict[str, float] = field(default_factory=dict)  # our other radios (device/radio) -> dBm
    htmode: str | None = None  # OpenWrt's (HE80, VHT40, ...); None for a FRITZ!Box

    @property
    def key(self) -> str:
        return f"{self.device}/{self.radio}"


def candidates(r: Radio, dfs: bool) -> list[int]:
    """Primary channels the radio could move to (whole blocks within what it may use)."""
    if r.allowed is None:
        return [r.channel] if r.channel else []  # never guess the radio's regulatory limits
    if r.band == "2g":
        return [c for c in CH24 if c in r.allowed]
    out = []
    for block in BLOCKS.get(r.width, BLOCKS[20]):
        if not dfs and any(c in DFS for c in block):
            continue
        if any(c not in r.allowed for c in block):
            continue
        # A channel within the block it is on now stays (36 and 44 are the same 80 MHz).
        out.append(r.channel if r.channel in block else block[0])
    return out


def cost(
    r: Radio,
    channel: int,
    others: dict[str, int],
    radios: dict[str, Radio],
    names: dict[str, str] | None = None,
) -> tuple[float, list[str]]:
    """How much `r` would suffer on `channel` (with our other radios on `others`), and why."""
    width = 20 if r.band == "2g" else r.width
    mine = span(channel, width, r.band)
    total, why = 0.0, []
    near = [
        n
        for n in r.neighbours
        if n.get("channel") and overlap(mine, span(int(n["channel"]), int(n.get("width") or 20), r.band))
    ]
    if near:
        louder = sum(loudness(n.get("signal")) for n in near)
        total += louder
        strongest = max((n.get("signal") or -100) for n in near)
        why.append(f"{len(near)} network{'s' if len(near) != 1 else ''} next door (loudest {strongest} dBm)")
    busy = [r.busy[c] for c in r.busy if overlap(mine, span(c, 20, r.band))]
    if busy:
        total += max(busy) * 0.5
        if max(busy) >= 30:
            why.append(f"busy {max(busy)}% of the time")
    for key, ch in others.items():
        o = radios[key]
        if o.band != r.band or key == r.key:
            continue
        if overlap(mine, span(ch, 20 if o.band == "2g" else o.width, o.band)):
            heard = r.hears.get(key, o.hears.get(r.key, OWN_ASSUMED))
            total += 2 * loudness(heard)
            who = (names or {}).get(o.device, o.device)
            how = f"{heard:.0f} dBm" if key in r.hears or r.key in o.hears else "not scanned: assumed near"
            why.append(f"shares it with {who} ({how})")
    return total, why


@dataclass
class Suggestion:
    device: str
    radio: str
    band: str
    current: int | None
    channel: int
    width: int
    htmode: str | None
    reason: str
    before: float
    after: float

    def view(self) -> dict[str, Any]:
        return self.__dict__ | {"change": self.current != self.channel or self.htmode is not None}


def _assign(mine: list[Radio], by_key: dict[str, Radio], dfs: bool) -> tuple[dict[str, int], float] | None:
    """The best channel for each of `mine` (one band) and its total disturbance."""
    options = [candidates(r, dfs) or ([r.channel] if r.channel else []) for r in mine]
    if any(not o for o in options):
        return None

    def score(choice: dict[str, int]) -> float:
        return sum(cost(by_key[k], ch, choice, by_key)[0] for k, ch in choice.items())

    combos = 1
    for o in options:
        combos *= len(o)
    best: dict[str, int] = {}
    best_score: float | None = None
    if combos <= 20000:
        for combo in itertools.product(*options):
            choice = {r.key: c for r, c in zip(mine, combo, strict=True)}
            sc = score(choice)
            # Ties: keep what is set now (no change for nothing).
            sc += 0.01 * sum(1 for r, c in zip(mine, combo, strict=True) if r.channel != c)
            if best_score is None or sc < best_score:
                best, best_score = choice, sc
    else:  # many radios: one after the other, three rounds
        best = {r.key: (r.channel if r.channel in o else o[0]) for r, o in zip(mine, options, strict=True)}
        for _ in range(3):
            for r, o in zip(mine, options, strict=True):
                best[r.key] = min(o, key=lambda c, r=r: score(best | {r.key: c}))
        best_score = score(best)
    return best, float(best_score or 0)


def _narrower(r: Radio, width: int) -> Radio:
    return Radio(
        r.device, r.radio, r.band, r.channel, width, r.neighbours, r.busy, r.allowed, r.hears, r.htmode
    )


def plan(radios: list[Radio], dfs: bool = False, names: dict[str, str] | None = None) -> dict[str, Any]:
    """Channels for our radios, band by band (see the top). On 5 GHz, when our access points
    can't be kept apart at their width, 40 MHz is tried for the ones that can change it."""
    names = names or {}
    hints: list[str] = []
    out: list[Suggestion] = []
    totals = {"before": 0.0, "after": 0.0}
    for band in ("2g", "5g"):
        mine = [r for r in radios if r.band == band]
        if not mine:
            continue
        by_key = {r.key: r for r in radios}
        found = _assign(mine, by_key, dfs)
        if found is None:
            continue
        best, best_score = found
        if band == "5g" and any(r.width > 40 and r.htmode for r in mine):
            narrow = [_narrower(r, 40) if r.width > 40 and r.htmode else r for r in mine]
            narrow_keys = by_key | {r.key: r for r in narrow}
            other = _assign(narrow, narrow_keys, dfs)
            if other is not None and other[1] < 0.7 * best_score:
                mine, by_key, (best, best_score) = narrow, narrow_keys, other
        current = {r.key: r.channel for r in mine if r.channel}
        spans = [span(best[r.key], 20 if band == "2g" else r.width, band) for r in mine]
        crowded = any(overlap(a, b) for a, b in itertools.combinations(spans, 2))
        if crowded and band == "5g" and not dfs:
            hints.append(
                "5 GHz without radar channels has too little room to keep your access points apart:"
                " allowing radar channels (DFS) gives them more."
            )
        elif crowded:
            hints.append(f"{'2.4' if band == '2g' else '5'} GHz: more access points than channels apart.")
        for r in mine:
            was = next(x for x in radios if x.key == r.key)  # as it is now
            ch = best[r.key]
            after, why = cost(r, ch, best, by_key, names)
            before = (
                cost(was, was.channel, current, {x.key: x for x in radios}, names)[0]
                if was.channel
                else after
            )
            totals["before"] += before
            totals["after"] += after
            htmode = None
            prefix = (re.match(r"[A-Z]+", r.htmode or "") or [None])[0] or "HE"
            if band == "2g" and r.width > 20:
                htmode = f"{prefix}20"
                why.insert(0, "2.4 GHz wider than 20 MHz overlaps most of the band: 20 MHz")
            elif r.width != was.width:
                htmode = f"{prefix}{r.width}"
                why.insert(0, f"{r.width} MHz instead of {was.width}, so your access points don't overlap")
            if was.channel == ch and htmode is None:
                reason = "stays: " + ("; ".join(why) if why else "nothing in the way")
            elif was.channel is None:
                reason = f"fixed instead of automatic: {'; '.join(why) or 'nothing in the way'}"
            else:
                now_why = "; ".join(cost(was, was.channel, current, {x.key: x for x in radios}, names)[1])
                then = "; ".join(why) or "nothing in the way"
                reason = f"now on {was.channel}: {now_why or '—'}. On {ch}: {then}"
            if not r.neighbours and not r.busy:
                reason += " (not scanned: kept apart from your access points only)"
            out.append(
                Suggestion(
                    r.device,
                    r.radio,
                    band,
                    was.channel,
                    ch,
                    20 if band == "2g" else r.width,
                    htmode,
                    reason,
                    round(before, 1),
                    round(after, 1),
                )
            )
    return {
        "radios": [s.view() for s in out],
        "before": round(totals["before"], 1),
        "after": round(totals["after"], 1),
        "dfs": dfs,
        "hints": hints,
    }


def radios_from(
    settings: dict[str, dict[str, Any]], scans: list[dict[str, Any]], fritz: dict[str, list[dict[str, Any]]]
) -> list[Radio]:
    """Our radios from the OpenWrt devices' wireless settings (radio section: band, channel,
    htmode), the FRITZ!Boxes' networks, and the newest scan of each radio."""
    newest: dict[str, dict[str, Any]] = {}
    for s in scans:
        newest[f"{s['device']}/{s['radio']}"] = s
    own_bssids: dict[str, str] = {}
    for s in newest.values():
        for b in s.get("bssids") or []:
            own_bssids[b.lower()] = f"{s['device']}/{s['radio']}"
    out: list[Radio] = []

    def heard(radio: Radio, scan: dict[str, Any]) -> None:
        """What the radio's newest scan heard: our other radios, the neighbours, busy channels."""
        for n in scan.get("neighbours") or []:
            mine = own_bssids.get(str(n.get("bssid") or "").lower())
            if mine and mine != radio.key:
                radio.hears[mine] = max(radio.hears.get(mine, -200), n.get("signal") or -100)
            elif not mine:
                radio.neighbours.append(n)
        radio.busy = {
            _channel_of(int(x["mhz"])): int(x["busy"])
            for x in scan.get("survey") or []
            if x.get("mhz") and x.get("busy") is not None
        }

    for device, values in settings.items():
        for r in values.get("radios") or []:
            band = r.get("band") or ""
            if band not in ("2g", "5g"):
                continue
            ch = r.get("channel")
            scan = newest.get(f"{device}/{r['section']}") or {}
            radio = Radio(
                device,
                r["section"],
                band,
                int(ch) if str(ch).isdigit() else None,
                width_of(r.get("htmode"), band),
                htmode=r.get("htmode"),
                allowed=[
                    f["channel"]
                    for f in scan.get("freqs") or []
                    if f.get("channel") and not f.get("restricted")
                ]
                if scan.get("freqs")
                else None,
            )
            heard(radio, scan)
            out.append(radio)
    for device, networks in fritz.items():
        seen: set[str] = set()
        for n in networks:
            if n.get("guest") or n.get("band") not in ("2g", "5g") or n["band"] in seen:
                continue
            seen.add(n["band"])
            radio = Radio(
                device,
                f"wlan{n['index']}",
                n["band"],
                n.get("channel") or None,
                20 if n["band"] == "2g" else 80,
                allowed=[c for c in n.get("possible_channels") or [] if c] or None,
            )
            heard(radio, newest.get(radio.key) or {})  # its own scan, from its web interface
            out.append(radio)
    return out


def _channel_of(mhz: int) -> int:
    if 2412 <= mhz <= 2472:
        return (mhz - 2407) // 5
    if mhz == 2484:
        return 14
    return (mhz - 5000) // 5


class Scans:
    """Scans kept over time."""

    def __init__(self, folder: Path) -> None:
        self.folder = folder
        self._lock = threading.Lock()

    def add(self, entries: list[dict[str, Any]]) -> None:
        with self._lock:
            self.folder.mkdir(parents=True, exist_ok=True)
            with open(self.folder / "scans.jsonl", "a") as f:
                for e in entries:
                    f.write(json.dumps(e, separators=(",", ":")) + "\n")
            self._prune()

    def all(self, since: float | None = None) -> list[dict[str, Any]]:
        out = []
        with contextlib.suppress(OSError):
            for ln in (self.folder / "scans.jsonl").read_text().splitlines():
                with contextlib.suppress(ValueError):
                    e = json.loads(ln)
                    if since is None or e.get("t", 0) >= since:
                        out.append(e)
        return out

    def _prune(self) -> None:
        keep = self.all(time.time() - KEEP_SCANS)
        path = self.folder / "scans.jsonl"
        if path.stat().st_size > 20 * 2**20 or len(keep) < len(self.all()):
            tmp = path.with_name(f".scans.{os.getpid()}.tmp")
            tmp.write_text("".join(json.dumps(e, separators=(",", ":")) + "\n" for e in keep[-5000:]))
            tmp.replace(path)

    def note_plan(self, applied: dict[str, Any]) -> None:
        self.folder.mkdir(parents=True, exist_ok=True)
        with open(self.folder / "plans.jsonl", "a") as f:
            f.write(json.dumps(applied) + "\n")

    def plans(self) -> list[dict[str, Any]]:
        out = []
        with contextlib.suppress(OSError):
            for ln in (self.folder / "plans.jsonl").read_text().splitlines()[-20:]:
                with contextlib.suppress(ValueError):
                    out.append(json.loads(ln))
        return out


# Findings anyone in reach could see with a phone: what the access points send out (encryption,
# WPS, country, channels), not what only their settings or their clients say.
OVER_THE_AIR = ("encryption:", "open:", "wpa:", "wps:", "country", "channel:", "grid:", "wide:")


def over_the_air(view: dict[str, Any]) -> dict[str, Any]:
    """The Wi-Fi overview as far as a phone scanning nearby would see it, for those who may only
    look: networks with their bands and encryption, the access points' radios and channels, what
    they hear around them. No clients, no password comparison, no read errors, no plans."""
    networks = [
        {k: v for k, v in n.items() if k != "same_key"}
        | {"on": [{k: v for k, v in e.items() if k != "key"} for e in n.get("on") or []]}
        for n in view["networks"]
    ]
    for r in view["radios"]:
        r["clients"] = None
    return view | {
        "networks": networks,
        "clients": [],
        "findings": [f for f in view["findings"] if f["key"].startswith(OVER_THE_AIR)],
        "errors": {},
        "plans": [],
        "over_the_air": True,
    }


def lineup(
    openwrt: dict[str, Any],
    fritz: dict[str, list[dict[str, Any]]],
    fingerprints: dict[tuple[str, int], str | None],
) -> list[dict[str, Any]]:
    """Every network by name, over OpenWrt devices (sync.survey's answer) and FRITZ!Boxes."""
    networks: dict[str, dict[str, Any]] = {}
    for n in openwrt.get("networks") or []:
        net = networks.setdefault(n["ssid"], {"ssid": n["ssid"], "on": []})
        for e in n["on"]:
            net["on"].append(e | {"kind": "openwrt", "guest": False})
    for device, nets in fritz.items():
        for n in nets:
            if not n.get("ssid"):
                continue
            net = networks.setdefault(n["ssid"], {"ssid": n["ssid"], "on": []})
            net["on"].append(
                {
                    "device": device,
                    "section": f"wlan{n['index']}",
                    "radio": f"wlan{n['index']}",
                    "band": n.get("band"),
                    "encryption": n.get("encryption"),
                    "key": fingerprints.get((device, n["index"])),
                    "disabled": not n.get("enabled"),
                    "kind": "fritzbox",
                    "guest": bool(n.get("guest")),
                    "clients": n.get("clients"),
                    "wps": bool(n.get("wps")),
                }
            )
    out = []
    for net in networks.values():
        on = net["on"]
        for e in on:  # not yet read (from_reports): no word yet, and nothing to compare
            e["security"] = None if e.get("pending") else encryption_word(e.get("encryption"))
        known = [e for e in on if not e.get("pending")]
        keys = {e["key"] for e in on if e.get("key")}
        net |= {
            "devices": sorted({e["device"] for e in on}),
            "bands": sorted({e["band"] for e in on if e.get("band")}),
            # Two different fingerprints differ for sure; one alone says nothing about the rest.
            "same_key": False
            if len(keys) > 1
            else (len(keys) == 1 if all(e.get("key") for e in on) else None),
            "security": sorted({e["security"] for e in known}),
            "same_encryption": len({encryption_word(e.get("encryption")) for e in known}) <= 1,
            "pending": len(known) < len(on),
            "off": sorted({e["device"] for e in on if e.get("disabled")}),
            "guest": any(e.get("guest") for e in on),
        }
        out.append(net)
    return sorted(out, key=lambda n: (n["guest"], -len(n["devices"]), n["ssid"]))


def encryption_word(e: str | None) -> str:
    """Encryption, the same words for OpenWrt and FRITZ!Box."""
    return {
        "psk2": "WPA2",
        "psk2+ccmp": "WPA2",
        "11i": "WPA2",
        "sae": "WPA3",
        "WPA3": "WPA3",
        "sae-mixed": "WPA2/WPA3",
        "11iandWPA3": "WPA2/WPA3",
        "psk-mixed": "WPA/WPA2",
        "WPAand11i": "WPA/WPA2",
        "none": "open",
        "None": "open",
        "owe": "OWE",
    }.get(e or "", e or "?")


# --- Clients and settings ----------------------------------------------------------------------

WEAK = -75  # dBm: below, the link is slow and drops
POOR_SNR = 20
SLOW_MBIT = 30


def diagnose(c: dict[str, Any]) -> list[str]:
    """What is off about one client's radio link (short phrases, worst first)."""
    out = []
    signal = c.get("signal")
    if c.get("kind") == "fritzbox":  # the FRITZ!Box says percent
        if isinstance(signal, int) and signal < 30:
            out.append("weak signal")
        if isinstance(c.get("speed"), int) and 0 < c["speed"] < SLOW_MBIT:
            out.append(f"slow ({c['speed']} Mbit/s)")
        return out
    if isinstance(signal, int) and signal < WEAK:
        out.append(f"weak signal ({signal} dBm)")
    snr = c.get("snr")
    if isinstance(snr, int) and snr < POOR_SNR and not (isinstance(signal, int) and signal < WEAK):
        out.append(f"noisy ({snr} dB above the noise)")
    tx = (c.get("tx") or {}).get("mbit")
    if isinstance(tx, int | float) and 0 < tx < SLOW_MBIT:
        out.append(f"slow ({tx:g} Mbit/s to it)")
    if c.get("band") == "2g" and isinstance(signal, int) and signal > -55:
        out.append("on 2.4 GHz while close (5 GHz would be faster)")
    return out


def country_note(countries: list[str], radios: list[dict[str, Any]]) -> str | None:
    """Whether the radios' regulatory country is set and the same everywhere."""
    if (
        any(r.get("country") in ("", "00") for r in radios if r.get("country") is not None)
        or "00" in countries
    ):
        return "a radio has no country set (00: the world's rules, fewer channels and less power)"
    if len(countries) > 1:
        return f"the radios have different countries ({', '.join(countries)}): set one for all"
    return None


# --- What is off (the Wi-Fi page's Findings) ---------------------------------------------------


def merge(parts: list[dict[str, Any]]) -> dict[str, Any]:
    """sync.survey answers of single access points as one: networks and meshes by name, radios
    and errors by device."""
    networks: dict[str, dict[str, Any]] = {}
    mesh: dict[str, list[dict[str, Any]]] = {}
    radios: dict[str, list[dict[str, Any]]] = {}
    errors: dict[str, str] = {}
    for part in parts:
        errors |= part.get("errors") or {}
        radios |= part.get("radios") or {}
        for n in part.get("networks") or []:
            networks.setdefault(n["ssid"], {"ssid": n["ssid"], "on": []})["on"].extend(n["on"])
        for m in part.get("mesh") or []:
            mesh.setdefault(m.get("mesh_id") or "", []).extend(m.get("on") or [])
    for n in networks.values():
        n["devices"] = sorted({e["device"] for e in n["on"]})
    return {
        "errors": errors,
        "networks": list(networks.values()),
        "radios": radios,
        "mesh": [
            {"mesh_id": k, "on": on, "devices": sorted({e["device"] for e in on})} for k, on in mesh.items()
        ],
    }


def from_reports(reports: dict[str, list[dict[str, Any]]]) -> dict[str, Any]:
    """A survey's shape from the OpenWrt devices' last reports (their radios), for while the live
    reading is under way: which networks are on which radio, but not their encryption, password
    or roaming settings (each entry `pending`)."""
    networks: dict[str, dict[str, Any]] = {}
    mesh: dict[str, list[dict[str, Any]]] = {}
    for id, radios in reports.items():
        for r in radios:
            for i in r.get("interfaces") or []:
                if not i.get("ssid"):
                    continue
                entry = {
                    "device": id,
                    "section": i.get("section") or i.get("ifname"),
                    "radio": r.get("name"),
                    "band": r.get("band"),
                    "encryption": None,
                    "key": None,
                    "disabled": bool(r.get("disabled")),
                    "pending": True,
                }
                if i.get("mode") == "mesh":
                    mesh.setdefault(i["ssid"], []).append(entry)
                elif (i.get("mode") or "ap") == "ap":
                    networks.setdefault(i["ssid"], {"ssid": i["ssid"], "on": []})["on"].append(entry)
    for n in networks.values():
        n["devices"] = sorted({e["device"] for e in n["on"]})
    return {
        "errors": {},
        "networks": list(networks.values()),
        "radios": {},
        "mesh": [
            {"mesh_id": k, "on": on, "devices": sorted({e["device"] for e in on})} for k, on in mesh.items()
        ],
    }


def of_members(survey: dict[str, Any], members: list[str]) -> dict[str, Any]:
    """The part of a merged survey on `members` (a group's), as roaming.check reads it."""
    keep = set(members)

    def only(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        out = []
        for n in items:
            on = [e for e in n.get("on") or [] if e["device"] in keep]
            if on:
                out.append(n | {"on": on, "devices": sorted({e["device"] for e in on})})
        return out

    return {
        "networks": only(survey.get("networks") or []),
        "mesh": only(survey.get("mesh") or []),
        "radios": {k: v for k, v in (survey.get("radios") or {}).items() if k in keep},
    }


BAND_WORD = {"2g": "2.4 GHz", "5g": "5 GHz", "6g": "6 GHz"}
# roaming.check's channel findings: the Wi-Fi page has its own, over every radio.
ROAMING_CHANNEL_KINDS = {"channel", "auto", "odd"}
WEAK_LINK = -70  # dBm: a FRITZ!Mesh repeater's Wi-Fi link below this passes on little
SECURITY_OLD = {"WPA/WPA2"}


def _and(items: list[str]) -> str:
    return items[0] if len(items) == 1 else f"{', '.join(items[:-1])} and {items[-1]}"


def findings(
    *,
    networks: list[dict[str, Any]],
    radios: list[dict[str, Any]],
    clients: list[dict[str, Any]],
    errors: dict[str, str],
    country: str | None,
    meshes: list[dict[str, Any]],
    fritz_mesh: dict[str, dict[str, Any]],
    roaming: dict[str, dict[str, Any]],
    scanned: bool,
    names: dict[str, str],
) -> list[dict[str, Any]]:
    """What is off about the Wi-Fi, as sentences with what fixes it: each has a `key`, `level`
    (warning, info), `text`, `fix`, the `devices` it is about, an `action` the page offers
    ({"kind": plan | network | wps-off | setup | clients | scan | roaming | radios, ...}) and the
    alarm keys that say the same (`alarms`: the page shows the alarm instead)."""
    out: list[dict[str, Any]] = []
    name = lambda id: names.get(id, id)  # noqa: E731

    def say(key: str, level: str, text: str, fix: str, devices: list[str], action=None, alarms=None) -> None:
        out.append(
            {
                "key": key,
                "level": level,
                "text": text,
                "fix": fix,
                "devices": sorted(set(devices)),
                "action": action,
                "alarms": alarms or [],
            }
        )

    for id, why in sorted(errors.items()):
        say(
            f"error:{id}",
            "warning",
            f"{name(id)}: its Wi-Fi couldn't be read",
            why,
            [id],
            {"kind": "setup", "device": id},
        )

    # Networks: one password, one encryption, not open.
    for n in networks:
        on = n.get("on") or []
        ssid, devices = n["ssid"], n.get("devices") or []
        action = {"kind": "network", "ssid": ssid}
        if n.get("same_key") is False:
            say(
                f"key:{ssid}",
                "warning",
                f"{ssid}: the passwords differ between access points",
                "Clients ask for the password again when they move: set one password for all",
                devices,
                action,
            )
        if not n.get("same_encryption", True):
            by = {}
            for e in on:
                by.setdefault(e.get("security") or encryption_word(e.get("encryption")), set()).add(
                    name(e["device"])
                )
            how = "; ".join(f"{w} on {', '.join(sorted(d))}" for w, d in sorted(by.items()))
            say(
                f"encryption:{ssid}",
                "warning",
                f"{ssid}: the encryption differs ({how})",
                "Clients may not move between them: one encryption for all",
                devices,
                action,
            )
        words = {
            e.get("security") or encryption_word(e.get("encryption")) for e in on if not e.get("disabled")
        }
        if "open" in words:
            say(
                f"open:{ssid}",
                "info" if n.get("guest") else "warning",
                f"{ssid} is open: no password",
                "Anyone nearby can join and listen in: WPA2/WPA3 with a password",
                devices,
                action,
            )
        elif words & SECURITY_OLD:
            say(
                f"wpa:{ssid}",
                "info",
                f"{ssid} still lets devices in with WPA",
                "WPA is broken; WPA2/WPA3 keeps old devices working",
                devices,
                action,
            )
    wps = sorted(
        {e["device"] for n in networks for e in n.get("on") or [] if e.get("wps") and not e.get("disabled")}
    )
    for id in wps:
        say(
            f"wps:{id}",
            "warning",
            f"{name(id)}: WPS is on",
            "A button or a PIN lets devices in without the password",
            [id],
            {"kind": "wps-off", "device": id},
        )
    if country:
        say(
            "country",
            "warning",
            f"Country: {country}",
            "It decides which channels and how much power are allowed",
            [r["device"] for r in radios if r.get("kind") == "openwrt"],
            {"kind": "radios"},
        )

    # Channels: our radios apart (a mesh needs one channel: its radios don't count).
    meshed = {
        frozenset((a["device"], a.get("radio")) for a in m.get("on") or [] if a.get("radio")) for m in meshes
    }

    def same_mesh(a: dict[str, Any], b: dict[str, Any]) -> bool:
        return any({(a["device"], a["radio"]), (b["device"], b["radio"])} <= m for m in meshed)

    plan = {"kind": "plan"}
    for band in ("2g", "5g", "6g"):
        mine = [r for r in radios if r.get("band") == band and r.get("channel") and not r.get("off")]
        groups: list[list[dict[str, Any]]] = []
        for r in mine:
            near = [
                g
                for g in groups
                if any(
                    not same_mesh(r, o)
                    and overlap(
                        span(r["channel"], r.get("width") or 20, band),
                        span(o["channel"], o.get("width") or 20, band),
                    )
                    for o in g
                )
            ]
            joined = [r] + [x for g in near for x in g]
            groups = [g for g in groups if g not in near] + [joined]
        for g in groups:
            if len({r["device"] for r in g}) < 2:
                continue
            g.sort(key=lambda r: name(r["device"]))
            if len({r["channel"] for r in g}) == 1:
                who = _and([name(r["device"]) for r in g])
                text = f"{BAND_WORD[band]}: {who} share channel {g[0]['channel']}"
            else:
                who = _and([f"{name(r['device'])} ({r['channel']})" for r in g])
                text = f"{BAND_WORD[band]}: {who} overlap"
            say(
                f"channel:{band}:{'+'.join(sorted(f'{r["device"]}/{r["radio"]}' for r in g))}",
                "warning",
                text,
                "Neighbours on one channel take turns: the channel plan spreads them",
                [r["device"] for r in g],
                plan,
            )
        if band == "2g":
            for r in mine:
                if r["channel"] not in CH24:
                    say(
                        f"grid:{r['device']}/{r['radio']}",
                        "info",
                        f"2.4 GHz: {name(r['device'])} is on channel {r['channel']}",
                        "Channels other than 1, 6 and 11 overlap two of them",
                        [r["device"]],
                        plan,
                    )
                if (r.get("width") or 20) > 20:
                    say(
                        f"wide:{r['device']}/{r['radio']}",
                        "info",
                        f"2.4 GHz: {name(r['device'])} uses {r['width']} MHz",
                        "Wider than 20 MHz covers most of the band and disturbs every neighbour",
                        [r["device"]],
                        plan,
                    )

    # FRITZ!Mesh: a repeater far away passes on little.
    for id, mesh in sorted(fritz_mesh.items()):
        members = {m["uid"]: m.get("name") or m.get("model") or m["uid"] for m in mesh.get("members") or []}
        for link in mesh.get("links") or []:
            signal = link.get("signal")
            if link.get("type") == "WLAN" and isinstance(signal, int | float) and signal < WEAK_LINK:
                a, b = members.get(link["a"], link["a"]), members.get(link["b"], link["b"])
                say(
                    f"mesh:{id}:{link['a']}:{link['b']}",
                    "warning",
                    f"{b}: weak Wi-Fi link to {a} ({signal:.0f} dBm)",
                    "A repeater this far out passes on little: closer, or connected by cable",
                    [id],
                )

    # Roaming in groups (roaming.check), without its channel findings.
    for gid, check in sorted(roaming.items()):
        for f in check.get("findings") or []:
            kind = f.get("kind") or ""
            if kind in ROAMING_CHANNEL_KINDS:
                continue
            alarms = (
                [f"roaming:{gid}:{d}:{kind}" for d in f.get("devices") or []]
                if kind in ("usteer", "view", "memory")
                else []
            )
            say(
                f"roaming:{gid}:{kind}:{'+'.join(f.get('devices') or [])}"
                + (f":{f['ssid']}" if f.get("ssid") is not None else ""),
                f.get("level") or "info",
                f["text"],
                f.get("fix") or "",
                f.get("devices") or [],
                {"kind": "roaming", "group": gid} if kind in ("ft", "domain", "kv") else None,
                alarms,
            )

    troubled = [c for c in clients if c.get("issues")]
    if troubled:
        who = [c.get("name") or c.get("mac") or "?" for c in troubled]
        say(
            "clients",
            "warning",
            f"{len(troubled)} client{'s have' if len(troubled) != 1 else ' has'} a weak or slow link",
            f"{', '.join(who[:3])}{' and more' if len(who) > 3 else ''}: an access point nearer helps",
            [c["device"] for c in troubled],
            {"kind": "clients"},
        )
    if radios and not scanned:
        say(
            "scan",
            "info",
            "No scan in the last week",
            "The channel chart and the channel plan need to know what the radios hear",
            [],
            {"kind": "scan"},
        )
    out.sort(key=lambda f: f["level"] != "warning")
    return out
