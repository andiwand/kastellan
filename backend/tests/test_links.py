"""Ethernet ports (links.py) and TP-Link Easy Smart switches (easysmart.py), on a made-up switch."""

from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qs

import httpx
import pytest

from kastellan import easysmart, links
from kastellan.config import Device
from kastellan.openwrt.client import ports_of

SYSTEM = """<script>var info_ds = {
descriStr:["Rack &amp; attic"],
macStr:["02:00:00:00:00:01"],
ipStr:["192.0.2.5"],
firmwareStr:["1.0.0 Build 20200101 Rel.1"],
hardwareStr:["TL-SG105E 1.0"]
};</script>"""
SETTINGS = """<script>var max_port_num = 5;
var all_info = {
state:[1,1,1,0,1,0,0],
trunk_info:[0,0,0,0,0,0,0],
spd_cfg:[1,1,5,1,1,0,0],
spd_act:[6,5,5,0,3,0,0],
fc_cfg:[0,0,0,0,0,0,0]
};</script>"""
STATISTICS = """<script>var max_port_num = 5;
var all_info = {
state:[1,1,1,0,1,0,0],
link_status:[6,5,5,0,3,0,0],
pkts:[100,0,200,0,10,1,20,2,5,0,5,0,0,0,0,0,7,0,8,0,0,0]
};</script>"""
LOGIN = '<form action="/logon.cgi"></form><script>var logonInfo = new Array(\n1,\n0,0);</script>'


class FakeSwitch:
    """Remembers who is signed in, without a cookie, as the old firmware does."""

    def __init__(self) -> None:
        self.signed_in = False
        self.asked: list[str] = []
        self.pages = {
            "/SystemInfoRpm.htm": SYSTEM,
            "/PortSettingRpm.htm": SETTINGS,
            "/PortStatisticsRpm.htm": STATISTICS,
        }

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.asked.append(f"{request.method} {path}")
        if path == "/logon.cgi":
            form = parse_qs(request.content.decode())
            self.signed_in = form == {"username": ["admin"], "password": ["pw"], "logon": ["Login"]}
            return httpx.Response(200, text="" if self.signed_in else LOGIN)
        if path == "/Logout.htm":
            self.signed_in = False
        if not self.signed_in:
            return httpx.Response(401, text=LOGIN)
        return httpx.Response(200, text=self.pages[path])

    async def read(self, password: str = "pw") -> dict:
        return await easysmart.read("switch", 80, "admin", password, httpx.MockTransport(self.handle))


async def test_a_switch_is_read_and_signed_out_of() -> None:
    switch = FakeSwitch()
    r = await switch.read()
    assert (r["model"], r["hardware"], r["name"]) == ("TL-SG105E", "1.0", "Rack & attic")
    assert r["firmware"] == "1.0.0 Build 20200101 Rel.1"
    keys = ("id", "up", "speed", "duplex", "configured", "good", "bad")
    seen = [tuple(p[k] for k in keys) for p in r["ports"]]
    assert seen == [
        ("1", True, 1000, "full", "auto", 300, 0),
        ("2", True, 100, "full", "auto", 30, 3),
        ("3", True, 100, "full", "100 full", 10, 0),
        ("4", False, None, None, "auto", 0, 0),
        ("5", True, 10, "full", "auto", 15, 0),
    ]
    assert not r["ports"][3]["enabled"]
    # Reading changes nothing: the login and the logout are all but plain page views.
    assert switch.asked == [
        "POST /logon.cgi",
        "GET /SystemInfoRpm.htm",
        "GET /PortSettingRpm.htm",
        "GET /PortStatisticsRpm.htm",
        "GET /Logout.htm",
    ]
    assert not switch.signed_in


async def test_a_refused_login_and_an_unknown_page_are_errors() -> None:
    switch = FakeSwitch()
    with pytest.raises(easysmart.LoginRefused, match="refused the login"):
        await switch.read("wrong")
    switch.pages["/PortStatisticsRpm.htm"] = STATISTICS.replace("pkts", "other")
    with pytest.raises(easysmart.SwitchError, match="Port Statistics page"):
        await switch.read()
    assert not switch.signed_in  # signed out all the same

    def off(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("off")

    with pytest.raises(easysmart.SwitchError, match="no answer"):
        await easysmart.read("switch", 80, "admin", "pw", httpx.MockTransport(off))


def ethernet(speed: str, carrier: bool = True, partner: tuple = (), errors: int = 0, **more: object) -> dict:
    return {
        "present": True,
        "up": True,
        "carrier": carrier,
        "speed": speed,
        "autoneg": True,
        "link-supported": ["10baseT-H", "100baseT-F", "1000baseT-F"],
        "link-advertising": ["10baseT-H", "100baseT-F", "1000baseT-F"],
        "link-partner-advertising": list(partner),
        "statistics": {"rx_packets": 10, "tx_packets": 5, "rx_errors": errors, "tx_errors": 0},
        **more,
    }


def test_openwrts_sockets_among_its_devices() -> None:
    gigabit = ("100baseT-F", "1000baseT-F")
    ports = ports_of(
        {
            "br-lan": {"present": True, "type": "bridge", "speed": "1000F", "carrier": True},
            "eth0": ethernet("1000F", autoneg=False),  # the processor's link to the switch chip
            "lan1": ethernet("100F", partner=gigabit, errors=4, devtype="dsa"),
            "lan2": ethernet("-1F", carrier=False, devtype="dsa"),
            "lan1.10": ethernet("100F"),
            "wan": ethernet("1000F", partner=gigabit),
            "phy0-ap0": {"present": True, "carrier": True, "devtype": "wlan"},
        }
    )
    assert [(p["id"], p["up"], p["speed"], p["common"], p["bad"]) for p in ports] == [
        ("lan1", True, 100, 1000, 4),
        ("lan2", False, None, None, 0),
        ("wan", True, 1000, 1000, 0),
    ]


CONFIG = """
devices:
  sw:
    host: 10.0.0.5
    name: Rack
    kind: switch
    checks: []
    easysmart: {}
    ports:
      2: {name: Attic}
      3: {device: pc}
  pc: {host: 192.0.2.6, name: PC, kind: pc}
"""


@pytest.fixture
def hub(admin_client, monkeypatch: pytest.MonkeyPatch):
    async def never(*_: object) -> dict:
        raise easysmart.SwitchError("no answer")

    monkeypatch.setattr(easysmart, "read", never)
    client = admin_client(CONFIG)
    client.app.state.hub.client = client
    return client.app.state.hub


def look(hub, *readings: tuple[float, list[dict]]) -> tuple[dict, set[str]]:
    """The alarms after these readings, each so many seconds ago."""
    now = datetime.now(UTC)
    hub.started = now - timedelta(days=1)
    status, device = hub.monitor.status["sw"], hub.config.devices["sw"]
    for ago, ports in readings:
        at = now - timedelta(seconds=ago)
        status.switch, status.switch_checked = {"ports": ports}, at
        hub.links.note("sw", device, ports, at, links.asleep(hub))
    unjudged: set[str] = set()
    return {p.key: p for p in links.problems(hub, now, unjudged)}, unjudged


def at_speed(speed: int, id: str = "2", **more: object) -> list[dict]:
    return [links.port(id, speed > 0, speed or None, "full", **more)]


def test_a_port_that_fell_back_is_an_alarm(hub) -> None:
    assert look(hub, (7200, at_speed(100)), (0, at_speed(100))) == ({}, set())  # never faster: fine
    found, unjudged = look(hub, (2000, at_speed(1000)), (0, at_speed(100)))
    assert not found and unjudged == {"link:sw:2:slow"}  # seen once: perhaps still negotiating
    hub.links.forget(set())
    found, _ = look(hub, (2000, at_speed(1000)), (1000, at_speed(100)), (0, at_speed(100)))
    assert found["link:sw:2:slow"].title == "Rack: port 2 (Attic) links at 100 Mbit/s instead of 1 Gbit/s"
    [port] = hub.client.get("/api/devices").json()[0]["ports"]
    assert port["slow"] and port["expected"] == 1000 and port["name"] == "Attic"
    # Unplugged, or fast again: over.
    assert not look(hub, (0, at_speed(0)))[0] and not look(hub, (0, at_speed(1000)))[0]
    # An old reading says nothing: an open alarm stays.
    assert look(hub, (9000, at_speed(100))) == ({}, {"link:sw:*"})


def test_what_a_port_should_link_at(hub, tmp_path: Path) -> None:
    store, device = links.Store(tmp_path / "x"), Device(host="a", ports={1: {"speed": 100}})
    [set_here] = at_speed(100, "1", common=1000)
    assert store.expected("d", device, set_here) == 100  # config.yaml decides
    [offered] = at_speed(100, common=1000)
    assert store.slow("d", device, offered)  # both ends can do more, though it never did
    [fixed] = at_speed(100, common=1000, limit=100)
    assert not store.slow("d", device, fixed)  # set to 100 on the switch itself
    now = datetime.now(UTC)
    assert store.note("d", device, at_speed(1000), now) and not store.note("d", device, at_speed(1000), now)
    store.save(store.dump())
    [slower] = at_speed(100)
    assert links.Store(tmp_path / "x").expected("d", device, slower) == 1000  # over a restart
    store.note("d", device.model_copy(update={"host": "b"}), at_speed(100), now)
    assert store.expected("d", device, slower) == 100  # another device at that id


def test_a_pc_that_is_off_may_link_slowly(hub) -> None:
    readings = (4000, at_speed(1000, "3")), (2000, at_speed(100, "3")), (0, at_speed(100, "3"))
    check = next(iter(hub.monitor.status["pc"].checks.values()))
    check.up = False
    assert not look(hub, *readings)[0]
    check.up = True
    assert not look(hub)[0]  # it just woke: the slow link is from when it slept
    assert "link:sw:3:slow" in look(hub, *readings)[0]


def test_bad_packets_that_keep_coming(hub) -> None:
    def counted(*bad: int) -> dict:
        n = len(bad)
        return look(hub, *((900 * (n - 1 - i), at_speed(1000, bad=b, good=1)) for i, b in enumerate(bad)))[0]

    assert not counted(5000, 5000, 5000, 5000)  # old ones
    hub.links.forget(set())
    assert not counted(0, 400, 400, 400)  # once: a cable being plugged in
    hub.links.forget(set())
    assert "link:sw:2:errors" in counted(0, 40, 80, 130)
    assert not counted(3, 4)  # the switch restarted, its counters too


def test_setting_a_switch_up_and_forgetting_it(hub, monkeypatch: pytest.MonkeyPatch) -> None:
    client, url = hub.client, "/api/devices/sw/easysmart"

    async def read(host: str, port: int, user: str, password: str) -> dict:
        assert (host, port, user) == ("10.0.0.5", 80, "admin")
        if password != "pw":
            raise easysmart.LoginRefused("the switch refused the login")
        return easysmart.parse(SYSTEM, SETTINGS, STATISTICS)

    monkeypatch.setattr(easysmart, "read", read)
    assert client.delete(url).json() == {"removed": True}
    assert "easysmart" not in hub.settings.config.read_text()

    assert client.post(f"{url}/setup", json={"password": "wrong"}).status_code == 409
    assert not hub.secrets.has("easysmart-sw") and hub.config.devices["sw"].easysmart is None
    r = client.post(f"{url}/setup", json={"password": "pw"})
    assert r.json() == {"model": "TL-SG105E", "firmware": "1.0.0 Build 20200101 Rel.1", "ports": 5}
    assert hub.secrets.get("easysmart-sw") == "pw" and hub.config.devices["sw"].easysmart is not None
    d = client.get("/api/devices").json()[0]
    assert d["easysmart"] and d["info"]["model"] == "TL-SG105E" and len(d["ports"]) == 5
    audit = (hub.settings.data / "audit.log").read_text()
    assert '"easysmart.setup"' in audit and '"pw"' not in audit and "wrong" not in audit
    # A form may not overwrite it, and it is gone with the login.
    assert client.put("/api/secrets/easysmart-sw", json={"value": "x"}).status_code == 403
    client.delete(url)
    assert not hub.secrets.has("easysmart-sw")


def test_a_password_never_crosses_the_internet_in_the_clear(admin_client) -> None:
    c = admin_client("devices:\n  sw: {host: 9.9.9.9, kind: switch, checks: []}\n")
    assert c.post("/api/devices/sw/easysmart/setup", json={"password": "pw"}).status_code == 400


def test_naming_the_ports(hub) -> None:
    client, url = hub.client, "/api/devices/sw/ports"
    version = client.get("/api/devices/sw/form").json()["version"]
    ports = {"1": {"name": "Uplink", "speed": 1000}, "2": {"name": ""}, "3": {"device": "pc"}}
    assert client.put(url, json={"ports": {"1": {"device": "x"}}, "version": version}).status_code == 400
    assert client.put(url, json={"ports": ports, "version": "old"}).status_code == 409
    assert client.put(url, json={"ports": ports, "version": version}).status_code == 200
    now = hub.config.devices["sw"].ports
    assert now.keys() == {"1", "3"} and now["1"].speed == 1000 and now["3"].device == "pc"
    assert client.delete("/api/devices/pc").status_code == 200  # the port outlives its device
    assert hub.config.devices["sw"].ports["3"].device is None
