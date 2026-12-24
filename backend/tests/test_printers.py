"""Printers: IPP, SNMP and mDNS on the wire, an HP's status pages, what is wrong with one, its ink
over time, the alarms, the API and the printers found on the network."""

import struct
import xml.etree.ElementTree as ET
from datetime import UTC, datetime, timedelta
from pathlib import Path

import dns.flags
import dns.message
import dns.rrset
import httpx
import pytest

from kastellan import ipp, mdns, printers, snmp
from kastellan.config import Config

NOW = datetime(2026, 12, 23, 18, 0, tzinfo=UTC)


def attribute(tag: int, name: str, *values: object) -> bytes:
    out = b""
    for i, v in enumerate(values):
        n = name.encode() if i == 0 else b""
        raw = struct.pack(">i", v) if tag in (0x21, 0x23) else bytes([v]) if tag == 0x22 else str(v).encode()
        out += struct.pack(">BH", tag, len(n)) + n + struct.pack(">H", len(raw)) + raw
    return out


def answer(*attributes: bytes, status: int = 0) -> bytes:
    head = struct.pack(">BBHI", 1, 1, status, 1) + b"\x01" + attribute(0x47, "attributes-charset", "utf-8")
    return head + b"\x04" + b"".join(attributes) + b"\x03"


# As an HP Officejet Pro 8100 (2011) answers: it has stopped, and still shows 20 % black.
OFFICEJET = answer(
    attribute(0x23, "printer-state", 5),
    attribute(0x44, "printer-state-reasons", "marker-supply-empty-error", "marker-supply-low-warning"),
    attribute(0x22, "printer-is-accepting-jobs", 1),
    attribute(0x21, "queued-job-count", 0),
    attribute(0x41, "printer-make-and-model", "HP Officejet Pro 8100"),
    attribute(0x41, "printer-device-id", "MFG:HP;MDL:Officejet Pro 8100;CLS:PRINTER;"),
    attribute(0x45, "printer-uuid", "urn:uuid:11111111-2222-3333-4444-555555555555"),
    attribute(0x23, "operations-supported", 2, 4, 8, 11),
    attribute(0x42, "marker-names", "black ink", "cyan ink", "magenta ink", "yellow ink"),
    attribute(0x44, "marker-types", *["inkCartridge"] * 4),
    attribute(0x42, "marker-colors", "#000000", "#00FFFF", "#FF00FF", "#FFFF00"),
    attribute(0x21, "marker-levels", 20, 20, 90, 20),
)
DD = 'xmlns:dd="urn:dd" xmlns:x="urn:x"'
LEDM = {
    "ProductConfigDyn": f"""<x:ProductConfigDyn {DD}><dd:Version><dd:Revision>SVN-IPG-LEDM.121</dd:Revision>
      <dd:Date>2010-09-02</dd:Date></dd:Version><x:ProductInformation><dd:Version>
      <dd:Revision>TSP1FN1547BR</dd:Revision><dd:Date>2015-11-17</dd:Date></dd:Version>
      <dd:PasswordStatus>notSet</dd:PasswordStatus></x:ProductInformation></x:ProductConfigDyn>""",
    "ProductUsageDyn": f"""<x:ProductUsageDyn {DD}><x:PrinterSubunit>
      <dd:TotalImpressions PEID="5082">29034</dd:TotalImpressions><x:UsageByMedia>
      <dd:TotalImpressions>1</dd:TotalImpressions></x:UsageByMedia></x:PrinterSubunit></x:ProductUsageDyn>""",
    "ConsumableConfigDyn": f"""<x:ConsumableConfigDyn {DD}><x:SupportedConsumable>
      <dd:ConsumableTypeEnum>ink</dd:ConsumableTypeEnum><dd:ConsumableLabelCode>K</dd:ConsumableLabelCode>
      <dd:ConsumableSelectibilityNumber>950XL</dd:ConsumableSelectibilityNumber>
      <dd:ConsumableSelectibilityNumber>950</dd:ConsumableSelectibilityNumber>
      <dd:ConsumableSelectibilityNumber>950XL Z20</dd:ConsumableSelectibilityNumber>
      </x:SupportedConsumable></x:ConsumableConfigDyn>""",
    "ProductStatusDyn": f"""<x:ProductStatusDyn {DD}>
      <x:Alert><x:ProductStatusAlertID>shaidOOITooEarlyFailure</x:ProductStatusAlertID>
      <x:Severity>Error</x:Severity><x:AlertDetailsMarkerColor>Black</x:AlertDetailsMarkerColor>
      <x:AlertDetailsConsumableTypeEnum>ink</x:AlertDetailsConsumableTypeEnum></x:Alert>
      <x:Alert><x:ProductStatusAlertID>cartridgeLow</x:ProductStatusAlertID>
      <x:Severity>Info</x:Severity><x:AlertDetailsMarkerColor>Yellow</x:AlertDetailsMarkerColor>
      <x:AlertDetailsConsumableTypeEnum>ink</x:AlertDetailsConsumableTypeEnum></x:Alert>
      </x:ProductStatusDyn>""",
}


def officejet() -> dict:
    reading = printers.from_ipp(ipp.decode(OFFICEJET)[1])
    printers.add_ledm(reading, {k: ET.fromstring(v) for k, v in LEDM.items()})
    return reading | {"endpoint": ["http", "/ipp/printer"]}


def simple(levels: dict[str, int | None], pages: int | None = None, **more: object) -> dict:
    """A reading with these levels."""
    names = attribute(0x42, "marker-names", *levels)
    given = [-2 if v is None else v for v in levels.values()]
    a = ipp.decode(
        answer(attribute(0x23, "printer-state", 3), names, attribute(0x21, "marker-levels", *given))
    )
    return printers.from_ipp(a[1]) | {"pages": pages, "endpoint": ["http", "/ipp/print"]} | more


def test_ipp_answers_are_read_and_broken_ones_refused() -> None:
    nested = b"\x34\x00\x03col\x00\x00" + attribute(0x4A, "", "size") + attribute(0x21, "", 7)
    nested += b"\x37\x00\x00\x00\x00"
    status, a = ipp.decode(answer(nested, b"\x13\x00\x01x\x00\x00", attribute(0x21, "marker-levels", 1, -3)))
    assert status == 0 and a == {"x": [None], "marker-levels": [1, -3]}  # collections are skipped
    for broken in (b"", b"<html>", OFFICEJET[:-20], OFFICEJET[:9]):
        with pytest.raises(ValueError):
            ipp.decode(broken)


async def test_finds_where_a_printer_answers() -> None:
    asked = []

    def old_hp(request: httpx.Request) -> httpx.Response:
        asked.append(str(request.url))
        if request.url.path != "/ipp/printer":
            raise httpx.ReadTimeout("silence")  # as the real one does on a wrong path
        return httpx.Response(200, content=OFFICEJET)

    async with httpx.AsyncClient(transport=httpx.MockTransport(old_hp)) as c:
        at, a = await ipp.printer_attributes(c, "p", ["printer-state"])
        assert at == ipp.Endpoint("http", "/ipp/printer") and a["marker-levels"] == [20, 20, 90, 20]
        asked.clear()
        await ipp.printer_attributes(c, "p", ["printer-state"], at)
        assert asked == ["http://p:631/ipp/printer"]  # straight there the next time

    def hangs_up(request: httpx.Request) -> httpx.Response:
        if request.url.path != "/ipp":
            raise httpx.RemoteProtocolError("Server disconnected without sending a response.")
        return httpx.Response(200, content=OFFICEJET)

    async with httpx.AsyncClient(transport=httpx.MockTransport(hangs_up)) as c:
        assert (await ipp.printer_attributes(c, "p", []))[0] == ipp.Endpoint("http", "/ipp")

    def only_https(request: httpx.Request) -> httpx.Response:
        asked.append(str(request.url))
        return (
            httpx.Response(200, content=OFFICEJET) if request.url.scheme == "https" else httpx.Response(426)
        )

    asked.clear()
    async with httpx.AsyncClient(transport=httpx.MockTransport(only_https)) as c:
        assert (await ipp.printer_attributes(c, "p", []))[0].scheme == "https"
    assert asked == ["http://p:631/ipp/print", "https://p:631/ipp/print"]

    def off(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("off")

    async with httpx.AsyncClient(transport=httpx.MockTransport(off)) as c:
        with pytest.raises(ipp.IppError, match="no answer on port 631"):
            await ipp.printer_attributes(c, "p", [])


def test_an_hp_says_which_cartridge_is_the_trouble() -> None:
    r = officejet()
    assert (r["model"], r["firmware"], r["firmware_date"]) == (
        "HP Officejet Pro 8100",
        "TSP1FN1547BR",
        "2015-11-17",
    )
    assert r["pages"] == 29034 and r["password_set"] is False and r["identify"] is False
    black, cyan, _, yellow = r["supplies"]
    assert black["empty"] and black["level"] == 20 and black["takes"] == ["950XL", "950"]
    assert not cyan["empty"] and not yellow["empty"]  # low is no error
    assert printers.trouble(r) == ["marker-supply-empty"]
    assert printers._why(r) == (
        "out of black ink",
        "it won't print, though it shows 20 % left; takes 950XL or 950",
    )


def test_levels_only_where_the_printer_tells() -> None:
    a = {"marker-names": ["Black", "Waste ink", "Cyan", "Black"], "marker-types": ["ink", "waste-ink", "ink"]}
    a |= {"marker-levels": [-3, 40, 0], "marker-colors": ["none", "none", "#00FFFF#FF00FF"]}
    black, waste, cyan, again = printers.from_ipp(a)["supplies"]
    assert black["level"] is None and not black["empty"]
    assert waste["waste"] and waste["level"] is None  # full or empty? printers disagree
    assert cyan["empty"] and cyan["colors"] == ["#00FFFF", "#FF00FF"]
    assert again["id"] == "black-4" and again["level"] is None


def test_what_counts_as_trouble() -> None:
    def reading(state: int, *reasons: str, jobs: int = 0) -> dict:
        a = {"printer-state": [state], "printer-state-reasons": list(reasons), "queued-job-count": [jobs]}
        return printers.from_ipp(a)

    assert printers.trouble(reading(3, "none")) == []
    assert printers.trouble(reading(3, "media-jam-error")) == ["media-jam"]
    assert printers.trouble(reading(3, "media-empty-error")) == []  # no paper, nothing to print
    assert printers.trouble(reading(3, "media-empty-error", jobs=1)) == ["media-empty"]
    assert printers.trouble(reading(5, "media-empty")) == ["media-empty"]
    assert printers.trouble(reading(3, "marker-supply-low-warning")) == []
    assert printers.trouble(reading(5)) == ["stopped"]


def test_when_a_supply_runs_out_and_pages_a_month() -> None:
    def rows(*points: tuple[int, int, int]) -> list[printers.Row]:
        return [(NOW - timedelta(days=d), {"black": level}, pages) for d, level, pages in points]

    # Refilled 20 days ago; since then 2 % a day, 40 % left.
    refilled = rows((40, 30, 100), (30, 10, 200), (20, 80, 240), (10, 60, 270), (0, 40, 300))
    assert printers.forecast(refilled, "black", NOW) == 20
    assert printers.pages_a_month(refilled, NOW) == 150
    assert printers.forecast(rows((3, 90, 1), (0, 40, 2)), "black", NOW) is None  # too short
    assert printers.forecast(rows((90, 60, 1), (0, 58, 2)), "black", NOW) is None  # hardly used
    assert printers.pages_a_month(rows((30, 1, 9000), (5, 1, 10), (0, 1, 20)), NOW) is None  # a new counter


def test_the_store_keeps_readings_over_a_restart(tmp_path: Path) -> None:
    store = printers.Store(tmp_path)
    start = NOW - timedelta(days=30)
    assert store.note("p", "p.lan", simple({"Black ink": 90}, 100), start)
    assert not store.note("p", "p.lan", simple({"Black ink": 90}, 100), start + timedelta(minutes=5))
    for day in range(1, 31):
        store.note("p", "p.lan", simple({"Black ink": 90 - 2 * day}, 100 + day), start + timedelta(days=day))
    store.save()
    again = printers.Store(tmp_path)
    assert again.last("p", "p.lan")[0]["supplies"][0]["level"] == 30
    assert again.last("p", "elsewhere") is None  # another address: not known to be the same
    assert again.days_left("p", NOW) == {"black-ink": 15}
    seen = again.view("p", again.last("p", "p.lan")[0], NOW, 30)
    assert seen["pages_month"] == 30 and seen["supplies"][0]["low"] and seen["supplies"][0]["days_left"] == 15
    assert "uuid" not in seen and "endpoint" not in seen
    again.note("p", "p.lan", simple({"Black ink": 80}, 5, uuid="another"), NOW)
    assert again.days_left("p", NOW) == {}  # another printer at this address starts afresh
    (tmp_path / "printers.json").write_text('{"p": {"rows": 3}}')
    assert printers.Store(tmp_path).last("p", "p.lan") is None


def test_printers_may_be_off_unless_said_otherwise() -> None:
    def always_on(**more: object) -> bool:
        return (
            Config.model_validate({"devices": {"p": {"host": "p", "kind": "printer", **more}}})
            .devices["p"]
            .always_on
        )

    assert always_on() is False and always_on(always_on=True) is True


@pytest.fixture
def hub(admin_client, monkeypatch: pytest.MonkeyPatch):
    async def asleep(*_: object) -> None:
        raise ipp.IppError("no answer")

    async def nobody() -> list:
        return []

    monkeypatch.setattr(printers, "read", asleep)
    monkeypatch.setattr(mdns, "printers", nobody)
    client = admin_client("devices:\n  p: {host: 127.0.0.1, name: Office, kind: printer, checks: []}\n")
    client.app.state.hub.client = client
    return client.app.state.hub


def judge(hub, reading: dict, *ago: float) -> tuple[dict, set[str]]:
    """The alarms after reading this so many seconds ago each."""
    now = datetime.now(UTC)
    hub.started = now - timedelta(days=1)
    hub.printers.forget(set())
    for s in ago:
        hub.printers.note("p", "127.0.0.1", reading, now - timedelta(seconds=s))
        hub._set_printer(hub.monitor.status["p"], reading, now - timedelta(seconds=s))
    unjudged: set[str] = set()
    return {p.key: p for p in printers.problems(hub, now, unjudged)}, unjudged


def test_alarms_for_a_stopped_printer_and_low_ink(hub) -> None:
    found, unjudged = judge(hub, officejet(), 0)
    # Once isn't enough (someone may be changing the cartridge); an open alarm stays meanwhile.
    assert "printer:p:stopped" not in found and "printer:p:stopped" in unjudged
    found, unjudged = judge(hub, officejet(), 300, 0)
    assert set(found) == {"printer:p:stopped", "printer:p:supply:cyan-ink", "printer:p:supply:yellow-ink"}
    stopped = found["printer:p:stopped"]
    assert stopped.title == "Office has stopped: out of black ink" and stopped.severity == "warning"
    assert "takes 950XL or 950" in stopped.detail
    # Black is in that alarm; if "low" was open before, it stays rather than "resolve".
    assert unjudged == {"printer:p:supply:black-ink"}
    assert found["printer:p:supply:cyan-ink"].title == "Office: cyan ink low (20 %)"


def test_a_printer_that_is_off_keeps_its_alarms_as_they_are(hub) -> None:
    found, unjudged = judge(hub, simple({"Black ink": 5}), 3600)
    assert not found and unjudged == {"printer:p:*"}


def test_ink_alarms_follow_the_setting(hub) -> None:
    hub.config.alarms.ink_warning = 0
    assert judge(hub, simple({"Black ink": 1}), 0)[0] == {}
    hub.config.alarms.ink_warning = 10
    assert judge(hub, simple({"Black ink": 11, "Cyan ink": 10}), 0)[0].keys() == {"printer:p:supply:cyan-ink"}


def test_the_api_shows_the_printer_and_identifies_it(hub, monkeypatch: pytest.MonkeyPatch) -> None:
    client, asked = hub.client, []
    assert client.post("/api/devices/p/printer/identify").status_code == 404  # not read yet

    async def identify(host: str, reading: dict) -> None:
        asked.append(host)

    monkeypatch.setattr(printers, "identify", identify)
    judge(hub, officejet(), 0)
    d = client.get("/api/devices").json()[0]
    assert d["printer"]["why"] == "out of black ink" and d["info"]["firmware"] == "TSP1FN1547BR"
    assert client.post("/api/devices/p/printer/identify").status_code == 400  # it can't
    judge(hub, officejet() | {"identify": True}, 0)
    assert client.post("/api/devices/p/printer/identify").json() == {"done": True}
    assert asked == ["127.0.0.1"]
    log = (hub.settings.data / "audit.log").read_text()
    assert '"printer.identify"' in log and '"outcome": "done"' in log


def announcement(flush: int = 0) -> bytes:
    """As an Epson answers a question for printers (`flush`: mDNS's own bit in the class)."""
    m = dns.message.make_response(dns.message.make_query("_ipp._tcp.local.", "PTR"))
    me = "Office\\032Epson._ipp._tcp.local."
    m.answer.append(dns.rrset.from_text("_ipp._tcp.local.", 10, "IN", "PTR", me))
    txt = '"rp=ipp/print" "ty=EPSON ET-4800 Series" "UUID=cfe92100-aaaa-bbbb-cccc-000000000001"'
    m.additional.append(dns.rrset.from_text(me, 10, "IN", "TXT", txt))
    m.additional.append(dns.rrset.from_text(me, 10, "IN", "SRV", "0 0 631 epson.local."))
    m.additional.append(dns.rrset.from_text("epson.local.", 10, "IN", "A", "192.168.1.9"))
    wire = m.to_wire()
    return wire.replace(b"\x00\x21\x00\x01", b"\x00\x21\x80\x01") if flush else wire


def test_printers_that_announce_themselves() -> None:
    epson = mdns.Announced("EPSON ET-4800 Series", "192.168.1.9", "cfe92100-aaaa-bbbb-cccc-000000000001")
    assert mdns.parse(announcement(), "192.168.1.9") == [epson]
    assert mdns.parse(announcement(flush=1), "192.168.1.9") == [epson]
    for junk in (b"", b"\x00" * 12, b"\xff" * 40, announcement()[:-9]):
        assert mdns.parse(junk, "192.168.1.9") == []


def test_found_printers_are_suggested_once(hub) -> None:
    client = hub.client
    epson, hp = mdns.Announced("Epson", "192.168.1.9", None), mdns.Announced("HP", "192.168.1.8", "abc-1")
    here = mdns.Announced("Mine", "127.0.0.1", None)
    hub._printers_seen = {p.address: (p, float("inf")) for p in (epson, hp, here)}
    leases = [{"mac": "02:00:00:00:00:01", "name": "EPSON123", "address": "192.168.1.9"}]
    hub.monitor.status["p"].router = {"dhcp": {"leases": leases}}
    found = client.get("/api/discovered").json()
    assert [(f["id"], f["name"], f["printer"]) for f in found] == [
        ("02:00:00:00:00:01", "Epson", True),  # the router's entry, known to be a printer
        ("printer:abc-1", "HP", True),
    ]
    for f in found:
        assert client.post(f"/api/discovered/{f['id']}/ignore").status_code == 200
    assert client.get("/api/discovered").json() == []


def test_snmp_asks_for_one_number() -> None:
    # A v2c GET of prtMarkerLifeCount.1.1 (request id 1), and an answer to it: a Counter32.
    request = "302a02010104067075626c6963a01d0201010201000201003012301006" + "0c2b060102012b0a020104010105 00"
    assert snmp.encode(snmp.PAGES, 1) == bytes.fromhex(request)
    said = "302c02010104067075626c6963a21f0201010201000201003014301206" + "0c2b060102012b0a020104010141020521"
    assert snmp.decode(bytes.fromhex(said), snmp.PAGES, 1) == 1313
    assert snmp.decode(bytes.fromhex(said), snmp.PAGES, 2) is None  # another question's
    assert snmp.decode(bytes.fromhex(said)[:-4], snmp.PAGES, 1) is None
    assert snmp.decode(b"", snmp.PAGES, 1) is None
