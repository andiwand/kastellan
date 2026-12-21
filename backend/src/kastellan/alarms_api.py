"""Alarms over HTTP: the open ones, acknowledging, dismissing, muting a device, maintenance, a test
notification."""

from __future__ import annotations

import re
import time
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from . import maintenance, notify
from .alarms import Message, Severity
from .auth_api import client_address, require_admin

if TYPE_CHECKING:
    from .hub import Hub


class Ack(BaseModel):
    note: str = Field(default="", max_length=500)


class Dismiss(BaseModel):
    note: str = Field(default="", max_length=500)
    # For an issue that isn't an alarm (the page's own: updates:<device>:security, ...), what it
    # said, so the list of dismissed issues can name it; an alarm's own title wins.
    title: str = Field(default="", max_length=300)
    device: str | None = Field(default=None, max_length=100)


# An issue's key as alarms.py and attention.ts make them ("hubbackup", "vuln:sv1:service ssh:CVE-…"):
# a word, maybe more after a colon; printable, bounded.
DISMISSABLE_KEY = re.compile(r"^[a-z][a-z0-9_-]{0,40}(:[^\x00-\x1f\x7f]{1,300})?$")
MAX_DISMISSED = 2000


class Mute(BaseModel):
    minutes: int = Field(ge=0, le=60 * 24 * 30)  # 0 unmutes


class Maintenance(BaseModel):
    minutes: int = Field(ge=0, le=60 * 24 * 7)  # 0 ends it
    reason: str = Field(default="", max_length=200)


def router(hub: Hub) -> APIRouter:
    api = APIRouter(prefix="/api")

    @api.get("/alarms")
    def alarms() -> dict[str, Any]:
        now = datetime.now(UTC)
        return {
            "open": [asdict(a) for a in hub.alarms.open.values()],
            "muted": hub.alarms.muted_now(now),
            "dismissed": hub.alarms.dismissed,
            "maintenance": {
                k: asdict(a) for k, a in maintenance.active(hub.config, now, hub.alarms.maintenance).items()
            },
            "windows": maintenance.upcoming(hub.config, now),
            "channels": len(hub.config.notify),
            "limits": {
                "disk_warning": hub.config.alarms.disk_warning,
                "disk_critical": hub.config.alarms.disk_critical,
                "disk_days": hub.config.alarms.disk_days,
            },
            # The dead man's switch: on (a URL is set), when it was last reached, and why not.
            "heartbeat": {
                "on": bool(hub.config.heartbeat),
                "last": hub.heartbeat_ok,
                "error": hub.heartbeat_error,
            },
        }

    @api.post("/alarms/{key:path}/ack")
    def acknowledge(key: str, body: Ack, request: Request) -> dict[str, Any]:
        w = require_admin(request)
        alarm = hub.alarms.acknowledge(key, w.user, body.note, datetime.now(UTC))
        if alarm is None:
            raise HTTPException(404, "no such open alarm")
        hub.audit.record("alarm.ack", w.user, client_address(request.scope), alarm=key, note=body.note)
        return asdict(alarm)

    @api.post("/alarms/{key:path}/dismiss")
    def dismiss(key: str, body: Dismiss, request: Request) -> dict[str, Any]:
        """Set an issue aside for good: off the list, no messages, until it is restored."""
        w = require_admin(request)
        if not DISMISSABLE_KEY.fullmatch(key):
            raise HTTPException(400, "not an issue's key")
        if key not in hub.alarms.dismissed and len(hub.alarms.dismissed) >= MAX_DISMISSED:
            raise HTTPException(400, f"{MAX_DISMISSED} issues dismissed already; restore some first")
        entry = hub.alarms.dismiss(key, w.user, body.note, body.title, body.device, datetime.now(UTC))
        hub.audit.record("alarm.dismiss", w.user, client_address(request.scope), alarm=key, note=body.note)
        return {"key": key, **entry}

    @api.delete("/alarms/{key:path}/dismiss")
    def restore(key: str, request: Request) -> dict[str, Any]:
        w = require_admin(request)
        if not hub.alarms.restore(key, w.user, datetime.now(UTC)):
            raise HTTPException(404, "not dismissed")
        hub.audit.record("alarm.restore", w.user, client_address(request.scope), alarm=key)
        return {"key": key}

    @api.post("/devices/{id}/mute")
    def mute(id: str, body: Mute, request: Request) -> dict[str, Any]:
        w = require_admin(request)
        if id not in hub.config.devices:
            raise HTTPException(404, "no such device")
        until = datetime.now(UTC) + timedelta(minutes=body.minutes) if body.minutes else None
        hub.alarms.mute(id, until)
        hub.audit.record(
            "device.mute", w.user, client_address(request.scope), device=id, minutes=body.minutes
        )
        return {"device": id, "muted_until": until}

    def start_maintenance(request: Request, devices: list[str], body: Maintenance, **what: str) -> dict:
        w = require_admin(request)
        until = datetime.now(UTC) + timedelta(minutes=body.minutes) if body.minutes else None
        for id in devices:
            hub.alarms.start_maintenance(id, until, body.reason.strip(), w.user)
        hub.audit.record(
            "device.maintenance" if until else "device.maintenance.end",
            w.user,
            client_address(request.scope),
            minutes=body.minutes,
            reason=body.reason,
            **what,
        )
        return {"devices": devices, "until": until}

    @api.post("/devices/{id}/maintenance")
    async def device_maintenance(id: str, body: Maintenance, request: Request) -> dict[str, Any]:
        if id not in hub.config.devices:
            raise HTTPException(404, "no such device")
        return start_maintenance(request, [id], body, device=id)

    @api.post("/groups/{id}/maintenance")
    async def group_maintenance(id: str, body: Maintenance, request: Request) -> dict[str, Any]:
        group = hub.config.groups.get(id)
        if group is None:
            raise HTTPException(404, "no such group")
        return start_maintenance(request, list(group.devices), body, group=id)

    last_test = [0.0]

    @api.post("/notify/test")
    async def test(request: Request) -> dict[str, int]:
        w = require_admin(request)
        if time.monotonic() - last_test[0] < 60:
            raise HTTPException(429, "one test a minute")
        last_test[0] = time.monotonic()
        if not hub.config.notify:
            raise HTTPException(400, "no notify: channels in config.yaml")
        message = Message(Severity.CRITICAL, "Kastellan test", f"sent by {w.user or 'an admin'}")
        failed = await notify.send(
            hub.config.notify, [message], datetime.now(UTC), push=hub.push, secrets=hub.secrets.get
        )
        hub.audit.record("notify.test", w.user, client_address(request.scope))
        if failed:
            raise HTTPException(502, f"{len(failed)} of {len(hub.config.notify)} channels failed")
        return {"channels": len(hub.config.notify)}

    return api
